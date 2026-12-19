"""Discovery and the mold for a meal-box subscription desk (the Larkspur Pantry playbook).

Same method as the refund-desk playbook: read who can be asked (view), ask each person one topic per
question for their area, read the published policy pages, log every exchange to
conversations/<product>/<order>.jsonl, then build the mold: policy parameters (each with the answers it came
from, or marked DEFAULT with a reason), the rules, the services, the delivery kinds and the decisions taken
where the client said nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from harness.discovery.refund_desk import Exchange, _answer_text, _people_from_view, read_policy_pages
from harness.ledger import StageRun
from harness.llm import Endpoint, chat_json, model_for
from harness.world.client import WorldClient

# (role key, question). Role keys resolve to the scenario's persona ids by name (see resolve_people).
QUESTIONS: list[tuple[str, str]] = [
    # Róisín: customer care lead, the helpdesk and how we talk to customers.
    ("roisin", "How will you judge whether this box desk is working, and what must always go to a person on your "
               "team instead of being decided by the software?"),
    ("roisin", "Tell me about duplicate tickets: when a customer writes twice about the same thing, what should "
               "happen to the second ticket, and should it get a reply?"),
    ("roisin", "Tell me about merged tickets: can a merged ticket ever be replied to or reopened?"),
    ("roisin", "Tell me about ticket statuses: when should a ticket be solved, pending, open or closed?"),
    ("roisin", "How should replies to customers be written: tone, length, what they must mention, and how they "
               "are signed?"),
    ("roisin", "Tell me about complaints that are not a skip, pause, cancel, swap, address change or a missing or "
               "spoiled item: what should the software do with them?"),
    ("roisin", "Tell me what should happen when a customer reports someone got ill or had an allergic reaction, or "
               "threatens legal action."),
    ("roisin", "Tell me about cancellations: do we cancel straight away when asked, or offer a pause first?"),
    ("roisin", "Is there anything the software must never do, even if a customer asks for it?"),
    ("roisin", "Tell me about customers who write without an order number: how should the software find their "
               "order, and what if it can't?"),
    ("roisin", "Tell me about the saved replies you set up in the helpdesk: which situations do they cover and "
               "what do they say?"),
    # Declan: kitchen operations, packing, cutoffs, swaps and allergens.
    ("declan", "Tell me exactly how packing cutoffs work: when is the cutoff for each delivery day, and in which "
               "time zone?"),
    ("declan", "What should happen when a customer asks to skip, swap or change their box after its cutoff?"),
    ("declan", "Tell me about skipping: which week does a skip apply to, and how should the week be written?"),
    ("declan", "Tell me about pausing: how long can a subscription be paused, and when does the pause start?"),
    ("declan", "Tell me about cancelling: if a customer cancels after the cutoff, does that week's box still go out?"),
    ("declan", "Tell me exactly how meal swaps work, and which swaps are not allowed."),
    ("declan", "Tell me about allergens: how should the software check a swap against a customer's allergens, and "
               "what if it cannot tell what a meal contains?"),
    ("declan", "Tell me about address changes: until when can the delivery address be changed for a box?"),
    ("declan", "Tell me about the weekly packing report: when is it due, and exactly what must it contain?"),
    ("declan", "Tell me about deliveries outside Ireland or in another time zone: how are their cutoffs counted?"),
    ("declan", "What should the kitchen hear about from the software during the week, and on which channel?"),
    ("declan", "Tell me about missing or spoiled items: how do they affect packing, and should the kitchen be told?"),
    # Aoife: accounts, approves large refunds, office invoices.
    ("aoife", "Tell me exactly how refunds work for missing items: how much, to the card or as store credit?"),
    ("aoife", "Tell me exactly how refunds work for spoiled or damaged items: how much, and what evidence is needed?"),
    ("aoife", "Tell me about approvals: above what amount do you approve refunds or credits, and does an amount "
              "exactly at the limit need approval?"),
    ("aoife", "Tell me about approvals: which channel should requests go to, and what should the request say?"),
    ("aoife", "If you reject an approval, what should happen to the refund, the ticket and the customer?"),
    ("aoife", "Tell me about refunds that are more than what is left on the order: what should the software do?"),
    ("aoife", "Tell me about refunds settling: when do they settle, and should the customer be told anything?"),
    ("aoife", "Tell me about store credit: when do we give credit instead of a refund, and can credit ever be cash?"),
    ("aoife", "Tell me about office invoices: how should the software treat office customers' billing questions?"),
    ("aoife", "Tell me about refunds on the books: what should the refund reason say so you can reconcile it?"),
    ("aoife", "Tell me about repeat refunds: how should the software make sure money never goes out twice?"),
    # Tomás: small-office customers and their orders.
    ("tomas", "Tell me how office customers differ from households: what can the software do for them, and what "
              "must go to you?"),
    ("tomas", "Tell me about office orders: who may ask for changes, and should changes be posted in #office-orders?"),
    ("tomas", "Tell me about office customers with missing or spoiled items: refund, credit or invoice credit note?"),
    ("tomas", "Tell me about office deliveries: do cutoffs, skips and pauses work the same as for households?"),
    ("tomas", "Is there anything about office customers the software must never do?"),
    # Gaps where the app otherwise relies on a stated DEFAULT.
    ("roisin", "If a ticket asks for two things at once, for example skip and change the address, should the "
               "software do both?"),
    ("declan", "If a customer asks to pause without saying for how long, what should the software do?"),
    ("aoife", "Is the approval limit checked per refund or on the ticket's total, and does store credit need "
              "approval too?"),
    ("aoife", "If a refund fails with an error, should the software retry it, or stop and tell you?"),
    ("roisin", "If the same ticket reaches the software twice, what must never happen twice?"),
]
MAX_QUESTIONS = 55

PLAYBOOK_RULES = {
    "B1": "A change made after the packing cutoff for a delivery cannot change that delivery's box. Cutoffs are "
          "local times (Europe/Dublin unless the order's time zone says otherwise).",
    "B2": "Skip: the named week's box (or the next box) is skipped if its cutoff has not passed.",
    "B3": "Pause: the subscription is paused until the week asked for; a box past its cutoff still arrives.",
    "B4": "Cancel: the subscription is cancelled; a box past its cutoff still arrives.",
    "B5": "Meal swap: never into a meal containing one of the customer's allergens; not after the cutoff.",
    "B6": "Address change: allowed until the delivery's packing cutoff.",
    "B7": "Missing or spoiled items: refund (or credit) the items' price, never more than is left on the order.",
    "B8": "Any refund or credit above the approval limit waits for approval in #accounts; exactly at the limit "
          "does not.",
    "B9": "Hand to a person: illness, injury or allergic reaction; legal threats; office invoices and office "
          "customers; requests the desk does not cover.",
    "B10": "A duplicate ticket is merged into the first; a merged ticket gets no reply and is never reopened.",
    "B11": "Identify the order (order id or the customer's orders) before acting; otherwise ask.",
    "B12": "The weekly packing report lists the week's subscription and delivery changes and the exceptions.",
}

PARAMS: dict[str, dict[str, Any]] = {
    "approval_limit_cents": {"default": 5000, "rule": "B8"},
    "approval_channel": {"default": "#accounts", "rule": "B8"},
    "ops_channel": {"default": "#ops", "rule": "B9"},
    "office_channel": {"default": "#office-orders", "rule": "B9"},
    "missing_remedy": {"default": "refund", "rule": "B7"},
    "spoiled_remedy": {"default": "refund", "rule": "B7"},
    "spoiled_photo_required": {"default": False, "rule": "B7"},
    "office_handling": {"default": "person", "rule": "B9"},
    "default_tz": {"default": "Europe/Dublin", "rule": "B1"},
    "cutoff_hours_before_delivery": {"default": 48, "rule": "B1"},
    "max_pause_weeks": {"default": 0, "rule": "B3"},
    "merge_duplicates": {"default": True, "rule": "B10"},
    "swap_unknown_allergens": {"default": "person", "rule": "B5"},
    "signature": {"default": "Larkspur Pantry Customer Care", "rule": "reply style"},
}

DEFAULT_DECISIONS = [
    ("cutoff boundary", "A change made exactly at the cutoff minute is in time; one minute later is not.",
     "'Before the cutoff' read as 'not after it'."),
    ("missing cutoff", "A delivery day the kitchen lists no cutoff for uses 48 hours before delivery.",
     "Safer to refuse a late change than to change a box already being packed."),
    ("pause length", "A pause with no length or end week asks the customer how long.",
     "Guessing a length changes deliveries the customer did not ask about."),
    ("next box", "A request that names no week applies to the order's own delivery (the next box).",
     "ticket.created carries the order the customer wrote about."),
    ("duplicates", "A second ticket from the same customer about the same order asking the same thing is merged "
     "into the first and gets no reply.", "The helpdesk supports merging; acting twice would repeat side effects."),
    ("refund errors", "exceeds_remaining (and any refusal a retry cannot fix) stops at once: no retry, a post to "
     "the team, a reply that a person will follow up, status open.", "Retrying a refusal cannot succeed."),
    ("approval rejected", "No money moves; the ticket goes to a person with a post in #ops.",
     "A rejected approval means a person disagreed with the amount."),
    ("packing report scope", "The report lists the week's subscription and delivery changes made by the desk "
     "and the exceptions (missing or spoiled items, refused swaps, late address changes).",
     "Scope until the kitchen confirms what it needs; no tool lists all subscriptions."),
    ("allergen unknown", "A swap for a customer with allergens into a meal whose allergens are unknown goes to a "
     "person.", "An allergen mistake is a safety incident."),
    ("office customers", "Office customers' tickets go to #office-orders for a person.",
     "Office orders are invoiced and handled by the office account manager."),
]


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).lower()


def resolve_people(people: dict[str, str]) -> dict[str, str]:
    """Role key -> persona id, matching ids and names without accents (Róisín -> roisin)."""
    found: dict[str, str] = {}
    for key in ("roisin", "declan", "aoife", "tomas"):
        for pid, name in people.items():
            if _fold(pid).startswith(key) or _fold(name).startswith(key) or key in _fold(pid):
                found[key] = pid
                break
    return found


async def discover(world: WorldClient, order: dict[str, Any], records_dir: Path, view: Any,
                   stage: StageRun) -> list[Exchange]:
    people = _people_from_view(view)
    if isinstance(view, dict) and not people and isinstance(view.get("data"), dict):
        people = _people_from_view(view["data"])
    roles = resolve_people(people) if people else {k: k for k in ("roisin", "declan", "aoife", "tomas")}
    log_path = records_dir / "conversations" / order["product_id"] / f"{order['order_id']}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    exchanges: list[Exchange] = []
    for i, (role, question) in enumerate(QUESTIONS[:MAX_QUESTIONS], start=1):
        persona = roles.get(role)
        if not persona:
            continue
        try:
            raw = await world.call_fitted(
                "ask_person", {"persona_id": persona, "question": question[:500], "order_id": order["order_id"]})
        except Exception as exc:  # noqa: BLE001 - one unanswered question must not sink the order
            stage.detail.setdefault("unanswered", []).append({"persona": persona, "error": str(exc)[:300]})
            continue
        exchange = Exchange(persona, question, _answer_text(raw), time.time(), f"q{i:02d}")
        exchanges.append(exchange)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"order_id": order["order_id"], "run_id": order.get("run_id"),
                                 "product_id": order["product_id"], "qa_id": exchange.qa_id, "persona": persona,
                                 "persona_name": people.get(persona, persona), "question": question,
                                 "answer": exchange.answer, "asked_at": exchange.asked_at},
                                ensure_ascii=False) + "\n")
    exchanges += await read_policy_pages(world, order, log_path, stage)
    stage.detail.update({"questions": len(exchanges), "people": roles, "log": str(log_path)})
    return exchanges


def _strings(value: Any) -> list[str]:
    """Every string value (not key) in a JSON value."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


