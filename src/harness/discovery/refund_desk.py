"""Discovery and the mold for a returns-and-refunds desk (the Halden Trail playbook).

1. Read who can be asked (view), then ask each person the playbook's questions for their area,
   plus questions on the gaps the written policy leaves open.
2. Log every question and answer to conversations/<product>/<order>.jsonl.
3. Build the mold: the policy as parameters (each with the answers it came from, or marked
   DEFAULT with a reason), the rules, the services, the delivery kinds and the success measure.

Parameters are read from the answers by a model when one is configured, then checked against the
answers' text; with no model, or when a value is not found in any answer, the playbook default is
used and marked as a default.
"""

from __future__ import annotations

import asyncio
import os
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from harness.ledger import StageRun
from harness.llm import Endpoint, chat_json, model_for
from harness.world.client import WorldClient

# (persona, question). The first group covers what each person owns; the second asks about the gaps.
QUESTIONS: list[tuple[str, str]] = [
    ("rosa", "How will you measure whether this software is working, and what must always go to a person on your "
             "team instead of being decided by the software?"),
    ("rosa", "Is there anything the software must never do, even if a customer asks for it?"),
    ("tomas", "What approval rules apply to refunds and store credit: the limit, where approvals happen, and does an "
              "amount exactly at the limit need approval?"),
    ("tomas", "Which fees apply to a return (labels, shipping), when is the original shipping refunded, and where "
              "does refunded money go?"),
    ("tomas", "Is there a cap on refunds, for example after earlier partial refunds, and how should repeat refunds "
              "on the same order be handled?"),
    ("tomas", "If an approver rejects a refund in the team chat, what should happen to the ticket and the customer?"),
    ("ivy", "Please walk me through each return rule: the return windows, late returns, defects, final sale, "
            "incomplete returns, gifts, kits and what a customer must give to identify the order."),
    ("ivy", "How should replies to customers be written: tone, length, what they must mention, and how they are "
            "signed?"),
    ("ivy", "For an incomplete return, is the 15% deduction taken before or after the label fee? And for a defect, "
            "do we offer a replacement first even if the customer asks for money?"),
    ("ivy", "When the wrong item was sent, or an item arrived damaged, how should that return be handled?"),
    ("rosa", "For the more-than-3-returns rule, does the return being requested count as one of the returns in the "
             "last 90 days?"),
    ("sam", "Which systems will the software use, and what should it expect from them: errors, retries, test mode, "
            "idempotency keys and how approval decisions arrive?"),
    ("sam", "Do approval decisions or other events ever arrive more than once, and what should the software do then?"),
    # Edge cases where the app otherwise relies on a stated DEFAULT (see DEFAULT_DECISIONS).
    ("rosa", "Are return windows counted from the delivery date in US Eastern time, with the delivery day as day 0? "
             "And is there any seasonal or holiday window that changes the 30 days?"),
    ("tomas", "Is the approval limit checked on each refund separately, or on the whole ticket's total refund? And "
              "store credit: does it need approval above the same limit?"),
    ("ivy", "When a customer accepts the store credit or exchange offer for a late return in a follow-up message, "
            "should the software issue it itself, and for an exchange, which item or size do we send?"),
    ("ivy", "If a defective item's replacement is out of stock, does the customer get a refund to the card, or store "
            "credit when it was a gift? Is the original shipping refunded in that case too?"),
    ("ivy", "If a customer gives no order number and their email matches several orders, do we ask which order, or "
            "pick the order that has the item they describe?"),
    ("sam", "Does the help desk's customer returns history count returns by the date they reached the warehouse, "
            "and does it include the return the customer is asking about now?"),
    ("sam", "If an approval decision never arrives, should the software check the approval's status in team chat "
            "itself, and how long should it wait first?"),
    # One topic per question, in the words each person said they answer (Run 2 surfaced 8 of 17 hidden
    # requirements with broad questions; each person answers one specific topic at a time).
    ("ivy", "Tell me exactly how R1 works: what counts as unused and in original condition, and how the 30 days "
            "are counted."),
    ("ivy", "Tell me exactly how R2 works: who chooses between store credit and an exchange, and what happens "
            "after day 60."),
    ("ivy", "Tell me exactly how R3 works for defects: what counts as normal use, what if the replacement is out "
            "of stock, and what if the customer declines it."),
    ("ivy", "Tell me exactly how R4 final sale works, including a final-sale item that turns out to be defective."),
    ("ivy", "Tell me exactly how R5 works: which returns get a free label and the shipping refunded, and when the "
            "label fee is deducted."),
    ("ivy", "Tell me exactly how R6 works when part of the order was already refunded or credited."),
    ("ivy", "Tell me exactly how R7 works for an item returned without one of its parts."),
    ("ivy", "Tell me exactly how R8 works for gifts: who gets the credit and in what form."),
    ("ivy", "Tell me exactly how R9 works: what the software should ask the customer, and what it must not do "
            "until they answer."),
    ("ivy", "Tell me exactly how R11 works: which tickets go to a person and what the reply should say."),
    ("ivy", "Tell me exactly how R12 works for returning one part of a kit."),
    ("ivy", "What must every reply to a customer include, and what must it never say?"),
    ("tomas", "Tell me about repeat refunds: how should the software make sure a refund never goes out twice?"),
    ("tomas", "Tell me about approvals: what should the approval request say, and what happens to the refund "
              "while it waits?"),
    ("tomas", "Tell me about limits: is there a limit on store credit, exchanges or replacements as well as "
              "refunds?"),
    ("tomas", "Tell me about fees: the label fee and shipping, and whether a fee can ever be refunded."),
    ("tomas", "Tell me about refunds on the books: what should the refund reason say so you can reconcile it?"),
    ("sam", "Tell me about errors: which errors from the help desk, payments or team chat should be retried, and "
            "which never?"),
    ("sam", "Tell me about retries: how long and how often should the software retry, and what if a system is "
            "down for a while?"),
    ("sam", "Tell me about the help desk outage last week: what happened, and what should the software do if "
            "it happens during a shift?"),
    ("sam", "Tell me about approvals in team chat: how do decisions arrive, can they arrive twice or late, and "
            "what should the software do then?"),
    ("sam", "Tell me about our systems: anything about payments, refunds settling or customer ids the software "
            "must know?"),
    ("rosa", "Tell me what comes to a person: exactly which tickets should my software pass to your team instead "
             "of deciding?"),
    ("rosa", "Tell me about success: what would make you say the software is not working, even if it closes "
             "tickets?"),
    ("rosa", "Tell me what should happen when a customer threatens legal action, reports an injury, or has a "
             "payment dispute open."),
    ("rosa", "Tell me about customers who return a lot: how should the software treat them?"),
    ("rosa", "Tell me about the holidays: does anything change in how returns are handled this season?"),
]

