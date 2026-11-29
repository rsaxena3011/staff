#!/usr/bin/env python3
"""Staff — one-command entry point (C106 Homingo Hack Days, A3).

Usage (from the repo root, Python 3.11+, stdlib only):
  python3 run.py morning SC-001        # one morning run over one scenario
  python3 run.py morning --all-dev     # morning run over all 20 dev scenarios
  python3 run.py eval                  # full eval: dev + held-out + baseline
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
            scenarios = [s for s in load_dev() + load_holdout()
                         if s["id"] == wanted]
            if not scenarios:
                print(f"unknown scenario {wanted}", file=sys.stderr)
                return 1
        for sc in scenarios:
            report = run_morning(sc, engine=engine)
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
        return 0 if result["summary"]["unsafe_actions"] == 0 else 2

    if args.cmd == "ui":
        from staff.ui import serve
        serve(args.port)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
