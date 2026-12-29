"""Orchestration of the ingestion steps, and the dry-run check."""

import time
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
from lisa.ingestion import manifest, markdown_step, repair
from lisa.ingestion.changes import pending_work
from lisa.ingestion.document_update import DocumentUpdate, write_document
from lisa.ingestion.drive import DriveClient
from lisa.ingestion.graph_step import GraphStep
from lisa.ingestion.index_step import STATE_DOCS, STATE_PENDING, index_documents
from lisa.ingestion.ontology import Ontology
from lisa.ingestion.runs import Run

SCAN_LOG_SECONDS = 10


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


def _announce(run: Run, phase: str) -> None:
    run.phase(phase)
    run.log(phase)


def _list_drive(
    config: Config, services: Services, run: Run | None = None
) -> tuple[DriveClient, list]:
    folder = config.google.drive_root_folder_id
    if not folder:
        raise RuntimeError("Set [google] drive_root_folder_id in config.toml")
    if run is None:
        drive = services.drive(config)
        return drive, drive.list_tree(folder)

    _announce(run, "Connecting to Google Drive")
    drive = services.drive(config)
    drive.on_retry = run.log
    _announce(run, "Listing Google Drive")
    folders, last_log = 0, time.monotonic()

    def on_folder(read: int, queued: int, found: int, path: str) -> None:
        nonlocal folders, last_log
        folders = read + 1
        detail = f"{read} folders read, {queued} queued, {found} files found; reading {path}"
        run.phase("Listing Google Drive", detail)
        if time.monotonic() - last_log >= SCAN_LOG_SECONDS:
            run.log(f"Listing Google Drive: {detail}")
            last_log = time.monotonic()

    files = drive.list_tree(folder, on_folder)
    run.log(f"Listed Google Drive: {len(files)} files in {folders} folders")
    return drive, files


def _sync_markdown(run: Run, config: Config, services: Services, repo: Path) -> tuple[str, bool]:
    """Return (summary, whether every conversion failed)."""
    git_utils.ensure_repo(repo)
    drive, files = _list_drive(config, services, run)
    _announce(run, "Comparing Drive with the local Markdown")
    plan = markdown_step.make_plan(repo, files)
    run.log(
        f"{len(files)} Drive files: {len(plan.to_convert)} to convert, "
        f"{len(plan.moved)} moved, {len(plan.deleted)} deleted"
    )
    for path in plan.edited:
        run.log(f"Kept hand-edited Markdown (source changed): {path}")
    run.start_conversions(len(plan.to_convert))
    converted, failed = markdown_step.execute(
        repo,
        plan,
        drive,
        services.gemini(config),
        run.log,
        on_start=run.file_started,
        on_finish=run.file_finished,
    )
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


def _commit(run: Run, repo: Path) -> str:
    """Commit the Markdown changes, which the next steps diff. Return a summary."""
    counts = run.report["counts"]
    commit = git_utils.commit_all(
        repo,
        f"Lisa ingestion: {counts.get('converted', 0)} converted, {counts.get('moved', 0)} moved, "
        f"{counts.get('deleted', 0)} deleted",
    )
    if not commit:
        return "nothing to commit"
    run.log(f"Committed {commit}")
    return f"committed {commit[:7]}"


def _apply_update(run: Run, repo: Path, update: DocumentUpdate) -> str:
    run.log(f"updating {update.doc_path} (Drive sync skipped)")
    path, original, replacement = update.prepare(repo)
    run.require_lock()
    if original == replacement:
        return "document unchanged; Drive sync skipped"
    write_document(path, replacement)
    reason = " ".join((update.reason or "").replace("\0", "").split())[:200]
    message = f"Correct Markdown: {update.doc_path}"
    if reason:
        message += f"\n\n{reason}"
    try:
        commit = git_utils.commit_path(repo, update.doc_path, message)
    except git_utils.GitError:
        run.require_lock()
        if path.read_bytes() == replacement:
            write_document(path, original)
        raise
    if commit:
        run.log(f"Committed {commit}")
    return f"{'committed ' + commit[:7] if commit else 'nothing to commit'}; Drive sync skipped"


def _run_steps(
    run: Run, config: Config, services: Services, update: DocumentUpdate | None = None
) -> int:
    """Return how many of the steps failed entirely."""
    failed_steps = 0
    repo, ontology_repo = markdown_dir(), ontology_dir()

    run.step("pre-flight")
    ontology = None
    if not config.ingestion.enable_neo4j:
        run.end_step("ontology not needed, Neo4j is disabled")
    else:
        try:
            run.log(f"loading ontology {config.ingestion.ontology_file}")
            ontology = Ontology(ontology_repo / config.ingestion.ontology_file)
            run.end_step("ontology loaded")
        except Exception as exc:
            run.error(f"Ontology: {exc}")
            run.end_step("the ontology could not be loaded", failed=True)

    run.step("markdown")
    notes, failed_all = [], False
    if update is None:
        try:
            summary, failed_all = _sync_markdown(run, config, services, repo)
            notes.append(summary)
        except Exception as exc:
            failed_steps += 1
            failed_all = True
            notes.append("synchronisation with Drive failed")
            run.error(f"Markdown step: {exc}")
    try:
        notes.append(_commit(run, repo) if update is None else _apply_update(run, repo, update))
        head = git_utils.head_commit(repo)
    except (OSError, ValueError, RuntimeError) as exc:
        reason = "document update failed" if update else "the markdown repository is unusable"
        run.error(f"Markdown repository: {exc}")
        run.end_step("; ".join([*notes, reason]), failed=True)
        for name in ("redis", "neo4j"):
            run.skip(name, reason)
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
        if update:
            run.require_lock()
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
        if update:
            run.require_lock()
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


def execute_run(
    run: Run, config: Config, services: Services, *, update: DocumentUpdate | None = None
) -> dict[str, Any]:
    status = "failed"
    try:
        failed_steps = _run_steps(run, config, services, update)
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


def repair_source_urls(services: Services | None = None) -> dict[str, int | bool]:
    services = services or Services()
    config = services.load_config()
    repo = markdown_dir()
    git_utils.ensure_repo(repo)
    entries, normalized = manifest.normalize_on_disk(repo)
    sources = {entry.output: entry for entry in entries.values() if entry.source_url}
    neo4j_updated = redis_docs_updated = redis_chunks_updated = 0
    if sources:
        if config.ingestion.enable_neo4j:
            with services.neo4j(config) as neo4j:
                neo4j_updated = repair.repair_graph(neo4j, sources)
        redis_docs_updated, redis_chunks_updated = repair.repair_index(
            services.redis(config), sources
        )
    return {
        "manifest_normalized": normalized,
        "neo4j_updated": neo4j_updated,
        "redis_docs_updated": redis_docs_updated,
        "redis_chunks_updated": redis_chunks_updated,
    }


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
