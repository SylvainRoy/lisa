"""Step 3: extract ontology entities from the markdown documents into Neo4j.

Every identified node carries the `Entity` label, is keyed by its EntityId and also gets
its class labels. Relationships written here list the documents stating them in `sources`,
so removing a document only removes what no other document supports. Entities are kept.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from lisa.common.gemini import Gemini
from lisa.common.logging_utils import utc_now_iso
from lisa.common.neo4j_client import STATE_ID, Neo4jClient
from lisa.common.paths import nfc
from lisa.ingestion.changes import pending_work, read_document, source_urls
from lisa.ingestion.entity_resolution import graph_entities, normalize_key_value, resolve_entities
from lisa.ingestion.index_step import doc_hash
from lisa.ingestion.ontology import ENTITY_ID_RE, Ontology

MAX_PROMPT_CHARS = 200_000
MAX_QUOTE_CHARS = 300
MAX_KNOWN_ENTITIES = 500
EXTRACTOR = "lisa-ingestion"
# Properties of the source Document that the model fills.
DOCUMENT_SLOTS = ("document_type", "authority", "document_date", "language")

SYSTEM_PROMPT = """\
You extract facts about a household from one document into a knowledge graph.
Answer with JSON only:
{"document": {"document_type": ..., "authority": ..., "document_date": ..., "language": ...},
 "entities": [{"class": "Person", "id": "life:person/jane-doe",
               "properties": {"name": "Jane Doe"},
               "quote": "short verbatim excerpt supporting it", "confidence": 0.9}]}
Rules:
- Only state what the document says. Never invent values.
- Ids have the form life:<kind>/<slug> (lowercase ascii, digits, . _ -). Derive the slug
  from the natural identity (person: first-last; payslip: person-employer-YYYY-MM) so that
  the same thing gets the same id in every document. Reuse a known id when it matches.
- References are ids; include the referenced entities in "entities".
- Value objects are nested JSON objects.
- Record uncertain or conflicting information as Claim entities (id life:claim/<slug>).

