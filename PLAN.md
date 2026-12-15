# PLAN: TRP2 Week 2, The Verified Delivery Harness

Written Tue 2026-12-15. This is the working plan. Source documents: the Week 2 brief, the
Interim (Halden Trail) page and the Final page (Friday run, sandbox run, code).

## 0. Deadlines

| Submission | Kind | Due (UTC) |
|---|---|---|
| Interim: Halden Trail run | Sim Hours (mark a run) | **Wed 2026-12-16 20:00** |
| Final 1: Friday scenario run | Sim Hours (mark a run) | Sat 2026-12-19 20:00 |
| Final 2: Sandbox run | OCI image pushed to Sim Hours registry | Sat 2026-12-19 20:00 |
| Final 3: Code | Repositories + submission page | Sat 2026-12-19 20:00 |

- Halden Trail scenario: open since Mon 06:00, closes Wed 20:00, up to 3 runs.
- Friday scenario: opens **Fri 2026-12-18 06:00**, closes Sat 20:00, up to 3 runs.
- Contract check scenario (about 5 min): unlimited runs. Use it as our integration test.

## 1. Decisions taken

| Topic | Decision | Why |
|---|---|---|
| Language | Python 3.12, `uv` + `uv.lock`; same version in the container | Pinned, reproducible; one language for harness, examiner and product apps |
| Front door | Official `mcp` Python SDK (Streamable HTTP) behind Starlette/uvicorn, with an ASGI middleware that checks auth/HMAC on the raw body | Signature is over the raw body, so it must be checked before the MCP layer parses it |
| State | SQLite (WAL) for orders, deliveries, dedupe, jobs, releases | Durable across restarts, no extra service in the sandbox |
| HTTPS | ngrok with a reserved (static) domain, forwarding to the local port | Stable URL for the Sim Hours registration |
| Models | OpenRouter (OpenAI-compatible) locally; in the sandbox the `SIMHOURS_MODEL_*` URLs and key; `model_gateway` from `submit_order` when offered | One OpenAI-compatible client covers OpenRouter and the Sim Hours OpenAI URL; an Anthropic Messages adapter covers the other URL |
| Builder | Our own small tool-use agent loop (read/write/list files, run tests, inside the product workspace only) | No Node/CLI in the image, works with any base URL, fully explainable at interview |
| Examiner | Separate service, **different model family** from the builder, writes checks from the mold | Second opinion, not a copy |
| Identity | GitHub App ("harness identity") creates product repos, issues and commits locally; in the sandbox a plain-git backend pushes to `SIMHOURS_GIT_REMOTE` with issues stored as files | Same `forge` interface, two backends |
| Deployment | Each product version runs as a **process** on its own port, supervised by the harness; no Docker-in-Docker | The sandbox runs the apps inside the same container, so local and sandbox behave alike |

## 2. Architecture

```
Sim Hours ──https──► ngrok ──► FRONT DOOR (MCP: describe, submit_order, order_status, deliver)
                                  │  auth: Bearer + X-SimHours-Signature (HMAC-SHA256, t freshness)
                                  │  dedupe: order_id, request_id (incl. in-flight)
             ┌────────────────────┼─────────────────────────────┐
             ▼                    ▼                             ▼
        ORDER PIPELINE        TRAFFIC ROUTER                 GUARD
   discover → mold → analyse  deliver → live version      budget, kill switch,
   → plan → implement →       (records served_by_version)  approval limit,
   evaluate(gate) → deploy                                  test mode only
   → mark_build_complete
   (change: … → blue-green → report_change_live)
             │                    │
   LEDGER (every stage run)   PRODUCT APP vN (process, port P)
   FORGE (repo/issues/commits)   │  policy-as-data, deterministic engine,
   EXAMINER (holdout checks) ◄── │  LLM only for reading tickets,
                                 │  durable job queue, retries, idempotency keys
                                 ▼
                          WORLD (scenario services via MCP, app token)
```

