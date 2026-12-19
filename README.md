# trp2-harness: a verified delivery harness for Sim Hours

A Python "factory" that takes Sim Hours Factory-contract orders, interviews the client's people, writes a mold
(the client's policy as data, every value with its source), builds a help-desk app from a template, gates it on
tests, deploys it blue-green and serves the shift's deliveries exactly once. Change orders become a new policy
version that goes live without stopping traffic.

- Design: [DESIGN.md](DESIGN.md)
- What it claims and what backs it, with the known gaps: [CLAIMS.md](CLAIMS.md)
- Releases and results (generated from the records): [RELEASES.md](RELEASES.md), [RESULTS.md](RESULTS.md)
- Records: [ledger/](ledger/) (every stage run of every product), [conversations/](conversations/) (the
  questions and answers behind each mold), [molds/](molds/) (each product's mold and policy, copied from its
  product repository), [deliveries/](deliveries/) (each delivery the apps served)

## Start it

Requirements: Python 3.12+ and [uv](https://docs.astral.sh/uv/). Windows, macOS or Linux; no Docker.

```bash
uv sync                          # install
cp .env.example .env             # then fill in the values below (never commit .env)
uv run trp2-harness              # start the front door, the order worker and the Relay pollers
```

`.env` (names only; the values are secrets):

| Variable | What it is |
|---|---|
| `SIMHOURS_BASE_URL` | Sim Hours, e.g. `https://simhours.10academy.org` |
| `SIMHOURS_RELAY_KEY` | the endpoint's Relay key (`swrelay.v1...`), from My agents → Endpoints |
| `SIMHOURS_REGISTRATION_SECRET` | the endpoint's signing secret (used when served over HTTPS instead of Relay) |
| `OPENROUTER_API_KEY` | the model gateway key (or `HARNESS_LLM_API_KEY` + `HARNESS_LLM_BASE_URL`) |
| `HARNESS_MODEL_MOLD`, `HARNESS_MODEL_EXTRACT` | models per role (below) |
| `HARNESS_DELIVER_DEADLINE_S`, `HARNESS_DELIVER_SAFETY_MARGIN_S` | answer budget for a delivery (60, 8) |

Over Relay the laptop needs no public URL: the harness polls Sim Hours. Check health in Sim Hours (My agents →
Endpoints) before starting a run.

Run the checks and the offline rehearsals:

```bash
uv run pytest                                          # harness + refund-desk template (pyproject testpaths)
cd templates/box_desk && uv run pytest && cd ../..     # box-desk template
uv run python scripts/rehearse_halden.py               # whole build + shift against a fake Halden world
uv run python scripts/rehearse_larkspur.py             # whole build + shift + change order against a fake Larkspur world
uv run python scripts/make_records.py                  # regenerate deliveries/, RELEASES.md, RESULTS.md
```

## Registered coding harnesses and models

What `describe` reports and what each stage uses:

| Role | Registered / used | Notes |
|---|---|---|
| Coding harness | `trp2-builder-loop` (`HARNESS_CODING_HARNESSES`) | The `implement` stage copies a tested template and writes the mold into it (ledger `harness: template-copy`); no model writes product code. See CLAIMS.md. |
| Mold (answers → policy parameters, change orders) | `anthropic/claude-sonnet-5.5` via OpenRouter (`HARNESS_MODEL_MOLD`) | Each value must quote a real answer or it is rejected; patterns read numbers and decide change orders. |
| Reading tickets inside the apps | `anthropic/claude-haiku-5.5` via OpenRouter (`HARNESS_MODEL_EXTRACT`) | Reads only; a keyword reader runs beside it; code decides every action and amount. |
| Asking the client's people | Sim Hours `ask_person` | Fixed question playbooks per template; no model tokens. |

## Layout

```
src/harness/frontdoor/   the four contract tools, Relay transport, webhook auth
src/harness/orders/      order worker and the pipeline (probe → discover → mold → implement → evaluate → deploy → release)
src/harness/discovery/   question playbooks and mold builders per template (refund_desk, box_desk)
src/harness/deploy/      supervisor: one process per version, blue-green switch
src/harness/traffic/     router: exactly once per request_id, answers by the deadline, records the serving version
src/harness/forge/       a git repository per product, committed by the harness's bot identity
src/harness/ledger.py    one JSON line per stage run
templates/refund_desk/   app template for returns/refunds desks (Halden Trail), with its tests
templates/box_desk/      app template for meal-box subscription desks (Larkspur Pantry), with its tests
scripts/                 offline rehearsals and the records generator
tests/                   harness tests
```

Product repositories are made by the harness under `var/products/<product>/repo` (one commit per release, by
`trp2-harness[bot]`, naming its run, order and stage run). The two submitted ones were pushed to GitHub unchanged,
so their commit ids match `RELEASES.md`:

| Product | Scenario | Repository |
|---|---|---|
| `halden-trail-885e89` | Halden Trail (interim) | https://github.com/codehena/halden-trail-885e89 |
| `larkspur-pantry-910a75` | Larkspur Pantry (Friday) | https://github.com/codehena/larkspur-pantry-910a75 |

The harness itself: https://github.com/codehena/trp2-week2-delivery-harness

## Credit

- Written by Henok Husen with Claude Code (Anthropic) as an AI pair programmer; every part was reviewed, run
  and is explained in DESIGN.md. All code in `src/`, `templates/`, `scripts/` and `tests/` is ours.
- Reused libraries (not copied into the repo): the MCP Python SDK (`mcp`), `httpx`/`httpx2`, `starlette`,
  `uvicorn`, `pydantic`, `python-dotenv`, `pytest`, `pytest-asyncio`.
- The Factory contract, Relay, webhook format and the worlds are Sim Hours' (10 Academy); test fixtures in
  `templates/box_desk/tests/data/` are responses recorded from our own Larkspur run.
