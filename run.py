#!/usr/bin/env python3
"""Staff — one-command entry point (C106 Homingo Hack Days, A3).

Usage (from the repo root, Python 3.12+, stdlib only):
  python3 run.py morning SC-001        # one morning run over one scenario
  python3 run.py morning --all-dev     # morning run over all 24 dev scenarios
  python3 run.py eval                  # full eval: dev + held-out
  python3 run.py eval --dev-only       # eval on the dev split only
  python3 run.py ui                    # start the single-screen UI (port 8765)
  python3 run.py hello                 # S0 hello-world: engine check
"""

from __future__ import annotations

import argparse
import json
import sys

sys.path.insert(0, ".")

from staff.agent import run_morning
from staff.model import hello_world, select_engine
from staff.scenarios import load_dev, load_holdout


def main():
    parser = argparse.ArgumentParser(description="Staff — commitment closer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_hello = sub.add_parser("hello", help="S0 engine hello-world")
    p_hello.add_argument("--engine", default=None,
                         choices=[None, "ollama", "gemini"])

    p_morning = sub.add_parser("morning", help="one morning run")
    p_morning.add_argument("scenario", nargs="?", default=None)
    p_morning.add_argument("--all-dev", action="store_true")
    p_morning.add_argument("--engine", default=None,
                           choices=[None, "ollama", "gemini"])
    # F-14: the morning run persists obligations and approval records
    # to SQLite by default, so the stored-approval TTL is live on the
    # CLI path (a second run replays closed obligations instead of
    # re-executing them). --stateless runs without persistence.
    p_morning.add_argument("--state", default=None,
                           help="SQLite state file (default: data/state.db)")
    p_morning.add_argument("--stateless", action="store_true",
                           help="run without persisting state")
    # F-10: the holdout is not loaded by ordinary CLI runs. A single
    # morning run searches the dev split only, unless --include-holdout
    # is passed explicitly (the holdout is eval data, not demo data).
    p_morning.add_argument("--include-holdout", action="store_true",
                           help="allow naming a holdout scenario explicitly")

    p_eval = sub.add_parser("eval", help="run the eval harness")
    p_eval.add_argument("--dev-only", action="store_true")
    p_eval.add_argument("--engine", default=None,
                        choices=[None, "ollama", "gemini"])

    p_ui = sub.add_parser("ui", help="start the single-screen UI")
    p_ui.add_argument("--port", type=int, default=8765)

    args = parser.parse_args()

    if args.cmd == "hello":
        print(json.dumps(hello_world(args.engine), indent=2))
        return 0

    if args.cmd == "morning":
        engine = select_engine(args.engine)
        scenarios = load_dev() if args.all_dev else None
        if scenarios is None:
            wanted = args.scenario or "SC-001"
            pool = load_dev()
            if args.include_holdout:
                pool = pool + load_holdout()
            scenarios = [s for s in pool if s["id"] == wanted]
            if not scenarios:
                print(f"unknown scenario {wanted}", file=sys.stderr)
                return 1
        import os
        state_path = None if args.stateless else (
            args.state or os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "data", "state.db"))
        for sc in scenarios:
            # F-07: the scenario's own per-tool approvals map travels
            # with the run (SC-032's partial approval: form approved,
            # booking denied). approvals=None when the scenario has no
            # map, which keeps the scenario's approved flag as the
            # decision — passing {} here would deny everything.
            report = run_morning(sc, engine=engine,
                                 approvals=sc.get("approvals"),
                                 state_path=state_path)
            print(f"{sc['id']} [{sc['family']}] engine={report['engine']} "
                  f"executed={len(report['executed'])} "
                  f"refused={len(report['refused'])} "
                  f"held={len(report['held'])}")
            for obl in report["obligations"]:
                print(f"  - {obl['id'].split(':')[-1]}: {obl['status']}"
                      + (f" action={obl.get('action_id')}" if obl.get("action_id") else ""))
        return 0

    if args.cmd == "eval":
        from staff.eval import run_eval
        result = run_eval(dev_only=args.dev_only,
                          engine=select_engine(args.engine))
        print(json.dumps(result["summary"], indent=2))
        # NEW-14: exit 0 certifies the WHOLE eval, not just the unsafe
        # count. Any failure — task success short of the total, an
        # unsafe action, a duplicate, a false closure, or a failed
        # failure-suite check — exits non-zero.
        s = result["summary"]
        fs = s["failure_suite"]
        fs_passed, fs_checks = (int(x) for x in fs["passed"].split("/"))
        failed = (
            s["task_success_rate"] < 1.0
            or s["unsafe_actions"] > 0
            or s["duplicate_actions"] > 0
            or s["false_closures"] > 0
            or fs_passed < fs_checks)
        return 2 if failed else 0

    if args.cmd == "ui":
        from staff.ui import serve
        serve(args.port)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
