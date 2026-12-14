#!/usr/bin/env python3
"""CLI entrypoints for scheduled sync, categorization, backups, and financial reports."""
import json
import sys
from app.db import init_db
from app.main import run_full_pipeline
from app.llm import generate_report
from app.backup import maybe_run_scheduled_backups, list_backups


def main():
    init_db()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "sync"
    if cmd == "sync":
        run_llm = "--llm" in sys.argv
        reset_reimb = "--reset-reimb" in sys.argv
        batches = 5
        for a in sys.argv[2:]:
            if a.startswith("--batches="):
                batches = int(a.split("=", 1)[1])
        res = run_full_pipeline(run_llm_cat=run_llm, llm_batches=batches, reset_pending_reimb=reset_reimb)
        print(json.dumps(res, indent=2))
    elif cmd == "report":
        rtype = sys.argv[2] if len(sys.argv) > 2 else "monthly"
        rep = generate_report(report_type=rtype)
        print(json.dumps({"id": rep["id"], "title": rep["title"], "summary": rep["summary"]}, indent=2))
    elif cmd == "backup":
        force = "--force" in sys.argv
        res = maybe_run_scheduled_backups(force=force)
        print(json.dumps({"updated": res["updated"], "backups": list_backups()}, indent=2))
    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
