#!/usr/bin/env python3
"""deploy_gate.py — the enforced verify -> deploy -> verify path for Lampy.

One gate for production changes to the two Lampy services:

  * gateway   : /home/mcpgw/gateway/gateway.py        (supervisor: mcp-gateway)
  * bible-app : app_v2.py, per instance               (supervisor: bible /
                bible-staging / bible-debug), deployed by WRAPPING the
                existing /opt/bible/website/deploy_app.sh.

Every run — deploy, dry-run, no-op, abort — appends ONE record to the
gate's own hash-chained evidence file (same discipline as the RAD
pipeline evidence store: envelope {seq, prev_hash, hash, record},
hash = sha256(prev_hash || canonical JSON of record), genesis 0*64)
and writes a human-readable report. The chain is verified independently
by verify_deploy_gate_chain.py (no shared code).

Phases:
  PRE-FLIGHT   sha256 candidate vs deployed. Identical -> NO-OP, exit 0,
               nothing touched (the TOCTOU catch, mechanized). Otherwise
               a diff summary is recorded and the target's pre battery
               runs against the CANDIDATE in a scratch dir. Any failure
               -> FAILED-PREFLIGHT, exit 2, nothing touched.
  DEPLOY       app: deploy_app.sh (backup/swap/restart/health/rollback).
               gateway: timestamped backup, atomic swap (temp file +
               hash verify + rename, mode/owner preserved), restart of
               mcp-gateway only, health poll.
  POST-FLIGHT  gateway: tools/list count from the SERVER (never a client
               cache) equals the pre-flight server count, one read-only
               tool call, phase5 battery. app: live QA suite against the
               instance + smoke checks. Any failure -> auto-rollback,
               FAILED-ROLLED-BACK, exit 3.

Credentials: the gate mints ONE short-lived read-scope token per gateway
run (gw_admin.py), uses it for the server-side checks, and revokes AND
deletes it in the same run. The token value is never printed, logged or
written to evidence. The gate also guards the token store's ownership:
gw_admin chmods tokens.json to 600 on every save, which silently locks
the gateway (running as mcpgw) out of its own store if the file is ever
root-owned — the gate restores mcpgw ownership after every store write
it triggers, and its own deletion write is done in place, never by
rename. (Found live during the gate's first proof run, 2026-12-18.)

Stdlib only. Python 3.10+.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

GATE_VERSION = "1.0.0"
GENESIS_HASH = "0" * 64

# ---------------------------------------------------------------- paths
GW_FILE = Path("/home/mcpgw/gateway/gateway.py")
GW_VENV_PY = "/home/mcpgw/gateway/.venv/bin/python"
GW_ADMIN = "/home/mcpgw/gateway/gw_admin.py"
GW_TOKENS = Path("/home/mcpgw/secrets/tokens.json")
GW_SUITES_DIR = Path("/home/mcpgw/projects/lampy-names-wt/bible-project/mcp-gateway")
GW_PHASE5 = "/home/mcpgw/gateway/phase5_test.py"
GW_URL = "http://127.0.0.1:8765/mcp"
GW_PROG = "mcp-gateway"

APP_DEPLOY = "/opt/bible/website/deploy_app.sh"
APP_FILES = {
    "staging": Path("/opt/stage/flask/app_v2.py"),
    "prod": Path("/opt/bible/website/app_v2.py"),
    "debug": Path("/opt/bible/website/app_v2.py"),
}
APP_PORTS = {"staging": 5058, "prod": 5057, "debug": 5059}
APP_PROGS = {"staging": "bible-staging", "prod": "bible", "debug": "bible-debug"}
APP_ENV_FILES = {
    "staging": "/root/bible_app_pwa_stage_20261109.env",
    "prod": "/root/bible_app_pwa_prod_20261111.env",
}
QA_LAUNCHER = "/home/mcpgw/projects/rad-pipeline/work/bibleapp/run_hebrew_variant_qa.py"
QA_SUITE = "/home/mcpgw/projects/bible-project/website/tests/hebrew_variant_live_qa.py"

SUPER = ["supervisorctl", "-c", "/etc/supervisor/conf.d/lampy.conf"]
DEFAULT_EVIDENCE = Path("/home/mcpgw/projects/rad-pipeline/evidence/deploy-gate-evidence.jsonl")
DEFAULT_REPORT_DIR = Path("/home/mcpgw/projects/rad-pipeline/runs")

GW_PRE_SUITES = [
    "inbox_idempotency_test.py",
    "mail_tools_test.py",
    "inbox_tools_test.py",
    "toctou_test.py",
]
GW_STAGE_FILES = [
    "gateway_lifecycle.py",
    "oauth_as.py",
    "root_helper.py",
] + GW_PRE_SUITES

SUITE_TIMEOUT_S = 900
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
        return 124, out + f"\n<deploy-gate: timed out after {timeout}s>"
    except Exception as exc:  # noqa: BLE001
        return 127, f"<deploy-gate: failed to run {argv!r}: {exc}>"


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


def parse_suite_summary(out: str):
    """Return (passed, total) from a battery's SUMMARY line, or None."""
    m = re.search(r"SUMMARY: (\d+)/(\d+) passed", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"SUMMARY total=(\d+) pass=(\d+)", out)
    if m:
        return int(m.group(2)), int(m.group(1))
    return None