Ontology (name*:type = required, [] = list, ->X = id of an X):
"""

SCHEMA_STATEMENTS = (
    "CREATE CONSTRAINT lisa_entity_id IF NOT EXISTS FOR (n:Entity) REQUIRE n.id IS UNIQUE",
    "CREATE CONSTRAINT lisa_document_path IF NOT EXISTS FOR (d:Document) REQUIRE d.path IS UNIQUE",
)

# Drop what `$path` alone states.
DETACH_STATEMENTS = (
    "MATCH (:Entity)-[r:SUPPORTED_BY]->(:Document {path: $path}) DELETE r",
    "MATCH ()-[r]->() WHERE $path IN r.sources "
    "SET r.sources = [s IN r.sources WHERE s <> $path] "
    "WITH r WHERE size(r.sources) = 0 DELETE r",
)


@dataclass
class Relation:
    source: str
    type: str
    target: str
    target_labels: list[str]
    properties: dict[str, Any] = field(default_factory=dict)


@dataclass
class Node:
    id: str
    labels: list[str]
    properties: dict[str, Any]
    lists: dict[str, list[Any]]
    evidence: dict[str, Any]


def _relation_properties(value: dict[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for name, item in value.items():
        if isinstance(item, dict):
            flat.update({f"{name}_{k}": v for k, v in _relation_properties(item).items()})
        else:
            flat[name] = item
    return flat


def relation_slot(ontology: Ontology, value_class: str) -> str | None:
    """The required reference making a value object a relationship, if it has one."""
    for slot in ontology.slots(value_class):
        if ontology.reference_target(value_class, slot):
            return slot if ontology.slots(value_class)[slot].required else None
    return None


def map_entity(
    ontology: Ontology, cls: str, entity_id: str, properties: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, list[Any]], list[Relation]]:
    """Split validated properties into scalars, accumulating lists and relationships.

    Value objects become prefixed properties (gross_pay_amount) or, in lists, JSON
    strings. Value objects naming an entity (ContractParty) become relationships.
    """
    scalars: dict[str, Any] = {}
    lists: dict[str, list[Any]] = {}
    relations: list[Relation] = []

    def relation(owner: str, name: str, target: str, extra: dict[str, Any]) -> Relation:
        target_class = ontology.reference_target(owner, name)
        abstract = ontology.classes[target_class].abstract
        labels = [] if abstract else ontology.labels(target_class)
        return Relation(entity_id, name.upper(), target, labels, extra)

    for name, value in properties.items():
        values = value if isinstance(value, list) else [value]
        if ontology.reference_target(cls, name):
            relations += [relation(cls, name, target, {}) for target in values]
            continue
        value_class = ontology.object_class(cls, name)
        if value_class:
            reference = relation_slot(ontology, value_class)
            if reference:
                for item in values:
                    target = item.get(reference)
                    if target is None:
                        continue
                    extra = {k: v for k, v in item.items() if k != reference}
                    found = relation(value_class, reference, target, _relation_properties(extra))
                    found.type = name.upper()
                    relations.append(found)
                continue
        if ontology.slots(cls)[name].multivalued:
            lists[name] = [
                json.dumps(v, sort_keys=True, ensure_ascii=False) if isinstance(v, dict) else v
                for v in values
            ]
        elif isinstance(value, dict):
            scalars.update({f"{name}_{k}": v for k, v in _relation_properties(value).items()})
        else:
            scalars[name] = value
    return scalars, lists, relations


def _evidence(entity: dict[str, Any], text: str, sha: str) -> dict[str, Any]:
    evidence: dict[str, Any] = {"markdown_sha256": sha, "verified": date.today().isoformat()}
    quote = entity.get("quote")
    if isinstance(quote, str) and quote:
        evidence["excerpt"] = quote[:MAX_QUOTE_CHARS]
        offset = text.find(quote)
        if offset >= 0:
            evidence["start_offset"] = offset
            evidence["end_offset"] = offset + len(quote)
    confidence = entity.get("confidence")
    if isinstance(confidence, (int, float)) and 0 <= confidence <= 1:
        evidence["confidence"] = float(confidence)
    return evidence


def parse_delta(
    ontology: Ontology, raw: str, text: str, sha: str
) -> tuple[dict[str, Any], list[Node], list[Relation], list[str]]:
    """Validate the model's answer: (document properties, nodes, relations, warnings)."""
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
        raise ValueError("The answer has no 'entities' list")
    warnings: list[str] = []
    nodes: list[Node] = []
    relations: list[Relation] = []
    for entity in data["entities"]:
        if not isinstance(entity, dict):
            warnings.append("entity is not an object")
            continue
        cls, entity_id = entity.get("class"), entity.get("id")
        if not isinstance(cls, str) or not ontology.is_extractable(cls):
            warnings.append(f"{entity_id}: invalid class {cls!r}")
            continue
        if not isinstance(entity_id, str) or not ENTITY_ID_RE.match(entity_id):
            warnings.append(f"{cls}: invalid id {entity_id!r}")
            continue
        given = entity.get("properties")
        given = {k: v for k, v in given.items() if k != "id"} if isinstance(given, dict) else {}
        properties = ontology.clean(cls, given, warnings, entity_id)
        if cls == "Claim":
            properties.setdefault("claim_status", "proposed")
            properties["extraction_method"] = "llm_extraction"
            properties["extracted_by"] = EXTRACTOR
            properties["recorded_at"] = utc_now_iso()
        if missing := ontology.missing_required(cls, properties):
            warnings.append(f"{entity_id}: missing required {', '.join(missing)}")
        scalars, lists, found = map_entity(ontology, cls, entity_id, properties)
        nodes.append(
            Node(entity_id, ontology.labels(cls), scalars, lists, _evidence(entity, text, sha))
        )
        relations += found

    document = data.get("document")
    if isinstance(document, dict) and "Document" in ontology.classes:
        document = ontology.clean(
            "Document", {k: document.get(k) for k in DOCUMENT_SLOTS}, warnings, "document"
        )
    else:
        document = {}
    return document, nodes, relations, warnings


def labels_clause(labels: list[str]) -> str:
    return "".join(f":`{label}`" for label in labels)


def merge_node(node: Node) -> tuple[str, dict[str, Any]]:
    """MERGE `n` by id and accumulate its lists; append to the clause as needed."""
    sets = ["n += $props"]
    if labels := labels_clause(node.labels):
        sets.append(f"n{labels}")
    parameters: dict[str, Any] = {"id": node.id, "props": node.properties}
    for index, (name, values) in enumerate(node.lists.items()):
        sets.append(
            f"n.`{name}` = [x IN coalesce(n.`{name}`, []) WHERE NOT x IN $list{index}] "
            f"+ $list{index}"
        )
        parameters[f"list{index}"] = values
    return f"SET {', '.join(sets)} ", parameters


