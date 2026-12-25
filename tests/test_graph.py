import json

import pytest
from conftest import ONTOLOGY

from lisa.ingestion.graph_step import build_statements, parse_delta
from lisa.ingestion.ontology import Ontology


@pytest.fixture(scope="module")
def ontology() -> Ontology:
    return Ontology(ONTOLOGY)


def delta(ontology, *entities, text="Jane signed."):
    raw = json.dumps({"document": {"document_type": "bogus"}, "entities": list(entities)})
    return parse_delta(ontology, raw, text, "abc")


def test_prompt_is_compact(ontology):
    prompt = ontology.prompt()
    assert "parties:Party[]" in prompt
    assert "Party: party*:->Agent, role*:lender|borrower" in prompt
    assert "manager:->Person" in prompt
    assert "EntityId: ^life:" in prompt
    assert "Document:" not in prompt and "Agent:" not in prompt


def test_validation_and_mapping(ontology):
    document, nodes, relations, warnings = delta(
        ontology,
        {
            "class": "Contract",
            "id": "life:contract/loan",
            "quote": "signed",
            "confidence": 0.8,
            "properties": {
                "name": "Loan",
                "months": "12",
                "color": "red",
                "manager": "life:person/jane",
                "price": {"amount": "10.5", "currency": "EUR"},
                "history": [{"amount": 1, "currency": "EUR"}],
                "parties": [{"party": "life:organization/bank", "role": "lender"}],
            },
        },
        {"class": "Person", "id": "Jane Doe", "properties": {}},
        {"class": "Document", "id": "life:document/x", "properties": {}},
        {"class": "Agent", "id": "life:agent/x", "properties": {}},
        {"class": "Person", "id": "life:person/jane", "properties": {"birth_date": "May 1980"}},
    )

    assert document == {}
    contract, person = nodes
    assert contract.labels == ["Contract", "Entity"]
    assert contract.properties == {
        "name": "Loan",
        "months": 12,
        "price_amount": 10.5,
        "price_currency": "EUR",
    }
    assert contract.lists == {"history": ['{"amount": 1.0, "currency": "EUR"}']}
    assert contract.evidence["excerpt"] == "signed"
    assert (contract.evidence["start_offset"], contract.evidence["end_offset"]) == (5, 11)
    assert contract.evidence["confidence"] == 0.8
    assert person.properties == {}
    assert [(r.type, r.target, r.properties) for r in relations] == [
        ("MANAGER", "life:person/jane", {}),
        ("PARTIES", "life:organization/bank", {"role": "lender"}),
    ]
    assert len(warnings) == 6


def test_claims_get_pipeline_provenance(ontology):
    _, (claim,), relations, _ = delta(
        ontology,
        {
            "class": "Claim",
            "id": "life:claim/birth",
            "properties": {"subject": "life:person/jane", "predicate": "birth_date"},
        },
    )
    assert claim.properties["claim_status"] == "proposed"
    assert claim.properties["extraction_method"] == "llm_extraction"
    assert relations[0].type == "SUBJECT" and relations[0].target_labels == []


def test_statements_are_idempotent_merges(ontology):
    _, nodes, relations, _ = delta(
        ontology,
        {
            "class": "Contract",
            "id": "life:contract/loan",
            "properties": {"manager": "life:person/jane"},
        },
    )
    statements = build_statements("a.md", {"markdown_sha256": "abc"}, nodes, relations)
    text = "\n".join(cypher for cypher, _ in statements)
    assert "CREATE" not in text.replace("ON CREATE SET", "")
    assert "MERGE (n:Entity {id: $id}) SET n += $props, n:`Contract`:`Entity`" in text
    assert "MERGE (n)-[r:SUPPORTED_BY]->(d)" in text
    assert "MERGE (b:Entity {id: $target}) SET b:`Person`:`Agent`:`Entity`" in text
    assert "MERGE (a)-[r:`MANAGER`]->(b)" in text


@pytest.mark.parametrize("raw", ["not json", "{}", "[]"])
def test_malformed_answers_are_rejected(ontology, raw):
    with pytest.raises(ValueError):
        parse_delta(ontology, raw, "", "abc")