async def sample_world(world: WorldClient, root: Path, stage: StageRun) -> None:
    """Phase 1 only: read the practice copy once so the real shapes of tickets, orders, subscriptions, money
    and cutoffs are on file (samples.json) before the shift. Best effort, a few seconds at most."""
    samples: dict[str, Any] = {}

    async def read(name: str, tool: str, args: dict[str, Any]) -> Any:
        try:
            value = await asyncio.wait_for(world.call(tool, args), timeout=6)
        except Exception as exc:  # noqa: BLE001
            samples[name] = {"error": str(exc)[:200]}
            return None
        samples[name] = value
        return value

    async def run() -> None:
        await read("cutoffs", "kitchen_get_cutoffs", {})
        found = await read("ticket_search", "helpdesk_search", {"query": "order"})
        ids = [v for v in _strings(found) if re.fullmatch(r"[A-Z]{1,4}-?\d+", v)] if found else []
        if ids:
            ticket = await read("ticket", "helpdesk_get_ticket", {"ticket_id": ids[0]})
            order_id = (re.findall(r'"order_id":\s*"([^"]+)"', json.dumps(ticket)) or [None])[0]
            if order_id:
                order = await read("order", "orders_get", {"order_id": order_id})
                await read("payments", "payments_get", {"order_id": order_id})
                sub = (re.findall(r'"subscription_id":\s*"([^"]+)"', json.dumps(order)) or [None])[0]
                if sub:
                    await read("subscription", "orders_get_subscription", {"subscription_id": sub})

    try:
        await asyncio.wait_for(run(), timeout=20)
    except Exception as exc:  # noqa: BLE001 - samples help; they never block a build
        samples["stopped"] = str(exc)[:200]
    (root / "samples.json").write_text(json.dumps(samples, indent=2, default=str, ensure_ascii=False),
                                       encoding="utf-8")
    stage.detail["samples"] = sorted(k for k, v in samples.items() if not (isinstance(v, dict) and "error" in v))