def merge_relation(
    relation: Relation, source_label: str = "Entity", target_label: str = "Entity"
) -> tuple[str, dict[str, Any]]:
    """MERGE the relationship `r`; append what to set on it."""
    labels = labels_clause(relation.target_labels)
    add_labels = f"SET b{labels} " if labels else ""
    # A role distinguishes two relationships between the same pair.
    role = " {role: $role}" if "role" in relation.properties else ""
    cypher = (
        f"MERGE (a:{source_label} {{id: $source}}) MERGE (b:{target_label} {{id: $target}}) "
        f"{add_labels}"
        f"MERGE (a)-[r:`{relation.type}`{role}]->(b) "
    )
    return cypher, {
        "source": relation.source,
        "target": relation.target,
        "props": relation.properties,
        "role": relation.properties.get("role"),
    }


def build_statements(
    path: str,
    document: dict[str, Any],
    nodes: list[Node],
    relations: list[Relation],
) -> list[tuple[str, dict[str, Any]]]:
    """Idempotent writes replacing everything `path` states."""
    statements = [(cypher, {"path": path}) for cypher in DETACH_STATEMENTS]
    statements.append(
        (
            # An imported document keeps the id it is referred to by.
            "MERGE (d:Document {path: $path}) WITH d, d.id AS id "
            "SET d += $props, d.id = coalesce(id, d.id), d.last_ingested = datetime()",
            {"path": path, "props": document},
        )
    )
    for node in nodes:
        sets, parameters = merge_node(node)
        statements.append(
            (
                f"MERGE (n:Entity {{id: $id}}) {sets}"
                "WITH n MATCH (d:Document {path: $path}) "
                "MERGE (n)-[r:SUPPORTED_BY]->(d) SET r = $evidence",
                {**parameters, "path": path, "evidence": node.evidence},
            )
        )
    for relation in relations:
        cypher, parameters = merge_relation(relation)
        statements.append(
            (
                # Without `sources`, a relationship was written by someone else and stays.
                cypher + "ON CREATE SET r.sources = [] "
                "SET r += $props, r.sources = CASE WHEN r.sources IS NULL THEN null "
                "ELSE [s IN r.sources WHERE s <> $path] + $path END",
                {**parameters, "path": path},
            )
        )
    return statements


