import json

import pytest
import yaml
from conftest import ONTOLOGY, git

from lisa.ingestion import graph_io, pipeline
from lisa.ingestion.__main__ import main
from lisa.ingestion.ontology import Ontology

GRAPH = """\
owner: life:person/jane
persons:
- id: life:person/jane
  name: Jane
  birth_date: '1980'
  nicknames: [Janie, J]
  documents: [life:document/loan]
organizations:
- id: life:organization/bank
  name: Bank
contracts:
- id: life:contract/loan
  name: Loan
  evidence:
  - {document: life:document/loan, quote: The bank, start_offset: 0}
  - {document: life:document/loan, quote: lends}
  history:
  - {amount: 1.0, currency: EUR}
  - {amount: 2.0, currency: EUR}
  manager: life:person/jane
  months: 12
  parties:
  - {party: life:organization/bank, role: borrower}
  - {party: life:organization/bank, role: lender}
  price: {amount: 10.5, currency: EUR}
documents_index:
- id: life:document/loan
  name: Loan deed
  document_type: letter
  authority: correspondence
  source_id: abc123
  markdown_path: loan.md
- id: life:document/scan
  document_type: other
  authority: unknown
  copy_of: life:document/loan
claims:
- id: life:claim/loan
  subject: life:contract/loan
  predicate: price
  object_value: {amount: 11, currency: EUR}
  recorded_at: '2024-01-02T03:04:05+00:00'
  supporting_evidence:
  - {document: life:document/scan}
  contradicting_evidence:
  - {document: life:document/loan, quote: lends}
"""


@pytest.fixture(scope="module")
def ontology() -> Ontology:
    return Ontology(ONTOLOGY)


def records(data: graph_io.GraphData):
    """What Neo4j would return after importing `data`."""
    nodes = {}
    for node in [*data.documents, *data.nodes]:
        nodes[node.id] = {
            "key": node.id,
            "labels": node.labels,
            "properties": {**node.properties, **node.lists, "id": node.id},
        }
    nodes[data.owner]["properties"]["lisa_owner"] = True
    edges = [
        {"source": r.source, "target": r.target, "type": r.type, "properties": r.properties}
        for r in data.relations
    ] + [
        {"source": e.source, "target": e.target, "type": e.type, "properties": e.properties}
        for e in data.evidence
    ]
    return list(nodes.values()), edges


def test_round_trip(ontology):
    data = graph_io.parse_graph(ontology, GRAPH)
    assert data.warnings == []
    assert (len(data.nodes), len(data.documents), len(data.evidence)) == (4, 2, 4)

    graph, warnings = graph_io.build_graph(ontology, *records(data))

    assert warnings == []
    assert yaml.safe_load(graph_io.dump_graph(graph)) == yaml.safe_load(GRAPH)


def test_yaml_scalars_are_not_reinterpreted():
    loaded = yaml.load("[NO, on, 2024-01-02, '0123', 0123, 12, 1.5, true]", graph_io._Loader)
    assert loaded == ["NO", "on", "2024-01-02", "0123", "0123", 12, 1.5, True]


def test_invalid_content_is_reported(ontology):
    data = graph_io.parse_graph(
        ontology,
        """
        owner: Jane
        pets: []
        persons:
        - {id: life:person/jane, color: red, birth_date: May, evidence: [{quote: x}]}
        - {id: Jane Doe}
        - just text
        organizations: [{id: life:organization/a}, {id: life:organization/a}]
        """,
    )

    assert [n.id for n in data.nodes][:1] == ["life:person/jane"]
    assert data.nodes[0].properties == {} and data.owner is None
    text = "\n".join(data.warnings)
    for expected in (
        "unknown collection pets",
        "color",
        "birth_date",
        "evidence: no document",
        "invalid id 'Jane Doe'",
        "not a mapping",
        "owner: invalid id",
        "life:organization/a: listed 2 times",
    ):
        assert expected in text


@pytest.mark.parametrize("text", ["just text", "persons: []", "pets: [{id: life:pet/x}]"])
def test_a_file_without_entities_is_refused(ontology, text):
    with pytest.raises(ValueError):
        graph_io.parse_graph(ontology, text)


