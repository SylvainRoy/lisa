import json
import os
from unittest.mock import Mock

import pytest
import yaml
from conftest import git

from lisa.common.neo4j_client import CypherResult, Neo4jClient
from lisa.ingestion import __main__, entity_resolution, graph_io, graph_step
from lisa.ingestion.entity_resolution import (
    dedup_graph,
    find_duplicates,
    normalize_key_value,
    resolve_entities,
)
from lisa.ingestion.graph_io import Evidence
from lisa.ingestion.graph_step import GraphStep, Node, Relation
from lisa.ingestion.ontology import Ontology

ISSUER = "life:organization/example"
KEEP = "life:grant/kept"
OTHER = "life:grant/other"
NEW = "life:grant/new"


@pytest.fixture
def ontology(world):
    path = world.markdown.parent / "ontology" / "ontology.yaml"
    schema = yaml.safe_load(path.read_text())
    classes = schema["classes"]
    classes["Agent"]["attributes"] = {"registry_number": {}}
    classes["Agent"]["unique_keys"] = {"registry": {"unique_key_slots": ["registry_number"]}}
    classes["Person"]["unique_keys"] = {
        "identity": {"unique_key_slots": ["id"]},
        "registry_again": {"unique_key_slots": ["registry_number"]},
        "birth": {"unique_key_slots": ["name", "birth_date"]},
    }
    classes["Grant"] = {
        "is_a": "Entity",
        "attributes": {
            "issuer": {"range": "Organization"},
            "grant_number": {},
            "legacy_number": {},
            "tags": {"multivalued": True},
        },
        "unique_keys": {
            "grant": {"unique_key_slots": ["issuer", "grant_number"]},
            "legacy": {"unique_key_slots": ["legacy_number"]},
        },
    }
    classes["PersonalGraph"]["attributes"]["grants"] = {"range": "Grant", "multivalued": True}
    path.write_text(yaml.safe_dump(schema, sort_keys=False))
    return Ontology(path)


def row(entity_id=KEEP, number="PSP 2021 - 008", issuer=ISSUER, degree=1, **props):
    return {
        "id": entity_id,
        "labels": ["Entity", "Grant"],
        "properties": {"id": entity_id, "grant_number": number, **props},
        "references": [["ISSUER", issuer]] if issuer else [],
        "degree": degree,
    }


def grant(entity_id=NEW, number="psp 2021–008", issuer=ISSUER, **props):
    node = Node(entity_id, ["Grant", "Entity"], {"grant_number": number, **props}, {}, {})
    return node, Relation(entity_id, "ISSUER", issuer, ["Organization"])


def neo4j(*rows):
    client = Mock(spec=Neo4jClient)
    client.execute.return_value = CypherResult(list(rows), {})
    return client


def test_linkml_keys_are_ordered_and_inherited(ontology):
    assert ontology.unique_keys("Person") == [("registry_number",), ("name", "birth_date")]
    assert ontology.key_slots("Person") == ["registry_number", "name", "birth_date"]
    assert ontology.key_slots("Grant") == ["issuer", "grant_number", "legacy_number"]
    assert ontology.unique_keys("Missing") == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" PSP 2021 - 008 ", "psp 2021-008"),
        ("PSP  2021 – 008", "psp 2021-008"),
        ("psp 2021−008", "psp 2021-008"),
        ("Psp\t2021—008", "psp 2021-008"),
        ("PSP 2021-8", "psp 2021-8"),
        ("CAFE\u0301", "café"),
        ("\u00a0 \t", ""),
        (None, ""),
        (0, "0"),
    ],
)
def test_normalize_key_value(raw, expected):
    assert normalize_key_value(raw) == expected


def test_remaps_exact_match_and_relationship_and_evidence_endpoints(ontology):
    client = neo4j(row())
    node, issuer = grant()
    incoming = Relation("life:claim/c", "SUBJECT", NEW, [])
    evidence = Evidence(NEW, "life:document/a", "SUPPORTED_BY", {})
    remap, warnings = resolve_entities(client, ontology, [node], [issuer, incoming], [evidence])
    assert (remap, warnings) == ({NEW: KEEP}, [])
    assert node.id == issuer.source == incoming.target == evidence.source == KEEP
    assert issuer.target == ISSUER
    assert client.execute.call_args.args[1] == {"classes": ["Grant"], "ref_types": ["ISSUER"]}


