#!/usr/bin/env python3
"""Validate self-improve suggestions and publish them below the data directory.

Drops suggestions lacking required fields or citing unknown run ids, keeps at most three and writes
``<data>/self-improve/<run_id>.suggestions.{json,md}``. Never posts to a code host.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from fabrikant.i18n import t
from fabrikant.self_improve import (
    MAX_SUGGESTIONS,
    PRIVATE_SESSION_DIR,
    SESSION_DIR,
    SelfImproveError,
    publish_suggestions,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Project name")
    parser.add_argument("--run-id", required=True, help="Current run id (output file prefix)")
    parser.add_argument(
        "--private-dir",
        type=Path,
        default=Path(PRIVATE_SESSION_DIR),
        help="Host-only directory with the trusted run-id list (default: .fabrikant-harness/self-improve)",
    )
    parser.add_argument("--suggestions", type=Path, default=Path(SESSION_DIR) / "suggestions.json")
    parser.add_argument("--out-dir", type=Path, help="Output directory (default: <data>/self-improve)")
    parser.add_argument("--max", type=int, default=MAX_SUGGESTIONS, help="At most this many suggestions are kept")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = publish_suggestions(
            args.project,
            args.run_id,
            args.suggestions,
            args.private_dir,
            out_dir=args.out_dir,
            max_suggestions=args.max,
        )
    except SelfImproveError as e:
        print(t("self_improve.error", error=e), file=sys.stderr)
        return 1
    print(result["summary"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
