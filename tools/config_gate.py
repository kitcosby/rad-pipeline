#!/usr/bin/env python3
"""config_gate.py — the enforced verify -> deploy -> verify path for
Lampy distro configuration (the sibling of deploy_gate.py).

One gate for production changes to the three Lampy config surfaces:

  * supervisor : /etc/supervisor/conf.d/lampy.conf
  * apache     : /etc/apache2/sites-available/lampy.conf (default) or
                 /etc/apache2/ports.conf (--name ports.conf);
                 sites-enabled/lampy.conf is a symlink to the former
  * james      : /opt/james/james-server-jpa-guice/conf/<name>.xml
                 (--name selects the file; default = candidate basename)

Every run — deploy, dry-run, no-op, abort — appends ONE record to the
gate's own hash-chained evidence file (same discipline as the deploy
gate: envelope {seq, prev_hash, hash, record}, hash = sha256(prev_hash
|| canonical JSON of record), genesis 0*64) and writes a human-readable
report. The chain is verified independently by
verify_config_gate_chain.py (no shared code).

Phases:
  PRE-FLIGHT   sha256 candidate vs live. Identical -> NO-OP, exit 0,
               nothing touched. Otherwise a diff summary is recorded
               and the candidate is validated per target:
                 supervisor: RawConfigParser (strict=False — the live
                   config legitimately repeats an option key in one
                   section, which supervisor merges) must parse it.
                 apache: the candidate is staged into a scratch copy
                   of /etc/apache2 and `apache2ctl -t` must answer
                   "Syntax OK" against the staged tree.
                 james: every candidate XML must parse as well-formed
                   XML (ElementTree).
               Any failure -> FAILED-PREFLIGHT, exit 2, nothing touched.
  DEPLOY       timestamped backup of the live file, in-place write
               (temp file in the same directory + hash verify +
               rename, mode/owner preserved), then activation:
                 supervisor: supervisorctl reread + update
                 apache: apache2ctl graceful (reload); falls back to
                   a supervisor restart of apache2 only if graceful
                   is unavailable
                 james: supervisorctl restart james
  POST-FLIGHT  per target:
                 supervisor: the after snapshot is COMPARED against
                   the pre-flight snapshot (polled until states settle
                   or the health timeout). A deploy fails only if a
                   program's state worsened — healthy -> FATAL/BACKOFF,
                   a state regression in an untouched program, or a
                   program the change touched not back in its expected
                   (pre-change) state after its restart window. Bad
                   states that are unchanged from pre-flight (e.g. the
                   pre-existing apache2 FATAL: httpd serves :80 while
                   supervisorctl shows FATAL, awaiting a supervised
                   restart window) are carried and reported as
                   pre-existing, never fatal. (v1.0.0 required zero bad
                   programs in a single snapshot; the gate's first real
                   supervisor deploy — the 2026-12-19 forum-secrets
                   move, chain seq 10 — false-failed on exactly that:
                   the pre-existing apache2 FATAL plus a snapshot that
                   raced forum's restart.)
                 apache: GET / on 127.0.0.1:80 answers 200
                 james: SMTP port 127.0.0.1:2525 accepts a connection
               Any failure -> auto-rollback from the backup,
               re-activate, FAILED-ROLLED-BACK, exit 3.

Config-as-code: the captured surface lives in the lampy-admin repo
under distro-config/ (see its MANIFEST.md). NOTE: four James XMLs are
deliberately NOT in that public repo because the live files embed
secret values (TLS keystore <secret> elements). The supervisor config
was withheld for the same reason (forum environment= literals) until
2026-12-19, when those credentials moved to a locked secrets file and
the cleaned config joined the capture. The gate operates on the live
files on the distro regardless; only repo snapshots are withheld.

Stdlib only. Python 3.10+.
"""

from __future__ import annotations

import argparse
import configparser
import difflib
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

GATE_VERSION = "1.1.0"
GENESIS_HASH = "0" * 64

SUPER = ["supervisorctl", "-c", "/etc/supervisor/conf.d/lampy.conf"]
SUPERVISOR_FILE = Path("/etc/supervisor/conf.d/lampy.conf")
APACHE_DIR = Path("/etc/apache2")
APACHE_FILES = {
    "lampy.conf": Path("/etc/apache2/sites-available/lampy.conf"),
    "ports.conf": Path("/etc/apache2/ports.conf"),
}
JAMES_CONF_DIR = Path("/opt/james/james-server-jpa-guice/conf")
JAMES_SMTP_PORT = 2525

