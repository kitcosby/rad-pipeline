# RAD Pipeline — Architecture (Program-Standard Companion)

> Living document — last full review: 2026-12-08; reviewed HEAD: `35746847bc8aa17983c589934d31d465a35d1f68` (branch `main`). Diagram rebuild: 2026-12-18 (Wave 1) — ERD, DFD and context diagram rebuilt in build order (ERD first, then DFD, then context) to close the 2026-12-18 diagram-audit gaps for this repo, including the config-gate item from the audit coordinator's addendum; gate and mail facts grounded in `tools/README.md` and the Lampy platform SAD §4.5, §4.11, §8.1. Companion to `docs/ARCHITECTURE.md` (the design baseline maintained by the RAD work packages); this file does not replace or contradict it — it renders the same system in the program-standard context / level-1 DFD / ERD form, grounded in the code and schemas at the reviewed HEAD.

## 1. System overview

The RAD pipeline is an architecture-led, evidence-first, structured stage pipe for task orchestration (OBSERVED: `README.md`). Declared inputs enter a cycle, pass through fixed stages, and produce declared outputs — including, at cycle close, the next cycle's intake package (OBSERVED: `README.md`, `radpipe/scheduler.py`).

Implemented core (Python package `radpipe/`, version `0.1`, OBSERVED: `radpipe/__init__.py`):

- WP2 — contracts and evidence: schema validation (`radpipe/validate.py`, schemas in `schemas/`), secret redaction (`radpipe/redact.py`), and an append-only, hash-chained JSONL evidence store (`radpipe/evidence.py`).
- WP3 — orchestration: a guarded cycle state machine (`radpipe/statemachine.py`), fail-closed policy gates (`radpipe/policy.py`), an allowlisted, shell-free, bounded subprocess executor (`radpipe/executor.py`), and a stage-pipe scheduler (`radpipe/scheduler.py`).
- WP4 — the first project adapter, BibleApp QA (`radpipe/adapters/bibleapp.py`, `radpipe/adapters/probe.py`, example config `radpipe/adapters/bibleapp.example.json`).
- Tools — the Lampy gates in `tools/`: `deploy_gate.py`, the mandatory verify-deploy-verify path for production changes to the MCP gateway (`gateway.py`) and the Bible app (`app_v2.py`), and `config_gate.py`, its sibling for the Lampy distro's supervisor, Apache and James config surfaces (config-as-code; the captured config snapshots live in the lampy-admin repo's `distro-config/`). Each gate keeps its own hash-chained evidence file, checked by its own independent chain verifier (`tools/verify_deploy_gate_chain.py`, `tools/verify_config_gate_chain.py`). See `tools/README.md`.

Team and authority (OBSERVED: `README.md`): Kit Cosby holds authority and approvals; GPT is the independent architecture / testing / evidence-review partner; Muse operates, builds, and verifies; Gwen assists inside her trust boundary and her outputs are unverified leads, never evidence.

Runtime placement (OBSERVED: `README.md`): an on-demand, non-production runner — no daemon, no scheduler entry — on the Lampy distro under `/home/mcpgw/projects/rad-pipeline/`, as user `radpipe`. Pilot project: BibleApp QA, non-production first. There is no database in this repository: persistence is files (JSON schemas, JSON adapter configuration, and the JSONL evidence store). See the ERD notes in §4. Coordination between the team lanes is mail-first over Apache James (in force since 2026-12-09): lanes check their own James inbox, take instructions only From kit@ and claude@, and report by mail.

## 2. Context diagram