@pytest.mark.parametrize(
    ("number", "targets"),
    [
        ("PSP 2021-008", []),
        ("PSP 2021-008", ["life:organization/unrelated"]),
        ("PSP 2021-008", [ISSUER, "life:organization/unrelated"]),
        ("PSP 2021-8", [ISSUER]),
        (" ", [ISSUER]),
    ],
)
def test_incomplete_or_nonmatching_key_keeps_slug(ontology, number, targets):
    node, _ = grant(number=number)
    relations = [Relation(NEW, "ISSUER", target, []) for target in targets]
    assert resolve_entities(neo4j(row()), ontology, [node], relations) == ({}, [])
    assert node.id == NEW


@pytest.mark.parametrize(
    ("second_number", "legacy"),
    [("PSP 2021-008", None), ("other number", "legacy")],
)
def test_ambiguous_keys_keep_slug_and_warn(ontology, second_number, legacy):
    client = neo4j(row(), row(OTHER, number=second_number, legacy_number=legacy))
    node, issuer = grant(legacy_number=legacy)
    remap, warnings = resolve_entities(client, ontology, [node], [issuer])
    assert remap == {}
    assert node.id == issuer.source == NEW
    assert warnings == [f"{NEW}: ambiguous Grant keys match {KEEP}, {OTHER}"]


def test_within_batch_and_resolved_reference_key(ontology):
    registered_issuer = "life:organization/registered"
    org_row = {
        "id": registered_issuer,
        "labels": ["Organization", "Agent", "Entity"],
        "properties": {"registry_number": "REG 100"},
        "references": [],
        "degree": 0,
    }
    first, first_issuer = grant(issuer=registered_issuer, number="PSP 2020-009")
    second, second_issuer = grant(OTHER, "psp 2020 – 009")
    existing, existing_issuer = grant("life:grant/another")
    org = Node(ISSUER, ["Organization", "Agent", "Entity"], {"registry_number": "reg 100"}, {}, {})
    remap, warnings = resolve_entities(
        neo4j(org_row, row(issuer=registered_issuer)),
        ontology,
        [first, second, existing, org],
        [first_issuer, second_issuer, existing_issuer],
    )
    assert warnings == []
    assert remap == {ISSUER: registered_issuer, OTHER: NEW, "life:grant/another": KEEP}
    assert first.id == second.id == second_issuer.source == NEW
    assert existing.id == KEEP
    assert second_issuer.target == existing_issuer.target == registered_issuer


def test_no_configured_key_skips_database_lookup(ontology):
    client = neo4j()
    claim = Node("life:claim/c", ["Claim"], {}, {}, {})
    assert resolve_entities(client, ontology, [claim], []) == ({}, [])
    client.execute.assert_not_called()


def test_reference_resolution_can_expose_ambiguous_alternate_key(ontology):
    registered_issuer = "life:organization/registered"
    org_row = {
        "id": registered_issuer,
        "labels": ["Organization", "Entity"],
        "properties": {"registry_number": "REG 100"},
        "references": [],
        "degree": 0,
    }
    node, issuer = grant(legacy_number="legacy")
    org = Node(ISSUER, ["Organization", "Agent", "Entity"], {"registry_number": "reg 100"}, {}, {})
    client = neo4j(
        org_row,
        row(issuer=registered_issuer),
        row(OTHER, number="other", legacy_number="legacy"),
    )
    remap, warnings = resolve_entities(client, ontology, [node, org], [issuer])
    assert remap == {ISSUER: registered_issuer}
    assert warnings == [f"{NEW}: ambiguous Grant keys match {KEEP}, {OTHER}"]
    assert node.id == issuer.source == NEW
    assert issuer.target == registered_issuer


def test_known_entities_prioritize_key_nickname_and_name_over_degree(monkeypatch, world, ontology):
    monkeypatch.setattr(graph_step, "MAX_KNOWN_ENTITIES", 4)

    def person(slug, degree, **props):
        return dict(
            id=f"life:person/{slug}",
            labels=["Person"],
            degree=degree,
            properties=props,
            references=[],
        )

    client = neo4j(
        row(degree=1, name="Equity award"),
        row(OTHER, number="ASP 2021-008", degree=99, name="Unrelated award"),
        person("name", 4, name="Lou Martin"),
        person("nick", 2, name="Jane Doe", nicknames=["Janie"]),
        person("popular", 100, name="Popular person"),
    )
    step = GraphStep(world.markdown, client, world.gemini, ontology, lambda _: None)
    lines = step._known_entities("Janie/report.md", "Lou Martin: psp 2021 — 008").splitlines()
    assert [line.split()[0] for line in lines] == [
        "life:person/name",
        "life:person/nick",
        KEEP,
        "life:person/popular",
    ]
    assert "nicknames=Janie" in lines[1]
    assert "grant_number=PSP 2021 - 008" in lines[2]
    assert "Grant" in client.execute.call_args.args[1]["classes"]
    assert "Asset" in client.execute.call_args.args[1]["classes"]


