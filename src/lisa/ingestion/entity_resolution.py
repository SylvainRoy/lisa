"""Resolve and reconcile entities using the ontology's declared business keys."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from lisa.common.config import ontology_dir
from lisa.common.neo4j_client import Neo4jClient
from lisa.common.paths import nfc
from lisa.ingestion.ontology import Ontology

if TYPE_CHECKING:
    from lisa.ingestion.graph_io import Evidence
    from lisa.ingestion.graph_step import Node, Relation
    from lisa.ingestion.pipeline import Services

Key = tuple[str, tuple[str, ...], tuple[str, ...]]
Refs = dict[str, set[str]]
DASHES = str.maketrans("–—−", "---")


def normalize_key_value(value: Any) -> str:
    if value is None:
        return ""
    text = nfc(str(value)).lower().translate(DASHES)
    return re.sub(r"\s*-\s*", "-", " ".join(text.split()))


def graph_entities(
    neo4j: Neo4jClient, ontology: Ontology, classes: list[str]
) -> list[dict[str, Any]]:
    if not classes:
        return []
    ref_types = sorted(
        {
            slot.upper()
            for cls in classes
            for slot in ontology.key_slots(cls)
            if ontology.reference_target(cls, slot)
        }
    )
    result = neo4j.execute(
        "MATCH (n:Entity) WHERE n.id IS NOT NULL AND any(l IN labels(n) WHERE l IN $classes) "
        "RETURN n.id AS id, labels(n) AS labels, properties(n) AS properties, "
        "COUNT { (n)--() } AS degree, "
        "[(n)-[r]->(t) WHERE type(r) IN $ref_types AND t.id IS NOT NULL "
        "| [type(r), t.id]] AS references",
        {"classes": classes, "ref_types": ref_types},
    )
    return result.records


def _class(ontology: Ontology, labels: list[str]) -> str | None:
    return max(
        (label for label in labels if ontology.is_identified(label)),
        key=lambda label: (len(ontology.labels(label)), label),
        default=None,
    )


def _references(pairs: list[list[str]]) -> Refs:
    refs: Refs = defaultdict(set)
    for kind, target in pairs:
        refs[kind].add(target)
    return refs


def _keys(ontology: Ontology, cls: str, properties: dict[str, Any], refs: Refs) -> list[Key]:
    keys: list[Key] = []
    for slots in ontology.unique_keys(cls):
        values = []
        for slot in slots:
            if slot not in ontology.slots(cls) or ontology.slots(cls)[slot].multivalued:
                break
            if ontology.reference_target(cls, slot):
                targets = refs.get(slot.upper(), set())
                if len(targets) != 1:
                    break
                value = next(iter(targets))
            else:
                value = properties.get(slot)
                if isinstance(value, (dict, list)):
                    break
            normalized = normalize_key_value(value)
            if not normalized:
                break
            values.append(normalized)
        else:
            keys.append((cls, slots, tuple(values)))
    return keys


def _key_index(ontology: Ontology, records: list[dict[str, Any]]) -> dict[Key, set[str]]:
    index: dict[Key, set[str]] = defaultdict(set)
    for row in records:
        if cls := _class(ontology, row["labels"]):
            for key in _keys(ontology, cls, row["properties"], _references(row["references"])):
                index[key].add(row["id"])
    return index


def resolve_entities(
    neo4j: Neo4jClient,
    ontology: Ontology,
    nodes: list[Node],
    relations: list[Relation],
    evidence: list[Evidence] | None = None,
) -> tuple[dict[str, str], list[str]]:
    candidates = [
        (node, cls)
        for node in nodes
        if (cls := _class(ontology, node.labels)) and ontology.unique_keys(cls)
    ]
    if not candidates:
        return {}, []
    classes = sorted({cls for _, cls in candidates})
    existing = _key_index(ontology, graph_entities(neo4j, ontology, classes))
    remap: dict[str, str] = {}

    def canonical(entity_id: str) -> str:
        while entity_id in remap:
            entity_id = remap[entity_id]
        return entity_id

    for _ in range(len(candidates) + 1):
        previous = remap
        remap = {}
        refs: dict[str, Refs] = defaultdict(lambda: defaultdict(set))
        for relation in relations:
            target = previous.get(relation.target, relation.target)
            refs[relation.source][relation.type].add(target)
        batch: dict[Key, set[str]] = defaultdict(set)
        warnings: dict[str, str] = {}
        keys_by_id: dict[str, list[Key]] = defaultdict(list)
        for node, cls in candidates:
            keys_by_id[node.id].extend(_keys(ontology, cls, node.properties, refs[node.id]))
        unmatched = []
        for entity_id, keys in keys_by_id.items():
            matches = {found for key in keys for found in existing.get(key, ())}
            if not matches:
                unmatched.append((entity_id, keys))
            elif len(matches) > 1:
                ids = ", ".join(sorted(matches))
                warnings[entity_id] = f"{entity_id}: ambiguous {keys[0][0]} keys match {ids}"
            else:
                match = canonical(next(iter(matches)))
                if match != canonical(entity_id):
                    remap[canonical(entity_id)] = match
                for key in keys:
                    batch[key].add(match)
        for entity_id, keys in unmatched:
            matches = {canonical(found) for key in keys for found in batch[key]}
            if len(matches) > 1:
                ids = ", ".join(sorted(matches))
                warnings[entity_id] = f"{entity_id}: ambiguous {keys[0][0]} keys match {ids}"
                continue
            if matches and canonical(entity_id) not in matches:
                remap[canonical(entity_id)] = next(iter(matches))
            for key in keys:
                batch[key].add(canonical(entity_id))
        remap = {entity_id: canonical(entity_id) for entity_id in remap}
        if remap == previous:
            break
    else:
        return {}, ["entity key resolution did not converge; keeping the supplied IDs"]

    for node in nodes:
        node.id = remap.get(node.id, node.id)
    for relation in relations:
        relation.source = remap.get(relation.source, relation.source)
        relation.target = remap.get(relation.target, relation.target)
    for item in evidence or ():
        item.source = remap.get(item.source, item.source)
    return remap, list(warnings.values())


def _rank(record: dict[str, Any]) -> tuple[int, int, str]:
    return (-record["degree"], len(record["id"]), record["id"])


def _conflicts(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    values: dict[str, dict[str, Any]] = defaultdict(dict)
    for row in records:
        for name, value in row["properties"].items():
            if name != "id" and value is not None and not isinstance(value, list):
                values[name][row["id"]] = value
    conflicts = {}
    for name, by_id in values.items():
        first = next(iter(by_id.values()))
        if any(type(value) is not type(first) or value != first for value in by_id.values()):
            conflicts[name] = by_id
    return conflicts


def _duplicates(
    neo4j: Neo4jClient, ontology: Ontology
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    classes = sorted(cls for cls in ontology.classes if ontology.unique_keys(cls))
    records = graph_entities(neo4j, ontology, classes)
    by_id = {row["id"]: row for row in records}
    groups = []
    for (cls, slots, values), ids in sorted(_key_index(ontology, records).items()):
        if len(ids) < 2:
            continue
        ranked = sorted((by_id[entity_id] for entity_id in ids), key=_rank)
        groups.append(
            {
                "class": cls,
                "key_slots": list(slots),
                "normalized_values": list(values),
                "canonical_id": ranked[0]["id"],
                "duplicate_ids": [row["id"] for row in ranked[1:]],
                "conflicts": _conflicts(ranked),
            }
        )
    return groups, by_id


def find_duplicates(neo4j: Neo4jClient, ontology: Ontology) -> list[dict[str, Any]]:
    """Report duplicate groups and scalar conflicts without writing to Neo4j."""
    return _duplicates(neo4j, ontology)[0]


def _components(groups: list[dict[str, Any]], by_id: dict[str, dict[str, Any]]) -> list[list[str]]:
    # Alternate keys can give overlapping groups. Only merge each node once.
    parents: dict[str, str] = {}

    def root(entity_id: str) -> str:
        while entity_id in parents:
            entity_id = parents[entity_id]
        return entity_id

    for group in groups:
        for other_id in group["duplicate_ids"]:
            left, right = root(group["canonical_id"]), root(other_id)
            if left != right:
                keep, remove = sorted((left, right), key=lambda entity_id: _rank(by_id[entity_id]))
                parents[remove] = keep
    components: dict[str, list[str]] = defaultdict(list)
    for duplicate in sorted(parents, key=lambda entity_id: _rank(by_id[entity_id])):
        components[root(duplicate)].append(duplicate)
    return [[keep, *duplicates] for keep, duplicates in sorted(components.items())]


MOVE_RELATIONSHIPS = (
    "MATCH (duplicate:Entity {id: $duplicate}), (canonical:Entity {id: $canonical}) "
    "MATCH (duplicate)-[old]-() "
    "WITH DISTINCT duplicate, canonical, old "
    "WITH old, "
    "CASE WHEN startNode(old) = duplicate THEN canonical ELSE startNode(old) END AS a, "
    "CASE WHEN endNode(old) = duplicate THEN canonical ELSE endNode(old) END AS b "
    "CALL { WITH old, a, b "
    "OPTIONAL MATCH (a)-[r]->(b) "
    "WHERE type(r) = type(old) "
    "AND (r.sources IS NULL) = (old.sources IS NULL) "
    "AND all(k IN keys(old) WHERE k = 'sources' OR old[k] = r[k]) "
    "AND all(k IN keys(r) WHERE k = 'sources' OR r[k] = old[k]) "
    "WITH old, a, b, head(collect(r)) AS existing "
    "FOREACH (_ IN CASE WHEN existing IS NULL THEN [1] ELSE [] END | "
    "CREATE (a)-[moved:$(type(old))]->(b) SET moved = properties(old)) "
    "FOREACH (_ IN CASE WHEN existing.sources IS NOT NULL THEN [1] ELSE [] END | "
    "SET existing.sources = existing.sources + [s IN old.sources WHERE NOT s IN existing.sources]) "
    "DELETE old } RETURN count(*) AS moved"
)


def _merge_statements(
    components: list[list[str]], by_id: dict[str, dict[str, Any]]
) -> list[tuple[str, dict[str, Any]]]:
    statements = []
    for canonical, *duplicates in components:
        properties = {
            name: value.copy() if isinstance(value, list) else value
            for name, value in by_id[canonical]["properties"].items()
            if name != "id"
        }
        for duplicate in duplicates:
            for name, value in by_id[duplicate]["properties"].items():
                if name == "id" or value is None:
                    continue
                if name not in properties:
                    properties[name] = value.copy() if isinstance(value, list) else value
                elif isinstance(properties[name], list) and isinstance(value, list):
                    for item in value:
                        if item not in properties[name]:
                            properties[name].append(item)
            parameters = {"canonical": canonical, "duplicate": duplicate}
            statements.append((MOVE_RELATIONSHIPS, parameters))
            statements.append(
                ("MATCH (d:Entity {id: $duplicate}) DELETE d", {"duplicate": duplicate})
            )
        statements.append(
            (
                "MATCH (n:Entity {id: $canonical}) SET n += $properties",
                {"canonical": canonical, "properties": properties},
            )
        )
    return statements


def dedup_graph(dry_run: bool = True, services: Services | None = None) -> dict[str, Any]:
    """Report duplicate entities, or merge them in one write transaction."""
    from lisa.ingestion.pipeline import Services

    services = services or Services()
    config = services.load_config()
    ontology = Ontology(ontology_dir() / config.ingestion.ontology_file)
    with services.neo4j(config) as neo4j:
        groups, by_id = _duplicates(neo4j, ontology)
        components = _components(groups, by_id)
        merges = [
            {
                "canonical_id": keep,
                "duplicate_ids": duplicates,
                "conflicts": _conflicts([by_id[entity_id] for entity_id in [keep, *duplicates]]),
            }
            for keep, *duplicates in components
        ]
        if not dry_run and components:
            neo4j.execute_batch(_merge_statements(components, by_id))
    return {
        "dry_run": dry_run,
        "groups": groups,
        "merges": merges,
        "merged": 0 if dry_run else sum(len(ids) - 1 for ids in components),
    }
