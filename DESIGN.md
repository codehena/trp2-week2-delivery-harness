# Design

```
Sim Hours ──Relay (MCP long poll)──► front door ──► order worker ──► pipeline ──► ledger/ (one line per stage)
    ▲                                   │ describe · submit_order · order_status · deliver
    │                                   ▼
    └──── endpoint_reply ◄──── router (exactly once per request_id; answers by the item's deadline)
                                        │ live pointer per product
                                        ▼
                     app version N (own process, own port) ──► world MCP (app token)
```

## Front door

`src/harness/frontdoor/` serves the four Factory-contract tools over MCP. `describe` is static and fast (health
checks allow about 5 s). `submit_order` is idempotent on `order_id` (a new run reusing an order id is a new order)
and only queues the work; `order_status` reports the stage and release; `deliver` hands off to the router.
Transport is Relay (`relay.py`): two pollers long-poll `endpoint_inbox_next`, ack without waiting, and handle every
item in its own task so a slow delivery never blocks the next. Each item's `deadline_ms` (60 s after Sim Hours
*sends* it) becomes the router's reply-by time minus 12 s. Replies go out on a separate session and fall back to
the live session, then a fresh one-off session, if a reconnect closed the original. Webhooks (approval decisions,
refund settlements) arrive as Relay items and take the same path. Secrets are redacted in every log.

## Discovery and the mold

`src/harness/discovery/<template>.py` holds one playbook per app template. It asks each of the client's people a
fixed set of short, single-topic questions through `ask_person` (about 45; one topic per question because the
people repeat a stock answer otherwise) and logs every exchange to `conversations/<product>/<order>.jsonl`.
The mold model (Sonnet) turns the answers into named parameters, each with the question ids and a quote; a value
counts only if its quote appears in a cited answer, and patterns read numbers straight from the answers when the
model misses them ("EUR 300.00 or more" is stored as 29999 cents because the engine approves strictly above).
Every parameter the people did not state gets the playbook DEFAULT with its reason, and every playbook decision
carries a reason (`mold.json`: `params[*].source`, `decisions[*].reason`). The mold is policy as data: versions
with `effective_from`, so a change order is a new version, not new code.

## Stages, routing and why

| Stage | Routed to | Why |
|---|---|---|
| probe | world `list_tools` + `view` | the template is chosen from the published tools (box_desk for kitchen/subscription tools, refund_desk for returns) |
| discover | Sim Hours `ask_person` | the people hold the rules; no model needed to ask fixed questions |
| mold | Sonnet, quote-checked; patterns for numbers | judgement to map answers to parameters, but nothing unquoted is trusted |
| implement | template copy + mold → product repo commit | a tested template beats generated code under a 2-hour build clock |
| evaluate | `pytest` on the release folder | the gate; see below |
| deploy / release | supervisor, then `mark_build_complete` / `report_change_live` | blue-green |
| inside the app | Haiku reads tickets; code decides | cheap reading, deterministic money |

Routing changes and their measured effects are in RESULTS.md (generated from `ledger/routing.json` and the ledger).

## The apps

`templates/box_desk/` (Larkspur) and `templates/refund_desk/` (Halden) share one shape. `extract.py`: the model
only fills fixed fields from the customer's text, told it is data; a keyword reader beside it wins towards a person
(injury, legal threat, invoice, injected instructions); code then grounds the reading on the order (catalogue
names, unit counts from the customer's own words, a whole box only if the text says it never arrived).
`engine.py`: plain code, integer cents, never above `remaining`, cutoffs in the order's zone, approvals, remedy,
allergens, hand-offs; it returns steps with idempotency keys built from the business action and order
(`refund:{order}:{kind}:{items}`), never from `request_id`. `desk.py` stores the decision before acting, records
each side effect under its key, saves an approval id before anything else, and stops at once on refusals a retry
cannot fix (`exceeds_remaining`). A ticket keeps the policy version it was opened under.

## Where the checks live and how the builders are kept from them

The checks are `pytest` suites beside each template (`templates/*/tests/`) plus the harness tests (`tests/`).
The builder is not a model: `implement` copies the template and writes the mold, so nothing that writes product
code can read or edit a check. The gate runs the release folder's own tests while the new version starts; the
version takes traffic only if they pass (`evaluate` outcome in the ledger). If the code digest matches a release
that already passed, only the new policy is load-checked, which is what lets a change go live in seconds. The
limits of this (checks in the same repository, no planted-bug record) are in CLAIMS.md.

## Deployment and the traffic channel

`src/harness/deploy/supervisor.py` runs each version from its own release folder on its own port; versions of a product share
one data folder, so a ticket waiting on an approval under 1.0.0 is finished by 1.1.0. `src/harness/traffic/router.py` keeps
one live pointer per product: a repeated `request_id` returns the stored answer, a concurrent duplicate waits for
the in-flight one, every answer records `served_by_version`, and an answer not ready by the reply-by time goes out
as `deferred` while the work finishes in the background (the world is graded on its final state).

## How a change goes live

A `submit_order` of kind `change` is answered at once. The pipeline reads the change text (patterns decide; the
model gets 1.5 s), appends policy version n+1 with `effective_from` = the change's virtual time, commits it,
starts the new version (green) while the gate runs, waits for `/healthz`, switches the live pointer in one
assignment, lets the old version (blue) drain its in-flight deliveries, stops it, and calls `report_change_live`.
Traffic never stops: until the switch the old version serves; after it the new one does; tickets opened before
the change keep the old rules. Measured times are in RESULTS.md (about 8–15 s order to live on a healthy platform).