DEFAULT_EVIDENCE = Path("/home/mcpgw/projects/rad-pipeline/evidence/config-gate-evidence.jsonl")
DEFAULT_REPORT_DIR = Path("/home/mcpgw/projects/rad-pipeline/runs")

HEALTH_TIMEOUT_S = 120


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_cmd(argv, timeout=120, cwd=None, env=None):
    """Run a command, return (rc, stdout+stderr tail). Never raises."""
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            cwd=cwd, env=env,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out
    except subprocess.TimeoutExpired as exc:
        out = ""
        if exc.stdout:
            out += exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout
        if exc.stderr:
            out += exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        return 124, out + f"\n<config-gate: timed out after {timeout}s>"
    except Exception as exc:  # noqa: BLE001
        return 127, f"<config-gate: failed to run {argv!r}: {exc}>"


def diff_summary(candidate: Path, deployed: Path) -> dict:
    cand = candidate.read_text(errors="replace").splitlines()
    dep = deployed.read_text(errors="replace").splitlines()
    added = removed = 0
    for line in difflib.unified_diff(dep, cand, lineterm=""):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return {
        "candidate_lines": len(cand),
        "deployed_lines": len(dep),
        "lines_added": added,
        "lines_removed": removed,
    }


# ------------------------------------------------------------- evidence
def canonical_bytes(obj) -> bytes:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def chain_hash(prev_hash: str, record) -> str:
    return hashlib.sha256(prev_hash.encode("ascii") + canonical_bytes(record)).hexdigest()


