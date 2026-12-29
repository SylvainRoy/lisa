import json

from lisa.common.config import config_path, load_config
from lisa.ingestion import pipeline, runs


def steps(report):
    return {step["name"]: step for step in report["steps"]}


def statuses(report):
    return [step["status"] for step in report["steps"]]


def test_a_successful_run_reports_every_step(world):
    world.drive.add("a", "a.pdf", "alpha")
    live = []

    def observe(operation):
        def wrapped(*args, **kwargs):
            run = runs.current_status(world.redis)["run"]
            live.append((run["step"], run["progress"]))
            return operation(*args, **kwargs)

        return wrapped

    world.gemini.ocr = observe(world.gemini.ocr)
    world.gemini.embed = observe(world.gemini.embed)
    world.gemini.generate_json = observe(world.gemini.generate_json)

    report = pipeline.run_ingestion("test", world.services)

    assert [s["name"] for s in report["steps"]] == ["pre-flight", "markdown", "redis", "neo4j"]
    assert statuses(report) == ["ok"] * 4, report["errors"]
    assert steps(report)["markdown"]["counts"]["converted"] == 1
    assert "1 converted, 0 failed" in steps(report)["markdown"]["summary"]
    assert "1 documents indexed" in steps(report)["redis"]["summary"]
    assert all(s["duration_s"] is not None for s in report["steps"])
    assert live == [
        ("markdown", "converting a.pdf"),
        ("redis", "indexing a.md"),
        ("neo4j", "extracting graph from a.md"),
    ]
    assert any(line.endswith("loading ontology ontology.yaml") for line in report["log_lines"])


def test_failures_are_attached_to_their_step(world):
    world.drive.add("a", "a.pdf", "alpha")
    world.drive.add("b", "b.pdf", "beta")
    ocr = world.gemini.ocr

    def fail_on_beta(data, suffix):
        if data == b"beta":
            raise RuntimeError("unreadable")
        return ocr(data, suffix)

    world.gemini.ocr = fail_on_beta
    world.config.ingestion.enable_neo4j = False

    report = pipeline.run_ingestion("test", world.services)

    assert statuses(report) == ["ok", "warning", "ok", "skipped"]
    assert "b.pdf" in steps(report)["markdown"]["errors"][0]
    assert "disabled" in steps(report)["neo4j"]["summary"]
    progress = [line.split(" ", 1)[1] for line in report["log_lines"]]
    failure = next(line for line in progress if line.endswith("FAILED b.pdf: unreadable"))
    assert progress.index("converting b.pdf") < progress.index(failure)
    assert not any(line.startswith("extracting graph") for line in progress)


def test_drive_listing_reports_what_it_is_doing(world, monkeypatch):
    monkeypatch.setattr(pipeline, "SCAN_LOG_SECONDS", 0)
    world.drive.add("a", "a.pdf", "alpha")
    list_tree = world.drive.list_tree
    seen = []

    def observe(root_id, on_folder):
        seen.append(runs.current_status(world.redis)["run"]["phase"]["name"])
        on_folder(3, 2, 7, "Taxes/2025/")
        seen.append(runs.current_status(world.redis)["run"]["phase"]["detail"])
        return list_tree(root_id)

    world.drive.list_tree = observe

    report = pipeline.run_ingestion("test", world.services)

    detail = "3 folders read, 2 queued, 7 files found; reading Taxes/2025/"
    assert seen == ["Listing Google Drive", detail]
    assert [line.split(" ", 1)[1] for line in report["log_lines"]][3:9] == [
        "Step: markdown",
        "Connecting to Google Drive",
        "Listing Google Drive",
        f"Listing Google Drive: {detail}",
        "Listed Google Drive: 1 files in 4 folders",
        "Comparing Drive with the local Markdown",
    ]
    assert report["phase"] is None


def test_extraction_lists_document_values_and_logs_every_warning(world):
    world.drive.add("a", "a.pdf", "alpha")
    prompts = []

    def generate_json(system, prompt):
        prompts.append(system)
        document = {"document_type": "invoice", "authority": "official"}
        return json.dumps({"document": document, "entities": []})

    world.gemini.generate_json = generate_json

    report = pipeline.run_ingestion("test", world.services)

    assert "document_type:letter|other, authority:correspondence|unknown" in prompts[0]
    assert any(
        line.endswith(
            "2 warnings: document.document_type: not a permissible value of DocumentType"
            " | document.authority: not a permissible value of SourceAuthority"
        )
        for line in report["log_lines"]
    )


def test_conversions_are_tracked_while_they_run(world):
    world.drive.add("a", "a.pdf", "alpha")
    world.drive.add("b", "b.pdf", "beta")
    ocr = world.gemini.ocr
    seen = {}

    def observe(data, suffix):
        conversion = runs.current_status(world.redis)["run"]["conversion"]
        name = "a.pdf" if data == b"alpha" else "b.pdf"
        seen[name] = (conversion["total"], name in conversion["active"])
        if data == b"beta":
            raise RuntimeError("unreadable")
        return ocr(data, suffix)

    world.gemini.ocr = observe
    finished = []
    publish = world.redis.publish

    def record(channel, payload):
        conversion = json.loads(payload)["conversion"]
        if conversion:
            finished.append((conversion["done"], sorted(conversion["active"])))
        return publish(channel, payload)

    world.redis.publish = record

    report = pipeline.run_ingestion("test", world.services)

    assert seen == {"a.pdf": (2, True), "b.pdf": (2, True)}
    assert finished[-1] == (2, [])
    assert report["conversion"] is None


def test_a_step_that_achieved_nothing_is_an_error(world):
    world.drive.add("a", "a.pdf", "alpha")
    world.gemini.fail = {"ocr"}

    report = pipeline.run_ingestion("test", world.services)

    assert steps(report)["markdown"]["status"] == "error"


def test_an_aborted_run_leaves_no_step_open(world):
    run = runs.Run(world.redis, "test")
    run.step("pre-flight")
    run.end_step("fine")
    run.step("markdown")

    report = run.finish("failed")

    assert statuses(report) == ["ok", "error", "skipped", "skipped"]


def test_an_interrupted_run_leaves_no_step_open(world):
    run = runs.Run(world.redis, "test")
    run.step("markdown")
    run._done.set()
    world.redis.delete(runs.LOCK_KEY)

    report = runs.current_status(world.redis)["run"]

    assert statuses(report) == ["skipped", "error", "skipped", "skipped"]


def test_retired_models_in_an_existing_file_are_replaced(world):
    load_config()
    path = config_path()
    path.write_text(path.read_text().replace("gemini-3.5-flash-lite", "gemini-2.5-flash"))

    models = load_config().models

    assert (models.ocr_model, models.extraction_model) == ("gemini-3.5-flash-lite",) * 2
