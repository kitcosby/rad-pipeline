#!/usr/bin/env python3
"""verify_deploy_gate_chain.py — independent verifier for the deploy
gate's evidence chain.

Recomputes the chain end-to-end from the file alone: envelope sequence
numbers from 0, prev_hash linkage from the genesis hash (64 zeros), and
each record's content hash = sha256(prev_hash || canonical JSON of the
record) where canonical JSON is keys-sorted, separator-compact, UTF-8.

This file deliberately shares NO code with deploy_gate.py — it is an
independent reimplementation of the chain discipline, so a bug in the
gate's writer cannot be rubber-stamped by the same bug in the checker.

Usage: verify_deploy_gate_chain.py [evidence.jsonl]
Default: /home/mcpgw/projects/rad-pipeline/evidence/deploy-gate-evidence.jsonl
Exit 0 iff the chain verifies with 0 breaks.
"""

import hashlib
import json
import sys
from pathlib import Path

GENESIS = "0" * 64
DEFAULT = "/home/mcpgw/projects/rad-pipeline/evidence/deploy-gate-evidence.jsonl"


def canonical(obj) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def main(argv) -> int:
    path = Path(argv[1]) if len(argv) > 1 else Path(DEFAULT)
    if not path.exists():
        print(f"records=0 breaks=0 head={GENESIS} (file does not exist: {path})")
        return 0
    prev = GENESIS
    expected_seq = 0
    count = 0
    breaks = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                env = json.loads(line)
            except json.JSONDecodeError as exc:
                breaks.append(f"line {lineno}: invalid JSON ({exc.msg})")
                break
            if not isinstance(env, dict) or not {"seq", "prev_hash", "hash", "record"} <= set(env):
                breaks.append(f"line {lineno}: envelope missing seq/prev_hash/hash/record")
                break
            if env["seq"] != expected_seq:
                breaks.append(f"line {lineno}: seq {env['seq']!r} != expected {expected_seq}")
                break
            if env["prev_hash"] != prev:
                breaks.append(f"line {lineno}: prev_hash linkage broken")
                break
            actual = hashlib.sha256(
                env["prev_hash"].encode("ascii") + canonical(env["record"])
            ).hexdigest()
            if actual != env["hash"]:
                breaks.append(f"line {lineno}: content hash mismatch")
                break
            prev = env["hash"]
            expected_seq += 1
            count += 1
    print(f"records={count} breaks={len(breaks)} head={prev}")
    for b in breaks:
        print(f"BREAK: {b}")
    return 0 if not breaks else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
