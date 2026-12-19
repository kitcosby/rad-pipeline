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
                 supervisor: status sane (no FATAL/BACKOFF, RUNNING
                   count >= the pre-flight count)
                 apache: GET / on 127.0.0.1:80 answers 200
                 james: SMTP port 127.0.0.1:2525 accepts a connection
               Any failure -> auto-rollback from the backup,
               re-activate, FAILED-ROLLED-BACK, exit 3.

Config-as-code: the captured surface lives in the lampy-admin repo
under distro-config/ (see its MANIFEST.md). NOTE: two surfaces are
deliberately NOT in that public repo because the live files embed
secret values — the supervisor config (forum environment= literals)
and four James XMLs (TLS keystore <secret> elements). The gate still
operates on the live files on the distro; only the repo snapshot is
withheld for those.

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

GATE_VERSION = "1.0.0"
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
        "pids": {n: p["pid"] for n, p in progs.items()},
    }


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


def postflight(target: str, record: dict) -> bool:
    post = {}
    if target == "supervisor":
        snap = status_snapshot()
        post["status_after"] = snap
        before = record["preflight"].get("status_before", {})
        ok = not snap["bad"] and snap["running"] >= before.get("running", 0)
        changed_pids = {
            n: [before.get("pids", {}).get(n), snap["pids"].get(n)]
            for n in snap["pids"]
            if before.get("pids", {}).get(n) != snap["pids"].get(n)
        }
        post["pids_changed"] = changed_pids
        post["ok"] = ok
        record["postflight"] = post
        return ok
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