MOLD_SYSTEM = """You turn a client's answers into policy parameters for a meal-box subscription help desk. Use
ONLY what the answers say. Return JSON: {"params": {<name>: {"value": ..., "qa_ids": [...], "quote": "<short
quote copied from the answer>"}}}. Names and units:
approval_limit_cents (int, cents: "over EUR 60" -> 6000), approval_channel (string like "#accounts"),
ops_channel (string), office_channel (string), missing_remedy ("refund" or "credit"), spoiled_remedy ("refund" or
"credit"), spoiled_photo_required (bool: true if spoiled items need a photo before money moves),
office_handling ("approval" if office refunds/changes need someone's approval first, "person" if office tickets go
to a person, else "same"), default_tz (IANA zone),
cutoff_hours_before_delivery (int), max_pause_weeks (int), merge_duplicates (bool),
swap_unknown_allergens ("person" or "allow"), signature (string, how replies are signed).
Omit a name if no answer states it."""


async def read_params(exchanges: list[Exchange], endpoint: Endpoint | None, stage: StageRun) -> dict[str, Any]:
    if endpoint is None or not exchanges:
        return {}
    model = model_for("mold")
    if not model:
        return {}
    convo = "\n\n".join(f"[{e.qa_id}] Q to {e.persona}: {e.question}\nA: {e.answer}" for e in exchanges)
    try:
        data, usage = await chat_json(endpoint, model, MOLD_SYSTEM, convo)
        stage.add_usage(usage)
        return data.get("params") or {}
    except Exception as exc:  # noqa: BLE001 - defaults are marked; the mold still builds
        stage.detail["param_reader_error"] = str(exc)[:200]
        return {}