def test_what_is_outside_the_ontology_is_not_exported(ontology):
    nodes = [
        {"key": 1, "labels": ["Entity", "Person"], "properties": {"id": "life:person/a", "x": 1}},
        {"key": 2, "labels": ["Entity"], "properties": {"id": "life:entity/stub"}},
        {"key": 3, "labels": ["Document"], "properties": {"id": "life:document/d", "path": "d"}},
    ]
    edges = [
        {"source": 1, "target": 2, "type": "LIKES", "properties": {}},
        {"source": 1, "target": 3, "type": "SUPPORTED_BY", "properties": {"verified": "2024"}},
    ]

    graph, warnings = graph_io.build_graph(ontology, nodes, edges)

    assert graph == {
        "persons": [{"id": "life:person/a", "evidence": [{"document": "life:document/d"}]}],
        "documents_index": [
            {"document_type": "other", "authority": "unknown", "id": "life:document/d"}
        ],
    }
    assert "left out: x" in warnings[0] and "LIKES" in warnings[1] and "1 nodes" in warnings[2]


def test_documents_are_matched_to_markdown(world, ontology):
    for name in ("by-url.md", "by-id.md", "été.md"):
        (world.markdown / name).write_text(name)
    entry = {"fingerprint": "f", "size": 1, "mtime": 0, "engine": "x", "generated_at": 0}
    files = {
        f"{n}.pdf": {
            **entry,
            "output": f"by-{n}.md",
            "source_url": f"https://drive.google.com/file/d/{n}ID",
        }
        for n in ("url", "id")
    }
    (world.markdown / ".pdftomd-manifest.json").write_text(
        json.dumps({"version": 2, "files": files})
    )
    documents = [
        graph_io.Node(key, ["Document"], properties, {}, {})
        for key, properties in {
            "url": {"source_url": "https://drive.google.com/open?id=urlID"},
            "id": {"source_id": "idID"},
            "path": {"markdown_path": "e\u0301te\u0301.md"},
            "copy": {"source_id": "idID"},
            "outside": {"markdown_path": "../secret.md"},
        }.items()
    ]

    assert graph_io.match_documents(world.markdown, documents) == {
        "url": "by-url.md",
        "id": "by-id.md",
        "path": "été.md",
    }


def test_import_is_one_transaction_and_marks_the_head(world):
    (world.markdown / "loan.md").write_text("The bank lends.")
    git(world.markdown, "add", "-A")
    git(world.markdown, "commit", "-q", "-m", "loan")
    batches = []
    world.neo4j.execute_batch = batches.append

    result = graph_io.import_graph(GRAPH, True, world.services)

    [statements] = batches
    assert result["marked_commit"] == git(world.markdown, "rev-parse", "HEAD").strip()
    assert "s.last_commit" in statements[-1][0]
    assert not any("sources = " in cypher for cypher, _ in statements)

    graph_io.import_graph(GRAPH, False, world.services)
    assert not any("LisaState" in cypher for cypher, _ in batches[-1])


def test_disabled_neo4j_is_neither_written_nor_read(world):
    world.config.ingestion.enable_neo4j = False
    world.config.ingestion.ontology_file = "missing.yaml"
    world.drive.add("a", "a.pdf", "alpha")

    assert pipeline.check(world.services)["graph"] == {"disabled": True}
    report = pipeline.run_ingestion("test", world.services)

    assert report["status"] == "success", report["errors"]
    assert report["counts"]["indexed"] == 1
    assert world.neo4j.statements == [] and world.gemini.extract_calls == []


def test_disabled_neo4j_still_fails_when_the_rest_does(world):
    world.config.ingestion.enable_neo4j = False
    world.config.google.drive_root_folder_id = ""
    (world.markdown / "a.md").write_text("alpha")

    def down(config):
        raise ConnectionError("redis down")

    client = world.redis
    pipeline.execute_run(
        run := pipeline.Run(client, "test"), world.config, pipeline.Services(redis=down)
    )

    assert run.report["status"] == "failed"


def test_cli(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("lisa.ingestion.__main__.setup_logging", lambda: None)
    calls = []
    result = {"entities": 1, "warnings": ["odd"]}
    monkeypatch.setattr(graph_io, "import_graph", lambda *a: calls.append(a) or dict(result))
    monkeypatch.setattr(graph_io, "export_graph", lambda: ("persons: []\n", ["left out"]))
    source = tmp_path / "graph.yaml"
    source.write_text("content")

    assert main(["import-graph", str(source), "--no-mark-head"]) == 0
    assert calls == [("content", False)]
    assert "WARNING odd" in capsys.readouterr().err

    assert main(["export-graph"]) == 0
    assert capsys.readouterr().out == "persons: []\n"
