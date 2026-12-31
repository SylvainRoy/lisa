"""Import and export of the whole graph as a `PersonalGraph` YAML document.

Entities are mapped onto the graph as by the extraction step. Imported relationships
carry no `sources`, so ingestion never removes them.
"""

import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from lisa.common import git_utils
from lisa.common.config import Config, markdown_dir, ontology_dir
from lisa.common.neo4j_client import STATE_ID
from lisa.common.paths import nfc
from lisa.ingestion import manifest
from lisa.ingestion.entity_resolution import resolve_entities
from lisa.ingestion.graph_step import (
    SCHEMA_STATEMENTS,
    Node,
    Relation,
    map_entity,
    merge_node,
    merge_relation,
    relation_slot,
)
from lisa.ingestion.ontology import ENTITY_ID_RE, Ontology
from lisa.ingestion.pipeline import Services

ROOT = "PersonalGraph"
BATCH_SIZE = 500
logger = logging.getLogger("lisa.ingestion.graph_io")
# Evidence slots and the relationship each becomes.
EVIDENCE = {
    "evidence": "SUPPORTED_BY",
    "supporting_evidence": "SUPPORTED_BY",
    "contradicting_evidence": "CONTRADICTED_BY",
}
OWNER = "lisa_owner"
# Node properties written by Lisa that are not part of the ontology.
INTERNAL = {"id", "path", "last_ingested", OWNER}
DOCUMENT_DEFAULTS = {"document_type": "other", "authority": "unknown"}
_URL_ID_RE = re.compile(r"(?:/d/|/folders/|[?&]id=)([A-Za-z0-9_-]+)")


# --- YAML -------------------------------------------------------------------


class _Loader(yaml.SafeLoader):
    """YAML 1.2 scalars: dates stay strings, `NO` is Norway and `0123` keeps its zero."""


_Loader.yaml_implicit_resolvers = {
    first: [
        (tag, pattern)
        for tag, pattern in resolvers
        if tag.split(":")[-1] not in ("bool", "int", "timestamp")
    ]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), "tTfF"
)
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$"), "-+0123456789"
)


# --- Import -----------------------------------------------------------------


@dataclass
class Evidence:
    source: str
    target: str
    type: str
    properties: dict[str, Any]


@dataclass
class GraphData:
    nodes: list[Node] = field(default_factory=list)
    documents: list[Node] = field(default_factory=list)
    relations: list[Relation] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    owner: str | None = None
    warnings: list[str] = field(default_factory=list)


def _collections(ontology: Ontology) -> dict[str, str]:
    """Collection name -> class, in the ontology's order."""
    return {
        name: slot.range
        for name, slot in ontology.slots(ROOT).items()
        if slot.multivalued and ontology.is_identified(slot.range)
    }


def _add_entity(data: GraphData, ontology: Ontology, cls: str, entity: Any, where: str) -> None:
    if not isinstance(entity, dict):
        data.warnings.append(f"{where}: not a mapping, skipped")
        return
    entity_id = entity.get("id")
    if not isinstance(entity_id, str) or not ENTITY_ID_RE.match(entity_id):
        data.warnings.append(f"{where}: invalid id {entity_id!r}, skipped")
        return
    given = {k: v for k, v in entity.items() if k != "id"}
    properties = ontology.clean(cls, given, data.warnings, entity_id, managed={"id"})
    if missing := ontology.missing_required(cls, properties):
        data.warnings.append(f"{entity_id}: missing required {', '.join(missing)}")

    for slot, relation_type in EVIDENCE.items():
        for reference in properties.pop(slot, []):
            if "document" not in reference:
                data.warnings.append(f"{entity_id}.{slot}: no document, skipped")
                continue
            values = {k: v for k, v in reference.items() if k != "document"}
            if "quote" in values:
                values["excerpt"] = values.pop("quote")
            values["slot"] = slot
            data.evidence.append(Evidence(entity_id, reference["document"], relation_type, values))

    scalars, lists, relations = map_entity(ontology, cls, entity_id, properties)
    data.relations += relations
    if cls == "Document":
        data.documents.append(Node(entity_id, ["Document"], scalars, lists, {}))
    else:
        data.nodes.append(Node(entity_id, ontology.labels(cls), scalars, lists, {}))


