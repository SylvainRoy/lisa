"""`python -m lisa.ingestion [serve|run|check]`."""

import argparse
import json
import sys

import uvicorn

from lisa.common.config import load_config
from lisa.common.logging_utils import setup_logging
from lisa.ingestion import pipeline, worker

PORT = 8081


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m lisa.ingestion")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "run", "check"])
    command = parser.parse_args(argv).command
    setup_logging()
    if command == "serve":
        load_config()
        uvicorn.run(worker.create_app(), host="0.0.0.0", port=PORT)
        return 0
    if command == "check":
        result = pipeline.check()
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 1 if result["errors"] else 0
    report = pipeline.run_ingestion("cli")
    print(json.dumps({k: v for k, v in report.items() if k != "log_lines"}, indent=2))
    return 0 if report["status"] == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
