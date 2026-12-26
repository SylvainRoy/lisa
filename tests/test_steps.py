from lisa.common.config import config_path, load_config
from lisa.ingestion import pipeline, runs


def steps(report):
    return {step["name"]: step for step in report["steps"]}


def statuses(report):
    return [step["status"] for step in report["steps"]]


def test_a_successful_run_reports_every_step(world):
    world.drive.add("a", "a.pdf", "alpha")

    report = pipeline.run_ingestion("test", world.services)

    assert [s["name"] for s in report["steps"]] == ["pre-flight", "markdown", "redis", "neo4j"]
    assert statuses(report) == ["ok"] * 4, report["errors"]
    assert steps(report)["markdown"]["counts"]["converted"] == 1
    assert "1 converted, 0 failed" in steps(report)["markdown"]["summary"]
    assert "1 documents indexed" in steps(report)["redis"]["summary"]
    assert all(s["duration_s"] is not None for s in report["steps"])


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
