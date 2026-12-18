# tools/ — the Lampy deploy gate

## The rule

**Production changes to the MCP gateway (`/home/mcpgw/gateway/gateway.py`)
and to the Bible app (`app_v2.py`, any instance) go through the deploy
gate.** Not by hand, not by copy-paste: the gate is the path, because the
failures it prevents were all failures of diligence, not of knowledge —
a redeploy that nearly stripped a security hardening because nothing
compared the candidate against the deployed file first; staging/prod
copies that drifted for weeks because nothing ran the same checks
against both; a deploy mis-verified against a stale client-side tool
registry. The gate makes the verification structural.

## Usage

```sh
# on the Lampy distro, as root
python3 tools/deploy_gate.py --target gateway  --candidate <new gateway.py>
python3 tools/deploy_gate.py --target bible-app --instance staging|prod|debug \
    --candidate <new app_v2.py>
python3 tools/deploy_gate.py --target gateway --candidate <file> --dry-run
```

Exit codes: 0 = DEPLOYED / NO-OP / DRY-RUN · 2 = FAILED-PREFLIGHT ·
3 = FAILED-ROLLED-BACK · 4 = gate internal error (also evidenced).

## What runs at each phase

**Pre-flight** (nothing is touched):
- sha256 of candidate vs deployed. **Identical → verdict NO-OP, exit 0.**
  This is the TOCTOU catch, mechanized: a candidate that is already
  what's running is never "deployed" over it.
- A diff summary (line counts, added/removed) is recorded.
- The target's pre battery runs against the **candidate staged in a
  scratch directory**:
  - gateway: `inbox_idempotency_test.py` (38), `mail_tools_test.py`
    (31), `inbox_tools_test.py` (45), `toctou_test.py` (29) — the
    worktree suites import the sibling `gateway.py`, so staging the
    candidate beside them tests the candidate, not the incumbent.
  - bible-app: the candidate must byte-compile.
- For the gateway, the gate also reads the expected tool count from the
  **running server** (tools/list over MCP) — never from a client cache.

**Deploy**:
- bible-app: the gate wraps `/opt/bible/website/deploy_app.sh`
  (timestamped backup → swap → restart that instance only → health
  check → its own rollback on failure).
- gateway: timestamped backup of `gateway.py`, atomic swap (temp file
  in the same directory + hash verify + rename, mode/owner preserved),
  restart of `mcp-gateway` only, health poll.

**Post-flight** (any failure → automatic rollback to the backup,
restart, health verification, verdict FAILED-ROLLED-BACK):
- gateway: the gateway answers MCP initialize; tools/list count from
  the server equals the pre-flight server count; one read-only tool
  call (`inbox_send_status`) succeeds; the phase5 battery passes
  against the live gateway (18/18).
- bible-app: smoke checks against the instance (`GET /` 200; for
  staging/prod also verse 200 and invalid-verse 404) and the live QA
  suite (`hebrew_variant_live_qa`, 8 checks; staging via the pipeline
  launcher, prod directly; debug is smoke-only because it shares
  prod's file and its search surface is prod's).

## Verdicts

| verdict | meaning |
|---|---|
| DEPLOYED | pre-flight passed, deployed, post-flight passed |
| NO-OP | candidate byte-identical to deployed; nothing touched |
| DRY-RUN | pre-flight passed; deploy not attempted (`--dry-run`) |
| FAILED-PREFLIGHT | hash/diff/battery/server-count check failed; nothing touched |
| FAILED-ROLLED-BACK | deploy or post-flight failed; backup restored and verified |
| FAILED-INTERNAL | the gate itself errored; the error is in the record |

## Evidence

Every run — including dry-runs, no-ops and aborts — appends exactly one
record to the gate's own hash-chained evidence file:

```
/home/mcpgw/projects/rad-pipeline/evidence/deploy-gate-evidence.jsonl
```

Same discipline as the RAD pipeline evidence store (envelope
`{seq, prev_hash, hash, record}`; `hash = sha256(prev_hash || canonical
JSON of record)`; genesis = 64 zeros) — but a **separate chain**: the
gate never appends foreign records to the pipeline's BibleApp store.
A human-readable report per run lands in
`/home/mcpgw/projects/rad-pipeline/runs/deploy-gate-<run_id>.md`.

Verify the chain independently (the verifier shares no code with the
gate):

```sh
python3 tools/verify_deploy_gate_chain.py
# records=7 breaks=0 head=<sha256>
```

## Credentials

Gateway runs mint ONE read-scope token (1-day) via `gw_admin.py`, use
it for the server-side checks, and revoke **and delete** it in the same
run. The token value is never printed, logged or evidenced.

The gate also guards the token store's ownership: `gw_admin` chmods
`tokens.json` to 600 on every save, which locks the gateway (running
as `mcpgw`) out of its own store if the file is ever root-owned — every
store token then 401s while the store on disk looks healthy. The gate
restores `mcpgw` ownership after every store write it triggers, and
its own deletion write is in place (never a rename, which would swap
in a root-owned inode). This failure was found live during the gate's
first proof run on 2026-12-18; the run is in the chain (seq 2,
FAILED-PREFLIGHT) and the fixed gate re-ran clean.

## Files

- `deploy_gate.py` — the gate (stdlib only, Python 3.10+). Deployed
  copy: `/home/mcpgw/projects/rad-pipeline/work/rad-pipeline/tools/`
  on the Lampy distro (identical hash).
- `verify_deploy_gate_chain.py` — the independent chain verifier.
