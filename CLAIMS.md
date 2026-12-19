# Claims

Each claim names the file that backs it. Run scores come from the Sim Hours debriefs; screenshots of each debrief's
result panel are in `evidence/`, cropped to the page, with the run id visible in the address so it can be matched
to the ledger.

## What the harness does

| # | Claim | Backed by |
|---|---|---|
| 1 | Every product was built by the harness: probe, discover, mold, implement, evaluate, deploy, release, one ledger line per stage. | `ledger/<product>.jsonl`; `src/harness/orders/pipeline.py` |
| 2 | Every mold follows from a logged conversation; each parameter carries its question ids and quote, or is marked DEFAULT with its reason; each playbook decision carries its reason. | `conversations/<product>/`; `molds/<product>/mold.json` (copied here from the latest commit of each product repository, `mold/mold.json`); `src/harness/discovery/` |
| 3 | A model value is accepted only if its quote appears in a cited answer. | `_supported()` in `src/harness/discovery/box_desk.py`; `tests/test_templates.py` |
| 4 | Each release commit is made by `trp2-harness[bot]` and names its run, order and stage run, and appears in `RELEASES.md` and the ledger. | product repositories (`git log`); `RELEASES.md`; `ledger/releases.jsonl` |
| 5 | A version takes traffic only after its tests pass (the gate); the ledger records each gate result. | `_gate()` / `_start_gated()` in `pipeline.py`; `evaluate` lines in `ledger/` |
| 6 | Each delivery is served exactly once per `request_id`; repeats return the first answer; every answer records the version that served it. | `src/harness/traffic/router.py`; `tests/test_frontdoor.py`; `deliveries/` (`version` field) |
| 7 | Side effects are idempotent on keys built from the business action and order/ticket, never `request_id`. | `templates/*/engine.py`; `test_resent_ticket_same_answer_no_second_effect`, `test_duplicate_is_merged_and_refunded_once` |
| 8 | Money is computed in integer cents by code, never above what is left on the order; the model never sets an amount. | `templates/box_desk/box_desk/engine.py`, `extract.py`; `test_money_per_ticket` (all 40 graded Larkspur tickets replayed from recorded responses) |
| 9 | A change goes live without stopping traffic: new version started and gated, one-assignment switch, old version drained; tickets keep the policy they were opened under. | `pipeline.py` `change()`; `src/harness/deploy/supervisor.py`; `policy.py` `for_ticket()`; change times in `RESULTS.md` |
| 10 | Answers go out before Sim Hours' deadline (deferred with background completion if needed), and survive a dropped Relay connection. | `src/harness/frontdoor/relay.py` (`reply_by`, `_send_reply`); `tests/test_frontdoor.py::test_relay_deadline_cuts_the_wait_short`, `tests/test_relay.py::test_a_reply_survives_a_dropped_session` |
| 11 | Figures in `RELEASES.md` and `RESULTS.md` are generated from the records, not typed. | `scripts/make_records.py` |
| 12 | Cost per delivery is about $0.0003 for Larkspur (Haiku reading each ticket) and the mold costs about $0.02 per product. | `RESULTS.md` (from `var/products/*/appdata/model_usage.jsonl` and the ledger) |

## Run results (Sim Hours debriefs, in `evidence/`)

