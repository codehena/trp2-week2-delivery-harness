"""The refund desk: one handler per delivery kind.

ticket.created
  1. Seen this ticket (or the same message on another ticket id) before: answer as before.
  2. Read the ticket from the help desk; pin the policy version by the ticket's opening time.
  3. Identify the order (R9): order number, else an email that matches an order. Otherwise ask.
  4. Read the message (extraction), count recent returns, decide (plain code), store the decision.
  5. Execute the decision as steps, each with an idempotency key, each recorded once done.
     Above the approval limit: request approval, add a note, answer `deferred`.
approval.decided
  Deduplicated by event_id; executes the stored decision (approved) or hands to a person (rejected).
schedule.<name>
  Nothing scheduled for this desk; acknowledged.

A service still failing after retries leaves the ticket in `retrying`; the answer is `deferred`
and a background loop finishes it later with the same keys.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import replace
from datetime import date, datetime, timezone
from typing import Any

from refund_desk import replies
from refund_desk.engine import (
    apply_replacement_fallback,
    ask_identification,
    cap_to_requested,
    decide,
    with_approval,
)
from refund_desk.extract import Extractor, requested_amount_cents
from refund_desk.model import SHIPPING, Decision, Order
from refund_desk.money import fmt
from refund_desk.policy import PolicyBook, PolicyVersion, parse_time
from refund_desk.services import DEADLINE, ServiceError, Services, Ticket
from refund_desk.store import AppStore, decision_from_json

log = logging.getLogger("refund_desk.desk")

ORDER_REF = re.compile(
    r"(?:order\s*(?:number|no\.?|num|id|#)?\s*[:#]?\s*#?\s*)([A-Z0-9][A-Z0-9-]{3,})|#([A-Z0-9-]{4,})|\b([A-Z]{2,4}-\d{3,})\b",
    re.I,
)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
APPROVED = {"approved", "approve", "yes", "true", "accepted", "granted", "ok"}
REJECTED = {"rejected", "reject", "denied", "declined", "refused", "no", "false"}


class RetryLater(Exception):
    """A service is still failing after retries; finish this ticket in the background."""


def _short(text: str, n: int = 160) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


class RefundDesk:
    def __init__(
        self,
        services: Services,
        book: PolicyBook,
        store: AppStore,
        extractor: Extractor,
        *,
        version: str,
        budget_s: float = 100.0,
    ):
        self._approval_seen: dict[str, float] = {}
        self._approval_polled: dict[str, float] = {}
        self.services = services
        self.book = book
        self.store = store
        self.extractor = extractor
        self.version = version
        self.budget_s = budget_s
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    # ---- entry point ----------------------------------------------------------------------------

    async def handle(self, delivery: dict[str, Any]) -> dict[str, Any]:
        kind = str(delivery.get("kind") or "")
        payload = delivery.get("payload") or {}
        virtual_now = delivery.get("virtual_now")
        token = DEADLINE.set(time.monotonic() + self.budget_s)
        if kind == "webhook" or (isinstance(payload.get("data"), dict) and "type" in payload):
            # A world webhook envelope {"type", "timestamp", "data"}: act on its type, keyed by its id.
            kind = str(payload.get("type") or kind)
            event_id = payload.get("event_id") or payload.get("webhook_id") or delivery.get("request_id")
            payload = {**payload["data"], "event_id": event_id} if isinstance(payload.get("data"), dict) else payload
        try:
            if kind == "refund.settled":
                return {"status": "handled", "summary": "refund settlement noted"}
            if kind == "ticket.created":
                return await self.on_ticket(payload, virtual_now)
            if kind == "approval.decided":
                return await self.on_approval(payload, virtual_now, delivery.get("request_id"))
            if kind.startswith("ticket.") or kind.startswith("customer."):
                return await self.on_followup(payload, virtual_now)
            if kind.startswith("schedule."):
                return {"status": "handled", "summary": f"{kind}: nothing scheduled for the refund desk"}
            return {"status": "rejected", "summary": f"unknown delivery kind {kind!r}"}
        finally:
            DEADLINE.reset(token)

    # ---- tickets --------------------------------------------------------------------------------

    @staticmethod
    def ticket_id_of(payload: dict[str, Any]) -> str | None:
        nested = payload.get("ticket") if isinstance(payload.get("ticket"), dict) else {}
        value = payload.get("ticket_id") or nested.get("ticket_id") or nested.get("id") or payload.get("id")
        return str(value) if value else None

    async def on_ticket(self, payload: dict[str, Any], virtual_now: str | None) -> dict[str, Any]:
        ticket_id = self.ticket_id_of(payload)
        if not ticket_id:
            return {"status": "rejected", "summary": "ticket.created without a ticket id"}
        async with self._lock(ticket_id):
            row = self.store.ticket(ticket_id)
            if row and row["state"] in ("done", "awaiting_approval"):
                return {"status": row["status"], "summary": row["summary"]}
            if row is None:
                self.store.save_ticket(ticket_id, state="deciding", virtual_now=virtual_now)
            return await self._process(ticket_id, payload, virtual_now)

    async def on_followup(self, payload: dict[str, Any], virtual_now: str | None) -> dict[str, Any]:
        """A later message on a ticket. If we had asked for identification, decide again with it;
        otherwise (DEFAULT) a person picks it up."""
        ticket_id = self.ticket_id_of(payload)
        if not ticket_id:
            return {"status": "rejected", "summary": "follow-up without a ticket id"}
        async with self._lock(ticket_id):
            row = self.store.ticket(ticket_id)
            if row is None:
                self.store.save_ticket(ticket_id, state="deciding", virtual_now=virtual_now)
                return await self._process(ticket_id, payload, virtual_now)
            decision = decision_from_json(row["decision_json"]) if row["decision_json"] else None
            if decision is not None and decision.kind == "ask_identification" and row["state"] == "done":
                self.store.save_ticket(ticket_id, state="deciding", decision=None, virtual_now=virtual_now)
                return await self._process(ticket_id, payload, virtual_now, attempt_tag="followup")
            try:
                await self._step(f"note:{ticket_id}:followup:{virtual_now}", ticket_id,
                                 self.services.note, ticket_id, "Customer follow-up received; passed to the team.",
                                 f"note:{ticket_id}:followup:{virtual_now}")
                await self._step(f"status:{ticket_id}:followup", ticket_id,
                                 self.services.set_status, ticket_id, "with_person", f"status:{ticket_id}:followup")
            except ServiceError:
                return {"status": "deferred", "summary": "follow-up noted; help desk unavailable, retrying"}
            return {"status": "handled", "summary": "follow-up passed to a person"}

    async def _process(
        self, ticket_id: str, payload: dict[str, Any], virtual_now: str | None, attempt_tag: str = ""
    ) -> dict[str, Any]:
        try:
            row = self.store.ticket(ticket_id)
            if not row or not row["decision_json"]:
                await self._decide(ticket_id, payload, virtual_now, attempt_tag)
            return await self._execute(ticket_id)
        except ServiceError as exc:
            if not exc.transient:
                return self._give_up(ticket_id, exc)
            return self._retry_later(ticket_id, exc)
        except RetryLater as exc:
            return self._retry_later(ticket_id, exc)

    def _retry_later(self, ticket_id: str, exc: Exception) -> dict[str, Any]:
        log.warning("ticket %s: %s; will retry in the background", ticket_id, exc)
        summary = f"accepted; a service is unavailable ({_short(str(exc), 80)}), finishing in the background"
        self.store.save_ticket(ticket_id, state="retrying", status="deferred", summary=summary)
        return {"status": "deferred", "summary": summary}

    def _give_up(self, ticket_id: str, exc: ServiceError) -> dict[str, Any]:
        """A refusal that retrying cannot fix: stop, say so, and leave the ticket for a person."""
        log.warning("ticket %s: %s refused for good; leaving it for a person", ticket_id, exc.tool)
        summary = f"not completed: {_short(str(exc), 160)}; left for a person"
        self.store.save_ticket(ticket_id, state="needs_person", status="rejected", summary=summary)
        return {"status": "rejected", "summary": summary}

    async def _decide(self, ticket_id: str, payload: dict[str, Any], virtual_now: str | None, tag: str) -> None:
        ticket = await self._read_ticket(ticket_id, payload)
        opened_at = ticket.opened_at or (parse_time(virtual_now) if virtual_now else datetime.now(timezone.utc))
        if tag == "followup" and virtual_now:
            opened_at = self._original_opening(ticket_id, opened_at)
        policy = self.book.for_ticket(opened_at)

        fingerprint = hashlib.sha256(
            f"{ticket.customer_email}\n{ticket.customer_id}\n{ticket.order_ref}\n{ticket.subject}\n{ticket.text}".encode()
        ).hexdigest()
        # Only a real message can be "the same request again": two tickets we could not read are not.
        earlier = (
            self.store.ticket_by_fingerprint(fingerprint, exclude=ticket_id) if len(ticket.text.strip()) >= 20 else None
        )
        if earlier is not None and tag != "followup":
            # The same request sent again under a new id: same decision, same keys, no new side effects.
            context = json.loads(earlier["context_json"])
            context["repeat_of"] = earlier["ticket_id"]
            self.store.save_ticket(
                ticket_id,
                fingerprint=fingerprint,
                order_id=earlier["order_id"],
                policy_version=earlier["policy_version"],
                decision=decision_from_json(earlier["decision_json"]),
                context_json=json.dumps(context),
                approval_id=earlier["approval_id"],
            )
            return

        orders, identified_by = await self._identify(ticket)
        context: dict[str, Any] = {
            "ticket_id": ticket_id,
            "customer_email": ticket.customer_email,
            "opened_at": opened_at.isoformat(),
            "identified_by": identified_by,
        }
        if not orders:
            decision = ask_identification(policy)
            self.store.save_ticket(
                ticket_id, fingerprint=fingerprint, policy_version=policy.version, decision=decision,
                context_json=json.dumps(context),
            )
            return

        undated = [o.order_id for o in orders if o.delivered_on == date.min]
        if undated:
            # DEFAULT: the world gives no delivery date; measure windows from the ticket's opening.
            orders = [replace(o, delivered_on=opened_at.date()) if o.delivered_on == date.min else o for o in orders]
            context["delivery_date_default"] = undated
        reading = await self.extractor.read(f"{ticket.subject}\n\n{ticket.text}", orders)
        order = next((o for o in orders if o.order_id == reading.order_id), orders[0])
        email = order.customer_email or ticket.customer_email
        recent = await self.services.customer_returns(
            email, ticket.customer_id or order.customer_id, policy.repeat_returns_days
        )
        decision = decide(order, reading.request, recent_returns=recent, opened_on=opened_at.date(), policy=policy)
        requested = requested_amount_cents(ticket.text)
        if requested:
            decision = cap_to_requested(decision, requested, policy)
            context["requested_cents"] = requested
        context.update(
            {
                "shipping_line_id": order.shipping_line_id,
                # The person who wrote in. On a gift order the order's customer is the buyer, and R8's
                # store credit belongs to the recipient (Run 3: TK-107/TK-126 credited the buyer).
                "customer_id": ticket.customer_id or order.customer_id,
                "order_id": order.order_id,
                "order_email": order.customer_email,
                "recent_returns": recent,
                "reading_source": reading.source,
                "instruction_attempt": reading.instruction_attempt,
                "return_key": self._return_key(order, reading.request),
                "line_names": {line.line_id: line.name for line in order.lines},
            }
        )
        self.store.save_ticket(
            ticket_id, fingerprint=fingerprint, order_id=order.order_id, policy_version=policy.version,
            decision=decision, context_json=json.dumps(context),
        )

    def _original_opening(self, ticket_id: str, fallback: datetime) -> datetime:
        row = self.store.ticket(ticket_id)
        if row and row["context_json"]:
            opened = json.loads(row["context_json"]).get("opened_at")
            if opened:
                return parse_time(opened)
        return fallback

    @staticmethod
    def _return_key(order: Order, request: Any) -> str:
        parts = sorted(f"{line.line_id}{'/' + '+'.join(sorted(line.part_ids)) if line.part_ids else ''}"
                       for line in request.lines)
        return f"{order.order_id}:{'|'.join(parts) or 'none'}"

    async def _read_ticket(self, ticket_id: str, payload: dict[str, Any]) -> Ticket:
        ticket = await self._fetch_ticket(ticket_id, payload)
        payload_order = payload.get("order_id") if isinstance(payload, dict) else None
        if payload_order and not ticket.order_ref:
            # The delivery names the order (ticket.created carries {"ticket_id", "order_id"}).
            ticket = replace(ticket, order_ref=str(payload_order))
        return ticket

    async def _fetch_ticket(self, ticket_id: str, payload: dict[str, Any]) -> Ticket:
        try:
            return await self.services.get_ticket(ticket_id)
        except ServiceError as exc:
            from refund_desk.services import normalize_ticket

            fallback = normalize_ticket(payload.get("ticket") or payload, ticket_id)
            if exc.transient or not fallback.text.strip():
                # Never decide from a ticket we could not read: retry later instead.
                raise RetryLater(f"could not read ticket {ticket_id}: {exc}") from exc
            log.warning("help desk refused ticket %s (%s); using the delivery payload", ticket_id, exc)
            return fallback

    async def _identify(self, ticket: Ticket) -> tuple[list[Order], str | None]:
        refs: list[str] = []
        if ticket.order_ref:
            refs.append(ticket.order_ref)
        for match in ORDER_REF.finditer(f"{ticket.subject}\n{ticket.text}"):
            ref = next(g for g in match.groups() if g)
            if ref not in refs and any(ch.isdigit() for ch in ref):
                refs.append(ref)
        for ref in refs[:4]:
            order = await self.services.get_order(ref)
            if order is not None and order.lines:
                return [order], "order_number"
        emails = [ticket.customer_email] if ticket.customer_email else []
        emails += [e.lower() for e in EMAIL.findall(ticket.text) if e.lower() not in emails]
        for email in emails[:3]:
            orders = [o for o in await self.services.find_orders(email) if o.lines]
            matching = [o for o in orders if not o.customer_email or o.customer_email == email]
            if matching:
                return matching, "email"
        return [], None

    # ---- execution --------------------------------------------------------------------------------

    async def _step(self, key: str, ticket_id: str, fn: Any, *args: Any) -> Any:
        """Run one side effect once: skip if recorded, else call (with key) and record."""
        if self.store.step_done(key):
            return self.store.step_result(key)
        result = await fn(*args)
        self.store.mark_step(key, ticket_id, result if isinstance(result, dict | list | str | int | bool) else str(result))
        return result

    def _finish(self, ticket_id: str, status: str, summary: str, state: str = "done", **extra: Any) -> dict[str, Any]:
        self.store.save_ticket(ticket_id, state=state, status=status, summary=summary, **extra)
        return {"status": status, "summary": summary}

    async def _execute(self, ticket_id: str, *, approved: bool = False) -> dict[str, Any]:
        row = self.store.ticket(ticket_id)
        decision = decision_from_json(row["decision_json"])
        context = json.loads(row["context_json"] or "{}")
        policy = self.book.by_version(decision.policy_version)
        s, t = self.services, ticket_id
        rules = ",".join(decision.rules)

        if decision.kind == "ask_identification":
            await self._step(f"reply:{t}:ask", t, s.reply, t, replies.ask_identification(policy), f"reply:{t}:ask")
            await self._step(f"status:{t}:ask", t, s.set_status, t, "waiting_on_customer", f"status:{t}:ask")
            return self._finish(t, "handled", f"asked for order number or email [R9] ({policy.version})")

        if decision.kind == "handoff":
            note = f"Handed to a person [R11]: {decision.reason}. Policy {policy.version}."
            await self._step(f"note:{t}:handoff", t, s.note, t, note, f"note:{t}:handoff")
            await self._step(f"status:{t}:handoff", t, s.set_status, t, "with_person", f"status:{t}:handoff")
            await self._step(f"reply:{t}:handoff", t, s.reply, t, replies.handoff(policy), f"reply:{t}:handoff")
            return self._finish(t, "handled", f"handed to a person [R11]: {decision.reason}")

        if decision.kind == "decline":
            await self._step(f"reply:{t}:decline", t, s.reply, t, replies.decline(decision, policy), f"reply:{t}:decline")
            await self._step(f"status:{t}:decline", t, s.set_status, t, "solved", f"status:{t}:decline")
            return self._finish(t, "handled", f"declined [{rules}]: {decision.reason}")

        order_id = context["order_id"]
        rkey = context.get("return_key", order_id)

        # R3: replacement first; out of stock means the fallback refund (or credit, for gifts).
        replacement_sent = False
        if decision.replacement_line_ids and (not decision.needs_approval or approved):
            out_of_stock = False
            for line_id in decision.replacement_line_ids:
                key = f"replacement:{order_id}:{line_id}"
                sent = await self._step(key, t, s.replacement, order_id, line_id, key)
                out_of_stock = out_of_stock or sent is False
                replacement_sent = replacement_sent or sent is True
            if out_of_stock:
                decision = with_approval(apply_replacement_fallback(decision), policy)
                replacement_sent = False
                self.store.save_ticket(t, decision=decision)

        if decision.needs_approval and not approved:
            key = f"approval:{rkey}"
            summary = (
                f"{'Refund' if decision.refund_cents >= decision.credit_cents else 'Store credit'} of "
                f"{fmt(decision.approval_amount_cents)} on order {order_id} (ticket {t}) under "
                f"[{rules}], policy {policy.version}. {decision.reason}"
            )
            approval_id = await self._step(key, t, s.request_approval, policy.approval_channel,
                                           decision.approval_amount_cents, _short(summary, 480), key,
                                           str(context.get("order_id") or t))
            # Record the approval at once: its decision can arrive before the note below is written
            # (Run 2: three approval.decided webhooks found no ticket and were answered "rejected").
            self.store.save_ticket(t, state="awaiting_approval", approval_id=str(approval_id))
            note = f"Waiting for approval {approval_id} in {policy.approval_channel}: {summary}"
            await self._step(f"note:{t}:approval", t, s.note, t, note, f"note:{t}:approval")
            return self._finish(
                t, "deferred",
                f"approval requested for {fmt(decision.approval_amount_cents)} [{rules}] ({policy.version})",
                state="awaiting_approval", approval_id=str(approval_id),
            )

        reason = f"[{rules}] {policy.version} ticket {t}"
        for line_id, cents in decision.refund_allocation:
            if cents <= 0:
                continue
            key = f"refund:{rkey}:{line_id}"
            if line_id == SHIPPING and context.get("shipping_line_id"):
                # Shipping is its own order line in this world: refund it by that line.
                await self._step(key, t, s.refund, order_id, context["shipping_line_id"], cents, key, reason)
            elif line_id == SHIPPING:
                await self._step(key, t, s.refund, order_id, None, cents, key, reason, True)
            else:
                await self._step(key, t, s.refund, order_id, line_id, cents, key, reason)
        if decision.credit_cents > 0:
            email = context.get("customer_email") or None
            customer = context.get("customer_id") or email
            allocation = [(lid, c) for lid, c in decision.credit_allocation if c > 0]
            if s.takes_line_id("credit") and allocation:
                # Credit tools that work per line (payments_credit_line) get one call per line.
                for line_id, cents in allocation:
                    if line_id == SHIPPING:
                        line_id = context.get("shipping_line_id") or line_id
                    key = f"credit:{rkey}:{line_id}"
                    await self._step(key, t, s.credit, order_id, cents, key, reason, email, line_id, customer)
            else:
                key = f"credit:{rkey}"
                await self._step(key, t, s.credit, order_id, decision.credit_cents, key, reason, email, None,
                                 customer)
        if decision.refund_cents or decision.credit_cents or replacement_sent:
            key = f"label:{rkey}"
            returned = [lid for lid, _ in (decision.refund_allocation + decision.credit_allocation
                                           + decision.replacement_allocation) if lid != SHIPPING]
            returned += [line.line_id for line in decision.lines if line.line_id != SHIPPING]
            await self._step(key, t, s.label, order_id, decision.free_label, key, returned[0] if returned else None)

        text = replies.completed(decision, policy, replacement_sent=replacement_sent, label_free=decision.free_label)
        await self._step(f"reply:{t}:done", t, s.reply, t, text, f"reply:{t}:done")
        waiting = decision.offer_credit_cents > 0 and not (decision.refund_cents or decision.credit_cents)
        status = "waiting_on_customer" if waiting else "solved"
        await self._step(f"status:{t}:done", t, s.set_status, t, status, f"status:{t}:done")

        bits = []
        if replacement_sent:
            bits.append("replacement sent")
        if decision.refund_cents:
            bits.append(f"refunded {fmt(decision.refund_cents)}")
        if decision.credit_cents:
            bits.append(f"credit {fmt(decision.credit_cents)}")
        if decision.offer_credit_cents:
            bits.append(f"offered {fmt(decision.offer_credit_cents)} credit or exchange")
        return self._finish(t, "handled", f"{', '.join(bits) or 'done'} [{rules}] ({policy.version})")

    # ---- approvals ------------------------------------------------------------------------------

    async def on_approval(self, payload: dict[str, Any], virtual_now: str | None, request_id: str | None) -> dict[str, Any]:
        event_id = str(payload.get("event_id") or request_id or "")
        approval_id = str(payload.get("approval_id") or payload.get("id") or "")
        seen = self.store.event(event_id) if event_id else None
        if seen is not None:
            return seen
        row = self.store.ticket_by_approval(approval_id) if approval_id else None
        if row is None and self.ticket_id_of(payload):
            row = self.store.ticket(self.ticket_id_of(payload))
        if row is None and payload.get("subject"):
            # We send the order id as the approval's subject: match a ticket waiting on that order.
            subject = str(payload["subject"])
            waiting = [r for r in self.store.tickets_in_state("awaiting_approval")
                       if subject in (str(r.get("order_id") or ""), r["ticket_id"])]
            row = waiting[0] if len(waiting) == 1 else None
        if row is None:
            # Not ours yet, or not at all. Not cached as the answer: a retry of this webhook, or the
            # approval status check, can still finish the ticket once its request is recorded.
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
            decision_value = payload.get("decision", payload.get("status", payload.get("approved", "")))
            approved = str(decision_value).strip().lower() in APPROVED
            try:
                if approved:
                    self.store.save_ticket(ticket_id, state="retrying_approved")
                    result = await self._execute(ticket_id, approved=True)
                    result = {**result, "summary": f"approved: {result['summary']}"}
                else:
                    self.store.save_ticket(ticket_id, state="retrying_rejected")
                    result = await self._rejected(ticket_id)
            except ServiceError as exc:
                result = {"status": "deferred", "summary": f"approval received; finishing in the background ({exc})"}
                if event_id:
                    self.store.save_event(event_id, result)
                return result
            if event_id:
                self.store.save_event(event_id, result)
            return result

    async def _rejected(self, ticket_id: str) -> dict[str, Any]:
        """DEFAULT: when the team rejects, no money moves and a person takes the ticket."""
        row = self.store.ticket(ticket_id)
        policy = self.book.by_version(row["policy_version"])
        t, s = ticket_id, self.services
        await self._step(f"note:{t}:rejected", t, s.note, t, "Approval rejected; no refund made. Passed to the team.",
                         f"note:{t}:rejected")
        await self._step(f"status:{t}:rejected", t, s.set_status, t, "with_person", f"status:{t}:rejected")
        await self._step(f"reply:{t}:rejected", t, s.reply, t, replies.approval_rejected(policy), f"reply:{t}:rejected")
        return self._finish(t, "handled", "approval rejected: no money moved, handed to a person [R10]")

    # ---- background ---------------------------------------------------------------------------

    async def check_approvals(self, wait_s: float = 10.0) -> int:
        """Safety net for a lost approval.decided webhook: ask team chat for the status of approvals we
        have waited on for wait_s seconds (real time). A decided approval is handled exactly like the
        webhook (same path, deduplicated by event id); a webhook arriving later finds it already done."""
        now = time.monotonic()
        decided = 0
        for row in self.store.tickets_in_state("awaiting_approval"):
            approval_id = row.get("approval_id")
            if not approval_id:
                continue
            first_seen = self._approval_seen.setdefault(approval_id, now)
            last = self._approval_polled.get(approval_id, 0.0)
            if now - first_seen < wait_s or now - last < wait_s:
                continue
            self._approval_polled[approval_id] = now
            try:
                status = await self.services.approval_status(approval_id)
            except ServiceError as exc:
                log.info("approval %s: status check failed (%s)", approval_id, exc)
                continue
            if status is None or not (status in APPROVED or status in REJECTED):
                continue  # still pending, or a word we do not trust: keep waiting for the webhook
            log.info("approval %s decided (%s) by status check; no webhook seen yet", approval_id, status)
            await self.on_approval({"approval_id": approval_id, "decision": status,
                                    "event_id": f"status-check:{approval_id}"}, None, None)
            decided += 1
        return decided

    async def retry_pending(self) -> int:
        """Finish tickets left in a retrying state. Returns how many were finished."""
        finished = 0
        for state in ("retrying", "retrying_approved", "retrying_rejected"):
            for row in self.store.tickets_in_state(state):
                ticket_id = row["ticket_id"]
                async with self._lock(ticket_id):
                    try:
                        if state == "retrying":
                            fresh = self.store.ticket(ticket_id)
                            if not fresh["decision_json"]:
                                await self._decide(ticket_id, {}, fresh["virtual_now"], "")
                            await self._execute(ticket_id)
                        elif state == "retrying_approved":
                            await self._execute(ticket_id, approved=True)
                        else:
                            await self._rejected(ticket_id)
                        finished += 1
                    except ServiceError as exc:
                        if not exc.transient:
                            self._give_up(ticket_id, exc)
                        else:
                            log.info("ticket %s still waiting on a service: %s", ticket_id, exc)
                    except RetryLater as exc:
                        log.info("ticket %s still waiting on a service: %s", ticket_id, exc)
        return finished