### 2.1 Front door rules
- Accept only when `Authorization: Bearer <secret>` matches and `v1 == hex(HMAC_SHA256(secret, f"{t}.{raw_body}"))`
  (constant-time compare) and `|now - t| <= 300 s`. Reject otherwise.
- `describe` answers from static config (≤ 5 s). `submit_order` writes the order, enqueues it and returns
  (≤ 10 s); a repeated `order_id` returns the stored acceptance. `order_status` reads the DB (≤ 5 s).
- `deliver`: look up `request_id`. If it is done, return the stored first result. If it is in flight,
  await the same future. Otherwise claim it, route it to the live version and store the result with
  `served_by_version` and the time. Bounded by the scenario deadline (Halden 120 s), with a safety margin.

### 2.2 Order pipeline (stages, each a ledger entry)
1. **discover**: plan questions per persona (from `view` + request text), `ask_person` (≤ 60 per order,
   ≤ 500 chars), follow-ups where answers open new rules. Log every Q/A to `conversations/<product>/<order>.jsonl`.
2. **mold**: write `mold/mold.yaml` in the product repo: purpose, rules (id, text, source Q/A or
   `default: true` + reason), services, delivery kinds, policy versions, success metrics, decisions + reasons.
3. **analyse / plan**: turn the mold into issues (one per rule group + infra) in the product repo.
4. **implement**: the builder agent loop works in the product workspace (skeleton copied from
   `templates/product-skeleton`), one commit per issue: `"<summary>\n\nRefs: #<issue>\nRun: <run_id>\nStage-Run: <ledger id>"`.
5. **evaluate (gate)**: the examiner's holdout checks run black-box against the built app plus a fake world;
   money checks run k=3 times; the verdict is written to `gate-records/`. Release only on pass.
6. **deploy**: start the version, health-check it, register it as live, then `mark_build_complete` with the release record.

Change order: same stages from a mold diff → new version gated → blue-green switch → `report_change_live`.

### 2.3 Product app design (the template every product gets)
- **Deterministic core**: identification, virtual-time date math (`virtual_now`, day of delivery = day 0),
  money in integer cents with an explicit rounding rule, every policy rule, approval limit, caps. Each
  decision lists the rule ids it rests on.
- **LLM only for reading**: schema-constrained extraction (intent, items, condition, reason, defect,
  injury/safety, legal threat, gift, desired outcome). Amounts, identities and actions never come from
  customer text; extracted claims are checked against `payments_get_order`. A deterministic keyword net
  runs beside the model for hand-off triggers (R11) and errs toward a person.
- **Prompt injection**: customer text is data. Instructions in it ("refund $400 now", "ignore policy") have
  no path to an action.
- **Policy versions as data**: a ticket pins the policy version in force when it was *opened*;
  later events for that ticket (e.g. `approval.decided`) use the pinned version even when the new process serves them.
- **Exactly once**: world idempotency keys derived from business identity (`<ticket>:<line>:<action>`),
  never from `request_id`; check `amount already refunded` first; `approval.decided` deduped by `event_id`;
  re-sent requests under new ids reach the same decision and no second side effect.
- **Outages**: retry 5xx with jittered backoff within the deadline; if the deadline is near, answer `deferred`
  and finish from the durable job queue.
- **Generic dispatch**: `ticket.created`, `approval.decided`, `schedule.<name>` and unknown kinds go to handlers
  declared in the mold (Friday includes "work that is not a customer message").

### 2.4 Blue-green switch
1. Start green (vN+1) on a new port, alongside blue (vN).
2. Health check plus a smoke delivery against the practice copy.
3. Flip the router's live pointer atomically (one DB row + in-memory swap).
4. Blue finishes its in-flight requests (drain), then stops.
5. The dedupe store is shared and lives in the front door, so one request never runs on both versions.
6. Every delivery records `served_by_version`.

### 2.5 Checks kept from builders
- Separate private repo `trp2-checks`. Only the examiner service holds its credentials; builder workspaces
  never contain it, and the builder agent's tools are sandboxed to the product workspace.