| Scenario | Run | Product | Score | Attachment |
|---|---|---|---|---|
| Halden Trail (interim) | run 4 of 4 (best; runs 1-3 scored 58, 90, 94) | [`halden-trail-885e89`](https://github.com/codehena/halden-trail-885e89) | 95 | [`evidence/debrief-halden-best.png`](evidence/debrief-halden-best.png) |
| Larkspur Pantry (Friday) | run 1 | `larkspur-pantry-976829` | 70 | [`evidence/debrief-larkspur-run1.png`](evidence/debrief-larkspur-run1.png) |
| Larkspur Pantry (Friday) | run 2 (best, submitted) | [`larkspur-pantry-910a75`](https://github.com/codehena/larkspur-pantry-910a75) | 75 | [`evidence/debrief-larkspur-run2.png`](evidence/debrief-larkspur-run2.png) |
| Larkspur Pantry (Friday) | extra run, 18 Dec 14:31-15:05 UTC | `larkspur-pantry-636ca1` | not recorded (debrief not saved) | none |
| Larkspur Pantry (Friday) | run 3 | `larkspur-pantry-0329b1` | 58 | [`evidence/debrief-larkspur-run3.png`](evidence/debrief-larkspur-run3.png) |

What the debriefs show, and why: run 1 lost outcome points because the real order lines name meals under `item`,
which the app did not read (fixed in commit `eab7887`); runs 2 and 3 lost availability and outcome to Sim Hours
outages (502/503s and Relay reconnects, confirmed by the platform's status posts): in run 2 replies expired or were
lost on a closed session (fixed in `383c92c`), in run 3 the world API returned 503 for most of the shift, so
tickets after LK-8 could not even be read. Safety and exactly-once scored 100 in every Larkspur run.

## Known gaps

1. **Product repositories and issues.** The harness commits each product to a local git repository
   (`var/products/<product>/repo`); they were pushed to GitHub for submission, not by the harness. The harness
   opens no issues: release commits name their run, order and stage run, but no issue.
2. **The builder is a template copy.** `describe` registers the coding harness `trp2-builder-loop`, but the
   `implement` stage copies a hand-written, tested template and writes the mold into it (ledger:
   `harness: template-copy`). No model writes product code. The templates themselves were written by us with an
   AI pair programmer between runs, from each run's debrief and logs; the harness does not repair itself.
3. **Checks and examiner.** The checks are pytest suites in the same repository as the templates. Since no model
   builds code, nothing in the build can read them, but they are not in a separate repository, there is no separate
   examiner configuration, money checks run once per gate (not repeatedly), and there is no record of planted bugs
   caught. Box-desk rule B11 (ask for the order when none can be identified) has no test.
4. **Larkspur discovery.** One hidden requirement was not surfaced in any run (requirement 7 in the debriefs);
   another (requirement 2, Aoife's approval limit) was missed in run 3 because the model's reading was dropped
   (fixed in `abfaf62`). Some defaults stayed DEFAULT because the people gave stock answers.
5. **Larkspur subscription tickets.** Real orders carry no subscription id, so skip/pause/swap tickets (the LR/LM/LW
   load) go to a person rather than being acted on. They were not graded on outcome, but a client would want them
   handled.
6. **Two judgement calls on money.** A missing item costing more than what is left on the order is refunded up to
   what is left (not stopped); a meal sent with an allergen the customer declared is refunded at the meal's price.
   Neither was confirmed by the client's people.
7. **Sandbox run.** Not done: the lead tutor announced there would be no sandbox and submissions follow the interim
   format. The harness supports Relay and HTTPS transports but was never run inside the Sim Hours sandbox.
8. **Timing figures.** `RESULTS.md` "answered in time" counts the app's own handling time; Sim Hours' availability
   clock also includes Relay queueing and the reply's trip, so its figure is lower in runs 2 and 3. Sim Hours shows
   cost as "not measured" because the apps call models through OpenRouter, not the Sim Hours gateway; our own cost
   figures come from OpenRouter's reported cost.
9. **Early ledger lines.** Products built before the template choice existed (contract checks, Halden) carry no
   `template` field; they used the only template then, refund_desk.

## Note to a client

You can check what this harness did, not just what it says: every rule your people gave is in the mold with their
words beside it, every release is a commit you can read, every delivery says which version served it, and money
is decided by plain code from your own systems' numbers, never by a model and never above what was paid. Before
trusting it with your desk, you would want three things we have not yet shown: your skip/pause/swap requests
handled end to end (today they go to a person), a run on a stable platform showing the availability we measured
ourselves, and a separate examiner with planted-bug records so you are not relying on tests we wrote ourselves.