```mermaid
flowchart LR
    KIT["Kit Cosby - Owner"]
    GPT["GPT - Architecture and Evidence Reviewer"]
    CLAUDE["Muse - Operator"]
    GWEN["Gwen - Assistant"]
    TARGET["Target Project - BibleApp Repository and Staging Services"]
    HOST["Lampy Runner Host"]
    GATEWAY["MCP Gateway - gateway.py"]
    BIBLEAPP["Bible App - app_v2.py Production Instances"]
    JAMES["Apache James Mail"]
    DISTROCFG["Distro-Config Store - lampy-admin distro-config/"]
    subgraph SYS["RAD Pipeline"]
        CORE["radpipe Core, Schemas, BibleApp Adapter and tools/ Gates"]
    end
    KIT -->|"approval records and release authorizations"| CORE
    CORE -->|"acceptance reports and blocker notices"| KIT
    GPT -->|"architecture and test review findings"| CORE
    CORE -->|"evidence packages for review"| GPT
    CLAUDE -->|"cycle intake records and run specifications"| CORE
    CORE -->|"run results and evidence records"| CLAUDE
    GWEN -->|"unverified lead notes"| CORE
    CORE -->|"scoped assistance requests"| GWEN
    CORE -->|"git identity probes and HTTP identity probes"| TARGET
    TARGET -->|"baseline identity, artifact inventory and test results"| CORE
    CORE -->|"runner workspace files and evidence files"| HOST
    HOST -->|"stored evidence files and workspace files"| CORE
    CLAUDE -->|"candidate gateway.py and app_v2.py files for the deploy gate"| CORE
    CORE -->|"deploy-gate deployed gateway.py files"| GATEWAY
    GATEWAY -->|"server tool counts and post-flight check results"| CORE
    CORE -->|"deploy-gate deployed app_v2.py files"| BIBLEAPP
    BIBLEAPP -->|"instance smoke-check and health results"| CORE
    DISTROCFG -->|"captured distro config files as config-gate candidates"| CORE
    CORE -->|"config-gate deployed supervisor, Apache and James config files"| HOST
    KIT -->|"coordination mail"| JAMES
    GPT -->|"coordination mail"| JAMES
    CLAUDE -->|"coordination mail and reports"| JAMES
    GWEN -->|"coordination mail"| JAMES
    JAMES -->|"inbox mail - instructions only from kit@ and claude@"| CLAUDE
    JAMES -->|"inbox mail"| KIT
    JAMES -->|"inbox mail"| GPT
    JAMES -->|"inbox mail"| GWEN
    CORE -->|"run reports by mail"| JAMES
```

Notes: Gwen's input is explicitly labelled unverified, matching `README.md` and `docs/ARCHITECTURE.md` §8. Notifications prompt review only and never change pipeline state (OBSERVED: `docs/STATE-MACHINE.md`). The deploy gate (`tools/deploy_gate.py`, inside the system boundary) is the mandatory verify-deploy-verify path for production changes to the MCP gateway's `gateway.py` and the Bible app's `app_v2.py`; the config gate (`tools/config_gate.py`) mirrors it for the Lampy distro's supervisor, Apache and James config surfaces, whose captured snapshots live in the lampy-admin repo's `distro-config/` store (config-as-code, live since 2026-12-18). Coordination is mail-first over Apache James (in force since 2026-12-09): lanes check their own James inbox, take instructions only From kit@ and claude@, and report by mail. Grok and Gemini are gateway/mail lanes on the wider Lampy platform but are not drawn as RAD cycle actors — no source ties them to rad-pipeline cycle intake.

## 3. Level-1 DFD

External entity names match §2 exactly. Every process has at least one input and one output; every arrow is labelled with a data noun phrase.