def test_extraction_resolves_before_writing(world, ontology, monkeypatch):
    (world.markdown / "grant.md").write_text("PSP 2021 - 008")
    git(world.markdown, "add", "grant.md")
    git(world.markdown, "commit", "-m", "add grant")
    read = world.neo4j.execute

    def execute(query, params=None):
        if "AS references" in query:
            return CypherResult([row()], {})
        return read(query, params)

    monkeypatch.setattr(world.neo4j, "execute", execute)
    monkeypatch.setattr(
        world.gemini,
        "generate_json",
        lambda *args: json.dumps(
            {
                "entities": [
                    {
                        "class": "Grant",
                        "id": NEW,
                        "properties": {"grant_number": "psp 2021-008", "issuer": ISSUER},
                    }
                ],
            }
        ),
    )
    step = GraphStep(world.markdown, world.neo4j, world.gemini, ontology, lambda _: None)
    counts, failures = step.run(git(world.markdown, "rev-parse", "HEAD").strip())
    assert counts["extracted"] == 1
    assert failures == {}
    assert any("SUPPORTED_BY]->" in q and p.get("id") == KEEP for q, p in world.neo4j.statements)
    assert any("[r:`ISSUER`]" in q and p["source"] == KEEP for q, p in world.neo4j.statements)


def test_import_resolves_owner_and_support(world, ontology, monkeypatch):
    canonical = "life:person/kept"
    existing = dict(
        id=canonical,
        labels=["Person", "Entity", "Agent"],
        degree=0,
        references=[],
        properties={"name": "Jane", "birth_date": "1980"},
    )
    read = world.neo4j.execute

    def execute(query, params=None):
        return CypherResult([existing], {}) if "AS references" in query else read(query, params)

    monkeypatch.setattr(world.neo4j, "execute", execute)
    text = """\
owner:
  id: life:person/new
  name: Jane
  birth_date: "1980"
  evidence:
    - document: life:document/a
      quote: Jane was born in 1980.
"""
    report = graph_io.import_graph(text, False, world.services)
    assert report["warnings"] == []
    assert any("SET n.lisa_owner" in q and p["id"] == canonical for q, p in world.neo4j.statements)
    assert any("SUPPORTED_BY" in q and p["source"] == canonical for q, p in world.neo4j.statements)


def test_find_duplicates_ranks_and_reports_scalar_conflicts(ontology):
    client = neo4j(
        row("life:grant/z", degree=2, name="Last"),
        row("life:grant/b", degree=3, name="Second"),
        row("life:grant/a", degree=3, name="First"),
        row(KEEP, degree=3, name="Longer"),
        row(OTHER, issuer="life:organization/unrelated"),
    )
    (group,) = find_duplicates(client, ontology)
    assert group["class"] == "Grant"
    assert group["key_slots"] == ["issuer", "grant_number"]
    assert group["normalized_values"] == [ISSUER, "psp 2021-008"]
    assert group["canonical_id"] == "life:grant/a"
    assert group["duplicate_ids"] == ["life:grant/b", KEEP, "life:grant/z"]
    assert group["conflicts"]["name"][KEEP] == "Longer"
    client.execute_batch.assert_not_called()


def test_dedup_dry_run_and_apply_overlapping_groups(world, ontology, monkeypatch):
    rows = [
        row(KEEP, degree=10, name="First", tags=["one", "both"]),
        row(OTHER, degree=4, name="Second", tags=["both", "two"], legacy_number="old"),
        row(NEW, degree=2, number=None, legacy_number="old", notes="retain"),
    ]
    read = world.neo4j.execute
    monkeypatch.setattr(
        world.neo4j,
        "execute",
        lambda query, params=None: (
            CypherResult(rows, {}) if "AS references" in query else read(query, params)
        ),
    )
    dry = dedup_graph(services=world.services)
    assert dry["dry_run"] and dry["merged"] == 0
    assert len(dry["groups"]) == 2
    assert len(dry["merges"]) == 1
    assert dry["merges"][0]["duplicate_ids"] == [OTHER, NEW]
    assert world.neo4j.statements == []
    applied = dedup_graph(dry_run=False, services=world.services)
    assert not applied["dry_run"] and applied["merged"] == 2
    *moves, update = world.neo4j.statements
    assert [props["duplicate"] for _, props in moves] == [OTHER, OTHER, NEW, NEW]
    assert update[1]["properties"] == {
        "grant_number": "PSP 2021 - 008",
        "name": "First",
        "tags": ["one", "both", "two"],
        "legacy_number": "old",
        "notes": "retain",
    }


