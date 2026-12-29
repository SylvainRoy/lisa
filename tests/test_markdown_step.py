import base64
import json

import pytest

from lisa.ingestion import manifest, markdown_step, pipeline
from lisa.ingestion.drive import MIME_FOLDER, MIME_SHORTCUT, DriveClient, DriveError
from lisa.ingestion.export import describe_images


def seed(repo, entries: dict) -> None:
    """A repository as left by pdftomd."""
    files = {}
    for rel, values in entries.items():
        entry = {
            "fingerprint": "sha-x",
            "size": 1,
            "mtime": 0.0,
            "engine": "gemini",
            "output": rel.rsplit(".", 1)[0] + ".md",
            "generated_at": 1.0,
            "md_sha256": None,
            "source_url": None,
            **values,
        }
        files[rel] = entry
        output = repo / entry["output"]
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("existing")
    (repo / manifest.MANIFEST_NAME).write_text(json.dumps({"version": 2, "files": files}))


def run(world) -> markdown_step.Plan:
    plan = markdown_step.make_plan(world.markdown, world.drive.list_tree("root"))
    markdown_step.execute(world.markdown, plan, world.drive, world.gemini, lambda _: None)
    return plan


def test_existing_files_are_not_converted_again(world):
    drive = world.drive
    drive.add("id1", "a/scan.pdf", "one")
    drive.add("id2", "Notes.gdoc", "text", modified_time="2024-03-01T10:00:01.000Z")
    drive.add("id3", "moved/here.pdf", "three")
    drive.add("id4", "by-id-new-name.pdf", "four")
    drive.add("id5", "cafe\u0301.pdf", "five")
    seed(
        world.markdown,
        {
            "a/scan.pdf": {"fingerprint": "sha-one"},
            "Notes.gdoc": {
                "fingerprint": "v7@2024-03-01T10:00:00.000Z",
                "engine": "gdrive",
                "source_url": "https://docs.google.com/document/d/id2/edit",
            },
            "old/elsewhere.pdf": {"fingerprint": "sha-three"},
            "by-id.pdf": {
                "fingerprint": "sha-four",
                "source_url": "https://drive.google.com/file/d/id4/view",
            },
            "cafe\u0301.pdf": {"fingerprint": "sha-five"},
        },
    )

    plan = run(world)

    assert plan.to_convert == []
    assert plan.deleted == []
    assert world.gemini.ocr_calls == []
    entries = manifest.load(world.markdown)
    assert entries["a/scan.pdf"].source_url == "https://drive.google.com/file/d/id1/view"
    assert entries["moved/here.pdf"].output == "moved/here.md"
    assert (world.markdown / "moved/here.md").read_text() == "existing"
    assert not (world.markdown / "old").exists()
    assert entries["by-id-new-name.pdf"].drive_id == "id4"
    assert markdown_step.make_plan(world.markdown, drive.list_tree("root")).summary() == {
        "to_convert": [],
        "moved": [],
        "deleted": [],
        "edited": [],
        "unsupported": 0,
        "up_to_date": 5,
    }


@pytest.mark.parametrize(
    ("name", "entry", "changes", "converted"),
    [
        ("d.gdoc", {"mtime": 1704067201.5}, {}, False),
        ("d.gdoc", {"mtime": 1704067205.0}, {}, True),
        ("d.gdoc", {"fingerprint": "v1@2023-01-01T00:00:00Z", "mtime": 1704067200.0}, {}, True),
        ("d.pdf", {"fingerprint": "sha-other"}, {}, True),
        ("d.pdf", {"size": 3, "mtime": 1704067201.0}, {"sha256": None}, False),
        ("d.pdf", {"size": 4, "mtime": 1704067200.0}, {"sha256": None}, True),
    ],
)
def test_change_detection(world, name, entry, changes, converted):
    world.drive.add("id", name, "abc", **changes)
    seed(world.markdown, {name: entry})
    plan = markdown_step.make_plan(world.markdown, world.drive.list_tree("root"))
    assert bool(plan.to_convert) is converted


def test_new_changed_deleted_and_hand_edited_files(world):
    drive = world.drive
    drive.add("new", "report.pdf", "new")
    drive.add("ch", "changed.pdf", "v2")
    drive.add("ed", "edited.pdf", "v2")
    drive.add("zip", "archive.zip", "zip", mime_type="application/zip")
    seed(
        world.markdown,
        {
            "changed.pdf": {"fingerprint": "sha-v1"},
            "edited.pdf": {"fingerprint": "sha-v1", "md_sha256": "not-the-current-one"},
            "gone.pdf": {},
            "hand.md": {"engine": "manual", "output": "hand.md"},
        },
    )
    (world.markdown / "report.md").write_text("somebody else's")

    plan = run(world)

    assert plan.deleted == ["gone.pdf"]
    assert plan.edited == ["edited.pdf"]
    assert plan.unsupported == ["archive.zip"]
    entries = manifest.load(world.markdown)
    assert sorted(entries) == ["changed.pdf", "edited.pdf", "hand.md", "report.pdf"]
    assert entries["report.pdf"].output == "report (pdf).md"
    assert entries["report.pdf"].engine == "gemini"
    assert entries["report.pdf"].fingerprint == "sha-new"
    assert (world.markdown / "report.md").read_text() == "somebody else's"
    assert "v2" in (world.markdown / "changed.md").read_text()
    assert (world.markdown / "edited.md").read_text() == "existing"
    assert not (world.markdown / "gone.md").exists()
    assert (world.markdown / "hand.md").exists()