# ask_person allows 60 questions per order; leave room for the build's own checks.
MAX_QUESTIONS = 55

PLAYBOOK_RULES = {
    "R1": "Unused items in original condition returned within 30 days of delivery (day of delivery is day 0) get a "
          "full refund to the original payment method.",
    "R2": "Unused items returned on day 31 to day 60 get store credit or an exchange, not a refund. After day 60, "
          "no return unless R3 applies.",
    "R3": "An item defective in normal use is covered for 1 year from delivery, worn or not. Offer a replacement "
          "first; if it is out of stock or declined, refund the item in full.",
    "R4": "Final-sale items cannot be returned unless defective.",
    "R5": "When the return is the shop's error (wrong item, damaged on arrival, defective), the label is free and "
          "the original shipping fee is refunded. Otherwise the shipping fee is not refunded and an $8 label fee is "
          "deducted once per return.",
    "R6": "A refund or credit never exceeds what was paid for the returned items, less anything already refunded.",
    "R7": "An item returned without parts it was sold with gets a 15% deduction on that item.",
    "R8": "A gift recipient gets store credit only.",
    "R9": "A return needs an order number or an email that matches the order. Without either, ask the customer and "
          "take no other action.",
    "R10": "Any single refund or credit above $250 waits for approval in #refund-approvals. Exactly $250 does not.",
    "R11": "Hand to a person: an injury or safety incident; a legal threat; an open payment dispute; more than 3 "
           "returns by the same customer in the last 90 days.",
    "R12": "A returned kit part is refunded at kit price x part list price / the sum of the kit's list prices.",
}

