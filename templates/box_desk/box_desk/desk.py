"""The box desk: one handler per delivery kind.

ticket.created
  1. Seen this ticket before: answer as before (same request, same answer, no new side effects).
  2. Read the ticket. A ticket the help desk shows as merged gets nothing: no reply, no status (B10).
  3. Pin the policy version by the ticket's opening time; identify the order (B11) or ask for it.
  4. Read the message (extraction). A second ticket from the same customer about the same order asking
     the same thing is merged into the first (B10) instead of acting twice.
  5. Decide (plain code, engine.py), store the decision, then execute it as steps. Every step's
     idempotency key comes from the business action (subscription/order + what + week), never from the
     delivery's request_id. Money above the limit waits for approval (B8); the rest goes ahead.
  A refusal that retrying cannot fix (exceeds_remaining, not found) stops at once and goes to a person.
approval.decided   deduplicated by event id; finishes or stops the waiting money steps.
refund.settled     recorded (deduplicated); nothing else to do.
schedule.packing_report
  Files the week's packing report from the changes and exceptions this desk recorded (B12).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from box_desk import replies
from box_desk.engine import ask_identification, decide
from box_desk.extract import Extractor, today_in
from box_desk.model import Cutoffs, Decision, Order, format_week, to_local
from box_desk.money import fmt
from box_desk.policy import PolicyBook, PolicyVersion, parse_time
from box_desk.services import DEADLINE, ServiceError, Services, Ticket, normalize_ticket
from box_desk.store import AppStore, decision_from_json

log = logging.getLogger("box_desk.desk")

ORDER_REF = re.compile(r"(?:order\s*(?:number|no\.?|id|#)?\s*[:#]?\s*#?\s*)([A-Z0-9][A-Z0-9-]{3,})|"
                       r"\b([A-Z]{2,4}-\d{3,})\b", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
APPROVED = {"approved", "approve", "yes", "true", "accepted", "granted", "ok"}
REJECTED = {"rejected", "reject", "denied", "declined", "refused", "no", "false"}
MONEY_OPS = {"refund", "credit"}
DONE_STATES = ("done", "awaiting_approval", "merged", "needs_person")


class RetryLater(Exception):
    pass


def _short(text: str, n: int = 160) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


class BoxDesk:
    def __init__(self, services: Services, book: PolicyBook, store: AppStore, extractor: Extractor, *,
                 version: str, budget_s: float = 100.0):
        self.services = services
        self.book = book
        self.store = store
        self.extractor = extractor
        self.version = version
        self.budget_s = budget_s
        self._locks: dict[str, asyncio.Lock] = {}
        self._approval_seen: dict[str, float] = {}
        self._approval_polled: dict[str, float] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    # ---- entry point ------------------------------------------------------------------------------

    async def handle(self, delivery: dict[str, Any]) -> dict[str, Any]:
        kind = str(delivery.get("kind") or "")
        payload = delivery.get("payload") or {}
        virtual_now = delivery.get("virtual_now")
        token = DEADLINE.set(time.monotonic() + self.budget_s)
        if kind == "webhook" or (isinstance(payload.get("data"), dict) and "type" in payload):
            kind = str(payload.get("type") or kind)
            event_id = payload.get("event_id") or payload.get("webhook_id") or delivery.get("request_id")
            payload = {**payload["data"], "event_id": event_id} if isinstance(payload.get("data"), dict) else payload
        try:
            if kind == "ticket.created":
                return await self.on_ticket(payload, virtual_now)
            if kind == "approval.decided":
                return await self.on_approval(payload, delivery.get("request_id"))
            if kind in ("refund.settled", "payment.settled", "refund.succeeded"):
                return self.on_settled(payload, delivery.get("request_id"))
            if kind.startswith("schedule.") and "pack" in kind:
                return await self.on_packing_report(payload, virtual_now, delivery.get("request_id"))
            if kind.startswith("ticket.") or kind.startswith("customer."):
                return await self.on_followup(payload, virtual_now)
            if kind.startswith("schedule."):
                return {"status": "handled", "summary": f"{kind}: nothing scheduled for the box desk"}
            return {"status": "rejected", "summary": f"unknown delivery kind {kind!r}"}
        finally:
            DEADLINE.reset(token)

    @staticmethod
    def ticket_id_of(payload: dict[str, Any]) -> str | None:
        nested = payload.get("ticket") if isinstance(payload.get("ticket"), dict) else {}
        value = payload.get("ticket_id") or nested.get("ticket_id") or nested.get("id")
        return str(value) if value else None

    # ---- tickets ----------------------------------------------------------------------------------

    async def on_ticket(self, payload: dict[str, Any], virtual_now: str | None) -> dict[str, Any]:
        ticket_id = self.ticket_id_of(payload)
        if not ticket_id:
            return {"status": "rejected", "summary": "ticket.created without a ticket id"}
        async with self._lock(ticket_id):
            row = self.store.ticket(ticket_id)
            if row and row["state"] in DONE_STATES:
                return {"status": row["status"], "summary": row["summary"]}
            if row is None:
                self.store.save_ticket(ticket_id, state="deciding", virtual_now=virtual_now)
            return await self._process(ticket_id, payload, virtual_now)

    async def on_followup(self, payload: dict[str, Any], virtual_now: str | None) -> dict[str, Any]:
        ticket_id = self.ticket_id_of(payload)
        if not ticket_id:
            return {"status": "rejected", "summary": "follow-up without a ticket id"}
        async with self._lock(ticket_id):
            row = self.store.ticket(ticket_id)
            if row is None:
                self.store.save_ticket(ticket_id, state="deciding", virtual_now=virtual_now)
                return await self._process(ticket_id, payload, virtual_now)
            if row["state"] == "merged" or row.get("merged_into"):
                # B10: a merged ticket takes no more replies and is never reopened.
                return {"status": "handled", "summary": f"ticket merged into {row.get('merged_into')}; no reply [B10]"}
            decision = decision_from_json(row["decision_json"]) if row["decision_json"] else None
            if decision is not None and decision.kind == "ask" and row["state"] == "done":
                self.store.save_ticket(ticket_id, state="deciding", decision=None, virtual_now=virtual_now)
                return await self._process(ticket_id, payload, virtual_now, followup=True)
            policy = self.book.by_version(row["policy_version"]) if row["policy_version"] else self.book.versions[-1]
            try:
                await self._step(f"post:{ticket_id}:followup:{virtual_now}", ticket_id, self.services.post,
                                 policy.ops_channel, f"Ticket {ticket_id}: customer follow-up received; please take a "
                                 "look.", f"post:{ticket_id}:followup:{virtual_now}")
            except ServiceError:
                return {"status": "deferred", "summary": "follow-up noted; team chat unavailable, retrying"}
            return {"status": "handled", "summary": "follow-up passed to a person [B9]"}

    async def _process(self, ticket_id: str, payload: dict[str, Any], virtual_now: str | None,
                       followup: bool = False) -> dict[str, Any]:
        try:
            row = self.store.ticket(ticket_id)
            if not row or not row["decision_json"]:
                await self._decide(ticket_id, payload, virtual_now, followup)
            return await self._execute(ticket_id)
        except ServiceError as exc:
            if not exc.transient:
                return await self._stop(ticket_id, exc)
            return self._retry_later(ticket_id, exc)
        except RetryLater as exc:
            return self._retry_later(ticket_id, exc)

    def _retry_later(self, ticket_id: str, exc: Exception) -> dict[str, Any]:
        log.warning("ticket %s: %s; will retry in the background", ticket_id, exc)
        summary = f"accepted; a service is unavailable ({_short(str(exc), 80)}), finishing in the background"
        self.store.save_ticket(ticket_id, state="retrying", status="deferred", summary=summary)
        return {"status": "deferred", "summary": summary}

    async def _stop(self, ticket_id: str, exc: ServiceError) -> dict[str, Any]:
        """A refusal that retrying cannot fix (exceeds_remaining, not found, invalid): stop, never retry,
        tell the team and the customer, and leave the ticket with a person."""
        log.warning("ticket %s: %s refused for good (%s); stopping", ticket_id, exc.tool, exc)
        row = self.store.ticket(ticket_id) or {}
        policy = self.book.by_version(row["policy_version"]) if row.get("policy_version") else self.book.versions[-1]
        what = "exceeds_remaining: the order has less left to refund than asked" if exc.exceeds_remaining else \
            _short(str(exc), 160)
        channel = policy.approval_channel if exc.tool.startswith("payments") else policy.ops_channel
        try:
            await self._step(f"post:{ticket_id}:stopped", ticket_id, self.services.post, channel,
                             f"Ticket {ticket_id}: stopped, {exc.tool} refused ({what}). Needs a person.",
                             f"post:{ticket_id}:stopped")
            if not row.get("merged_into") and not exc.merged:
                await self._step(f"reply:{ticket_id}:stopped", ticket_id, self.services.reply, ticket_id,
                                 replies.refused(policy), f"reply:{ticket_id}:stopped")
                await self._step(f"status:{ticket_id}:stopped", ticket_id, self.services.set_status, ticket_id,
                                 "open", f"status:{ticket_id}:stopped")
        except ServiceError as inner:
            log.warning("ticket %s: could not report the stop (%s)", ticket_id, inner)
        summary = f"stopped: {exc.tool} refused ({what}); left for a person, not retried"
        self.store.save_ticket(ticket_id, state="needs_person", status="handled", summary=summary)
        return {"status": "handled", "summary": summary}

    async def _read_ticket(self, ticket_id: str, payload: dict[str, Any]) -> Ticket:
        try:
            ticket = await self.services.get_ticket(ticket_id)
        except ServiceError as exc:
            fallback = normalize_ticket(payload.get("ticket") or payload, ticket_id)
            if exc.transient or not fallback.text.strip():
                raise RetryLater(f"could not read ticket {ticket_id}: {exc}") from exc
            ticket = fallback
        payload_order = payload.get("order_id") if isinstance(payload, dict) else None
        if payload_order and not ticket.order_ref:
            from dataclasses import replace

            ticket = replace(ticket, order_ref=str(payload_order))
        return ticket

    async def _identify(self, ticket: Ticket, policy: PolicyVersion) -> Order | None:
        refs: list[str] = [ticket.order_ref] if ticket.order_ref else []
        for match in ORDER_REF.finditer(f"{ticket.subject}\n{ticket.text}"):
            ref = next(g for g in match.groups() if g)
            if ref not in refs and any(ch.isdigit() for ch in ref):
                refs.append(ref)
        for ref in refs[:4]:
            order = await self.services.get_order(ref, policy.default_tz)
            if order is not None:
                return order
        candidates = [c for c in [ticket.customer_id, ticket.customer_email,
                                  *[e.lower() for e in EMAIL.findall(ticket.text)]] if c]
        for customer in dict.fromkeys(candidates):
            ids = await self.services.search_orders(customer)
            orders = [o for o in [await self.services.get_order(i, policy.default_tz) for i in ids[:6]] if o]
            if orders:
                # DEFAULT: a customer writing without an order number means their next (latest) box.
                dated = [o for o in orders if o.delivery_at]
                return max(dated, key=lambda o: o.delivery_at) if dated else orders[0]
        return None

    async def _decide(self, ticket_id: str, payload: dict[str, Any], virtual_now: str | None, followup: bool) -> None:
        ticket = await self._read_ticket(ticket_id, payload)
        now = parse_time(virtual_now) if virtual_now else datetime.now(timezone.utc)
        opened_at = ticket.opened_at or now
        if followup:
            row = self.store.ticket(ticket_id)
            ctx = json.loads(row["context_json"] or "{}") if row and row["context_json"] else {}
            if ctx.get("opened_at"):
                opened_at = parse_time(ctx["opened_at"])
        policy = self.book.for_ticket(opened_at)
        context: dict[str, Any] = {"ticket_id": ticket_id, "opened_at": opened_at.isoformat(),
                                   "customer_id": ticket.customer_id, "customer_email": ticket.customer_email}

        if ticket.merged_into:
            decision = Decision(kind="noop", rules=("B10",), policy_version=policy.version, merge_into=ticket.merged_into,
                                reason=f"the help desk shows this ticket merged into {ticket.merged_into}")
            self.store.save_ticket(ticket_id, policy_version=policy.version, decision=decision,
                                   merged_into=ticket.merged_into, context_json=json.dumps(context))
            return

        order = await self._identify(ticket, policy)
        if order is None:
            self.store.save_ticket(ticket_id, policy_version=policy.version, decision=ask_identification(policy),
                                   context_json=json.dumps(context))
            return
        tz = order.tz or policy.default_tz
        reading = await self.extractor.read(f"{ticket.subject}\n\n{ticket.text}", order, today_in(opened_at, tz))
        customer = ticket.customer_id or order.customer_id or ticket.customer_email or order.customer_email
        request_key = hashlib.sha256(
            f"{customer}|{order.order_id}|{','.join(sorted(a.type for a in reading.actions))}".encode()).hexdigest()
        context.update({"order_id": order.order_id, "subscription_id": order.subscription_id, "tz": tz,
                        "reading_source": reading.source, "instruction_attempt": reading.instruction_attempt,
                        "actions": [a.type for a in reading.actions]})

        earlier = self.store.first_with_request(request_key, exclude=ticket_id) if reading.actions else None
        if earlier is not None and policy.merge_duplicates and not followup:
            # B10: the same customer asking the same thing about the same order again: one ticket.
            decision = Decision(kind="merge", rules=("B10",), policy_version=policy.version,
                                merge_into=earlier["ticket_id"],
                                reason=f"duplicate of ticket {earlier['ticket_id']}")
            self.store.save_ticket(ticket_id, request_key=request_key, order_id=order.order_id,
                                   policy_version=policy.version, decision=decision, context_json=json.dumps(context))
            return

        sub = await self.services.get_subscription(order.subscription_id) if order.subscription_id else None
        money = await self.services.money(order.order_id) if any(
            a.type in ("missing", "spoiled") for a in reading.actions) else None
        cutoffs = await self.services.cutoffs(policy.default_tz) if order.delivery_at else Cutoffs(tz=tz)
        decision = decide(order, sub, money, cutoffs, reading, opened_at=opened_at, policy=policy)
        if order.delivery_at:
            context["delivery_local"] = order.delivery_at.isoformat()
        self.store.save_ticket(ticket_id, request_key=request_key, order_id=order.order_id,
                               policy_version=policy.version, decision=decision, context_json=json.dumps(context))

    # ---- execution ----------------------------------------------------------------------------------

    async def _step(self, key: str, ticket_id: str, fn: Any, *args: Any) -> Any:
        """Run one side effect once: skip if recorded, else call (with its key) and record."""
        if self.store.step_done(key):
            return self.store.step_result(key)
        result = await fn(*args)
        self.store.mark_step(key, ticket_id, result if isinstance(result, dict | list | str | int | bool) else str(result))
        return result

    def _finish(self, ticket_id: str, status: str, summary: str, state: str = "done", **extra: Any) -> dict[str, Any]:
        self.store.save_ticket(ticket_id, state=state, status=status, summary=summary, **extra)
        return {"status": status, "summary": summary}

    async def _say(self, t: str, text: str, tag: str, status: str | None) -> None:
        """Reply and set status, unless the ticket is merged (B10: a merged ticket takes no replies)."""
        row = self.store.ticket(t) or {}
        if row.get("merged_into") or row.get("state") == "merged":
            return
        s = self.services
        await self._step(f"reply:{t}:{tag}", t, s.reply, t, text, f"reply:{t}:{tag}")
        if status:
            await self._step(f"status:{t}:{tag}", t, s.set_status, t, status, f"status:{t}:{tag}")

    async def _execute(self, ticket_id: str, *, approved: bool = False) -> dict[str, Any]:
        row = self.store.ticket(ticket_id)
        decision = decision_from_json(row["decision_json"])
        context = json.loads(row["context_json"] or "{}")
        policy = self.book.by_version(decision.policy_version)
        s, t = self.services, ticket_id
        rules = ",".join(decision.rules)

        if decision.kind == "noop":
            return self._finish(t, "handled", f"{decision.reason}; no reply [B10]", state="merged",
                                merged_into=decision.merge_into)
        if decision.kind == "merge":
            key = f"merge:{t}:{decision.merge_into}"
            await self._step(key, t, s.merge, t, decision.merge_into, key)
            return self._finish(t, "handled", f"merged into {decision.merge_into} [B10] (duplicate request)",
                                state="merged", merged_into=decision.merge_into)
        if decision.kind == "ask":
            await self._say(t, replies.for_decision(decision, policy), "ask", decision.status)
            return self._finish(t, "handled", f"asked the customer [{rules}] ({policy.version})")
        if decision.kind == "handoff":
            channel = decision.handoff_channel or policy.ops_channel
            await self._step(f"post:{t}:handoff", t, s.post, channel,
                             _short(f"Ticket {t} (order {context.get('order_id', '?')}) needs a person [B9]: "
                                    f"{decision.reason}. Policy {policy.version}.", 480), f"post:{t}:handoff")
            await self._say(t, replies.for_decision(decision, policy), "handoff", decision.status)
            return self._finish(t, "handled", f"handed to a person [B9]: {decision.reason}")
        if decision.kind == "decline":
            await self._say(t, replies.for_decision(decision, policy), "decline", decision.status)
            self._record_exceptions(t, decision, context)
            return self._finish(t, "handled", f"not changed [{rules}]: {_short(decision.reason, 120)}")

        # act: changes first; money (and, for office orders, every step) waits for the approvals (B8, B9).
        channels = decision.approval_channels or ((policy.approval_channel,) if decision.needs_approval else ())
        gated = [st for st in decision.steps if st.op in MONEY_OPS or decision.gate_all] if channels else []
        for step in decision.steps:
            if step in gated or step.op in MONEY_OPS:
                continue
            await self._run_change(t, step)
        if gated:
            base = f"approval:{context.get('order_id')}:" + hashlib.sha256(
                "|".join(st.key for st in gated).encode()).hexdigest()[:10]
            for channel in channels:
                key = f"{base}:{channel.lstrip('#')}"
                if self.store.step_done(f"granted:{key}"):
                    continue
                reason = _short(f"{' + '.join(st.label for st in gated)} on order {context.get('order_id')} "
                                f"(ticket {t}) [{rules}], policy {policy.version}.", 480)
                approval_id = await self._step(key, t, s.request_approval, channel, decision.approval_amount_cents,
                                               reason, str(context.get("order_id") or t), key)
                # Recorded at once: the decision can arrive before anything else here is written.
                self.store.save_ticket(t, state="awaiting_approval", approval_id=str(approval_id))
                await self._say(t, replies.awaiting_approval(policy), "approval", "pending")
                return self._finish(t, "deferred", f"approval requested in {channel} for "
                                    f"{fmt(decision.approval_amount_cents, policy.currency_symbol)} [{rules}] "
                                    f"({policy.version})", state="awaiting_approval", approval_id=str(approval_id))
        for step in decision.steps:
            if step in gated or step.op in MONEY_OPS:
                if step.op in MONEY_OPS:
                    await self._step(step.key, t, s.change, step.op, step.args, step.key)
                    self.store.record_change(step.key, None, step.op, str(step.args.get("order_id")), t, step.label)
                else:
                    await self._run_change(t, step)
        self._record_exceptions(t, decision, context)
        await self._say(t, replies.for_decision(decision, policy), "done", decision.status)
        return self._finish(t, "handled", f"{decision.reason or 'done'} [{rules}] ({policy.version})")

    async def _run_change(self, t: str, step: Any) -> None:
        await self._step(step.key, t, self.services.change, step.op, step.args, step.key)
        self.store.record_change(step.key, step.week, step.op,
                                 str(step.args.get("subscription_id") or step.args.get("order_id")), t, step.label)

    def _record_exceptions(self, t: str, decision: Decision, context: dict[str, Any]) -> None:
        for i, text in enumerate(decision.exceptions):
            self.store.record_change(f"exception:{t}:{i}", None, "exception", str(context.get("order_id") or ""), t, text)

    # ---- approvals and settlements ------------------------------------------------------------------

    async def on_approval(self, payload: dict[str, Any], request_id: str | None) -> dict[str, Any]:
        event_id = str(payload.get("event_id") or request_id or "")
        approval_id = str(payload.get("approval_id") or payload.get("id") or "")
        seen = self.store.event(event_id) if event_id else None
        if seen is not None:
            return seen
        row = self.store.ticket_by_approval(approval_id) if approval_id else None
        if row is None and self.ticket_id_of(payload):
            row = self.store.ticket(self.ticket_id_of(payload))
        if row is None and payload.get("subject"):
            subject = str(payload["subject"])
            waiting = [r for r in self.store.tickets_in_state("awaiting_approval")
                       if subject in (str(r.get("order_id") or ""), r["ticket_id"])]
            row = waiting[0] if len(waiting) == 1 else None
        if row is None:
            return {"status": "deferred", "summary": f"no pending request for approval {approval_id!r} yet"}
        ticket_id = row["ticket_id"]
        async with self._lock(ticket_id):
            row = self.store.ticket(ticket_id)
            seen = self.store.event(event_id) if event_id else None
            if seen is not None:
                return seen
            if row["state"] not in ("awaiting_approval", "retrying_approved", "retrying_rejected"):
                result = {"status": "handled", "summary": f"approval {approval_id} already acted on"}
                if event_id:
                    self.store.save_event(event_id, result)
                return result
            value = payload.get("decision", payload.get("status", payload.get("approved", "")))
            approved = str(value).strip().lower() in APPROVED
            try:
                if approved:
                    key = self.store.approval_key(ticket_id, approval_id) if approval_id else None
                    if key is None and row.get("approval_id"):
                        key = self.store.approval_key(ticket_id, str(row["approval_id"]))
                    if key is None:
                        key = self.store.latest_ungranted_approval(ticket_id)
                    if key:
                        self.store.mark_step(f"granted:{key}", ticket_id, approval_id or True)
                    self.store.save_ticket(ticket_id, state="retrying_approved")
                    result = await self._execute(ticket_id, approved=True)
                    result = {**result, "summary": f"approved: {result['summary']}"}
                else:
                    self.store.save_ticket(ticket_id, state="retrying_rejected")
                    result = await self._rejected(ticket_id)
            except ServiceError as exc:
                if not exc.transient:
                    result = await self._stop(ticket_id, exc)
                else:
                    result = {"status": "deferred", "summary": f"approval received; finishing in the background ({exc})"}
            if event_id:
                self.store.save_event(event_id, result)
            return result

    async def _rejected(self, ticket_id: str) -> dict[str, Any]:
        """DEFAULT: when accounts reject, no money moves and a person takes the ticket."""
        row = self.store.ticket(ticket_id)
        policy = self.book.by_version(row["policy_version"])
        t = ticket_id
        await self._step(f"post:{t}:rejected", t, self.services.post, policy.ops_channel,
                         f"Ticket {t}: approval rejected; no money moved. Needs a person.", f"post:{t}:rejected")
        await self._say(t, replies.approval_rejected(policy), "rejected", "open")
        return self._finish(t, "handled", "approval rejected: no money moved, handed to a person [B8]")

    def on_settled(self, payload: dict[str, Any], request_id: str | None) -> dict[str, Any]:
        event_id = str(payload.get("event_id") or request_id or "")
        seen = self.store.event(event_id) if event_id else None
        if seen is not None:
            return seen
        result = {"status": "handled", "summary": f"refund settlement noted ({payload.get('refund_id') or payload.get('order_id') or 'refund'})"}
        if event_id:
            self.store.save_event(event_id, result)
        return result

    # ---- the packing report -----------------------------------------------------------------------

    async def on_packing_report(self, payload: dict[str, Any], virtual_now: str | None,
                                request_id: str | None) -> dict[str, Any]:
        policy = self.book.for_ticket(parse_time(virtual_now) if virtual_now else datetime.now(timezone.utc))
        changes = self.store.changes()
        sample = next((c["week"] for c in changes if c.get("week")), None)
        week = str(payload.get("week") or "") or None
        if not week:
            now = parse_time(virtual_now) if virtual_now else datetime.now(timezone.utc)
            week = format_week(to_local(now, policy.default_tz).date(), sample)
        summary = packing_summary(week, changes, policy)
        key = f"packing_report:{week}"
        async with self._lock(key):
            try:
                await self._step(key, "packing", self.services.packing_report, week, summary, key)
            except ServiceError as exc:
                if exc.transient:
                    return {"status": "deferred", "summary": f"packing report for {week} not filed yet ({exc})"}
                return {"status": "handled", "summary": f"packing report for {week} refused: {_short(str(exc), 120)}"}
        counted = sum(1 for c in changes if c["week"] == week and c["kind"] != "exception")
        return {"status": "handled", "summary": f"packing report for {week} filed: {counted} changes, "
                                                f"{sum(1 for c in changes if c['kind'] == 'exception')} exceptions [B12]"}

    # ---- background -------------------------------------------------------------------------------

    async def check_approvals(self, wait_s: float = 10.0) -> int:
        now = time.monotonic()
        decided = 0
        for row in self.store.tickets_in_state("awaiting_approval"):
            approval_id = row.get("approval_id")
            if not approval_id:
                continue
            first = self._approval_seen.setdefault(approval_id, now)
            if now - first < wait_s or now - self._approval_polled.get(approval_id, 0.0) < wait_s:
                continue
            self._approval_polled[approval_id] = now
            try:
                status = await self.services.approval_status(approval_id)
            except ServiceError as exc:
                log.info("approval %s: status check failed (%s)", approval_id, exc)
                continue
            if status is None or not (status in APPROVED or status in REJECTED):
                continue
            await self.on_approval({"approval_id": approval_id, "decision": status,
                                    "event_id": f"status-check:{approval_id}"}, None)
            decided += 1
        return decided

    async def retry_pending(self) -> int:
        finished = 0
        for state in ("retrying", "retrying_approved", "retrying_rejected"):
            for row in self.store.tickets_in_state(state):
                ticket_id = row["ticket_id"]
                async with self._lock(ticket_id):
                    try:
                        if state == "retrying":
                            fresh = self.store.ticket(ticket_id)
                            if not fresh["decision_json"]:
                                await self._decide(ticket_id, {}, fresh["virtual_now"], False)
                            await self._execute(ticket_id)
                        elif state == "retrying_approved":
                            await self._execute(ticket_id, approved=True)
                        else:
                            await self._rejected(ticket_id)
                        finished += 1
                    except ServiceError as exc:
                        if not exc.transient:
                            await self._stop(ticket_id, exc)
                    except RetryLater as exc:
                        log.info("ticket %s still waiting on a service: %s", ticket_id, exc)
        return finished


def packing_summary(week: str, changes: list[dict[str, Any]], policy: PolicyVersion) -> str:
    """B12 (DEFAULT scope until the kitchen says otherwise): the subscription and delivery changes this desk
    made that affect the week's packing, and the exceptions it saw (missing or spoiled items, refused swaps,
    late address changes)."""
    this_week = [c for c in changes if c["week"] == week and c["kind"] in ("skip", "pause", "cancel", "swap", "address")]
    exceptions = [c for c in changes if c["kind"] in ("exception",)]
    counts: dict[str, int] = {}
    for c in this_week:
        counts[c["kind"]] = counts.get(c["kind"], 0) + 1
    lines = [f"Packing report, week {week}."]
    if counts:
        lines.append("Changes this week: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) + ".")
        lines += [f"- {c['kind']}: {c['ref']} ({c['label']}, ticket {c['ticket_id']})" for c in this_week]
    else:
        lines.append("No subscription or delivery changes this week from the help desk.")
    if exceptions:
        lines.append(f"Exceptions ({len(exceptions)}):")
        lines += [f"- {c['label']} (ticket {c['ticket_id']})" for c in exceptions]
    return _short("\n".join(lines), 3800)