```mermaid
flowchart LR
    KIT["Kit Cosby - Owner"]
    GPT["GPT - Architecture and Evidence Reviewer"]
    CLAUDE["Muse - Operator"]
    GWEN["Gwen - Assistant"]
    TARGET["Target Project - BibleApp Repository and Staging Services"]
    GATEWAY["MCP Gateway - gateway.py"]
    BIBLEAPP["Bible App - app_v2.py Production Instances"]
    JAMES["Apache James Mail"]
    DISTROCFG["Distro-Config Store - lampy-admin distro-config/"]
    HOST["Lampy Runner Host"]
    D1[("D1 Evidence Store - JSONL")]
    D2[("D2 Contract Schemas")]
    D3[("D3 Adapter Configuration")]
    D4[("D4 Deploy Gate Evidence Store - JSONL")]
    D5[("D5 Config Gate Evidence Store - JSONL")]
    P1["1.0 Validate and Record Evidence"]
    P2["2.0 Guard Cycle State Transitions"]
    P3["3.0 Evaluate Policy Gates"]
    P4["4.0 Schedule the Stage Pipe"]
    P5["5.0 Execute Allowlisted Tasks"]
    P6["6.0 Probe and Inventory the Target Project"]
    P7["7.0 Emit the Next-Cycle Intake Package"]
    P8["8.0 Deploy Through the Deploy Gate"]
    P9["9.0 Deploy Through the Config Gate"]
    CLAUDE -->|"cycle records and run specifications"| P4
    GWEN -->|"unverified lead notes"| P1
    GPT -->|"review finding records"| P1
    D2 -->|"record schemas"| P1
    P1 -->|"validated redacted evidence records"| D1
    P1 -->|"validation error reports"| CLAUDE
    D1 -->|"recorded transition evidence"| P2
    CLAUDE -->|"requested state transitions"| P2
    KIT -->|"release authorization references"| P2
    P2 -->|"guarded cycle state records"| P4
    P2 -->|"transition evidence records"| P1
    P4 -->|"gate evaluation requests"| P3
    D3 -->|"policy profile and gate flags"| P3
    P3 -->|"policy gate decisions"| P4
    P3 -->|"policy decision evidence records"| P1
    P4 -->|"allowlisted task commands"| P5
    P5 -->|"task outcomes and exit codes"| P4
    P5 -->|"task attempt evidence records"| P1
    P4 -->|"probe and inventory requests"| P6
    D3 -->|"repository paths, endpoints and battery definitions"| P6
    P6 -->|"git and HTTP probe requests"| TARGET
    TARGET -->|"baseline identity, inventory entries and battery results"| P6
    P6 -->|"adapter result records"| P4
    P6 -->|"probe evidence records"| P1
    P4 -->|"completed cycle records and open finding identifiers"| P7
    P7 -->|"next-cycle intake packages"| D1
    P7 -->|"next-cycle intake notices"| CLAUDE
    P4 -->|"run results and acceptance reports"| KIT
    P7 -->|"coordination reports and report mail"| JAMES
    JAMES -->|"mail-first inbox messages - instructions only from kit@ and claude@"| CLAUDE
    CLAUDE -->|"candidate gateway.py and app_v2.py files"| P8
    P8 -->|"deployed gateway.py files"| GATEWAY
    GATEWAY -->|"server tool counts and post-flight check results"| P8
    P8 -->|"deployed app_v2.py files"| BIBLEAPP
    BIBLEAPP -->|"instance smoke-check and health results"| P8
    P8 -->|"deploy gate evidence records"| D4
    P8 -->|"deploy gate verdicts and run reports"| CLAUDE
    DISTROCFG -->|"captured distro config files as gate candidates"| P9
    CLAUDE -->|"candidate supervisor, Apache and James config files"| P9
    P9 -->|"deployed config files and activation requests"| HOST
    HOST -->|"live config files and activation and post-flight results"| P9
    P9 -->|"config gate evidence records"| D5
    P9 -->|"config gate verdicts and run reports"| CLAUDE
```

Process grounding: 1.0 = `radpipe/evidence.py` + `radpipe/validate.py` + `radpipe/redact.py`; 2.0 = `radpipe/statemachine.py`; 3.0 = `radpipe/policy.py` (including `CegGenerationGate` and `FlagGate`); 4.0 = `radpipe/scheduler.py` (stages run strictly in pipe order; parallelism only inside a stage, bounded by `parallel_bound`); 5.0 = `radpipe/executor.py` (`shell=False`, argv allowlist, timeout, output cap); 6.0 = `radpipe/adapters/bibleapp.py` + `probe.py`; 7.0 = the scheduler's cycle-close emission in `radpipe/scheduler.py`; 8.0 = `tools/deploy_gate.py` — the mandatory verify-deploy-verify path for production `gateway.py` (MCP gateway) and `app_v2.py` (Bible app, prod / staging / debug instances) changes, with its own hash-chained evidence store D4 and the independent verifier `tools/verify_deploy_gate_chain.py`; 9.0 = `tools/config_gate.py` — the config gate mirroring 8.0 for the Lampy distro's supervisor, Apache and James config surfaces, with its own hash-chained evidence store D5 and the independent verifier `tools/verify_config_gate_chain.py`; the config surfaces themselves are captured as code in the lampy-admin repo's `distro-config/` store (config-as-code; surfaces embedding live secrets are withheld from that capture — see `tools/README.md`). Mail flows run over Apache James under the mail-first protocol (in force since 2026-12-09): lanes check their own James inbox, instructions are accepted only From kit@ and claude@, and reports go by mail.