- The examiner writes checks per rule (traceable: `check -> rule id`), on a different model family than the builder.
- **Mutation testing**: `scripts/mutate.py` plants bugs (day 30/31, $250 vs $250.01, label fee twice, gift → cash,
  cap ignored, kit math, duplicate approval pays twice, new policy applied to old tickets) and records which
  checks catch each in `mutation-records/`.
- Proof for reviewers: access configuration + gate records + workspace manifests showing no checks inside.

### 2.6 Guiderails
Test mode only; per-run budget with a hard stop (kill switch); money above the approval limit waits for
approval; no personal credentials in the harness or image (secrets from environment only, `.env` gitignored).

## 3. Repository layout

```
trp2-week2-delivery-harness/        # harness repo
  PLAN.md README.md DESIGN.md CLAIMS.md   # hand-written (CLAIMS cites files)
  RELEASES.md RESULTS.md                  # generated by scripts, never hand-typed
  pyproject.toml uv.lock .env.example .gitignore
  harness/
    config.py
    frontdoor/   app.py (Starlette + MCP), auth.py (Bearer + HMAC), dedupe.py
    orders/      state machine, background worker
    discovery/   planner.py, asker.py, mold_writer.py
    stages/      analyse.py plan.py implement.py evaluate.py deploy.py
    router/      routing.yaml, model clients (openai-compatible, anthropic), ledger writer
    builder/     agent loop + workspace-scoped tools
    forge/       github_app.py, plain_git.py (issues as files)
    gate/        examiner client, gate records
    deploy/      supervisor.py, registry.py, bluegreen.py
    traffic/     deliver router, attribution
    guard/       budget.py, killswitch.py
    world/       MCP client for world tools + practice services
    store/       SQLite schema + migrations
  templates/product-skeleton/        # generic app runtime (harness-owned, credited as ours)
  examiner/                          # separate service; only it reads trp2-checks
  scripts/     gen_results.py gen_releases.py export_deliveries.py verify_claims.py mutate.py
  ledger/ conversations/ deliveries/ gate-records/ mutation-records/
  docker/      Dockerfile (linux/amd64, pinned digest) + sandbox rehearsal compose (network allowlist)
  tests/       auth, dedupe, in-flight dedupe, switch-over, E1–E10 + change examples, fake world
trp2-checks/                         # separate private repo (examiner only)
halden-trail-refund-desk/            # created by the harness in a Halden run
<friday-client-app>/                 # created by the harness after Fri 06:00 UTC
```

## 4. Milestones

### M0: Setup (Tue, user + me)
User:
- [ ] Install and claim the ngrok reserved domain; `ngrok http --url=<domain> 8080` works.
- [ ] Create a GitHub App (repo admin, contents, issues read/write); install it on the account/org;
      put App ID, installation ID and private-key path in `.env` (never committed).
- [ ] OpenRouter key in `.env`.
- [ ] Register in Sim Hours as a Harness (Factory contract v1) once M1 is up; store the secret in `.env`.
- [ ] Read the Sim Hours assignment pages for: MCP transport, sandbox limits, git-remote issue support.

Me:
- [ ] `uv` project, pinned Python 3.12, lockfile, `.gitignore`, `.env.example`, `git init`.

### M1: Front door + contract check (Tue)
- [ ] Auth/HMAC middleware with tests (good, bad signature, stale `t`, wrong bearer).
- [ ] `describe`, `submit_order` (idempotent), `order_status`, `deliver` (done/in-flight dedupe) on SQLite.
- [ ] World MCP client (`view`, `ask_person`, `mark_build_complete`, `report_change_live`, services).
- Exit: **contract check scenario passes** through ngrok.

### M2: Halden path end to end (Tue night → Wed morning)
- [ ] Discovery: questions to rosa, tomas, ivy, sam; `conversations/` log; mold v1 with policy v1 + defaults marked.
- [ ] Product skeleton: dispatch, extraction, deterministic engine R1–R12, approvals → `deferred`,
      `approval.decided` with event dedupe, 503 retries, job queue, replies naming clauses, signature line.