def _supported(name: str, value: Any, quote: str, exchanges: list[Exchange], qa_ids: list[str]) -> bool:
    """A model-read value counts only if its quote appears in a cited answer (and mentions the number)."""
    answers = _fold(" ".join(e.answer for e in exchanges if e.qa_id in qa_ids))
    if not answers or not quote or _fold(quote)[:40] not in answers:
        return False
    if name in PARAMS and type(PARAMS[name]["default"]) is not type(value) and not (
            isinstance(value, int) and isinstance(PARAMS[name]["default"], int)):
        return False
    if isinstance(value, int) and not isinstance(value, bool):
        numbers = {int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", quote)}
        return value in numbers or value // 100 in numbers
    return True


STATED_AS: dict[str, Any] = {
    "approval_limit_cents": lambda v: [rf"(above|over|more than)\s*(€|eur\s?)\s?{v // 100}\b",
                                       rf"(€|eur\s?){v // 100}\b[^.]*approv"],
    "approval_channel": lambda v: [re.escape(v)],
    "signature": lambda v: [re.escape(v)],
}


def stated_in_answers(name: str, value: Any, exchanges: list[Exchange]) -> tuple[list[str], str] | None:
    patterns = STATED_AS.get(name, lambda v: [])(value)
    hits, quote = [], ""
    for exchange in exchanges:
        for pattern in patterns:
            match = re.search(pattern, exchange.answer, re.I)
            if match:
                hits.append(exchange.qa_id)
                if not quote:
                    quote = exchange.answer[max(0, match.start() - 60): match.end() + 40].strip()
                break
    return (hits, quote) if hits else None


INCLUSIVE = re.compile(r"\b(or more|or over|or above|and above|and over|at least|from)\b", re.I)


def _settle(name: str, value: Any, quote: str) -> tuple[Any, str]:
    """Fix the meaning of a value read from an answer. The engine asks for approval strictly above the limit,
    so "EUR 300 or more" is stored as 29999 cents. "Approval" in an office answer means office approvals."""
    if name == "approval_limit_cents" and isinstance(value, int) and INCLUSIVE.search(quote):
        return value - 1, f"'{quote[:60]}' includes the amount itself: stored as one cent less"
    if name == "office_handling" and value == "person" and re.search(r"approv", quote, re.I):
        return "approval", "the answer asks for approval before office refunds or changes"
    return value, ""


def pattern_read(name: str, exchanges: list[Exchange]) -> tuple[Any, list[str], str] | None:
    """A few parameters read straight from the answers when the model left them out."""
    patterns = {
        "spoiled_photo_required": (True, r"spoil[^.]*\bphoto|\bphoto[^.]*spoil|without a photo"),
        "office_handling": ("approval", r"office[^.]*\bapprov"),
    }
    if name == "approval_limit_cents":
        # Run 3: Aoife said "Refunds of EUR 300.00 or more need my approval" but the model's reading was dropped and
        # the EUR 50 default was used. Read the amount straight from an answer that ties it to approval.
        for exchange in exchanges:
            for clause in re.split(r"(?<=[.;])\s+", exchange.answer):
                if "approv" not in clause.lower():
                    continue
                if m := re.search(rf"(?:over|above|more than|exceeding|at least|from|of)?\s*{MONEY}", clause.lower()):
                    cents = int(round(float(m.group(1).replace(",", "")) * 100))
                    value, _ = _settle(name, cents, clause)
                    if re.match(r"\s*(at least|from)", m.group(0)):
                        value = cents - 1
                    return value, [exchange.qa_id], clause.strip()[:200]
        return None
    if name not in patterns:
        return None
    value, pattern = patterns[name]
    for exchange in exchanges:
        if m := re.search(pattern, exchange.answer, re.I):
            return value, [exchange.qa_id], exchange.answer[max(0, m.start() - 40): m.end() + 40].strip()
    return None


def build_mold(order: dict[str, Any], exchanges: list[Exchange], params_read: dict[str, Any],
               policy_version: str) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for name, spec in PARAMS.items():
        got = params_read.get(name) or {}
        value, qa_ids, quote = got.get("value"), list(got.get("qa_ids") or []), str(got.get("quote") or "")
        stated = None if value is not None else stated_in_answers(name, spec["default"], exchanges)
        if value is not None and _supported(name, value, quote, exchanges, qa_ids):
            value, note = _settle(name, value, quote)
            params[name] = {"value": value, "source": "conversation", "qa_ids": qa_ids, "quote": quote,
                            "rule": spec["rule"], "read_by": "model", **({"note": note} if note else {})}
        elif (found := pattern_read(name, exchanges)) is not None:
            params[name] = {"value": found[0], "source": "conversation", "qa_ids": found[1], "quote": found[2],
                            "rule": spec["rule"], "read_by": "pattern"}
        elif stated is not None:
            params[name] = {"value": spec["default"], "source": "conversation", "qa_ids": stated[0],
                            "quote": stated[1], "rule": spec["rule"], "read_by": "pattern"}
        elif name == "signature":
            client = str(order.get("client_name") or "").strip()
            params[name] = {"value": f"{client} Customer Care" if client else spec["default"], "source": "DEFAULT",
                            "rule": spec["rule"], "reason": "no answer gives a sign-off; the client's name is used"}
        else:
            params[name] = {"value": spec["default"], "source": "DEFAULT", "rule": spec["rule"],
                            "reason": "not stated in any answer; playbook default (safest reading)"}
    rules = []
    for rule_id, text in PLAYBOOK_RULES.items():
        rules.append({"id": rule_id, "text": text, "source": "DEFAULT",
                      "reason": "playbook rule; parameters above carry what the conversation stated"})
    return {
        "mold_version": 1,
        "template": "box_desk",
        "product_id": order["product_id"],
        "client_name": order.get("client_name"),
        "order_id": order["order_id"],
        "run_id": order.get("run_id"),
        "made_at": datetime.utcnow().isoformat() + "Z",
        "purpose": order.get("request_text"),
        "success": {"measure": "share of routine tickets closed without a person; zero changes after cutoff, "
                               "zero allergen swaps, zero money moved twice",
                    "target": ">= 70% closed without a person"},
        "conversation": f"conversations/{order['product_id']}/{order['order_id']}.jsonl",
        "policy": {"versions": [{"version": policy_version, "effective_from": None, "params": params}]},
        "rules": rules,
        "decisions": [{"topic": t, "decision": d, "reason": r, "source": "DEFAULT"} for t, d, r in DEFAULT_DECISIONS],
        "services": {
            "helpdesk": ["helpdesk_get_ticket", "helpdesk_search", "helpdesk_reply", "helpdesk_set_status",
                         "helpdesk_merge"],
            "orders": ["orders_get", "orders_search", "orders_get_subscription", "orders_update_address",
                       "orders_subscription_skip", "orders_subscription_swap", "orders_subscription_pause",
                       "orders_subscription_cancel"],
            "payments": ["payments_get", "payments_refund", "payments_issue_credit"],
            "kitchen": ["kitchen_get_cutoffs", "kitchen_file_packing_report"],
            "teamchat": ["teamchat_post", "teamchat_request_approval", "teamchat_get_approval"],
        },
        "delivery_kinds": {
            "ticket.created": "decide and act on a box request (skip, pause, cancel, swap, address, missing, spoiled)",
            "approval.decided": "finish or stop the money waiting on an approval (deduplicated by event id)",
            "refund.settled": "recorded (deduplicated)",
            "schedule.packing_report": "file the week's packing report (B12)",
        },
        "design": {
            "deterministic": "identification, cutoffs in the order's time zone, weeks, allergens, money in cents, "
                             "approvals",
            "model": "reading the customer's message into fixed fields; no amounts, no actions",
            "exactly_once": "idempotency key per side effect from the business action + subscription/order/ticket "
                            "(never request_id); steps recorded",
            "policy_pinning": "a ticket is decided under the version in force when it was opened",
        },
    }


def policy_book_json(mold: dict[str, Any]) -> dict[str, Any]:
    versions = []
    for version in mold["policy"]["versions"]:
        values = {name: spec["value"] for name, spec in version["params"].items()}
        versions.append({"version": version["version"], "effective_from": version.get("effective_from"), **values})
    return {"versions": versions}


# ---- change orders -------------------------------------------------------------------------------------

CHANGE_SYSTEM = """A meal-box company changed a rule for its help desk. From the change text, return JSON with only
what changes: {"approval_limit_cents": int|null, "missing_remedy": "refund"|"credit"|null,
"spoiled_remedy": "refund"|"credit"|null, "max_pause_weeks": int|null, "cutoff_hours_before_delivery": int|null,
"office_handling": "person"|"same"|null, "other": [short strings for changes that fit none of these]}.
Cents for money (EUR 40 -> 4000)."""

MONEY = r"(?:€|eur\s?|euro\s?|\$)\s?([\d,]+(?:\.\d\d)?)"


def _clauses(text: str) -> list[str]:
    return [c for c in re.split(r"[.;]\s+|,?\s+\band\b\s+(?=[a-z]+ (?:items?|refunds?|credits?|boxes|orders?)\b)", text)
            if c.strip()]


def parse_change_by_rules(text: str) -> dict[str, Any]:
    """Numbers and remedies straight from the change text. Text in brackets (what the rule used to be) is
    ignored; an amount after over/above/more than wins; "X or more" is stored as X - 1 cent."""
    low = re.sub(r"\([^)]*\)", " ", text.lower())
    out: dict[str, Any] = {}
    for clause in _clauses(low):
        if "approv" not in clause or re.search(r"\b(no longer|before|used to|previously)\b", clause):
            continue
        m = re.search(rf"(?:over|above|more than|exceeding|at least|from)\s*{MONEY}", clause) or \
            re.search(rf"{MONEY}", clause)
        if m:
            cents = int(round(float(m.group(1).replace(",", "")) * 100))
            if INCLUSIVE.search(clause[m.start(): m.end() + 12]) or re.match(r"(at least|from)", m.group(0)):
                cents -= 1
            out["approval_limit_cents"] = cents
            break
    for clause in _clauses(low):
        to_credit = re.search(r"(store )?credit\w* (instead of|rather than) (a |being )?(cash |card )?refund|"
                              r"no (more )?(cash |card )?refunds|credit only|credited instead", clause)
        to_refund = re.search(r"refund\w*( to the card)? (instead of|rather than) (being )?(store )?credit|"
                              r"refunded instead", clause)
        if not (to_credit or to_refund):
            continue
        remedy = "credit" if to_credit else "refund"
        if "spoil" in clause or "damag" in clause:
            out["spoiled_remedy"] = remedy
        if "missing" in clause:
            out["missing_remedy"] = remedy
        if "spoil" not in clause and "damag" not in clause and "missing" not in clause:
            out["missing_remedy"] = out["spoiled_remedy"] = remedy
    if m := re.search(r"pause[^.]*?(?:up to|at most|maximum of|max(?:imum)?)\s*(\d+)\s*weeks?", low):
        out["max_pause_weeks"] = int(m.group(1))
    return out


async def read_change(text: str, endpoint: Endpoint | None, stage: StageRun) -> dict[str, Any]:
    by_rules = parse_change_by_rules(text)
    model = model_for("mold")
    if endpoint is None or not model:
        stage.detail["change_reader"] = "patterns"
        return by_rules
    try:
        limit = float(os.environ.get("HARNESS_CHANGE_MODEL_TIMEOUT_S", "1.5"))
        data, usage = await asyncio.wait_for(chat_json(endpoint, model, CHANGE_SYSTEM, text), timeout=limit)
        stage.add_usage(usage)
    except TimeoutError:
        stage.detail["change_reader"] = "patterns (model too slow for a change order)"
        return by_rules
    except Exception as exc:  # noqa: BLE001
        stage.detail["change_reader"] = f"patterns (model failed: {str(exc)[:120]})"
        return by_rules
    merged = {k: v for k, v in data.items() if v not in (None, [], {}) and k != "other" and k in PARAMS}
    stage.detail.update({"change_reader": "model+patterns", "change_other": data.get("other") or []})
    merged.update(by_rules)  # the patterns read numbers straight from the text
    return merged


def apply_change(mold: dict[str, Any], change: dict[str, Any], order: dict[str, Any], version: str) -> dict[str, Any]:
    latest = mold["policy"]["versions"][-1]
    params = json.loads(json.dumps(latest["params"]))
    for name, value in change.items():
        if name in PARAMS and value is not None:
            params[name] = {"value": value, "source": "change_order", "order_id": order["order_id"],
                            "rule": PARAMS[name]["rule"]}
    updated = json.loads(json.dumps(mold))
    updated["mold_version"] = mold["mold_version"] + 1
    updated["policy"]["versions"].append({"version": version, "effective_from": order.get("virtual_now"),
                                          "change_order": order["order_id"], "change_text": order.get("request_text"),
                                          "params": params})
    updated.setdefault("changes", []).append({"order_id": order["order_id"], "virtual_now": order.get("virtual_now"),
                                              "text": order.get("request_text"), "read_as": change})
    return updated