## 4. ERD

This repository has no relational database (OBSERVED: no database code or migrations in the tree at the reviewed HEAD; `docs/ARCHITECTURE.md` §11 specifies filesystem-backed records for the MVP). The entities below therefore model the actual persistent artifacts — schema-validated JSON records, the JSONL evidence envelope, JSON adapter configuration, in-memory scheduler specifications that are persisted only through evidence and stage records, and the gate run records written by the `tools/` deploy and config gates, each in its own hash-chained JSONL evidence file. Attributes and types are taken from `schemas/*.schema.json` (schema_version `0.1`) and the dataclasses in `radpipe/scheduler.py` where a schema does not exist.

```mermaid
erDiagram
    CYCLE ||--o{ STAGE_RECORD : "has stage records"
    CYCLE ||--o{ EVIDENCE_RECORD : "has evidence records"
    CYCLE ||--o{ FINDING : "raises findings"
    CYCLE ||--o{ APPROVAL : "has approvals"
    CYCLE ||--o{ RUN_SPEC : "is executed by run specs"
    RUN_SPEC ||--o{ STAGE_SPEC : "orders stage specs"
    STAGE_SPEC ||--o{ TASK_SPEC : "contains task specs"
    EVIDENCE_ENVELOPE ||--|| EVIDENCE_RECORD : "wraps one evidence record"
    FINDING ||--o{ ARTIFACT_LINK : "links artifacts through"
    ARTIFACT ||--o{ ARTIFACT_LINK : "is linked through"
    ADAPTER_CONFIG ||--o{ CYCLE : "configures cycles for a project"
    CYCLE }o--o| CYCLE : "superseded by successor cycle"
    DEPLOY_GATE_RECORD ||--|| GATE_EVIDENCE_ENVELOPE : "is chained in the deploy-gate chain"
    CONFIG_GATE_RECORD ||--|| GATE_EVIDENCE_ENVELOPE : "is chained in the config-gate chain"
    CYCLE {
        string cycle_id PK
        string schema_version
        string project_id FK
        string created_at
        string intent
        string state
        string policy_profile
        string artifact_inventory_ref
        string successor_cycle_id FK
    }
    STAGE_RECORD {
        string stage_id PK
        string cycle_id FK
        string run_id
        int attempt
        string kind
        string state
        string actor
        string started_at
        string completed_at
        int exit_code
        string policy_decision_ref
    }
    EVIDENCE_RECORD {
        string evidence_id PK
        string cycle_id FK
        string run_id
        string stage_id FK
        string class
        string source
        string captured_at
        string actor
        string summary
        string sha256
    }
    EVIDENCE_ENVELOPE {
        int seq PK
        string prev_hash
        string hash
        string evidence_id FK
    }
    FINDING {
        string finding_id PK
        string project_id FK
        string cycle_id FK
        string title
        string status
        string severity
        string confidence
        string created_at
    }
    ARTIFACT {
        string artifact_id PK
        string project_id FK
        string type
        string canonical_location
        string revision
        string content_hash
        string authority
    }
    ARTIFACT_LINK {
        string artifact_id PK, FK
        string finding_id PK, FK
        string relationship
        string revision
        string content_hash
    }
    APPROVAL {
        string approval_id PK
        string project_id FK
        string cycle_id FK
        string action
        string decision
        string approver
        string decided_at
    }
    ADAPTER_CONFIG {
        string project_id PK
        string policy_profile
        string repo_path
        string evidence_path
        string intent
        int parallel_bound
    }
    RUN_SPEC {
        string run_id PK
        string cycle_id FK
        string next_cycle_id FK
    }
    STAGE_SPEC {
        string stage_id PK
        string kind
        string action
    }
    TASK_SPEC {
        string task_id PK
        string stage_id FK
        float timeout_s
        boolean retryable
        boolean idempotent
        int max_attempts
    }
    DEPLOY_GATE_RECORD {
        string run_id PK
        string gate_version
        string captured_at
        string target
        string instance
        boolean dry_run
        string candidate_sha256
        string deployed_path
        string verdict
    }
    CONFIG_GATE_RECORD {
        string run_id PK
        string gate_version
        string captured_at
        string target
        string config_name
        boolean dry_run
        string candidate_sha256
        string deployed_path
        string verdict
    }
    GATE_EVIDENCE_ENVELOPE {
        int seq PK
        string prev_hash
        string hash
        string run_id FK
    }
```