def append_evidence(evidence_path: Path, record: dict) -> dict:
    prev_hash = GENESIS_HASH
    seq = 0
    if evidence_path.exists():
        last = None
        with open(evidence_path, encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = line
        if last is not None:
            env = json.loads(last)
            prev_hash = env["hash"]
            seq = env["seq"] + 1
    envelope = {
        "seq": seq,
        "prev_hash": prev_hash,
        "hash": chain_hash(prev_hash, record),
        "record": record,
    }
    evidence_path.parent.mkdir(parents=True, exist_ok=True)
    with open(evidence_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n")
    return envelope


def write_report(report_dir: Path, record: dict, envelope: dict) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / f"config-gate-{record['run_id']}.md"
    rec = record
    lines = [
        f"# config-gate run {rec['run_id']}",
        "",
        f"- captured_at: {rec['captured_at']}",
        f"- target: {rec['target']} ({rec['config_name']})",
        f"- verdict: **{rec['verdict']}**",
        f"- dry_run: {rec['dry_run']}",
        f"- candidate: {rec['candidate_path']} sha256 {rec['candidate_sha256']}",
        f"- deployed before: {rec['deployed_before_sha256']}",
        f"- deployed after: {rec['deployed_after_sha256']}",
        f"- backup: {rec.get('backup_path')}",
        f"- evidence: seq {envelope['seq']}, hash {envelope['hash']}",
        "",
        "## diff",
        "",
        "```json",
        json.dumps(rec.get("diff") or {}, indent=2, sort_keys=True),
        "```",
        "",
        "## pre-flight",
        "",
        "```json",
        json.dumps(rec.get("preflight") or {}, indent=2, sort_keys=True),
        "```",
        "",
        "## deploy",
        "",
        "```json",
        json.dumps(rec.get("deploy") or {}, indent=2, sort_keys=True),
        "```",
        "",
        "## post-flight",
        "",
        "```json",
        json.dumps(rec.get("postflight") or {}, indent=2, sort_keys=True),
        "```",
        "",
        "## notes",
        "",
        *(f"- {n}" for n in rec.get("notes", [])),
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# --------------------------------------------------------- shared bits
def supervisor_status() -> dict:
    """Parse supervisorctl status into {name: (state, pid_or_None)}."""
    rc, out = run_cmd(SUPER + ["status"], timeout=60)
    progs = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and not line.startswith("unix:"):
            name, state = parts[0], parts[1]
            pid = None
            if "pid" in parts:
                try:
                    pid = int(parts[parts.index("pid") + 1].rstrip(","))
                except (ValueError, IndexError):
                    pid = None
            progs[name] = {"state": state, "pid": pid}
    return {"exit": rc, "programs": progs}


def status_snapshot() -> dict:
    snap = supervisor_status()
    progs = snap["programs"]
    return {
        "running": sum(1 for p in progs.values() if p["state"] == "RUNNING"),
        "bad": {n: p["state"] for n, p in progs.items()
                if p["state"] in ("FATAL", "BACKOFF")},
        "states": {n: p["state"] for n, p in progs.items()},
        "pids": {n: p["pid"] for n, p in progs.items()},
    }


BAD_STATES = ("FATAL", "BACKOFF")
TRANSITIONAL_STATES = ("STARTING", "STOPPING")


def _program_sections(text: str):
    """Parse a supervisor config into ({program: body}, {section: body})."""
    parser = configparser.RawConfigParser(strict=False)
    parser.read_string(text)
    progs, others = {}, {}
    for section in parser.sections():
        body = dict(parser.items(section))
        if section.startswith("program:"):
            progs[section.split(":", 1)[1]] = body
        else:
            others[section] = body
    return progs, others


def touched_programs(candidate: Path, deployed: Path) -> dict:
    """Which [program:*] sections differ between the live config and the
    candidate. Those programs are the ones an activation may restart, so
    post-flight grants them a restart window and expects them back in
    their pre-change state. A difference in any non-program section (or
    an unparseable side) sets global_change, which treats every program
    as touched."""
    try:
        cand_progs, cand_others = _program_sections(candidate.read_text(errors="replace"))
        live_progs, live_others = _program_sections(deployed.read_text(errors="replace"))
    except Exception:  # noqa: BLE001 - conservative: everything touched
        return {"touched": [], "global_change": True}
    touched = sorted(
        n for n in set(cand_progs) | set(live_progs)
        if cand_progs.get(n) != live_progs.get(n)
    )
    return {"touched": touched, "global_change": cand_others != live_others}


def supervisor_compare(before: dict, after: dict, touched: set) -> tuple:
    """Compare two supervisor program maps {name: {state, pid}}.

    Returns (ok, details). Failure means a program's state WORSENED
    relative to before:
      * healthy -> FATAL/BACKOFF (any program);
      * a program present before but missing now, unless the change
        removed it (it is in `touched`);
      * a state change to a different non-bad state in a program whose
        expected state is its pre-change state — i.e. an untouched
        program regressed (RUNNING -> STOPPED), or a touched program
        did not come back to its pre-change state after restarting;
      * a program added by the change sitting in a bad state.
    A bad state unchanged from before is pre-existing: reported, never
    fatal. Bad -> healthy is an improvement. Pid changes alone (a
    restart that returns to the same state) are recorded, not fatal.
    details["pending"] is True while a verdict could still change by
    waiting: any program in a transitional state, or a worsened program
    in BACKOFF (supervisor still retrying it).
    """
    worsened, preexisting_bad, improved = {}, {}, {}
    state_changes, added, removed = {}, [], []
    pending = False
    for name in sorted(set(before) | set(after)):
        b = before.get(name)
        a = after.get(name)
        if a is not None and a["state"] in TRANSITIONAL_STATES:
            pending = True
        if b is None:
            added.append(name)
            if a["state"] in BAD_STATES:
                worsened[name] = {"before": None, "after": a["state"],
                                  "reason": "added by the change and in a bad state"}
            continue
        if a is None:
            removed.append(name)
            if name not in touched:
                worsened[name] = {"before": b["state"], "after": None,
                                  "reason": "program vanished without its config changing"}
            continue
        bs, as_ = b["state"], a["state"]
        if bs in BAD_STATES and as_ in BAD_STATES:
            preexisting_bad[name] = as_
        elif as_ in BAD_STATES:
            worsened[name] = {"before": bs, "after": as_,
                              "reason": "healthy -> bad"}
            if as_ == "BACKOFF":
                pending = True
        elif bs in BAD_STATES:
            improved[name] = {"before": bs, "after": as_}
        elif as_ != bs:
            state_changes[name] = {"before": bs, "after": as_}
            worsened[name] = {
                "before": bs, "after": as_,
                "reason": ("touched program not back in its pre-change state"
                           if name in touched else
                           "state regression in a program the change did not touch"),
            }
    pids_changed = {
        n: [before[n]["pid"], after[n]["pid"]]
        for n in set(before) & set(after)
        if before[n]["pid"] != after[n]["pid"]
    }
    details = {
        "ok": not worsened,
        "pending": pending,
        "worsened": worsened,
        "preexisting_bad": preexisting_bad,
        "improved": improved,
        "state_changes": state_changes,
        "added": added,
        "removed": removed,
        "pids_changed": pids_changed,
    }
    return not worsened, details


def http_status(port: int, path: str, timeout=10):
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:  # noqa: BLE001
        return None


def tcp_open(port: int, timeout=5) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


# ------------------------------------------------------------- preflight
def supervisor_validate(candidate: Path, record: dict) -> bool:
    parser = configparser.RawConfigParser(strict=False)
    try:
        with open(candidate, encoding="utf-8") as fh:
            parser.read_file(fh)
    except Exception as exc:  # noqa: BLE001
        record["preflight"]["configparser"] = f"FAIL: {exc}"
        record["notes"].append("candidate does not parse as a supervisor config; aborting")
        return False
    sections = parser.sections()
    record["preflight"]["configparser"] = f"ok: {len(sections)} sections"
    if not any(s.startswith("program:") for s in sections):
        record["preflight"]["configparser"] += " but no [program:*] sections"
        record["notes"].append("candidate has no program sections; aborting")
        return False
    record["preflight"]["status_before"] = status_snapshot()
    touch = touched_programs(candidate, SUPERVISOR_FILE)
    record["preflight"]["touched_programs"] = touch["touched"]
    record["preflight"]["global_change"] = touch["global_change"]
    return True


def apache_validate(candidate: Path, live_path: Path, record: dict) -> bool:
    scratch = Path(tempfile.mkdtemp(prefix="config-gate-apache-"))
    record.setdefault("notes", []).append(f"pre-flight staged apache tree: {scratch}")
    try:
        staged_root = scratch / "apache2"
        # symlinks=True is load-bearing: sites-enabled/lampy.conf is a
        # symlink to ../sites-available/lampy.conf. Dereferencing it
        # (the copytree default) would stage a frozen copy of the OLD
        # vhost in sites-enabled, and configtest would test that instead
        # of the candidate — found live by the gate's first negative
        # proof (2026-12-18, chain seq 5: a bogus-directive candidate
        # passed pre-flight, deployed, and had to be rolled back).
        shutil.copytree(APACHE_DIR, staged_root, symlinks=True)
        # Replace the file under test inside the staged tree.
        rel = live_path.relative_to(APACHE_DIR)
        shutil.copy2(candidate, staged_root / rel)
        env = dict(os.environ)
        env["APACHE_CONFDIR"] = str(staged_root)
        rc, out = run_cmd(["apache2ctl", "-t"], timeout=60, env=env)
        tail = out.strip().splitlines()[-3:] if out.strip() else []
        record["preflight"]["configtest"] = {"exit": rc, "output_tail": tail}
        if rc == 0 and "Syntax OK" in out:
            return True
        record["notes"].append("apache configtest failed against the staged tree; aborting")
        return False
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def james_validate(candidate: Path, record: dict) -> bool:
    try:
        ET.parse(candidate)
    except Exception as exc:  # noqa: BLE001
        record["preflight"]["xml_parse"] = f"FAIL: {exc}"
        record["notes"].append("candidate is not well-formed XML; aborting")
        return False
    record["preflight"]["xml_parse"] = "ok"
    return True


# --------------------------------------------------------------- deploy
def deploy_file(candidate: Path, live_path: Path, record: dict) -> bool:
    st = live_path.stat()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = live_path.with_name(f"{live_path.name}.bak-pre-cfgate-{ts}")
    shutil.copy2(live_path, backup)
    record["backup_path"] = str(backup)
    tmp = live_path.with_name(f".{live_path.name}.cfgate-tmp-{record['run_id']}")
    shutil.copy2(candidate, tmp)
    if sha256_file(tmp) != record["candidate_sha256"]:
        tmp.unlink(missing_ok=True)
        record["notes"].append("staged copy hash mismatch; deploy aborted, original untouched")
        return False
    os.chown(tmp, st.st_uid, st.st_gid)
    os.chmod(tmp, st.st_mode & 0o7777)
    os.rename(tmp, live_path)
    record["deploy"] = {"method": "backup + atomic rename", "backup": str(backup)}
    if sha256_file(live_path) != record["candidate_sha256"]:
        record["notes"].append("post-swap hash mismatch")
        return False
    return True


def activate(target: str, record: dict, phase: str) -> bool:
    key = f"{phase}_activation"
    if target == "supervisor":
        rc1, out1 = run_cmd(SUPER + ["reread"], timeout=120)
        rc2, out2 = run_cmd(SUPER + ["update"], timeout=300)
        record["deploy"][key] = {
            "reread_exit": rc1, "reread_tail": out1.strip().splitlines()[-3:] if out1.strip() else [],
            "update_exit": rc2, "update_tail": out2.strip().splitlines()[-3:] if out2.strip() else [],
        }
        return rc1 == 0 and rc2 == 0
    if target == "apache":
        rc, out = run_cmd(["apache2ctl", "graceful"], timeout=120)
        record["deploy"][key] = {
            "method": "apache2ctl graceful", "exit": rc,
            "output_tail": out.strip().splitlines()[-3:] if out.strip() else [],
        }
        if rc == 0:
            time.sleep(2)
            return True
        record["notes"].append("apache2ctl graceful unavailable; falling back to supervisor restart of apache2")
        rc2, out2 = run_cmd(SUPER + ["restart", "apache2"], timeout=180)
        record["deploy"][key] = {
            "method": "supervisorctl restart apache2 (graceful failed)",
            "exit": rc2,
            "output_tail": out2.strip().splitlines()[-3:] if out2.strip() else [],
        }
        return rc2 == 0
    if target == "james":
        rc, out = run_cmd(SUPER + ["restart", "james"], timeout=600)
        record["deploy"][key] = {
            "method": "supervisorctl restart james", "exit": rc,
            "output_tail": out.strip().splitlines()[-3:] if out.strip() else [],
        }
        return rc == 0
    return False


def supervisor_postflight(record: dict) -> dict:
    """Poll supervisor status and compare each snapshot against the
    pre-flight one (see supervisor_compare for the verdict rules).
    Returns the post-flight details dict; details["ok"] is the verdict.
    Polls until the comparison settles (no verdict-relevant state is
    transitional) or HEALTH_TIMEOUT_S elapses."""
    before_snap = record["preflight"].get("status_before", {})
    before = {
        n: {"state": before_snap.get("states", {}).get(n), "pid": pid}
        for n, pid in before_snap.get("pids", {}).items()
    }
    touched = set(record["preflight"].get("touched_programs", []))
    if record["preflight"].get("global_change"):
        touched |= set(before)
    deadline = time.time() + HEALTH_TIMEOUT_S
    attempts = 0
    snap, details = {}, {}
    while True:
        attempts += 1
        snap = status_snapshot()
        after = {
            n: {"state": snap["states"].get(n), "pid": pid}
            for n, pid in snap["pids"].items()
        }
        _, details = supervisor_compare(before, after, touched)
        if details["ok"] or not details["pending"] or time.time() >= deadline:
            break
        time.sleep(3)
    details["attempts"] = attempts
    details["status_after"] = snap
    return details


def postflight(target: str, record: dict) -> bool:
    post = {}
    if target == "supervisor":
        post.update(supervisor_postflight(record))
        record["postflight"] = post
        return post["ok"]
    if target == "apache":
        deadline = time.time() + HEALTH_TIMEOUT_S
        code = None
        while time.time() < deadline:
            code = http_status(80, "/")
            if code == 200:
                break
            time.sleep(3)
        post["GET / on :80"] = code
        post["ok"] = code == 200
        record["postflight"] = post
        return post["ok"]
    if target == "james":
        deadline = time.time() + HEALTH_TIMEOUT_S
        ok = False
        while time.time() < deadline:
            if tcp_open(JAMES_SMTP_PORT):
                ok = True
                break
            time.sleep(5)
        post[f"tcp 127.0.0.1:{JAMES_SMTP_PORT}"] = "open" if ok else "closed"
        post["ok"] = ok
        record["postflight"] = post
        return ok
    return False


def rollback(target: str, live_path: Path, record: dict) -> bool:
    backup = Path(record["backup_path"])
    shutil.copy2(backup, live_path)
    ok = activate(target, record, "rollback")
    healthy = postflight(target, record) if ok else False
    restored = sha256_file(live_path) == sha256_file(backup)
    record["notes"].append(
        f"rollback restored {backup}; re-activated: {ok}; healthy: {healthy}; hash restored: {restored}")
    return bool(healthy and restored)


# ----------------------------------------------------------------- main
def live_path_for(target: str, name: str | None, candidate: Path) -> Path:
    if target == "supervisor":
        return SUPERVISOR_FILE
    if target == "apache":
        key = name or "lampy.conf"
        if key not in APACHE_FILES:
            raise ValueError(f"apache --name must be one of {sorted(APACHE_FILES)}")
        return APACHE_FILES[key]
    if target == "james":
        fname = name or candidate.name
        if not fname.endswith(".xml") or "/" in fname or ".." in fname:
            raise ValueError("james --name must be a plain *.xml file name")
        return JAMES_CONF_DIR / fname
    raise ValueError(f"unknown target {target}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="config-gate: enforced verify/deploy/verify for Lampy distro config")
    ap.add_argument("--target", choices=["supervisor", "apache", "james"], required=True)
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--name", default=None,
                    help="apache: lampy.conf|ports.conf; james: config file name (default: candidate basename)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    ap.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR))
    args = ap.parse_args(argv)

    candidate = Path(args.candidate)
    if not candidate.exists():
        print(f"FAIL: candidate {candidate} not found", file=sys.stderr)
        return 4
    try:
        deployed_path = live_path_for(args.target, args.name, candidate)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 4
    if not deployed_path.exists():
        print(f"FAIL: live file {deployed_path} not found", file=sys.stderr)
        return 4

    config_name = deployed_path.name
    run_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + f"-{args.target}-{config_name}"
        + f"-{os.getpid() % 10000:04d}"
    )
    record = {
        "run_id": run_id,
        "gate_version": GATE_VERSION,
        "captured_at": utcnow(),
        "target": args.target,
        "config_name": config_name,
        "dry_run": bool(args.dry_run),
        "candidate_path": str(candidate),
        "candidate_sha256": sha256_file(candidate),
        "deployed_path": str(deployed_path),
        "deployed_before_sha256": sha256_file(deployed_path),
        "deployed_after_sha256": None,
        "backup_path": None,
        "diff": None,
        "preflight": {},
        "deploy": {},
        "postflight": {},
        "verdict": None,
        "notes": [],
    }
    evidence_path = Path(args.evidence)
    report_dir = Path(args.report_dir)

    exit_code = 0
    try:
        if record["candidate_sha256"] == record["deployed_before_sha256"]:
            record["verdict"] = "NO-OP"
            record["notes"].append("candidate is byte-identical to the live file; nothing touched")
            record["deployed_after_sha256"] = record["deployed_before_sha256"]
        else:
            record["diff"] = diff_summary(candidate, deployed_path)
            if args.target == "supervisor":
                pre_ok = supervisor_validate(candidate, record)
            elif args.target == "apache":
                pre_ok = apache_validate(candidate, deployed_path, record)
            else:
                pre_ok = james_validate(candidate, record)
            if not pre_ok:
                record["verdict"] = "FAILED-PREFLIGHT"
                exit_code = 2
            elif args.dry_run:
                record["verdict"] = "DRY-RUN"
                record["notes"].append("pre-flight passed; deploy not attempted (dry-run)")
                record["deployed_after_sha256"] = record["deployed_before_sha256"]
            else:
                deployed_ok = deploy_file(candidate, deployed_path, record)
                activated = deployed_ok and activate(args.target, record, "deploy")
                post_ok = activated and postflight(args.target, record)
                if post_ok:
                    record["verdict"] = "DEPLOYED"
                    record["deployed_after_sha256"] = sha256_file(deployed_path)
                else:
                    if record.get("backup_path"):
                        rolled = rollback(args.target, deployed_path, record)
                        record["notes"].append(f"auto-rollback succeeded: {rolled}")
                    else:
                        record["notes"].append("deploy failed before a backup existed; nothing to roll back")
                    record["verdict"] = "FAILED-ROLLED-BACK"
                    record["deployed_after_sha256"] = sha256_file(deployed_path)
                    exit_code = 3
    except Exception as exc:  # noqa: BLE001 - evidence the crash, then report it
        record["verdict"] = "FAILED-INTERNAL"
        record["notes"].append(f"gate internal error: {exc!r}")
        try:
            record["deployed_after_sha256"] = sha256_file(deployed_path)
        except Exception:  # noqa: BLE001
            pass
        exit_code = 4
    finally:
        envelope = append_evidence(evidence_path, record)
        report = write_report(report_dir, record, envelope)
        print(f"verdict: {record['verdict']}")
        print(f"evidence: {evidence_path} seq={envelope['seq']} hash={envelope['hash']}")
        print(f"report: {report}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
