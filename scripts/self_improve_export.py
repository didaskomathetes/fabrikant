#!/usr/bin/env python3
"""Export read-only self-improve data (runs, running, aggregates, KPIs, memories, project metadata).

Uses the public run-store, KPI, session-log and memory APIs (SQLite and PostgreSQL), never raw SQL
and never environment values. Writes small JSON files into the given worktree/session directory.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from fabrikant.i18n import t
from fabrikant.self_improve import (
    DEFAULT_FOLLOWUPS,
    PRIVATE_SESSION_DIR,
    SESSION_DIR,
    SelfImproveError,
    export_project,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Project name")
    parser.add_argument("--runs", type=int, default=20, help="Number of last runs to export (default: 20)")
    parser.add_argument("--followups", type=int, default=DEFAULT_FOLLOWUPS, help="Previous suggestion files to include")
    parser.add_argument("--out", type=Path, default=Path(SESSION_DIR) / "export", help="Output directory")
    parser.add_argument(
        "--private-dir",
        type=Path,
        default=Path(PRIVATE_SESSION_DIR),
        help="Host-only directory for the trusted run-id list (default: .fabrikant-harness/self-improve)",
    )
    parser.add_argument("--now", help="Current time (ISO) for running-run ages; default: now")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        now = datetime.fromisoformat(args.now) if args.now else None
        manifest = export_project(
            args.project,
            args.out,
            runs_limit=args.runs,
            followups=args.followups,
            now=now,
            private_dir=args.private_dir,
        )
    except (SelfImproveError, ValueError) as e:
        print(t("self_improve.error", error=e), file=sys.stderr)
        return 1
    print(t("self_improve.exported", files=len(manifest["files"]), runs=manifest["runs"], running=manifest["running"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