Entity notes:

- CYCLE, STAGE_RECORD, EVIDENCE_RECORD, FINDING, APPROVAL and ARTIFACT_LINK are schema entities (OBSERVED: `schemas/cycle.schema.json`, `stage.schema.json`, `evidence.schema.json`, `finding.schema.json`, `approval.schema.json`, `artifact-link.schema.json`). `cycle.state` is the 17-value enum in the cycle schema, matching `radpipe/statemachine.py` (`PRIMARY_CHAIN` plus side states). A SUPERSEDED cycle requires `successor_cycle_id` (OBSERVED: cycle schema `allOf` rule), modelled as the self-relationship.
- EVIDENCE_ENVELOPE is the on-disk JSONL line `{seq, prev_hash, hash, record}`; `hash` is SHA-256 of `prev_hash` concatenated with the canonical JSON of the record, chaining to a genesis hash of 64 zero digits (OBSERVED: `radpipe/evidence.py`). The envelope-to-record relation is 1:1 by construction.
- ARTIFACT has no standalone schema file at the reviewed HEAD; its attributes are the Artifact record fields in `docs/CONTRACTS.md`. ARTIFACT_LINK is the junction resolving the FINDING–ARTIFACT many-to-many: a finding's `affected_artifacts` entries each carry `artifact_id` plus a `relationship` enum (OBSERVED: `schemas/finding.schema.json`, `schemas/artifact-link.schema.json`).
- RUN_SPEC / STAGE_SPEC / TASK_SPEC are dataclasses in `radpipe/scheduler.py`, not JSON schemas; a run is identified idempotently by `run_id` plus a content-hash fingerprint of the spec (OBSERVED: `radpipe/scheduler.py`). Their persistence is indirect, through stage and evidence records.
- ADAPTER_CONFIG is the JSON adapter configuration shape exemplified by `radpipe/adapters/bibleapp.example.json` (project_id `bibleapp`, allowlist, batteries, endpoints, evidence_path, work_dir). No adapter-config schema file was observed.
- FINDING persistence: no finding-store code was observed at the reviewed HEAD; findings are schema-defined records carried in cycle `open_findings` (finding_id pattern `FND-YYYYMMDD-NNN`) and referenced by evidence — INFERRED as records exchanged/stored alongside the evidence store, not as a separate implemented store.
- DEPLOY_GATE_RECORD and CONFIG_GATE_RECORD are the run records written by `tools/deploy_gate.py` and `tools/config_gate.py` (OBSERVED: `tools/deploy_gate.py`, `tools/config_gate.py`, `tools/README.md`). Each gate appends exactly one record per run to its own hash-chained JSONL evidence file (`deploy-gate-evidence.jsonl` / `config-gate-evidence.jsonl`), in the same envelope shape as EVIDENCE_ENVELOPE — `{seq, prev_hash, hash, record}`, genesis hash of 64 zero digits — but in a separate chain from the pipeline's evidence store; the independent verifiers are `tools/verify_deploy_gate_chain.py` and `tools/verify_config_gate_chain.py`. Deploy-gate targets are `gateway` and `bible-app` (with `instance`); config-gate targets are `supervisor`, `apache` and `james` (with `config_name`). Verdicts include DEPLOYED, NO-OP, DRY-RUN, FAILED-PREFLIGHT, FAILED-ROLLED-BACK and FAILED-INTERNAL.

## 5. Grounding notes

