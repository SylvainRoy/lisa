import json
import shutil
import subprocess
from pathlib import Path

import fakeredis
import pytest

from lisa.common.config import Config
from lisa.common.neo4j_client import CypherResult
from lisa.ingestion import pipeline
from lisa.ingestion.drive import MIME_DOC, DriveFile

ONTOLOGY = Path(__file__).parent / "fixtures" / "ontology.yaml"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "--quiet", "-b", "main")


class FakeDrive:
    def __init__(self) -> None:
        self.files: dict[str, tuple[DriveFile, bytes]] = {}

    def add(self, file_id: str, rel_path: str, content: str, **changes) -> DriveFile:
        data = content.encode()
        native = rel_path.endswith(".gdoc")
        values = dict(
            id=file_id,
            rel_path=rel_path,
            mime_type=MIME_DOC if native else "application/pdf",
            modified_time="2024-01-01T00:00:00.000Z",
            size=len(data),
            sha256=None if native else f"sha-{content}",
        )
        file = DriveFile(**{**values, **changes})
        self.files[file_id] = (file, data)
        return file

    def list_tree(self, root_id: str, on_folder=None) -> list[DriveFile]:
        if on_folder:
            on_folder(0, 0, 0, "/")
        return sorted((f for f, _ in self.files.values()), key=lambda f: f.rel_path)

    def export(self, file: DriveFile, mime: str) -> bytes:
        return self.files[file.id][1]

    def download(self, file: DriveFile) -> bytes:
        return self.files[file.id][1]


class FakeGemini:
    def __init__(self) -> None:
        self.ocr_calls: list[bytes] = []
        self.embed_calls: list[list[str]] = []
        self.extract_calls: list[str] = []
        self.fail: set[str] = set()

    def ocr(self, data: bytes, suffix: str) -> str:
        self.ocr_calls.append(data)
        if "ocr" in self.fail:
            raise RuntimeError("OCR down")
        return f"# Scan\n\n{data.decode()}\n"

    def describe_image(self, data: bytes, mime: str) -> str:
        return f"image of {data.decode()}"

    def embed(self, texts, *, dim, task_type="RETRIEVAL_DOCUMENT"):
        self.embed_calls.append(texts)
        if "embed" in self.fail:
            raise RuntimeError("quota")
        return [[0.5] * dim for _ in texts]

    def generate_json(self, system: str, prompt: str) -> str:
        self.extract_calls.append(prompt)
        if "extract" in self.fail:
            raise RuntimeError("quota")
        return json.dumps(
            {
                "document": {"document_type": "letter", "authority": "correspondence"},
                "entities": [
                    {
                        "class": "Person",
                        "id": "life:person/jane-doe",
                        "properties": {"name": "Jane Doe"},
                        "quote": "Scan",
                        "confidence": 0.9,
                    }
                ],
            }
        )


class FakeNeo4j:
    """Records writes and keeps the state the pipeline reads back."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, dict]] = []
        self.documents: dict[str, str] = {}
        self.last_commit: str | None = None
        self.pending: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def execute(self, cypher: str, params: dict | None = None) -> CypherResult:
        self.statements.append((cypher, params or {}))
        records: list[dict] = []
        if "RETURN s.pending" in cypher:
            records = [{"pending": self.pending}]
        elif "d.markdown_sha256 AS sha" in cypher:
            records = [{"path": p, "sha": s} for p, s in self.documents.items()]
        elif "SET s.last_commit" in cypher:
            self.last_commit, self.pending = params["commit"], params["pending"]
        return CypherResult(records, {})

    def execute_batch(self, statements) -> None:
        for cypher, params in statements:
            self.statements.append((cypher, params))
            if cypher.startswith("MERGE (d:Document"):
                self.documents[params["path"]] = params["props"]["markdown_sha256"]
            elif cypher.endswith("DETACH DELETE d"):
                self.documents.pop(params["path"], None)

    def get_last_commit(self) -> str | None:
        return self.last_commit


class World:
    def __init__(self, data: Path) -> None:
        self.markdown = data / "markdown"
        self.drive = FakeDrive()
        self.gemini = FakeGemini()
        self.neo4j = FakeNeo4j()
        self.redis = fakeredis.FakeRedis(decode_responses=True)
        self.redis.ft = lambda *a, **k: _FakeIndex()
        self.config = Config()
        self.config.google.drive_root_folder_id = "root"
        self.config.ingestion.ontology_file = "ontology.yaml"
        self.services = pipeline.Services(
            load_config=lambda: self.config,
            redis=lambda _: self.redis,
            neo4j=lambda _: self.neo4j,
            gemini=lambda _: self.gemini,
            drive=lambda _: self.drive,
        )


class _FakeIndex:
    def create_index(self, *args, **kwargs) -> None:
        pass


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    data = tmp_path / "data"
    monkeypatch.setenv("LISA_DATA_DIR", str(data))
    init_repo(data / "markdown")
    init_repo(data / "ontology")
    shutil.copy(ONTOLOGY, data / "ontology" / "ontology.yaml")
    world = World(data)
    return world
