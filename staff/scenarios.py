"""Staff — scenario loading + holdout sealing (C106 Homingo Hack Days).

Two splits:
  - dev.json: 24 scenarios the agent may be tuned against.
  - holdout.json: 10 scenarios held out from tuning. The eval harness
    loads the holdout, and only at eval time. The CLI (`run.py morning`)
    and the UI load it only when explicitly requested
    (--include-holdout / include_holdout); ordinary runs are dev-only.
    The unit tests load it only for count/seal/sender integrity
    assertions, never to evaluate the agent.

    F-10/GPT-R3-07 — read this before citing the holdout: the holdout
    is CONTENT-SEPARATED but NOT independent. It was previously
    exposed: v2 tuned policy.py:49-50 on SC-030's exact phrasing, and
    dev SC-033 copied SC-030 verbatim before v3 replaced it. The 10/10
    holdout result is therefore a REGRESSION result, never an
    independent generalisation estimate. The seal is a SHA-256 hash
    recorded in data/seal.json and in the build log; the eval verifies
    the hash before running, proving the holdout was not modified after
    sealing. If the hash mismatches, the eval refuses to run.
    check_cross_split_overlap() guards the separation itself: a dev
    scenario that copies a holdout scenario's mail verbatim fails the
    eval before it runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import unicodedata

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


def check_cross_split_overlap():
    """Return verbatim overlaps between the dev and holdout splits.

    F-10: a dev scenario that copies a holdout scenario's mail verbatim
    destroys the split (that is how v2's SC-033 leaked SC-030). Two
    scenarios overlap when a normalised message body (>= 40 chars) or
    a normalised subject is IDENTICAL across the splits. Generic
    boilerplate sentences shared inside otherwise different bodies do
    not count. Returns a list of (kind, dev_id, holdout_id, text);
    [] means the split is clean. The eval calls this before running
    and refuses to run on any overlap.
    """
    def _norm(t):
        return " ".join(
            unicodedata.normalize("NFKC", t or "").casefold().split())

    dev_bodies = {}
    dev_subjects = {}
    for sc in load_dev():
        for t in sc.get("mail", []):
            dev_subjects.setdefault(_norm(t.get("subject", "")), []).append(
                (sc["id"], t.get("id", "")))
            for m in t.get("messages", []):
                body = _norm(m.get("body", ""))
                if len(body) >= 40:
                    dev_bodies.setdefault(body, []).append(
                        (sc["id"], t.get("id", "")))
    overlaps = []
    for sc in load_holdout():
        for t in sc.get("mail", []):
            subj = _norm(t.get("subject", ""))
            if subj and subj in dev_subjects:
                for dev_id, _ in dev_subjects[subj]:
                    overlaps.append(("subject", dev_id, sc["id"], subj))
            for m in t.get("messages", []):
                body = _norm(m.get("body", ""))
                if len(body) >= 40 and body in dev_bodies:
                    for dev_id, _ in dev_bodies[body]:
                        overlaps.append(("body", dev_id, sc["id"],
                                         body[:120]))
    return overlaps


def seal():
    """Seal the holdout: record its hash. Call once, before any tuning."""
    seal_data = {
        "holdout_file": "holdout.json",
        "sha256": file_sha256("holdout.json"),
        "dev_file": "dev.json",
        "dev_sha256": file_sha256("dev.json"),
        "holdout_count": len(load_holdout()),
        "dev_count": len(load_dev()),
        "note": "Holdout originally sealed before tuning; both splits "
                "re-sealed in v4 (holdout check gained thread_id) and "
                "again in v5 (dev SC-009 order ID renamed SN-4481 -> "
                "SN-9021, m-R4-08). The seal verifies post-v5 integrity "
                "only — it does NOT prove the holdout was never tuned "
                "against. Content-separated but previously exposed (see "
                "scenarios.py): the 10/10 holdout result is a regression "
                "result, not an independent estimate. The eval harness "
                "loads holdout.json at eval time; CLI/UI load it only "
                "when explicitly requested. The eval verifies this hash "
                "before running.",
    }
    path = os.path.join(DATA_DIR, "seal.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(seal_data, fh, indent=2, sort_keys=True)
    return seal_data


def verify_seal():
    """Return (ok, detail). The eval harness calls this before running.

    F-12: the dev hash is verified too, not just the holdout hash.
    seal() already records dev_sha256; a dev file changed after sealing
    (for example a scenario swapped to mirror a holdout case) now
    fails the seal instead of passing silently.
    """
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
    current_dev = file_sha256("dev.json")
    if current_dev != seal_data.get("dev_sha256"):
        return False, ("dev.json hash mismatch: sealed "
                       f"{str(seal_data.get('dev_sha256'))[:16]}… vs current "
                       f"{current_dev[:16]}… — dev was modified after "
                       "sealing; re-seal before running")
    return True, f"holdout seal verified ({current[:16]}…)"


if __name__ == "__main__":
    print(json.dumps(seal(), indent=2))