- OBSERVED (`README.md`): stage-pipe purpose, fixed stage sequence in prose (intake, contracts, evidence, scheduling, adapter work, reconciliation, acceptance), team roles, Lampy on-demand runner placement, BibleApp QA pilot, CEG generation gate.
- OBSERVED (`docs/ARCHITECTURE.md`): design baseline v0.1, logical components, lifecycle, finding/artifact/traceability models, evidence classes (VERIFIED / DEMONSTRATED / ATTESTED / INFERRED), safety boundaries, and the §11 MVP topology (single-process modular runner, filesystem-backed append-only records, no database / broker / daemon initially). This companion is consistent with it; no contradiction was found.
- OBSERVED (`docs/STATE-MACHINE.md`, `radpipe/statemachine.py`): primary chain INTAKE → DESIGN_READY → IMPLEMENTATION_READY → BUILT → BASELINED → TESTED → TRIAGED → RECONCILING → CORRECTED → REGRESSION_VERIFIED → ACCEPTANCE_READY → RELEASED; side states WAITING_FOR_INPUT, BLOCKED, FAILED, CANCELLED, SUPERSEDED; RELEASED requires an explicit authorization reference; every accepted transition is recorded as evidence.
- OBSERVED (`radpipe/scheduler.py`): stages run strictly in order; tasks may depend only on tasks in the same or an earlier stage; invalid specs fail closed before anything runs; retries only for tasks declared both retryable and idempotent; duplicate `run_id` with the same spec returns the stored result, with a different spec is refused; cycle close emits the next cycle's INTAKE record.
- OBSERVED (`radpipe/policy.py`): unknown, crashing, or malformed gates deny; `CegGenerationGate` denies CEG generation unless context flag `ceg_paradigm_cleanup` equals `DONE`.
- OBSERVED (`radpipe/executor.py`): argv allowlist, `shell=False`, per-task timeout with process-group kill, stdout/stderr capped (default 64 KiB each), timeout never reported as success.
- OBSERVED (`radpipe/evidence.py`, `radpipe/redact.py`, `radpipe/validate.py`): records are redacted, then schema-validated, then appended; corrections supersede, never mutate; validation uses JSON Schema draft 2020-12 plus explicit RFC 3339 checks.
- OBSERVED (`radpipe/adapters/bibleapp.example.json`): BibleApp adapter configuration shape, staging endpoints on the Lampy host, evidence path under `/home/mcpgw/projects/rad-pipeline/evidence/`, and `ceg_paradigm_cleanup` shown as `IN_PROGRESS` in the example.
- OBSERVED (`tools/README.md`, `tools/deploy_gate.py`, `tools/config_gate.py`): the deploy gate is the mandatory path for production `gateway.py` / `app_v2.py` changes (verify-deploy-verify, verdicts, own hash-chained evidence file and independent verifier, per-run report); the config gate mirrors it for the supervisor / Apache / James config surfaces, with the config-as-code snapshots captured in the lampy-admin repo's `distro-config/` (surfaces embedding live secrets withheld from that capture).
- OBSERVED (Lampy platform SAD §4.5, §8.1): Apache James is the platform mail system and the RAD coordination loop is mail-first over it — lanes check their own inbox, instructions are accepted only From kit@ and claude@, and reports go by mail (protocol in force since 2026-12-09).
- INFERRED: the context/DFD grouping of Muse, GPT, and Gwen as external actors — the code has no user/actor subsystem; actor identity is a free-text `actor` string on stage and evidence records (schemas and `radpipe/scheduler.py` / `statemachine.py` defaults).
- INFERRED: FINDING as a stored entity (see §4 note) — schema-observed, store not observed in code.
- UNVERIFIED: the live Lampy runner workspace (`/home/mcpgw/projects/rad-pipeline/`) and any evidence files held there — not inspectable from this repository.
- UNVERIFIED: `radpipe/adapters/bibleapp.py` and `probe.py` internals beyond their file presence, sizes, and the adapter's documented operations in `docs/CONTRACTS.md` and the WP4 commit messages; the DFD's process 6.0 is grounded on those documents and the example configuration, not a line-by-line read of the adapter.
- Status note: `README.md` still says "WP2 contracts & evidence store: next" while WP2–WP4 are in fact merged at the reviewed HEAD (commit messages for WP2, WP3, WP4) — a stale status line in the README, not a contradiction of `docs/ARCHITECTURE.md`.