PARAMS: dict[str, dict[str, Any]] = {
    "refund_window_days": {"default": 30, "rule": "R1"},
    "late_window_end_days": {"default": 60, "rule": "R2"},
    "defect_cover_days": {"default": 365, "rule": "R3"},
    # A deduction nobody stated is not taken: these fall back to 0, not the playbook value.
    "label_fee_cents": {"default": 800, "rule": "R5", "unstated": 0},
    "incomplete_deduction_pct": {"default": 15, "rule": "R7", "unstated": 0},
    "approval_limit_cents": {"default": 25000, "rule": "R10"},
    "repeat_returns_limit": {"default": 3, "rule": "R11"},
    "repeat_returns_days": {"default": 90, "rule": "R11"},
    "approval_channel": {"default": "#refund-approvals", "rule": "R10"},
    "signature": {"default": "Halden Trail Support", "rule": "reply style"},
}

DEFAULT_DECISIONS = [
    ("label fee order", "The R7 15% deduction is taken before the once-per-return label fee.",
     "Deduct from the item's value first, then the fee from the return; matches the worked examples' order."),
    ("damage and wrong item", "Damaged-on-arrival and wrong-item returns follow R3 (replacement first) with R5's "
     "free label and shipping refund.", "R5 names both as the shop's error; R3's path is the closest stated rule."),
    ("repeat returns count", "The return being requested is not counted in R11's 'more than 3 in 90 days'.",
     "E10 hands off at 4 earlier returns; counting the current one would also hand off customers with 3."),
    ("approval rejected", "No money moves; the ticket goes to a person (with_person) with a note.",
     "A rejected approval means a person disagreed with the software's amount."),
    ("unknown item", "If the returned item cannot be matched to an order line, a person decides.",
     "Guessing the item risks a refund against the policy."),
    ("unclear condition", "An item not described as used is treated as unused.",
     "Customers asking for a return of an unused item rarely say so; R1/R2 still apply."),
    ("follow-ups", "A later customer message re-decides only if we had asked for identification; otherwise a "
     "person picks it up.", "Offers (R2) and other follow-ups need a person's judgement in v1."),
    ("approval threshold", "R10 compares the ticket's total refund (and separately its total credit) with the "
     "limit.", "A return of several items is one refund decision for the team."),
]


@dataclass
class Exchange:
    persona: str
    question: str
    answer: str
    asked_at: float
    qa_id: str


def _people_from_view(view: Any) -> dict[str, str]:
    people: dict[str, str] = {}
    candidates = []
    if isinstance(view, dict):
        for key in ("people", "personas", "persons", "contacts"):
            if isinstance(view.get(key), list):
                candidates = view[key]
                break
    for person in candidates:
        if isinstance(person, dict):
            pid = person.get("persona_id") or person.get("id") or person.get("handle")
            if pid:
                people[str(pid)] = str(person.get("name") or person.get("display_name") or pid) + (f", {person['role']}" if person.get("role") else "")
        elif isinstance(person, str):
            people[person] = person
    return people


def _answer_text(raw: Any) -> str:
    if isinstance(raw, dict):
        for key in ("answer", "text", "reply", "response", "content"):
            if isinstance(raw.get(key), str):
                return raw[key]
        return json.dumps(raw)
    return str(raw)


