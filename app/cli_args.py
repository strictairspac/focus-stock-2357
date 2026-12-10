import argparse
import os

from app.domain.contracts import PROFILE


def parser():
    root = argparse.ArgumentParser(prog="python3 -m app", description=PROFILE["summary"])
    root.add_argument("--db", default=os.environ.get("CATALOG_DB", "data/catalog.sqlite3"),
                      help="SQLite state file")
    root.add_argument("--actor", default="local-operator")
    root.add_argument("--role", choices=("editor", "publisher", "viewer"), default="publisher")
    commands = root.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "seed": "Load the local sample data", "profile": "Print fields and operation names",
        "demo": "Run the sample catalog and query cases", "status": "Check database and active generation",
        "releases": "Inspect release and policy history",
    }.items():
        commands.add_parser(name, help=help_text)
    search = commands.add_parser("search", help="Run a query from JSON")
    search.add_argument("input")
    search.add_argument("--observe", action="store_true")
    preview = commands.add_parser("preview", help="Preview a staged policy on a draft snapshot")
    preview.add_argument("input")
    for name in ("ingest", "stage", "publish", "rollback", "operate"):
        edit = commands.add_parser(name, help="Apply a versioned JSON change")
        edit.add_argument("input")
        edit.add_argument("--key", required=True, help="Retry key, unique per actor")
    responses = commands.add_parser("feedback", help="Record feedback on a visible result")
    responses.add_argument("input")
    metrics = commands.add_parser("measurements", help="Read indicators for a released version")
    metrics.add_argument("generation", type=int)
    changes = commands.add_parser("deltas", help="Page through staged change metadata")
    changes.add_argument("--after", type=int, default=0)
    changes.add_argument("--ceiling", type=int)
    changes.add_argument("--limit", type=int, default=25)
    events = commands.add_parser("audit", help="Read the mutation trail")
    events.add_argument("--after", type=int, default=0)
    handover_report = commands.add_parser(
        "handover-report",
        help="Compute the darkroom handover return-rate report (exact fractions, snapshot read, streaming)")
    handover_report.add_argument("--ledger",
                                  help="JSONL event ledger path; defaults to the SQLite handover ledger")
    handover_report.add_argument("--handover-db",
                                 default=os.environ.get("HANDOVER_DB", "data/handover.sqlite3"),
                                 help="SQLite handover ledger path")
    handover_report.add_argument("--markdown", action="store_true",
                                 help="Render the Chinese handover checklist as Markdown")
    handover_report.add_argument("--out", help="Write the report to this file (Markdown or JSON)")
    handover_seed = commands.add_parser("handover-seed",
                                        help="Seed the exact shift scenario (idempotent)")
    handover_seed.add_argument("--handover-db",
                                default=os.environ.get("HANDOVER_DB", "data/handover.sqlite3"),
                                help="SQLite handover ledger path")
    handover_receipt = commands.add_parser("handover-receipt",
                                           help="Confirm or idempotently replay a re-inspection receipt")
    handover_receipt.add_argument("--key", required=True, help="Idempotency/receipt key")
    handover_receipt.add_argument("--order", required=True, help="Return order id")
    handover_receipt.add_argument("--pieces", type=int, required=True, help="Confirmed filter pieces")
    handover_receipt.add_argument("--handover-db",
                                  default=os.environ.get("HANDOVER_DB", "data/handover.sqlite3"),
                                  help="SQLite handover ledger path")
    serve = commands.add_parser("serve", help="Start the standard-library HTTP service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", default=8000, type=int)
    serve.add_argument("--seed", action="store_true")
    return root