def test_empty_dedup_does_not_write(world, ontology):
    report = dedup_graph(dry_run=False, services=world.services)
    assert report == {"dry_run": False, "groups": [], "merges": [], "merged": 0}
    assert len(world.neo4j.statements) == 1


@pytest.mark.parametrize("args", [[], ["--apply"]])
def test_cli_dry_run_default(args, monkeypatch, capsys):
    dedup = Mock(return_value={"merged": 0})
    monkeypatch.setattr(__main__, "setup_logging", lambda: None)
    monkeypatch.setattr(entity_resolution, "dedup_graph", dedup)
    assert __main__.main(["dedup", *args]) == 0
    dedup.assert_called_once_with(dry_run=not args)
    assert json.loads(capsys.readouterr().out) == {"merged": 0}


@pytest.mark.skipif(not os.environ.get("LISA_TEST_NEO4J_URI"), reason="Neo4j test URI is not set")
def test_dedup_preserves_relationships_in_neo4j(world, ontology):
    uri = os.environ["LISA_TEST_NEO4J_URI"]
    world.config.security.db_password = os.environ.get("LISA_TEST_DB_PASSWORD", "")
    world.services.neo4j = lambda config: Neo4jClient(config, uri)
    keep = "life:grant/dedup-keep"
    duplicate = "life:grant/dedup-duplicate"
    issuer = "life:organization/dedup-issuer"
    document = "life:document/dedup-doc"
    ids = [keep, duplicate, issuer, document]
    with world.services.neo4j(world.config) as db:
        db.execute(
            "CREATE (a:Entity:Grant {id: $keep, grant_number: 'PSP 2021 - 008', tags: ['a']}), "
            "(b:Entity:Grant {id: $duplicate, grant_number: 'psp 2021—008', tags: ['a','b']}), "
            "(i:Entity:Organization {id: $issuer}), (d:Document {id: $document}), "
            "(a)-[:ISSUER {sources: ['a.md']}]->(i), (b)-[:ISSUER {sources: ['b.md']}]->(i), "
            "(a)-[:SUPPORTED_BY {excerpt: 'first'}]->(d), "
            "(b)-[:SUPPORTED_BY {excerpt: 'second'}]->(d), "
            "(b)-[:CONTRADICTED_BY {key: 'original', excerpt: 'contradiction'}]->(d), "
            "(d)-[:MENTIONS {sources: ['b.md']}]->(b), (b)-[:RELATED]->(a), "
            "(a)-[:TAGGED]->(i), (a)-[:ALSO_TAGGED]->(i)",
            {"keep": keep, "duplicate": duplicate, "issuer": issuer, "document": document},
        )
        try:
            assert dedup_graph(services=world.services)["merged"] == 0
            assert dedup_graph(dry_run=False, services=world.services)["merged"] == 1
            result = db.execute(
                "MATCH (a:Entity {id: $keep})-[r]-() "
                "RETURN a.tags AS tags, type(r) AS rel, properties(r) AS props, "
                "startNode(r).id AS source, endNode(r).id AS target",
                {"keep": keep},
            )
            rels = {}
            for item in result.records:
                assert item["tags"] == ["a", "b"]
                rels.setdefault(item["rel"], []).append(item)
            assert [item["props"]["sources"] for item in rels["ISSUER"]] == [["a.md", "b.md"]]
            excerpts = {item["props"]["excerpt"] for item in rels["SUPPORTED_BY"]}
            assert excerpts == {"first", "second"}
            assert rels["CONTRADICTED_BY"][0]["props"]["key"] == "original"
            assert rels["MENTIONS"][0]["source"] == document
            assert rels["RELATED"][0]["source"] == rels["RELATED"][0]["target"] == keep
            assert db.execute("MATCH (n {id: $id}) RETURN n", {"id": duplicate}).records == []
            assert dedup_graph(dry_run=False, services=world.services)["merged"] == 0
        finally:
            db.execute("MATCH (n) WHERE n.id IN $ids DETACH DELETE n", {"ids": ids})