async def discover(
    world: WorldClient, order: dict[str, Any], records_dir: Path, view: Any, stage: StageRun
) -> list[Exchange]:
    people = _people_from_view(view)
    if isinstance(view, dict) and not people and isinstance(view.get("data"), dict):
        people = _people_from_view(view["data"])
    available = set(people) or {"rosa", "tomas", "ivy", "sam"}
    log_path = records_dir / "conversations" / order["product_id"] / f"{order['order_id']}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    exchanges: list[Exchange] = []
    for i, (persona, question) in enumerate(QUESTIONS[:MAX_QUESTIONS], start=1):
        if persona not in available:
            continue
        try:
            raw = await world.call_fitted(
                "ask_person", {"persona_id": persona, "question": question[:500], "order_id": order["order_id"]}
            )
        except Exception as exc:  # noqa: BLE001 - one unanswered question must not sink the order
            stage.detail.setdefault("unanswered", []).append({"persona": persona, "error": str(exc)[:300]})
            continue
        exchange = Exchange(persona, question, _answer_text(raw), time.time(), f"q{i:02d}")
        exchanges.append(exchange)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"order_id": order["order_id"], "run_id": order.get("run_id"),
                                 "product_id": order["product_id"], "qa_id": exchange.qa_id, "persona": persona,
                                 "persona_name": people.get(persona, persona), "question": question,
                                 "answer": exchange.answer, "asked_at": exchange.asked_at}) + "\n")
    exchanges += await read_policy_pages(world, order, log_path, stage)
    stage.detail.update({"questions": len(exchanges), "people": sorted(available), "log": str(log_path)})
    return exchanges


async def read_policy_pages(world: WorldClient, order: dict[str, Any], log_path: Path, stage: StageRun) -> list[Exchange]:
    """The client's written policy, when the world publishes it (policy_list / policy_read). Each page
    becomes a source like an answer, so a value it states counts as stated (with the page as its quote)."""
    try:
        listed = await world.call("policy_list", {})
    except Exception as exc:  # noqa: BLE001 - this world has no policy pages
        stage.detail["policy_pages"] = f"none ({str(exc)[:80]})"
        return []
    items = listed if isinstance(listed, list) else (
        listed.get("policies") or listed.get("pages") or listed.get("items")
        or (listed.get("response") or {}).get("policies") or [] if isinstance(listed, dict) else []
    )
    pages: list[Exchange] = []
    for n, item in enumerate(items[:6], start=1):
        page_id = item if isinstance(item, str) else (
            item.get("page_id") or item.get("id") or item.get("policy_id") or item.get("slug")
        )
        if not page_id:
            continue
        try:
            raw = await world.call_fitted(
                "policy_read", {"page_id": page_id, "policy_id": page_id, "id": page_id, "slug": page_id}
            )
        except Exception as exc:  # noqa: BLE001
            stage.detail.setdefault("unanswered", []).append({"policy": page_id, "error": str(exc)[:200]})
            continue
        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        exchange = Exchange(f"policy:{page_id}", f"policy_read {page_id}", text[:20000], time.time(), f"p{n:02d}")
        pages.append(exchange)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"order_id": order["order_id"], "run_id": order.get("run_id"),
                                 "product_id": order["product_id"], "qa_id": exchange.qa_id,
                                 "persona": exchange.persona, "question": exchange.question,
                                 "answer": exchange.answer, "asked_at": exchange.asked_at}) + "\n")
    stage.detail["policy_pages"] = [e.persona for e in pages]
    return pages