def parse_graph(ontology: Ontology, text: str) -> GraphData:
    """Validate the YAML; what is invalid is left out and reported in `warnings`."""
    content = yaml.load(text, Loader=_Loader)
    if not isinstance(content, dict):
        raise ValueError("The file is not a PersonalGraph mapping")
    data = GraphData()
    collections = _collections(ontology)
    for key, value in content.items():
        if key == "owner" or value is None:
            continue
        if key not in collections:
            data.warnings.append(f"unknown collection {key}, skipped")
        elif not isinstance(value, list):
            data.warnings.append(f"{key}: not a list, skipped")
        else:
            for index, entity in enumerate(value):
                _add_entity(data, ontology, collections[key], entity, f"{key}[{index}]")

    ids = Counter(node.id for node in [*data.nodes, *data.documents])
    data.warnings += [f"{i}: listed {n} times, merged" for i, n in ids.items() if n > 1]

    owner = content.get("owner")
    if isinstance(owner, dict):
        if set(owner) - {"id"}:
            _add_entity(data, ontology, "Person", owner, "owner")
        owner = owner.get("id")
    if owner is not None:
        if isinstance(owner, str) and ENTITY_ID_RE.match(owner):
            data.owner = owner
        else:
            data.warnings.append(f"owner: invalid id {owner!r}")
    if not data.nodes and not data.documents:
        raise ValueError("No valid entity found: " + "; ".join(data.warnings[:5]))
    return data


def _drive_id(url: str) -> str | None:
    match = _URL_ID_RE.search(url)
    return match.group(1) if match else None


def match_documents(repo: Path, documents: list[Node]) -> dict[str, str]:
    """Document id -> Markdown path in `repo`, by Drive file id, else by path."""
    by_drive_id = {
        entry.drive_id: entry.output for entry in manifest.load(repo).values() if entry.drive_id
    }
    by_path = {
        nfc(path): path
        for path in (p.relative_to(repo).as_posix() for p in repo.rglob("*.md"))
    }
    matched: dict[str, str] = {}
    taken: set[str] = set()
    for document in documents:
        properties = document.properties
        markdown_path = nfc(str(properties.get("markdown_path", "")))
        path = (
            by_drive_id.get(_drive_id(str(properties.get("source_url", ""))))
            or by_drive_id.get(str(properties.get("source_id", "")))
            or by_path.get(markdown_path)
        )
        if path and not (repo / path).is_file():
            path = by_path.get(nfc(path))
        # A path identifies one Document node; further copies stay unlinked.
        if path and path not in taken and (repo / path).is_file():
            matched[document.id] = path
            taken.add(path)
    return matched


