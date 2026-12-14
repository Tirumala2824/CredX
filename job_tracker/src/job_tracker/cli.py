"""Command-line entrypoint for the containerized serverless job-tracking scheduler."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from job_tracker import __version__
from job_tracker.config import (
    MissingCriteriaError,
    load_runtime_config,
    require_valid_search_criteria,
)
from job_tracker.pipeline import run_job_tracking_cycle


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="job-tracker",
        description="Serverless 6-hour AI/GenAI job discovery, deduplication, and Google Workspace sync.",
    )
    parser.add_argument(
        "--config",
        type=str,
        default=None,
        help="Optional path to a JSON runtime configuration file.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="Validate startup search criteria in one batch and exit without running discovery.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Use local ledger, local Sheet mirror, and local Drive archive instead of cloud APIs.",
    )
    parser.add_argument(
        "--digest-out",
        type=str,
        default=None,
        help="Optional file path to write the approval-gated Markdown digest.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config = load_runtime_config(args.config)
    if args.dry_run:
        config.dry_run = True

    try:
        require_valid_search_criteria(config.criteria)
    except MissingCriteriaError as exc:
        sys.stderr.write(json.dumps(exc.to_payload(), indent=2) + "\n")
        return 2

    if args.validate_only:
        sys.stdout.write(
            json.dumps(
                {
                    "status": "criteria_valid",
                    "version": __version__,
                    "criteria": config.criteria.model_dump(),
                },
                indent=2,
            )
            + "\n"
        )
        return 0

    try:
        result = run_job_tracking_cycle(config)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(json.dumps({"status": "failed", "error": str(exc)}, indent=2) + "\n")
        return 1

    if args.digest_out:
        Path(args.digest_out).write_text(result.digest.markdown_summary, encoding="utf-8")

    sys.stdout.write(
        json.dumps(
            {
                "status": result.checkpoint.status,
                "run_id": result.checkpoint.run_id,
                "new_rows_logged": result.checkpoint.new_rows_logged,
                "deduplicated_count": result.checkpoint.deduplicated_count,
                "archived_count": result.checkpoint.archived_count,
                "approval_required": result.digest.approval_required,
                "external_actions_taken": result.digest.external_actions_taken,
            },
            indent=2,
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