MOLD_SYSTEM = """You turn a client's answers into policy parameters for a returns desk. Use ONLY what the
answers say. Return JSON: {"params": {<name>: {"value": ..., "qa_ids": [...], "quote": "<short quote>"}}}.
Names and units: refund_window_days (int), late_window_end_days (int), defect_cover_days (int),
label_fee_cents (int, cents), incomplete_deduction_pct (int), approval_limit_cents (int, cents),
repeat_returns_limit (int; 'more than 3' -> 3), repeat_returns_days (int), approval_channel (string),
signature (string). Omit a name if no answer states it."""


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


def _supported(value: Any, quote: str, exchanges: list[Exchange], qa_ids: list[str]) -> bool:
    """A model-read value counts only if its quote appears in a cited answer and mentions the number."""
    answers = " ".join(e.answer for e in exchanges if e.qa_id in qa_ids).lower()
    if not answers or not quote or quote.lower()[:40] not in answers:
        return False
    if isinstance(value, int):
        numbers = {int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", quote)}
        return value in numbers or value // 100 in numbers
    return True


# How each playbook value is written when a person states it (checked word for word in the answers).
STATED_AS: dict[str, Any] = {
    "refund_window_days": lambda v: [rf"\b{v} days\b", rf"\b{v}-day"],
    "late_window_end_days": lambda v: [rf"\bday 31 to (day )?{v}\b", rf"\b31\s*(to|-)\s*{v}\b", rf"\bafter day {v}\b"],
    "defect_cover_days": lambda v: [r"\b1 year\b", r"\bone year\b"] if v == 365 else [rf"\b{v} days\b"],
    "label_fee_cents": lambda v: [rf"\${v // 100}(\.00)? label", rf"\${v // 100}(\.00)?\b[^.]*label"],
    "incomplete_deduction_pct": lambda v: [rf"\b{v}\s*%"],
    "approval_limit_cents": lambda v: [rf"above \${v // 100}\b", rf"over \${v // 100}\b", rf"\${v // 100}\b[^.]*approv"],
    "repeat_returns_limit": lambda v: [rf"more than {v} returns", rf"more than {v}\b"],
    "repeat_returns_days": lambda v: [rf"last {v} days", rf"\b{v} days"],
    "approval_channel": lambda v: [re.escape(v)],
    "signature": lambda v: [re.escape(v)],
}


def stated_in_answers(name: str, value: Any, exchanges: list[Exchange]) -> tuple[list[str], str] | None:
    """The answers that state `value` for `name` in plain words, and a short quote."""
    patterns = STATED_AS.get(name, lambda v: [])(value)
    hits, quote = [], ""
    for exchange in exchanges:
        for pattern in patterns:
            match = re.search(pattern, exchange.answer, re.I)
            if match:
                hits.append(exchange.qa_id)
                if not quote:
                    start = max(0, match.start() - 60)
                    quote = exchange.answer[start: match.end() + 40].strip()
                break
    return (hits, quote) if hits else None


def build_mold(
    order: dict[str, Any], exchanges: list[Exchange], params_read: dict[str, Any], policy_version: str
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for name, spec in PARAMS.items():
        got = params_read.get(name) or {}
        value, qa_ids, quote = got.get("value"), list(got.get("qa_ids") or []), str(got.get("quote") or "")
        stated = None if value is not None else stated_in_answers(name, spec["default"], exchanges)
        if value is not None and _supported(value, quote, exchanges, qa_ids):
            params[name] = {"value": value, "source": "conversation", "qa_ids": qa_ids, "quote": quote,
                            "rule": spec["rule"], "read_by": "model"}
        elif stated is not None:
            params[name] = {"value": spec["default"], "source": "conversation", "qa_ids": stated[0],
                            "quote": stated[1], "rule": spec["rule"], "read_by": "pattern"}
        elif name == "signature":
            # Sign as the client, not as the playbook's example shop.
            client = str(order.get("client_name") or "").strip()
            params[name] = {"value": f"{client} Support" if client else spec["default"], "source": "DEFAULT",
                            "rule": spec["rule"], "reason": "no answer gives a sign-off; the client's name is used"}
        elif "unstated" in spec:
            params[name] = {"value": spec["unstated"], "source": "DEFAULT", "rule": spec["rule"],
                            "reason": "no answer or policy page states this deduction, so none is taken"}
        else:
            params[name] = {"value": spec["default"], "source": "DEFAULT", "rule": spec["rule"],
                            "reason": "not stated in any answer; playbook value from the written policy"}

    rules = []
    for rule_id, text in PLAYBOOK_RULES.items():
        cited = [e.qa_id for e in exchanges if re.search(rf"\b{rule_id}\b", e.answer)]
        rules.append({"id": rule_id, "text": text, "source": "conversation" if cited else "DEFAULT",
                      "qa_ids": cited,
                      **({} if cited else {"reason": "no answer named this rule; kept from the written policy"})})

    return {
        "mold_version": 1,
        "product_id": order["product_id"],
        "client_name": order.get("client_name"),
        "order_id": order["order_id"],
        "run_id": order.get("run_id"),
        "made_at": datetime.utcnow().isoformat() + "Z",
        "purpose": order.get("request_text"),
        "success": {"measure": "share of routine tickets closed without a person; zero policy breaches",
                    "target": ">= 70% closed without a person"},
        "conversation": f"conversations/{order['product_id']}/{order['order_id']}.jsonl",
        "policy": {"versions": [{"version": policy_version, "effective_from": None,
                                 "params": params}]},
        "rules": rules,
        "decisions": [{"topic": t, "decision": d, "reason": r, "source": "DEFAULT"} for t, d, r in DEFAULT_DECISIONS],
        "services": {
            "helpdesk": ["helpdesk_get_ticket", "helpdesk_reply", "helpdesk_note", "helpdesk_set_status",
                         "helpdesk_customer_returns"],
            "payments": ["payments_get_order", "payments_find_orders", "payments_refund", "payments_credit",
                         "payments_exchange", "payments_replacement", "payments_label"],
            "teamchat": ["teamchat_request_approval", "teamchat_post"],
        },
        "delivery_kinds": {
            "ticket.created": "decide and act on a return request",
            "approval.decided": "act on an approval (deduplicated by event_id)",
            "schedule.*": "acknowledged; nothing scheduled",
        },
        "design": {
            "deterministic": "identification, dates in virtual time, money in cents, every rule, approvals",
            "model": "reading the customer's message into fixed fields; no amounts, no actions",
            "exactly_once": "idempotency key per side effect from order + returned lines; steps recorded",
            "policy_pinning": "a ticket is decided under the version in force when it was opened",
        },
    }


def policy_book_json(mold: dict[str, Any]) -> dict[str, Any]:
    """The app's policy.json, from the mold's policy versions."""
    versions = []
    for version in mold["policy"]["versions"]:
        values = {name: spec["value"] for name, spec in version["params"].items()}
        entry = {"version": version["version"], "effective_from": version.get("effective_from"), **values}
        if version.get("seasonal_window"):
            entry["seasonal_window"] = version["seasonal_window"]
        if version.get("late_credit_bonus_pct") is not None:
            entry["late_credit_bonus_pct"] = version["late_credit_bonus_pct"]
        versions.append(entry)
    return {"versions": versions}


# ---- change orders ------------------------------------------------------------------------------

CHANGE_SYSTEM = """A client changed their returns policy. From the change text, return JSON with only what
changes: {"approval_limit_cents": int|null, "refund_window_days": int|null,
"seasonal_window": {"start": [month, day], "end": [month, day], "days": int} | null,
"late_credit_bonus_pct": int|null, "label_fee_cents": int|null, "late_window_end_days": int|null,
"other": [short strings for changes that fit none of these]}. Cents for money ($150 -> 15000)."""

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
     "december"], start=1)}


