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

---

# tools/ — the Lampy config gate

## The rule

**Production changes to the Lampy distro's config surfaces —
supervisor (`/etc/supervisor/conf.d/lampy.conf`), Apache
(`/etc/apache2/sites-available/lampy.conf`, `ports.conf`), and James
(`/opt/james/james-server-jpa-guice/conf/*.xml`) — go through the
config gate.** It is the deploy gate's sibling: same phases, same
verdicts, same evidence discipline, its own chain
(`config-gate-evidence.jsonl` in the same evidence directory).

The config surface itself is captured as code in the **lampy-admin**
repo under `distro-config/` (see its MANIFEST.md). Four James XMLs
are deliberately withheld from that public repo because the live
files embed secret values (TLS keystore `<secret>` elements). The
supervisor config was withheld for the same reason (forum
`environment=` literals) until 2026-12-19, when those credentials
moved to a locked secrets file and the cleaned config joined the
capture. The gate operates on the live files regardless; only the
snapshots are withheld.

## Usage

```sh
# on the Lampy distro, as root
python3 tools/config_gate.py --target supervisor --candidate <new lampy.conf>
python3 tools/config_gate.py --target apache [--name lampy.conf|ports.conf] --candidate <file>
python3 tools/config_gate.py --target james [--name <file>.xml] --candidate <file>
python3 tools/config_gate.py --target james --candidate <file> --dry-run
```

Exit codes: 0 = DEPLOYED / NO-OP / DRY-RUN · 2 = FAILED-PREFLIGHT ·
3 = FAILED-ROLLED-BACK · 4 = gate internal / usage error.

## What runs at each phase

**Pre-flight** (nothing is touched): sha256 candidate vs live —
identical → **NO-OP**. Otherwise a diff summary, then per-target
validation of the candidate:

- supervisor: `RawConfigParser(strict=False)` must parse it (the live
  config legitimately repeats an option key in one section, which
  supervisor merges and strict configparser rejects).
- apache: the candidate is staged into a scratch copy of
  `/etc/apache2` — **with symlinks preserved**, because
  `sites-enabled/lampy.conf` is a symlink to `sites-available/` and a
  dereferencing copy would test a frozen copy of the old vhost
  instead of the candidate — and `apache2ctl -t` against the staged
  tree must answer "Syntax OK".
- james: the candidate XML must parse as well-formed XML.

**Deploy**: timestamped backup, in-place write (temp + hash verify +
rename, mode/owner preserved), then activation — supervisor:
`supervisorctl reread + update`; apache: `apache2ctl graceful`
(fallback: supervisor restart of apache2 only); james:
`supervisorctl restart james`.

**Post-flight** (any failure → auto-rollback + re-activate,
FAILED-ROLLED-BACK): supervisor — the after snapshot is **compared
against the pre-flight snapshot**, polled until states settle or the
health timeout; a deploy fails only if a program's state worsened
(healthy → FATAL/BACKOFF, a regression in an untouched program, or a
program the change touched not back in its pre-change state after
its restart window). Bad states unchanged from pre-flight are
carried and reported as `preexisting_bad`, never fatal; pid changes
are recorded (a comment-only change must change none). Apache:
`GET /` on :80 answers 200; james: SMTP port 2525 accepts a
connection.

## Proof state (2026-12-18, chain seq 0–9)

- supervisor: NO-OP; comment-only DEPLOYED (`reread` answered "No
  config updates to processes", `pids_changed: {}` — nothing
  restarted); canonical restore DEPLOYED; live file back at its
  starting hash.
- apache: comment-only DEPLOYED via `apache2ctl graceful`, route
  check 200; canonical restore DEPLOYED.
- **seq 5 is the honest failure**: the first bogus-directive negative
  proof *passed* pre-flight because the staged tree dereferenced the
  sites-enabled symlink (see above), deployed, failed activation, and
  was auto-rolled-back live (FAILED-ROLLED-BACK, apache restored and
  verified). The staging fix followed; seq 6 re-ran the same broken
  candidate to FAILED-PREFLIGHT with the live file untouched, and
  seq 7 confirmed a valid candidate still passes the fixed staging.
- james: **DRY-RUN only** (seq 8: comment-modified logback.xml passed
  XML validation in pre-flight; seq 9: malformed XML →
  FAILED-PREFLIGHT). The james deploy path is implemented but its
  **live proof is deferred to the first real James config change** —
  James was not restarted for the proofs.

## Proof state addendum (2026-12-19, gate 1.1.0, chain seq 10–14)

- **seq 10 is the defect that commissioned this fix**: the first real
  supervisor deploy (moving the forum credentials out of the conf
  into a locked secrets file) FAILED-ROLLED-BACK under gate 1.0.0,
  whose post-flight demanded zero bad programs in a single snapshot —
  impossible while the pre-existing apache2 FATAL stands (httpd
  serves :80; supervisorctl shows FATAL; awaiting a supervised
  restart window), and racy against forum's restart. The change
  itself was sound and was completed manually with gate-identical
  mechanics; forum has run healthy on it since.
- Gate 1.1.0: supervisor post-flight is a **comparison against the
  pre-flight snapshot with polling** (see above). Under the fixed
  logic the seq-10 change passes: forum is a touched program that
  restarted and returned to RUNNING (pid change recorded, not fatal),
  and apache2 FATAL is unchanged across the snapshots, so it is
  carried as `preexisting_bad`.
- seq 11: supervisor comment-only **DEPLOYED** with apache2 FATAL
  present in both snapshots (`preexisting_bad: {apache2: FATAL}`,
  `worsened: {}`, `pids_changed: {}` — nothing restarted).
  seq 12: canonical restore **DEPLOYED**; live conf back at its
  starting sha (95c45130…). seq 13: supervisor **NO-OP** regression.
  seq 14: james **DRY-RUN** regression. The comparison logic is also
  covered by synthetic-snapshot unit cases (unchanged-bad passes,
  healthy→bad fails, touched restart settling through the poll
  passes, untouched regression fails).
- Verifier after seq 14: `records=15 breaks=0 head=74d7aec8…`. The
  record envelope is unchanged, so `verify_config_gate_chain.py`
  needed no modification.

## Files

- `config_gate.py` — the gate (stdlib only, Python 3.10+). Deployed
  copy: `/home/mcpgw/projects/rad-pipeline/work/rad-pipeline/tools/`
  on the Lampy distro (identical hash).
- `verify_config_gate_chain.py` — the independent chain verifier
  (shares no code with the gate). First verification:
  `records=10 breaks=0 head=99dea7e8…`; latest (2026-12-19):
  `records=15 breaks=0 head=74d7aec8…`.