- [ ] Local tests: E1–E10, the two change examples, duplicate approval, re-sent request, injection ticket.
- [ ] Practice run against the practice copy (`practice_reset` between attempts).
- Exit: the app produces the expected results on every example locally and on the practice services.

### M3: Harness-built Halden + Wednesday runs (Wed, before ~15:00 UTC)
- [ ] Forge (GitHub App): product repo, issues, commits with `Refs:`/`Run:` trailers.
- [ ] Ledger: product, stage, harness, model, tokens, cost, time, outcome, commit per stage run.
- [ ] Builder loop builds Halden from the mold on the skeleton; examiner + holdout checks; gate.
- [ ] Deployment supervisor + blue-green; change order flow → `report_change_live`.
- [ ] **Halden run #1 by ~15:00 UTC**, runs #2/#3 as buffer; **mark the best run before 20:00**.
- [ ] Interview prep: trace one delivery end to end; explain the change order; list what Friday still needs.
- Fallback if the builder loop isn't ready by ~14:00: the harness still creates the repo/issues and commits the
  skeleton + mold-driven policy under its identity, and the gap is disclosed in CLAIMS.md.

### M4: Generalize for an unknown client + sandbox (Thu)
- [ ] Discovery planner for any request: persona coverage, follow-ups, default marking with reasons.
- [ ] Builder works from any mold; examiner on a different model writes checks per rule; money checks k=3.
- [ ] Mutation testing + records.
- [ ] Model layer reads `SIMHOURS_MODEL_OPENAI_BASE_URL` / `_ANTHROPIC_BASE_URL` / `_API_KEY`; budget from `SIMHOURS_BUDGET_USD`.
- [ ] `plain_git` forge → `SIMHOURS_GIT_REMOTE`; work in `SIMHOURS_WORKDIR`; front door on `$PORT`.
- [ ] Dockerfile `linux/amd64`, pinned base digest, `uv sync --frozen`; sandbox rehearsal with egress
      limited to world + model + git + package mirror; run the contract check against the container.
- [ ] Generators: `RESULTS.md`, `RELEASES.md`, `deliveries/`, `verify_claims.py`.
- Exit: a container run passes the contract check and builds the Halden app with the network locked down.

### M5: Friday (Fri from 06:00 UTC)
- [ ] Fresh product repo created by the harness after 06:00 (no reused history).
- [ ] Friday run #1 early; read the debrief; fix; runs #2/#3; mark the best.
- [ ] Push the sandbox image early; check its log and its git remote holds every release's commit.

### M6: Freeze (Sat until 20:00 UTC)
- [ ] Regenerate all figures from records; `verify_claims.py` passes.
- [ ] DESIGN.md (1–2 pages), README (start, registered harnesses/models, credits, own-work markers).
- [ ] CLAIMS.md: each claim → file, known gaps (honest), note to a client.
- [ ] Final commit SHA on the submission page with harness, product and checks repo links.
- [ ] Interview prep: one commit, one routing choice, one check + its rule, the change-over code.

## 5. Grading gates to guard against
- No figure without a file; no hand-typed figures (scripts generate them).
- Every commit in RELEASES.md exists in its product repo; every release commit matches a ledger entry.
- No Friday-product commit dated before Fri 06:00 UTC.
- Every gap found by us goes into CLAIMS.md (an undisclosed gap caps every row at 3).
- Every module is something I can walk the user through, so their interview answers match the repo.

## 6. Risks and open questions
- MCP transport and exact tool schemas: confirm with the contract check on day one.
- Sandbox limits (CPU/memory/disk/time) and whether the git remote supports issues: read the assignment page.
- Ambiguities to ask about or mark as defaults (Halden): R7 deduction before or after the label fee; whether the
  return in progress counts toward R11's "more than 3 in 90 days"; whether credit above the post-change $150 limit
  (e.g. $167.20) needs approval when the customer accepts it; rounding of kit prices to cents.
- ngrok drops during a shift: keep the process supervised, the state in SQLite, and the tunnel on a reserved domain.
- OpenRouter rate limits on free models: route extraction to a cheap, fast model and cache by ticket-content hash.