def import_statements(data: GraphData, paths: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    statements: list[tuple[str, dict[str, Any]]] = []
    document_ids = {d.id for d in data.documents}
    document_ids |= {e.target for e in data.evidence}
    document_ids |= {r.target for r in data.relations if "Document" in r.target_labels}

    def label(entity_id: str) -> str:
        return "Document" if entity_id in document_ids else "Entity"

    for document in data.documents:
        sets, parameters = merge_node(document)
        parameters["props"] = {**document.properties, "id": document.id}
        path = paths.get(document.id)
        if path is None:
            statements.append((f"MERGE (n:Document {{id: $id}}) {sets}", parameters))
            continue
        parameters["path"] = path
        # Adopt the node of an earlier import made before the Markdown file existed.
        statements.append(
            (
                "OPTIONAL MATCH (p:Document {path: $path}) WITH p WHERE p IS NULL "
                "MATCH (d:Document {id: $id}) WHERE d.path IS NULL SET d.path = $path",
                {"id": document.id, "path": path},
            )
        )
        statements.append((f"MERGE (n:Document {{path: $path}}) {sets}", parameters))
    for node in data.nodes:
        sets, parameters = merge_node(node)
        statements.append((f"MERGE (n:Entity {{id: $id}}) {sets}", parameters))
    for relation in data.relations:
        if relation.target in document_ids:
            relation = Relation(
                relation.source, relation.type, relation.target, [], relation.properties
            )
        cypher, parameters = merge_relation(
            relation, label(relation.source), label(relation.target)
        )
        statements.append((cypher + "SET r += $props REMOVE r.sources", parameters))
    for evidence in data.evidence:
        key = hashlib.sha256(
            json.dumps(evidence.properties, sort_keys=True, default=str).encode()
        ).hexdigest()[:16]
        statements.append(
            (
                f"MERGE (n:{label(evidence.source)} {{id: $source}}) "
                "MERGE (d:Document {id: $target}) "
                f"MERGE (n)-[r:{evidence.type} {{key: $key}}]->(d) SET r += $props",
                {
                    "source": evidence.source,
                    "target": evidence.target,
                    "key": key,
                    "props": evidence.properties,
                },
            )
        )
    if data.owner:
        statements.append((f"MATCH (n:Entity) WHERE n.{OWNER} IS NOT NULL REMOVE n.{OWNER}", {}))
        statements.append(
            (f"MERGE (n:Entity {{id: $id}}) SET n.{OWNER} = true", {"id": data.owner})
        )
    return statements


def _load_ontology(config: Config) -> Ontology:
    return Ontology(ontology_dir() / config.ingestion.ontology_file)


def import_graph(text: str, mark_head: bool, services: Services | None = None) -> dict[str, Any]:
    """Merge the YAML into Neo4j in one transaction."""
    services = services or Services()
    config = services.load_config()
    repo = markdown_dir()
    git_utils.ensure_repo(repo)
    ontology = _load_ontology(config)
    data = parse_graph(ontology, text)
    paths = match_documents(repo, data.documents)
    head = git_utils.head_commit(repo) if mark_head else None
    if mark_head and not head:
        data.warnings.append("The markdown repository has no commit: nothing marked as extracted")
    with services.neo4j(config) as neo4j:
        for statement in (
            *SCHEMA_STATEMENTS,
            "CREATE INDEX lisa_document_id IF NOT EXISTS FOR (d:Document) ON (d.id)",
        ):
            neo4j.execute(statement)
        remap, warnings = resolve_entities(
            neo4j, ontology, data.nodes, data.relations, data.evidence
        )
        if data.owner:
            data.owner = remap.get(data.owner, data.owner)
        data.warnings.extend(warnings)
        statements = import_statements(data, paths)
        if head:
            statements.append(
                (
                    "MERGE (s:LisaState {id: $id}) SET s.last_commit = $commit, s.pending = []",
                    {"id": STATE_ID, "commit": head},
                )
            )
        total = len(statements)
        for start in range(0, total, BATCH_SIZE):
            chunk = statements[start : start + BATCH_SIZE]
            neo4j.execute_batch(chunk)
            logger.info("Imported %d/%d Cypher statements", min(start + len(chunk), total), total)
    return {
        "entities": len(data.nodes),
        "documents": len(data.documents),
        "documents_matched_to_markdown": len(paths),
        "relationships": len(data.relations),
        "evidence": len(data.evidence),
        "marked_commit": head,
        "warnings": data.warnings,
    }


# --- Export -----------------------------------------------------------------


def _plain(value: Any) -> Any:
    """Neo4j temporal and other driver values as YAML scalars."""
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value.iso_format() if hasattr(value, "iso_format") else str(value)


def _decode(value: Any) -> Any:
    """Undo the JSON encoding of objects stored as strings."""
    if isinstance(value, str) and value[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def _sort_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _unflatten(
    ontology: Ontology, cls: str, properties: dict[str, Any], prefix: str, used: set[str]
) -> dict[str, Any]:
    """Rebuild a value object from its `prefix`ed properties."""
    result: dict[str, Any] = {}
    for name in ontology.slots(cls):
        key = prefix + name
        value_class = ontology.object_class(cls, name)
        if value_class:
            if nested := _unflatten(ontology, value_class, properties, f"{key}_", used):
                result[name] = nested
        elif key in properties:
            result[name] = properties[key]
            used.add(key)
    return result


def _class_of(ontology: Ontology, labels: list[str]) -> str | None:
    if "Document" in labels:
        return "Document"
    classes = [
        label
        for label in labels
        if ontology.is_identified(label) and not ontology.classes[label].abstract
    ]
    return max(classes, key=lambda c: len(ontology.labels(c)), default=None)


def _export_entity(
    ontology: Ontology,
    cls: str,
    node: dict[str, Any],
    edges: list[tuple[str, str, dict[str, Any]]],
    warnings: list[str],
) -> dict[str, Any]:
    """`edges` are the outgoing (type, target id, properties)."""
    properties = _plain(node["properties"])
    entity: dict[str, Any] = {"id": properties["id"]}
    used = set(INTERNAL)
    used_edges: set[int] = set()

    def outgoing(relation_type: str) -> list[tuple[str, dict[str, Any]]]:
        found = []
        for index, (kind, target, extra) in enumerate(edges):
            if kind == relation_type:
                used_edges.add(index)
                found.append((target, _plain(extra)))
        return found

    default_evidence = "supporting_evidence" if cls == "Claim" else "evidence"
    for name, slot in ontology.slots(cls).items():
        if name == "id":
            continue
        value_class = ontology.object_class(cls, name)
        reference = relation_slot(ontology, value_class) if value_class else None
        values: list[Any] = []
        ordered = False  # relationships come in no particular order
        if name in EVIDENCE:
            for target, extra in outgoing(EVIDENCE[name]):
                if extra.get("slot", default_evidence) != name:
                    continue
                if "excerpt" in extra:
                    extra["quote"] = extra.pop("excerpt")
                known = ontology.slots("EvidenceRef")
                values.append(
                    {"document": target, **{k: v for k, v in extra.items() if k in known}}
                )
        elif ontology.reference_target(cls, name):
            values = [target for target, _ in outgoing(name.upper())]
        elif reference:
            for target, extra in outgoing(name.upper()):
                rest = _unflatten(ontology, value_class, extra, "", set())
                values.append({reference: target, **rest})
        elif value_class and not slot.multivalued:
            if found := _unflatten(ontology, value_class, properties, f"{name}_", used):
                values = [found]
        elif name in properties:
            used.add(name)
            value = properties[name]
            values = value if isinstance(value, list) and slot.multivalued else [value]
            if value_class or slot.range == "Any":
                values = [_decode(v) for v in values]
            ordered = True
        if not values:
            continue
        if slot.multivalued:
            entity[name] = values if ordered else sorted(values, key=_sort_key)
        else:
            if len(values) > 1:
                warnings.append(f"{entity['id']}.{name}: several values, kept the first")
            entity[name] = sorted(values, key=_sort_key)[0]

    if unknown := sorted(set(properties) - used):
        warnings.append(f"{entity['id']}: not in the ontology, left out: {', '.join(unknown)}")
    types = {kind for i, (kind, _, _) in enumerate(edges) if i not in used_edges}
    if types:
        warnings.append(
            f"{entity['id']}: not in the ontology, left out: {', '.join(sorted(types))}"
        )
    return entity


def build_graph(
    ontology: Ontology, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
) -> tuple[dict[str, Any], list[str]]:
    """PersonalGraph from node {key, labels, properties} and edge
    {source, target, type, properties} records."""
    warnings: list[str] = []
    ids = {n["key"]: n["properties"].get("id") for n in nodes}
    outgoing: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
    for edge in edges:
        if target := ids.get(edge["target"]):
            outgoing.setdefault(edge["source"], []).append(
                (edge["type"], target, edge["properties"])
            )

    collections = _collections(ontology)
    by_class = {cls: name for name, cls in collections.items()}
    found: dict[str, list[dict[str, Any]]] = {}
    owner = None
    references_only = 0
    for node in nodes:
        entity_id = node["properties"].get("id")
        cls = _class_of(ontology, node["labels"])
        if not entity_id:
            warnings.append(f"node without id left out: {', '.join(node['labels'])}")
            continue
        if node["properties"].get(OWNER):
            owner = entity_id
        ancestors = ontology.labels(cls) if cls else []
        collection = next((by_class[c] for c in ancestors if c in by_class), None)
        if collection is None:
            references_only += 1
            continue
        entity = _export_entity(ontology, cls, node, outgoing.get(node["key"], []), warnings)
        if cls == "Document":
            entity = {**DOCUMENT_DEFAULTS, **entity}
        if missing := ontology.missing_required(cls, entity):
            warnings.append(f"{entity_id}: missing required {', '.join(missing)}")
        found.setdefault(collection, []).append(entity)
    if references_only:
        warnings.append(
            f"{references_only} nodes without a class (only referenced by others) not listed"
        )

    graph: dict[str, Any] = {"owner": owner} if owner else {}
    for name in collections:
        if name in found:
            graph[name] = sorted(found[name], key=lambda e: e["id"])
    return graph, warnings


def dump_graph(graph: dict[str, Any]) -> str:
    return yaml.safe_dump(graph, allow_unicode=True, sort_keys=False, width=100)


def export_graph(services: Services | None = None) -> tuple[str, list[str]]:
    """Return (YAML, warnings)."""
    services = services or Services()
    config = services.load_config()
    ontology = _load_ontology(config)
    with services.neo4j(config) as neo4j:
        nodes = neo4j.execute(
            "MATCH (n) WHERE n:Entity OR n:Document "
            "RETURN elementId(n) AS key, labels(n) AS labels, properties(n) AS properties",
        ).records
        edges = neo4j.execute(
            "MATCH (a)-[r]->(b) WHERE (a:Entity OR a:Document) AND (b:Entity OR b:Document) "
            "RETURN elementId(a) AS source, elementId(b) AS target, type(r) AS type, "
            "properties(r) AS properties",
        ).records
    graph, warnings = build_graph(ontology, nodes, edges)
    return dump_graph(graph), warnings