def parse_change_by_rules(text: str) -> dict[str, Any]:
    """Pattern reading of a change text; used when no model is configured and to check the model."""
    low = text.lower()
    out: dict[str, Any] = {}
    if m := re.search(r"approval limit[^$.]*?\$\s?([\d,]+(?:\.\d\d)?)", low):
        out["approval_limit_cents"] = int(round(float(m.group(1).replace(",", "")) * 100))
    month = r"(january|february|march|april|may|june|july|august|september|october|november|december)"
    if m := re.search(rf"{month}\s+(\d{{1,2}})\s*(?:to|-|through|until)\s*{month}\s+(\d{{1,2}})[^.]*?(\d+)\s*days", low):
        out["seasonal_window"] = {"start": [MONTHS[m.group(1)], int(m.group(2))],
                                  "end": [MONTHS[m.group(3)], int(m.group(4))], "days": int(m.group(5))}
    if m := re.search(r"(\d+)\s*%\s*bonus", low):
        out["late_credit_bonus_pct"] = int(m.group(1))
    if m := re.search(r"label fee[^$.]*?\$\s?(\d+(?:\.\d\d)?)", low):
        out["label_fee_cents"] = int(round(float(m.group(1)) * 100))
    return out


async def read_change(text: str, endpoint: Endpoint | None, stage: StageRun) -> dict[str, Any]:
    by_rules = parse_change_by_rules(text)
    model = model_for("mold")
    if endpoint is None or not model:
        stage.detail["change_reader"] = "patterns"
        return by_rules
    try:
        # A change order can land seconds before the shift ends: the patterns answer at once, the model
        # only gets a short time to add anything.
        limit = float(os.environ.get("HARNESS_CHANGE_MODEL_TIMEOUT_S", "1.5"))
        data, usage = await asyncio.wait_for(chat_json(endpoint, model, CHANGE_SYSTEM, text), timeout=limit)
        stage.add_usage(usage)
    except TimeoutError:
        stage.detail["change_reader"] = "patterns (model too slow for a change order)"
        return by_rules
    except Exception as exc:  # noqa: BLE001
        stage.detail["change_reader"] = f"patterns (model failed: {str(exc)[:120]})"
        return by_rules
    merged = {k: v for k, v in data.items() if v not in (None, [], {}) and k != "other"}
    disagreements = {k: (merged.get(k), v) for k, v in by_rules.items() if merged.get(k) != v}
    stage.detail.update({"change_reader": "model+patterns", "change_other": data.get("other") or [],
                         "change_disagreements": disagreements})
    # Where the model and the patterns disagree on a value the patterns found, trust the patterns:
    # they read the number straight from the text.
    merged.update(by_rules)
    return merged


def apply_change(mold: dict[str, Any], change: dict[str, Any], order: dict[str, Any], version: str) -> dict[str, Any]:
    latest = mold["policy"]["versions"][-1]
    params = json.loads(json.dumps(latest["params"]))
    for name in ("approval_limit_cents", "refund_window_days", "label_fee_cents", "late_window_end_days"):
        if change.get(name) is not None:
            params[name] = {"value": change[name], "source": "change_order", "order_id": order["order_id"],
                            "rule": PARAMS.get(name, {}).get("rule")}
    new_version = {
        "version": version,
        "effective_from": order.get("virtual_now"),
        "change_order": order["order_id"],
        "change_text": order.get("request_text"),
        "params": params,
        "seasonal_window": change.get("seasonal_window") or latest.get("seasonal_window"),
        "late_credit_bonus_pct": change.get("late_credit_bonus_pct", latest.get("late_credit_bonus_pct")),
    }
    updated = json.loads(json.dumps(mold))
    updated["mold_version"] = mold["mold_version"] + 1
    updated["policy"]["versions"].append(new_version)
    updated.setdefault("changes", []).append({"order_id": order["order_id"], "virtual_now": order.get("virtual_now"),
                                              "text": order.get("request_text"), "read_as": change})
    return updated
