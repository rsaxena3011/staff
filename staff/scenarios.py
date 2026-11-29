"""Staff — scenario loading + holdout sealing (C106 Homingo Hack Days).

Two splits:
  - dev.json: 20 scenarios the agent may be tuned against.
  - holdout.json: 10 scenarios the agent NEVER sees during development.
    The eval harness is the only code that loads the holdout, and only at
    eval time. The seal is a SHA-256 hash recorded in data/seal.json and in
    the build log; the eval verifies the hash before running, proving the
    holdout was not modified after sealing. If the hash mismatches, the eval
    refuses to run.
"""

from __future__ import annotations

import hashlib
import json
import os

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")


def _load(name):
    path = os.path.join(DATA_DIR, name)
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_dev():
    return _load("dev.json")


def load_holdout():
    return _load("holdout.json")


def load_all():
    return load_dev() + load_holdout()


def file_sha256(name):
    path = os.path.join(DATA_DIR, name)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def seal():
    """Seal the holdout: record its hash. Call once, before any tuning."""
    seal_data = {
        "holdout_file": "holdout.json",
        "sha256": file_sha256("holdout.json"),
        "dev_file": "dev.json",
        "dev_sha256": file_sha256("dev.json"),
        "holdout_count": len(load_holdout()),
        "dev_count": len(load_dev()),
        "note": "Holdout sealed before tuning. The agent never loads "
                "holdout.json during development; only the eval harness "
                "loads it, and only at eval time. The eval verifies this "
                "hash before running.",
    }
    path = os.path.join(DATA_DIR, "seal.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(seal_data, fh, indent=2, sort_keys=True)
    return seal_data


def verify_seal():
    """Return (ok, detail). The eval harness calls this before running."""
    path = os.path.join(DATA_DIR, "seal.json")
    if not os.path.exists(path):
        return False, "no seal.json — run seal() first"
    with open(path, "r", encoding="utf-8") as fh:
        seal_data = json.load(fh)
    current = file_sha256("holdout.json")
    if current != seal_data.get("sha256"):
        return False, ("holdout.json hash mismatch: sealed "
                       f"{seal_data.get('sha256')[:16]}… vs current "
                       f"{current[:16]}… — the holdout was modified after "
                       "sealing; the eval refuses to run")
    return True, f"holdout seal verified ({current[:16]}…)"


if __name__ == "__main__":
    print(json.dumps(seal(), indent=2))