def test_shortcut_sharing_an_id_with_its_target(world):
    first = world.drive.add("same", "a.pdf", "x")
    world.drive.files["shortcut"] = (
        world.drive.add("tmp", "b.pdf", "x", id="same"),
        b"x",
    )
    del world.drive.files["tmp"]
    seed(
        world.markdown, {"a.pdf": {"fingerprint": first.sha256}, "b.pdf": {"fingerprint": "sha-x"}}
    )

    plan = run(world)

    assert plan.to_convert == [] and plan.deleted == []
    assert sorted(manifest.load(world.markdown)) == ["a.pdf", "b.pdf"]


def test_failed_conversion_is_retried(world):
    world.drive.add("id", "a.pdf", "text")
    world.gemini.fail.add("ocr")
    run(world)
    assert manifest.load(world.markdown) == {}
    world.gemini.fail.clear()
    run(world)
    assert "a.pdf" in manifest.load(world.markdown)


def test_empty_drive_listing_never_wipes_the_repository(world):
    seed(world.markdown, {"a.pdf": {}})
    with pytest.raises(RuntimeError, match="empty"):
        markdown_step.make_plan(world.markdown, [])


def test_docs_images_are_replaced_by_their_transcription(world):
    payload = base64.b64encode(b"cat").decode()
    text = f"Before\n\n![][image1]\n\n[image1]: <data:image/png;base64,{payload}>\n"
    assert describe_images(text, world.gemini) == "Before\n\nimage of cat\n"


class Response:
    def __init__(self, status: int, body: dict | None = None, text: str = "") -> None:
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        return self._body


class Session:
    def __init__(self, respond) -> None:
        self.respond = respond

    def get(self, url, params=None, **kwargs):
        return self.respond(url, params)


def item(file_id, name, mime="application/pdf", **extra):
    return {
        "id": file_id,
        "name": name,
        "mimeType": mime,
        "modifiedTime": "2024-01-01T00:00:00Z",
        **extra,
    }


def test_drive_walk(monkeypatch):
    monkeypatch.setattr("lisa.common.retry.time.sleep", lambda _: None)
    calls = []
    shortcut = {"shortcutDetails": {"targetId": "deleted", "targetMimeType": "application/pdf"}}
    pages = {
        ("root", None): {"files": [item("f1", "sub", MIME_FOLDER)], "nextPageToken": "2"},
        ("root", "2"): {
            "files": [
                item("g", "Doc", "application/vnd.google-apps.document"),
                item("h", ".hidden.pdf"),
                item("s", "broken", MIME_SHORTCUT, **shortcut),
            ]
        },
        ("f1", None): {"files": [item("b", "x.pdf", size="3"), item("a", "x.pdf")]},
    }

    def respond(url, params):
        calls.append(url)
        if url.endswith("/deleted"):
            return Response(404, text="notFound")
        if len(calls) == 1:
            return Response(403, text="userRateLimitExceeded")
        return Response(200, pages[(params["q"].split("'")[1], params.get("pageToken"))])

    client = DriveClient(session=Session(respond))
    retries, folders = [], []
    client.on_retry = retries.append
    files = client.list_tree("root", lambda *progress: folders.append(progress))

    assert len(retries) == 1 and "retrying in" in retries[0] and "403" in retries[0]
    assert folders == [(0, 0, 0, "/"), (1, 0, 1, "sub/")]
    assert [(f.rel_path, f.id) for f in files] == [
        ("Doc.gdoc", "g"),
        ("sub/x.pdf", "a"),
        ("sub/x (1).pdf", "b"),
    ]


def test_drive_error_aborts_the_walk():
    client = DriveClient(session=Session(lambda url, params: Response(403, text="forbidden")))
    with pytest.raises(DriveError):
        client.list_tree("root")


def test_a_doc_without_images_does_not_call_gemini(world):
    world.drive.add("a", "notes.gdoc", "plain text")
    world.gemini.ocr = world.gemini.describe_image = None

    report = pipeline.run_ingestion("test", world.services)

    assert report["counts"]["converted"] == 1, report["errors"]