class GraphStep:
    def __init__(
        self,
        repo: Path,
        neo4j: Neo4jClient,
        gemini: Gemini,
        ontology: Ontology,
        progress: Callable[[str], None],
    ) -> None:
        self.repo = repo
        self.neo4j = neo4j
        self.gemini = gemini
        self.ontology = ontology
        self.progress = progress

    def pending_documents(self) -> list[str]:
        result = self.neo4j.execute(
            "MATCH (s:LisaState {id: $id}) RETURN s.pending AS pending", {"id": STATE_ID}
        )
        return (result.records[0]["pending"] or []) if result.records else []

    def known_documents(self) -> dict[str, str]:
        result = self.neo4j.execute(
            "MATCH (d:Document) WHERE d.path IS NOT NULL RETURN d.path AS path, "
            "d.markdown_sha256 AS sha"
        )
        return {r["path"]: r["sha"] for r in result.records}

    def _known_entities(self, path: str, text: str) -> str:
        classes = sorted(
            {"Person", "Organization", "Asset"}
            | {cls for cls in self.ontology.classes if self.ontology.unique_keys(cls)}
        )
        content = normalize_key_value(text)
        filename = normalize_key_value(path)
        ranked: list[tuple[bool, int, str, str]] = []
        for row in graph_entities(self.neo4j, self.ontology, classes):
            props = row["properties"]
            name = props.get("name") or ""
            nicknames = props.get("nicknames") or []
            if isinstance(nicknames, str):
                nicknames = [nicknames]
            slots = dict.fromkeys(
                slot for cls in sorted(row["labels"]) for slot in self.ontology.key_slots(cls)
            )
            attributes = {}
            for slot in slots:
                targets = {target for kind, target in row["references"] if kind == slot.upper()}
                value = next(iter(targets)) if len(targets) == 1 else props.get(slot)
                if normalize_key_value(value):
                    attributes[slot] = value
            values = [name, *nicknames, *attributes.values()]
            relevant = False
            for value in values:
                if normalized := normalize_key_value(value):
                    pattern = rf"(?<![^\W_]){re.escape(normalized)}(?![^\W_])"
                    if re.search(pattern, content) or re.search(pattern, filename):
                        relevant = True
                        break
            details = [f"{slot}={value}" for slot, value in attributes.items()]
            if nicknames:
                details.append(f"nicknames={', '.join(map(str, nicknames))}")
            line = f"{row['id']} {name}".rstrip()
            if details:
                line += f" ({'; '.join(details)})"
            ranked.append((not relevant, -row["degree"], row["id"], line))
        return "\n".join(line for _, _, _, line in sorted(ranked)[:MAX_KNOWN_ENTITIES])

    def _remove(self, path: str) -> None:
        statements = [(cypher, {"path": path}) for cypher in DETACH_STATEMENTS]
        statements.append(("MATCH (d:Document {path: $path}) DETACH DELETE d", {"path": path}))
        self.neo4j.execute_batch(statements)

    def _extract(
        self, path: str, text: str, sha: str
    ) -> tuple[dict[str, Any], list[Node], list[Relation], list[str]]:
        system = SYSTEM_PROMPT + self.ontology.prompt()
        if "Document" in self.ontology.classes:
            system += (
                '\n## The "document" object (a|b = use one of these values)\n'
                + self.ontology.describe("Document", DOCUMENT_SLOTS)
            )
        document: dict[str, Any] = {}
        nodes: list[Node] = []
        relations: list[Relation] = []
        warnings: list[str] = []
        known = self._known_entities(path, text)
        for start in range(0, len(text) or 1, MAX_PROMPT_CHARS):
            prompt = (
                f"Known entities:\n{known}\n\nDocument path: {path}\n"
                f"Document content:\n{text[start : start + MAX_PROMPT_CHARS]}"
            )
            try:
                delta = parse_delta(
                    self.ontology, self.gemini.generate_json(system, prompt), text, sha
                )
            except ValueError:  # malformed JSON: one more attempt
                delta = parse_delta(
                    self.ontology, self.gemini.generate_json(system, prompt), text, sha
                )
            document = {**delta[0], **document}
            nodes += delta[1]
            relations += delta[2]
            warnings += delta[3]
        return document, nodes, relations, warnings

    def run(self, head: str) -> tuple[dict[str, int], dict[str, str]]:
        """Return (counts, failures)."""
        for statement in SCHEMA_STATEMENTS:
            self.neo4j.execute(statement)
        known = self.known_documents()
        work = pending_work(
            self.repo, head, self.neo4j.get_last_commit(), known, self.pending_documents()
        )
        counts = {"extracted": 0, "removed": 0, "entities": 0, "relations": 0, "warnings": 0}
        for path in work.removed:
            self.progress(f"removing {path} from Neo4j")
            self._remove(path)
            counts["removed"] += 1

        urls = source_urls(self.repo)
        failed: dict[str, str] = {}
        for number, path in enumerate(work.updated, 1):
            position = f"[{number}/{len(work.updated)}]"
            try:
                text, sha = read_document(self.repo, path)
                if known.get(path) == sha:
                    continue
                self.progress(f"extracting graph from {path}")
                properties, nodes, relations, warnings = self._extract(path, text, sha)
                url = urls.get(nfc(path))
                slug = doc_hash(path)
                properties.update(
                    id=f"life:document/{slug}",
                    name=PurePosixPath(path).stem,
                    source_system="john_corpus",
                    source_id=url.split("/d/")[-1].split("/")[0] if url else path,
                    source_url=url,
                    markdown_path=path,
                    markdown_sha256=sha,
                )
                _, resolution_warnings = resolve_entities(
                    self.neo4j, self.ontology, nodes, relations
                )
                warnings.extend(resolution_warnings)
                self.neo4j.execute_batch(build_statements(path, properties, nodes, relations))
                counts["extracted"] += 1
                counts["entities"] += len(nodes)
                counts["relations"] += len(relations)
                counts["warnings"] += len(warnings)
                self.progress(
                    f"{position} extracted {len(nodes)} entities from {path}"
                    + (f"; {len(warnings)} warnings: {' | '.join(warnings)}" if warnings else "")
                )
            except Exception as exc:
                failed[path] = str(exc)
                self.progress(f"{position} FAILED to extract {path}: {exc}")
        self.neo4j.execute(
            "MERGE (s:LisaState {id: $id}) SET s.last_commit = $commit, s.pending = $pending",
            {"id": STATE_ID, "commit": head, "pending": sorted(failed)},
        )
        return counts, failed
