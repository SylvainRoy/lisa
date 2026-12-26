"""Orchestration of the ingestion steps, and the dry-run check."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from redis import Redis

from lisa.common import git_utils, redis_client
from lisa.common.config import Config, load_config, markdown_dir, ontology_dir
from lisa.common.gemini import Gemini
from lisa.common.google_auth import load_credentials
from lisa.common.neo4j_client import Neo4jClient
from lisa.ingestion import markdown_step
from lisa.ingestion.changes import pending_work
from lisa.ingestion.drive import DriveClient
from lisa.ingestion.graph_step import GraphStep
from lisa.ingestion.index_step import STATE_DOCS, STATE_PENDING, index_documents
from lisa.ingestion.ontology import Ontology
from lisa.ingestion.runs import Run


def _drive(config: Config) -> DriveClient:
    return DriveClient(load_credentials(config))


@dataclass
class Services:
    """External systems, replaceable in tests."""

    load_config: Callable[[], Config] = load_config
    redis: Callable[[Config], Redis] = redis_client.connect
    neo4j: Callable[[Config], Neo4jClient] = Neo4jClient
    gemini: Callable[[Config], Gemini] = Gemini
    drive: Callable[[Config], DriveClient] = _drive


def _list_drive(config: Config, services: Services) -> tuple[DriveClient, list]:
    folder = config.google.drive_root_folder_id
    if not folder:
        raise RuntimeError("Set [google] drive_root_folder_id in config.toml")
    drive = services.drive(config)
    return drive, drive.list_tree(folder)


def _sync_markdown(run: Run, config: Config, services: Services, repo: Path) -> tuple[str, bool]:
    """Return (summary, whether every conversion failed)."""
    git_utils.ensure_repo(repo)
    drive, files = _list_drive(config, services)
    plan = markdown_step.make_plan(repo, files)
    run.log(
        f"{len(files)} Drive files: {len(plan.to_convert)} to convert, "
        f"{len(plan.moved)} moved, {len(plan.deleted)} deleted"
    )
    for path in plan.edited:
        run.log(f"Kept hand-edited Markdown (source changed): {path}")
    converted, failed = markdown_step.execute(repo, plan, drive, services.gemini(config), run.log)
    summary = plan.summary()
    run.count(
        converted=converted,
        moved=len(summary["moved"]),
        deleted=len(plan.deleted),
        up_to_date=summary["up_to_date"],
        unsupported=summary["unsupported"],
        edited=len(plan.edited),
        conversion_failed=len(failed),
    )
    for path, message in failed.items():
        run.error(f"Conversion of {path}: {message}")
    text = (
        f"{len(files)} Drive files: {converted} converted, {len(failed)} failed, "
        f"{len(summary['moved'])} moved, {len(plan.deleted)} deleted, "
        f"{summary['up_to_date']} up to date"
    )
    return text, bool(failed) and not converted


def _commit_and_push(run: Run, config: Config, repo: Path) -> str:
    """Return a summary."""
    counts = run.report["counts"]
    commit = git_utils.commit_all(
        repo,
        f"Lisa ingestion: {counts.get('converted', 0)} converted, {counts.get('moved', 0)} moved, "
        f"{counts.get('deleted', 0)} deleted",
    )
    if commit:
        run.log(f"Committed {commit}")
    committed = f"committed {commit[:7]}" if commit else "nothing to commit"
    if not config.ingestion.git_auto_push:
        return f"{committed}, push disabled"
    result = git_utils.push(repo, git_utils.auth_from_config(config))
    run.report["push_ok"] = result.ok
    if result.ok:
        return f"{committed}, pushed"
    message = f"git push: {result.message}"
    if remote := git_utils.local_remote(repo):
        message += (
            f"\nHint: the remote '{remote}' is a folder on your computer, which the ingestion "
            "container cannot see. Use an HTTPS or SSH remote (git remote set-url origin <url>), "
            "or untick git_auto_push and push from your computer."
        )
    run.error(message)
    return f"{committed}, push failed"


def _run_steps(run: Run, config: Config, services: Services) -> int:
    """Return how many of the steps failed entirely."""
    failed_steps = 0
    repo, ontology_repo = markdown_dir(), ontology_dir()

    run.step("pre-flight")
    pulled = git_utils.pull_ff_only(ontology_repo, git_utils.auth_from_config(config))
    if not pulled.ok:
        run.warning(f"ontology not updated: {pulled.message}")
    ontology = None
    if not config.ingestion.enable_neo4j:
        run.end_step("ontology not needed, Neo4j is disabled")
    else:
        try:
            ontology = Ontology(ontology_repo / config.ingestion.ontology_file)
            run.end_step("ontology loaded")
        except Exception as exc:
            run.error(f"Ontology: {exc}")
            run.end_step("the ontology could not be loaded", failed=True)

    run.step("markdown")
    notes, failed_all = [], False
    try:
        summary, failed_all = _sync_markdown(run, config, services, repo)
        notes.append(summary)
    except Exception as exc:
        failed_steps += 1
        failed_all = True
        notes.append("synchronisation with Drive failed")
        run.error(f"Markdown step: {exc}")
    try:
        notes.append(_commit_and_push(run, config, repo))
        head = git_utils.head_commit(repo)
    except git_utils.GitError as exc:
        run.error(f"Markdown repository: {exc}")
        run.end_step("; ".join([*notes, "the markdown repository is unusable"]), failed=True)
        for name in ("redis", "neo4j"):
            run.skip(name, "the markdown repository is unusable")
        return _step_count(config)
    run.end_step("; ".join(notes), failed=failed_all)
    run.report["git_commit"] = head
    disabled = "disabled in the configuration ([ingestion] enable_neo4j)"
    if head is None:
        reason = "the markdown repository has no commit: nothing to index"
        run.skip("redis", reason)
        run.skip("neo4j", reason if config.ingestion.enable_neo4j else disabled)
        return failed_steps

    gemini = services.gemini(config)
    run.step("redis")
    try:
        client = services.redis(config)
        counts, failed = index_documents(repo, head, client, gemini, config, run.log)
        run.count(**counts, index_failed=len(failed))
        for path, message in failed.items():
            run.error(f"Indexing of {path}: {message}")
        run.end_step(
            f"{counts['indexed']} documents indexed, {counts['deindexed']} removed, "
            f"{len(failed)} failed",
            failed=bool(failed) and not counts["indexed"],
        )
    except Exception as exc:
        failed_steps += 1
        run.error(f"Index step: {exc}")
        run.end_step("indexing failed", failed=True)

    if not config.ingestion.enable_neo4j:
        run.skip("neo4j", disabled)
        return failed_steps

    run.step("neo4j")
    try:
        if ontology is None:
            raise RuntimeError("skipped, the ontology could not be loaded")
        with services.neo4j(config) as neo4j:
            counts, failed = GraphStep(repo, neo4j, gemini, ontology, run.log).run(head)
        run.count(**counts, extraction_failed=len(failed))
        for path, message in failed.items():
            run.error(f"Extraction of {path}: {message}")
        run.end_step(
            f"{counts['extracted']} documents extracted, {counts['removed']} removed, "
            f"{len(failed)} failed, {counts['entities']} entities, "
            f"{counts['relations']} relationships",
            failed=bool(failed) and not counts["extracted"],
        )
    except Exception as exc:
        failed_steps += 1
        run.error(f"Graph step: {exc}")
        run.end_step("extraction failed", failed=True)
    return failed_steps


def _step_count(config: Config) -> int:
    """Markdown, index and, unless disabled, graph."""
    return 3 if config.ingestion.enable_neo4j else 2


def execute_run(run: Run, config: Config, services: Services) -> dict[str, Any]:
    status = "failed"
    try:
        failed_steps = _run_steps(run, config, services)
        if failed_steps < _step_count(config):
            status = "partial" if run.report["errors"] else "success"
    except BaseException as exc:
        run.error(f"Ingestion aborted: {exc}")
        raise
    finally:
        report = run.finish(status)
    return report


def run_ingestion(trigger: str, services: Services | None = None) -> dict[str, Any]:
    services = services or Services()
    config = services.load_config()
    return execute_run(Run(services.redis(config), trigger), config, services)


def check(services: Services | None = None) -> dict[str, Any]:
    """What a run would do, without changing anything."""
    services = services or Services()
    config = services.load_config()
    repo = markdown_dir()
    result: dict[str, Any] = {"drive": None, "index": None, "graph": None, "errors": []}
    try:
        git_utils.ensure_repo(repo)
        _, files = _list_drive(config, services)
        result["drive"] = markdown_step.make_plan(repo, files).summary()
    except Exception as exc:
        result["errors"].append(f"Drive: {exc}")

    def pending(last_commit: str | None, known: Any, retry: Any) -> dict[str, list[str]]:
        head = git_utils.head_commit(repo)
        if head is None:
            return {"updated": [], "removed": []}
        work = pending_work(repo, head, last_commit, known, retry)
        return {"updated": work.updated, "removed": work.removed}

    try:
        client = services.redis(config)
        result["index"] = pending(
            client.get(redis_client.STATE_REDIS_LAST_COMMIT),
            client.hkeys(STATE_DOCS),
            client.smembers(STATE_PENDING),
        )
    except Exception as exc:
        result["errors"].append(f"Redis: {exc}")
    if not config.ingestion.enable_neo4j:
        result["graph"] = {"disabled": True}
        return result
    try:
        with services.neo4j(config) as neo4j:
            step = GraphStep(repo, neo4j, None, None, lambda _: None)
            result["graph"] = pending(
                neo4j.get_last_commit(), step.known_documents(), step.pending_documents()
            )
    except Exception as exc:
        result["errors"].append(f"Neo4j: {exc}")
    return result