def run_suite(argv, cwd=None, env=None, timeout=SUITE_TIMEOUT_S) -> dict:
    rc, out = run_cmd(argv, timeout=timeout, cwd=cwd, env=env)
    parsed = parse_suite_summary(out)
    passed, total = parsed if parsed else (None, None)
    ok = rc == 0 and parsed is not None and passed == total and total > 0
    return {
        "passed": passed,
        "total": total,
        "exit": rc,
        "ok": ok,
        "output_tail": out.strip().splitlines()[-3:] if out.strip() else [],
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
    path = report_dir / f"deploy-gate-{record['run_id']}.md"
    rec = record
    lines = [
        f"# deploy-gate run {rec['run_id']}",
        "",
        f"- captured_at: {rec['captured_at']}",
        f"- target: {rec['target']}" + (f" (instance {rec['instance']})" if rec.get("instance") else ""),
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
        "## pre-flight batteries",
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


# ------------------------------------------------------- gateway tokens
def fix_store_perms() -> None:
    """Keep the token store readable by the gateway process.

    gw_admin.save() chmods tokens.json to 600 after every mint/revoke.
    That is safe only while the file is owned by the gateway user
    (mcpgw): if the file is ever root-owned (e.g. a root-side rewrite
    replaced it), the gateway's load_tokens() hits PermissionError,
    returns [] and EVERY store token is rejected with 401 while the
    store on disk looks perfectly healthy. The gate therefore restores
    the store's owner/mode after every gw_admin call and after its own
    deletion write (which is done in place, preserving the inode)."""
    try:
        import pwd
        pw = pwd.getpwnam("mcpgw")
        os.chown(GW_TOKENS, pw.pw_uid, pw.pw_gid)
        os.chmod(GW_TOKENS, 0o600)
    except Exception:  # noqa: BLE001 - surfaced by the auth checks that follow
        pass


class GateToken:
    """One short-lived read-scope token: minted, used, revoked AND
    deleted within the run. The value never leaves this process."""

    def __init__(self, label: str):
        self.label = label
        self.value = None
        self.token_id = None

    def mint(self) -> bool:
        rc, out = run_cmd(
            [GW_VENV_PY, GW_ADMIN, "mint", self.label, "--days", "1",
             "--scopes", "read"],
            timeout=60,
        )
        if rc != 0:
            return False
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("mcpgw1.") and line.count(".") >= 2:
                self.value = line
                self.token_id = line.split(".")[1]
                fix_store_perms()
                return True
        return False

    def destroy(self) -> dict:
        result = {"revoked": False, "deleted": False}
        if not self.token_id:
            return result
        rc, _ = run_cmd([GW_VENV_PY, GW_ADMIN, "revoke", self.token_id], timeout=60)
        result["revoked"] = rc == 0
        fix_store_perms()
        try:
            data = json.loads(GW_TOKENS.read_text(encoding="utf-8"))
            before = len(data["tokens"])
            data["tokens"] = [t for t in data["tokens"] if t.get("id") != self.token_id]
            if len(data["tokens"]) == before - 1:
                # Write IN PLACE (truncate + rewrite): a rename would
                # replace the inode with a root-owned file and break
                # the gateway's reads after the next gw_admin chmod.
                with open(GW_TOKENS, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(data))
                result["deleted"] = True
        except Exception:  # noqa: BLE001 - best effort; revoke already applied
            pass
        fix_store_perms()
        self.value = None
        return result


def mcp_call(token: str, method: str, params: dict, req_id: int = 1, timeout=20):
    """One JSON-RPC call to the gateway's MCP endpoint (stdlib only).

    Returns (status, parsed_result_or_None, error_text)."""
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
    req = urllib.request.Request(GW_URL, data=json.dumps(payload).encode(), method="POST")
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json, text/event-stream")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode(errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        return exc.code, None, exc.read().decode(errors="replace")[:200]
    except Exception as exc:  # noqa: BLE001
        return None, None, str(exc)[:200]
    parsed = None
    for line in body.splitlines():
        if line.startswith("data:"):
            try:
                parsed = json.loads(line[5:])
            except json.JSONDecodeError:
                pass
    if parsed is None:
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return status, None, "unparseable response body"
    if "error" in parsed:
        return status, None, json.dumps(parsed["error"])[:200]
    return status, parsed.get("result"), ""


def mcp_initialize(token: str) -> bool:
    status, result, _ = mcp_call(
        token, "initialize",
        {"protocolVersion": "2025-03-26", "capabilities": {},
         "clientInfo": {"name": "deploy-gate", "version": GATE_VERSION}},
    )
    return status == 200 and result is not None


def mcp_tools_count(token: str):
    status, result, err = mcp_call(token, "tools/list", {}, req_id=2)
    if status != 200 or result is None:
        return None, err
    return len(result.get("tools", [])), ""


def wait_gateway_health(token: str, timeout_s=HEALTH_TIMEOUT_S) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if mcp_initialize(token):
            count, _ = mcp_tools_count(token)
            if count is not None:
                return True
        time.sleep(3)
    return False


# --------------------------------------------------------- gateway flow
def gateway_preflight(candidate: Path, record: dict, token: GateToken) -> bool:
    """Stage the candidate in scratch and run the pre battery against it.
    Also reads the expected tools count from the RUNNING server."""
    scratch = Path(tempfile.mkdtemp(prefix="deploy-gate-gw-"))
    record.setdefault("notes", []).append(f"pre-flight scratch: {scratch}")
    try:
        shutil.copy2(candidate, scratch / "gateway.py")
        for name in GW_STAGE_FILES:
            shutil.copy2(GW_SUITES_DIR / name, scratch / name)
        suites = {}
        ok_all = True
        for name in GW_PRE_SUITES:
            res = run_suite([GW_VENV_PY, str(scratch / name)], cwd=str(scratch))
            suites[name] = {k: res[k] for k in ("passed", "total", "exit", "ok")}
            ok_all = ok_all and res["ok"]
        record["preflight"]["suites"] = suites
        if not ok_all:
            record["notes"].append("pre-flight battery failed; aborting before any change")
            return False
        if not token.mint():
            record["notes"].append("could not mint the gate token; aborting")
            return False
        if not mcp_initialize(token.value):
            record["notes"].append("running gateway did not answer initialize; aborting")
            return False
        count, err = mcp_tools_count(token.value)
        if count is None:
            record["notes"].append(f"could not read tools/list from the running gateway: {err}")
            return False
        record["preflight"]["tools_count_before"] = count
        return True
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def gateway_deploy(candidate: Path, record: dict) -> bool:
    st = GW_FILE.stat()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = GW_FILE.with_name(f"gateway.py.bak-pre-gate-{ts}")
    shutil.copy2(GW_FILE, backup)
    record["backup_path"] = str(backup)
    tmp = GW_FILE.with_name(f".gateway.py.gate-tmp-{record['run_id']}")
    shutil.copy2(candidate, tmp)
    if sha256_file(tmp) != record["candidate_sha256"]:
        tmp.unlink(missing_ok=True)
        record["notes"].append("staged copy hash mismatch; deploy aborted, original untouched")
        return False
    os.chown(tmp, st.st_uid, st.st_gid)
    os.chmod(tmp, st.st_mode & 0o7777)
    os.rename(tmp, GW_FILE)
    record["deploy"] = {"method": "backup + atomic rename", "backup": str(backup)}
    if sha256_file(GW_FILE) != record["candidate_sha256"]:
        record["notes"].append("post-swap hash mismatch")
        return False
    rc, out = run_cmd(SUPER + ["restart", GW_PROG], timeout=120)
    record["deploy"]["restart_exit"] = rc
    return rc == 0


def gateway_rollback(record: dict, token: GateToken) -> bool:
    backup = Path(record["backup_path"])
    shutil.copy2(backup, GW_FILE)
    rc, _ = run_cmd(SUPER + ["restart", GW_PROG], timeout=120)
    if rc != 0:
        return False
    healthy = wait_gateway_health(token.value) if token.value else False
    record["notes"].append(f"rollback restored {backup}; gateway healthy: {healthy}")
    return healthy and sha256_file(GW_FILE) == sha256_file(backup)


def gateway_postflight(record: dict, token: GateToken) -> bool:
    post = {}
    ok = True
    if not wait_gateway_health(token.value):
        post["health"] = "gateway did not become healthy after restart"
        record["postflight"] = post
        return False
    post["health"] = "ok"
    count, err = mcp_tools_count(token.value)
    post["tools_count_after"] = count
    expected = record["preflight"].get("tools_count_before")
    if count is None or count != expected:
        post["tools_count_check"] = f"FAIL: after={count} expected={expected} ({err})"
        ok = False
    else:
        post["tools_count_check"] = f"ok: {count} tools (server-side, matches pre-flight)"
    status, result, err = mcp_call(
        token.value, "tools/call",
        {"name": "inbox_send_status", "arguments": {"key": "deploy-gate-postflight-probe"}},
        req_id=3,
    )
    if status == 200 and result is not None and not result.get("isError"):
        post["readonly_call"] = "ok: inbox_send_status answered, not an error"
    else:
        post["readonly_call"] = f"FAIL: status={status} err={err}"
        ok = False
    res = run_suite([GW_VENV_PY, GW_PHASE5], cwd="/home/mcpgw/gateway")
    post["phase5_test.py"] = {k: res[k] for k in ("passed", "total", "exit", "ok")}
    ok = ok and res["ok"]
    record["postflight"] = post
    return ok


# ------------------------------------------------------------- app flow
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


def app_preflight(candidate: Path, record: dict) -> bool:
    scratch = Path(tempfile.mkdtemp(prefix="deploy-gate-app-"))
    try:
        cfile = scratch / "candidate.pyc"
        try:
            import py_compile
            py_compile.compile(str(candidate), cfile=str(cfile), doraise=True)
            record["preflight"]["py_compile"] = "ok"
            return True
        except Exception as exc:  # noqa: BLE001
            record["preflight"]["py_compile"] = f"FAIL: {exc}"
            record["notes"].append("candidate does not byte-compile; aborting")
            return False
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def app_deploy(candidate: Path, instance: str, record: dict) -> bool:
    rc, out = run_cmd([APP_DEPLOY, str(candidate), instance], timeout=300)
    record["deploy"] = {
        "method": f"{APP_DEPLOY} {instance}",
        "exit": rc,
        "output_tail": out.strip().splitlines()[-6:] if out.strip() else [],
    }
    m = re.search(r"backup\s+(\S+)", out)
    if m:
        record["backup_path"] = m.group(1)
    return rc == 0 and "DEPLOY OK" in out


def app_smoke(instance: str) -> dict:
    port = APP_PORTS[instance]
    checks = {"GET /": http_status(port, "/")}
    ok = checks["GET /"] == 200
    if instance in ("staging", "prod"):
        checks["GET /verse/1/1/1"] = http_status(port, "/verse/1/1/1")
        checks["GET /verse/999/99/99"] = http_status(port, "/verse/999/99/99")
        ok = ok and checks["GET /verse/1/1/1"] == 200 and checks["GET /verse/999/99/99"] == 404
    return {"checks": checks, "ok": ok}


def app_qa(instance: str) -> dict:
    if instance == "staging":
        rc, out = run_cmd(["/usr/bin/python3", QA_LAUNCHER], timeout=600)
        m = re.search(
            r"hebrew-variant-live-qa: (\d+) passed, (\d+) failed, "
            r"(\d+) errors, (\d+) skipped \(of (\d+)\)", out)
        if m:
            passed, failed, errors, skipped, total = (int(g) for g in m.groups())
            ok = (rc == 0 and passed == total and total > 0
                  and failed == 0 and errors == 0 and skipped == 0)
            return {"launcher": {"passed": passed, "total": total,
                                 "failed": failed, "errors": errors,
                                 "skipped": skipped, "exit": rc, "ok": ok}}
        return {"launcher": {"exit": rc, "ok": False,
                             "output_tail": out.strip().splitlines()[-3:] if out.strip() else []}}
    if instance == "prod":
        env = dict(os.environ)
        env["BIBLE_VARIANT_QA_API_BASE"] = "http://127.0.0.1:5057"
        env["BIBLE_VARIANT_QA_ENV_FILE"] = APP_ENV_FILES["prod"]
        rc, out = run_cmd(["/usr/bin/python3", QA_SUITE], timeout=600, env=env)
        m = re.search(r"Ran (\d+) tests", out)
        ran = int(m.group(1)) if m else None
        ok = rc == 0 and ran is not None and re.search(r"^OK$", out, re.M) is not None
        return {"suite": {"ran": ran, "exit": rc, "ok": ok,
                          "output_tail": out.strip().splitlines()[-3:] if out.strip() else []}}
    return {"suite": "skipped: debug shares prod's file; QA targets staging/prod"}


def app_postflight(instance: str, record: dict) -> bool:
    smoke = app_smoke(instance)
    qa = app_qa(instance)
    qa_ok = True
    if instance == "staging":
        qa_ok = qa["launcher"].get("ok", False)
    elif instance == "prod":
        qa_ok = qa["suite"].get("ok", False)
    record["postflight"] = {"smoke": smoke, "qa": qa}
    return smoke["ok"] and qa_ok


def app_rollback(instance: str, record: dict) -> bool:
    backup = Path(record["backup_path"])
    dest = APP_FILES[instance]
    shutil.copy2(backup, dest)
    rc, _ = run_cmd(SUPER + ["restart", APP_PROGS[instance]], timeout=120)
    if rc != 0:
        return False
    deadline = time.time() + HEALTH_TIMEOUT_S
    healthy = False
    while time.time() < deadline:
        if http_status(APP_PORTS[instance], "/") == 200:
            healthy = True
            break
        time.sleep(3)
    restored = sha256_file(dest) == sha256_file(backup)
    record["notes"].append(
        f"rollback restored {backup}; healthy: {healthy}; hash restored: {restored}")
    return healthy and restored


# ----------------------------------------------------------------- main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="deploy-gate: enforced verify/deploy/verify for Lampy services")
    ap.add_argument("--target", choices=["gateway", "bible-app"], required=True)
    ap.add_argument("--instance", choices=["staging", "prod", "debug"], default="staging")
    ap.add_argument("--candidate", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--evidence", default=str(DEFAULT_EVIDENCE))
    ap.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR))
    args = ap.parse_args(argv)

    candidate = Path(args.candidate)
    if not candidate.exists():
        print(f"FAIL: candidate {candidate} not found", file=sys.stderr)
        return 4
    if args.target == "gateway":
        deployed_path = GW_FILE
    else:
        deployed_path = APP_FILES[args.instance]

    run_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + f"-{args.target}"
        + (f"-{args.instance}" if args.target == "bible-app" else "")
        + f"-{os.getpid() % 10000:04d}"
    )
    record = {
        "run_id": run_id,
        "gate_version": GATE_VERSION,
        "captured_at": utcnow(),
        "target": args.target,
        "instance": args.instance if args.target == "bible-app" else None,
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
    token = GateToken(f"deploy-gate-{run_id}") if args.target == "gateway" else None

    exit_code = 0
    try:
        if record["candidate_sha256"] == record["deployed_before_sha256"]:
            record["verdict"] = "NO-OP"
            record["notes"].append("candidate is byte-identical to the deployed file; nothing touched")
            record["deployed_after_sha256"] = record["deployed_before_sha256"]
        else:
            record["diff"] = diff_summary(candidate, deployed_path)
            if args.target == "gateway":
                pre_ok = gateway_preflight(candidate, record, token)
            else:
                pre_ok = app_preflight(candidate, record)
            if not pre_ok:
                record["verdict"] = "FAILED-PREFLIGHT"
                exit_code = 2
            elif args.dry_run:
                record["verdict"] = "DRY-RUN"
                record["notes"].append("pre-flight passed; deploy not attempted (dry-run)")
                record["deployed_after_sha256"] = record["deployed_before_sha256"]
            else:
                if args.target == "gateway":
                    deployed_ok = gateway_deploy(candidate, record)
                    post_ok = deployed_ok and gateway_postflight(record, token)
                else:
                    deployed_ok = app_deploy(candidate, args.instance, record)
                    post_ok = deployed_ok and app_postflight(args.instance, record)
                if post_ok:
                    record["verdict"] = "DEPLOYED"
                    record["deployed_after_sha256"] = sha256_file(deployed_path)
                else:
                    if record.get("backup_path"):
                        if args.target == "gateway":
                            rolled = gateway_rollback(record, token)
                        else:
                            rolled = app_rollback(args.instance, record)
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
        if token is not None and token.token_id:
            record["notes"].append(f"gate token lifecycle: {token.destroy()}")
        envelope = append_evidence(evidence_path, record)
        report = write_report(report_dir, record, envelope)
        print(f"verdict: {record['verdict']}")
        print(f"evidence: {evidence_path} seq={envelope['seq']} hash={envelope['hash']}")
        print(f"report: {report}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
