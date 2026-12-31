"""Command-line entry point for the ingestion service."""

import argparse
import json
import sys
from pathlib import Path

import uvicorn

from lisa.common.config import load_config
from lisa.common.logging_utils import setup_logging
from lisa.ingestion import entity_resolution, graph_io, pipeline, worker

PORT = 8081


def _import_graph(file: str, mark_head: bool) -> None:
    text = sys.stdin.read() if file == "-" else Path(file).read_text("utf-8")
    result = graph_io.import_graph(text, mark_head)
    for warning in result.pop("warnings"):
        print(f"WARNING {warning}", file=sys.stderr)
    print(json.dumps(result, indent=2))


def _export_graph(file: str) -> None:
    text, warnings = graph_io.export_graph()
    for warning in warnings:
        print(f"WARNING {warning}", file=sys.stderr)
    if file == "-":
        sys.stdout.write(text)
    else:
        Path(file).write_text(text, "utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lisa.ingestion")
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=[
            "serve", "run", "check", "import-graph", "export-graph", "repair-source-urls", "dedup"
        ],
    )
    parser.add_argument("file", nargs="?", default="-", help="graph YAML; - for stdin/stdout")
    parser.add_argument(
        "--no-mark-head",
        action="store_true",
        help="import-graph: let the next run still extract the documents",
    )
    parser.add_argument("--apply", action="store_true", help="dedup: merge the reported duplicates")
    arguments = parser.parse_args(argv)
    command = arguments.command
    setup_logging()
    if command == "serve":
        load_config()
        uvicorn.run(worker.create_app(), host="0.0.0.0", port=PORT)
        return 0
    if command == "check":
        result = pipeline.check()
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 1 if result["errors"] else 0
    if command in ("import-graph", "export-graph", "repair-source-urls", "dedup"):
        try:
            if command == "import-graph":
                _import_graph(arguments.file, not arguments.no_mark_head)
            elif command == "export-graph":
                _export_graph(arguments.file)
            elif command == "dedup":
                result = entity_resolution.dedup_graph(dry_run=not arguments.apply)
                print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
            else:
                print(json.dumps(pipeline.repair_source_urls(), indent=2))
        except Exception as exc:
            print(f"{command} failed: {exc}", file=sys.stderr)
            return 1
        return 0
    report = pipeline.run_ingestion("cli")
    print(json.dumps({k: v for k, v in report.items() if k != "log_lines"}, indent=2))
    return 0 if report["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
