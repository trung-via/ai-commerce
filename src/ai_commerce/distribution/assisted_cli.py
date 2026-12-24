"""A08 CLI routing. No posting, OAuth or external validation."""
from __future__ import annotations

import json
import sqlite3
import sys
from argparse import Namespace
from pathlib import Path

from ai_commerce.e2e import E01Error
from .assisted import DistributionError, export_package, inspect_package
from .model import CapabilityError
from .receipt import PublicationJournal


def add_a03_export_args(parser):
    from .a03_assisted import CHANNELS, DEFAULT_ACCOUNT
    parser.add_argument("--run", "--source", dest="source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--channel", choices=tuple(CHANNELS), required=True)
    parser.add_argument("--account", default=DEFAULT_ACCOUNT)
    parser.add_argument("--brief", type=Path, help="Exact original ContentBrief, optional")


def add_a03_inspect_args(parser):
    parser.add_argument("--package", "--run", dest="package", type=Path, required=True)
    parser.add_argument("--source", type=Path, help="Optional original source full-decode readback")


def run_a03(args, export):
    from .a03_assisted import export_a03_package, inspect_a03_package
    try:
        result = (export_a03_package(args.source, args.output, channel=args.channel,
                    account=args.account, brief=args.brief)
                  if export else inspect_a03_package(args.package, source=args.source))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (DistributionError, CapabilityError, E01Error, sqlite3.DatabaseError,
            ValueError, OSError, UnicodeError) as exc:
        print("ERROR " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return 2


def run(args: Namespace) -> int:
    try:
        op = args.distribution_operation
        if op in {"export-a03", "inspect-a03"}:
            return run_a03(args, op == "export-a03")
        if op == "export":
            result = export_package(
                args.source, args.output, platform=args.platform, surface=args.surface,
                account=args.account, caption=args.caption, title=args.title,
                hashtags=args.hashtag, market=args.market, capability_db=args.capability_db)
        elif op == "inspect":
            result = inspect_package(args.package)
        elif op == "handoff":
            result = PublicationJournal(args.db).create(
                args.package, idempotency_key=args.idempotency_key)
        elif op == "event":
            result = PublicationJournal(args.db).record(
                args.publication_id, args.type, evidence_file=args.evidence,
                provider_post_id=args.post_id, public_url=args.url)
        elif op == "status":
            result = PublicationJournal(args.db).get(args.publication_id)
        else:
            raise DistributionError("UNKNOWN_DISTRIBUTION_COMMAND")
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (DistributionError, CapabilityError, E01Error, sqlite3.DatabaseError,
            ValueError, OSError, UnicodeError) as exc:
        print("ERROR " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return 2
