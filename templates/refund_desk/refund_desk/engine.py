"""The refund decision: plain code, no model. Same facts, same decision.

Inputs are the order (from payments), what the customer is returning and why (from extraction),
the customer's recent returns (from the help desk), the ticket's opening date and the policy
version pinned to the ticket. Output is a Decision with final amounts and the rules it rests on.

Defaults taken where the policy is silent are marked DEFAULT and listed in the mold.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from refund_desk.model import (
    HALDEN_ERROR_REASONS,
    SHIPPING,
    Decision,
    LineOutcome,
    Order,
    OrderLine,
    ReturnLine,
    ReturnRequest,
)
from refund_desk.money import fraction_of, percent_of
from refund_desk.policy import PolicyVersion


def _sorted_rules(rules: set[str]) -> tuple[str, ...]:
    return tuple(sorted(rules, key=lambda r: int(r[1:]) if r[1:].isdigit() else 99))


def ask_identification(policy: PolicyVersion) -> Decision:
    return Decision(
        kind="ask_identification",
        rules=("R9",),
        policy_version=policy.version,
        reason="no order number and no email matching an order",
    )


def handoff_reasons(order: Order, request: ReturnRequest, recent_returns: int, policy: PolicyVersion) -> list[str]:
    reasons = []
    if request.injury_or_safety:
        reasons.append("injury or safety incident")
    if request.legal_threat:
        reasons.append("legal threat")
    if order.open_dispute:
        reasons.append("open payment dispute")
    if recent_returns > policy.repeat_returns_limit:
        reasons.append(f"{recent_returns} returns in the last {policy.repeat_returns_days} days")
    return reasons


def _item_value(line: OrderLine, returned: ReturnLine) -> tuple[int, set[str]]:
    """What the returned item is worth: the line price, or its kit share (R12)."""
    if returned.part_ids and line.kit_parts:
        parts = {p.part_id: p for p in line.kit_parts}
        chosen = [parts[pid] for pid in returned.part_ids if pid in parts]
        total_list = sum(p.list_price_cents for p in line.kit_parts)
        if chosen and len(chosen) < len(line.kit_parts) and total_list > 0:
            share = fraction_of(line.price_paid_cents, sum(p.list_price_cents for p in chosen), total_list)
            return share, {"R12"}
    return line.price_paid_cents, set()


def _decide_line(
    line: OrderLine, returned: ReturnLine, request: ReturnRequest, order: Order, opened_on: date, policy: PolicyVersion
) -> LineOutcome:
    days = (opened_on - order.delivered_on).days
    value, rules = _item_value(line, returned)
    gift = order.gift or request.gift_recipient
    halden_error = request.reason in HALDEN_ERROR_REASONS

    # R3: defects (and, by DEFAULT, damage on arrival and wrong items) are covered for a year,
    # worn or not, final sale or not: replacement first.
    if halden_error and days <= policy.defect_cover_days:
        rules |= {"R3", "R5"}
        if gift:
            rules.add("R8")
        amount = min(value, line.remaining_cents)
        if amount < value:
            rules.add("R6")
        return LineOutcome(line.line_id, line.name, "replacement", amount, _sorted_rules(rules), note=f"day {days}")

    if line.final_sale:
        return LineOutcome(line.line_id, line.name, "decline", 0, ("R4",), note="final sale, not defective")

    if returned.condition == "used":
        return LineOutcome(line.line_id, line.name, "decline", 0, ("R1", "R2"), note="used, not defective")

    if days > policy.late_window_end_days:
        return LineOutcome(line.line_id, line.name, "decline", 0, ("R2",), note=f"day {days}, after day 60")

    amount = value
    if returned.missing_parts:
        amount -= percent_of(amount, policy.incomplete_deduction_pct)
        rules.add("R7")
    capped = min(amount, line.remaining_cents)
    if capped < amount:
        rules.add("R6")
    amount = capped

    window = policy.window_days(order.delivered_on)
    if days <= window:
        rules.add("R1")
        if gift:
            rules.add("R8")
            return LineOutcome(line.line_id, line.name, "credit", amount, _sorted_rules(rules), note=f"day {days}")
        return LineOutcome(line.line_id, line.name, "refund", amount, _sorted_rules(rules), note=f"day {days}")

    rules.add("R2")
    return LineOutcome(
        line.line_id, line.name, "offer_credit_or_exchange", amount, _sorted_rules(rules), note=f"day {days}"
    )


def _deduct(allocation: list[list], fee: int) -> int:
    """Take the fee from the allocation lines in order; returns what could not be taken."""
    for item in allocation:
        take = min(item[1], fee)
        item[1] -= take
        fee -= take
        if fee == 0:
            break
    return fee


def decide(
    order: Order,
    request: ReturnRequest,
    *,
    recent_returns: int,
    opened_on: date,
    policy: PolicyVersion,
) -> Decision:
    reasons = handoff_reasons(order, request, recent_returns, policy)
    if reasons:
        return Decision(kind="handoff", rules=("R11",), policy_version=policy.version, reason="; ".join(reasons))

    outcomes: list[LineOutcome] = []
    for returned in request.lines:
        line = order.line(returned.line_id)
        if line is None:
            continue
        outcomes.append(_decide_line(line, returned, request, order, opened_on, policy))

    if not outcomes:
        # DEFAULT: we cannot tell which item is being returned; a person decides.
        return Decision(
            kind="handoff",
            rules=("R11",),
            policy_version=policy.version,
            reason="could not match the returned item to a line of the order",
        )

    rules: set[str] = set()
    for outcome in outcomes:
        rules |= set(outcome.rules)

    if all(o.outcome == "decline" for o in outcomes):
        return Decision(
            kind="decline",
            rules=_sorted_rules(rules),
            policy_version=policy.version,
            lines=tuple(outcomes),
            reason="; ".join(f"{o.name}: {o.note}" for o in outcomes),
        )

    halden_error = request.reason in HALDEN_ERROR_REASONS
    refund_alloc = [[o.line_id, o.amount_cents] for o in outcomes if o.outcome == "refund"]
    credit_alloc = [[o.line_id, o.amount_cents] for o in outcomes if o.outcome == "credit"]
    offer_alloc = [[o.line_id, o.amount_cents] for o in outcomes if o.outcome == "offer_credit_or_exchange"]
    replacement = [o for o in outcomes if o.outcome == "replacement"]

    # R5: the label fee is deducted once per return, unless the return is Halden Trail's error.
    free_label = halden_error
    if not halden_error and policy.label_fee_cents > 0 and (refund_alloc or credit_alloc or offer_alloc):
        rules.add("R5")
        fee = policy.label_fee_cents
        for bucket in (refund_alloc, credit_alloc, offer_alloc):
            fee = _deduct(bucket, fee)
            if fee == 0:
                break

    refund_cents = sum(a for _, a in refund_alloc)
    credit_cents = sum(a for _, a in credit_alloc)
    offer_cents = sum(a for _, a in offer_alloc)
    if offer_cents and policy.late_credit_bonus_pct:
        offer_cents += percent_of(offer_cents, policy.late_credit_bonus_pct)

    gift = order.gift or request.gift_recipient
    fallback_alloc: tuple[tuple[str, int], ...] = ()
    if replacement:
        fallback_alloc = tuple((o.line_id, o.amount_cents) for o in replacement)
        if order.shipping_fee_cents:
            fallback_alloc += ((SHIPPING, order.shipping_fee_cents),)  # R5: shipping refunded
    replacement_ids = tuple(o.line_id for o in replacement)

    decision = Decision(
        kind="act",
        rules=_sorted_rules(rules),
        policy_version=policy.version,
        refund_cents=refund_cents,
        credit_cents=credit_cents,
        offer_credit_cents=offer_cents,
        replacement_line_ids=replacement_ids,
        replacement_fallback_refund_cents=sum(a for _, a in fallback_alloc),
        replacement_allocation=fallback_alloc,
        replacement_fallback_is_credit=gift,
        free_label=free_label,
        lines=tuple(outcomes),
        refund_allocation=tuple((lid, a) for lid, a in refund_alloc if a > 0),
        credit_allocation=tuple((lid, a) for lid, a in credit_alloc if a > 0),
        reason="; ".join(f"{o.name}: {o.outcome} ({o.note})" for o in outcomes),
    )

    # R3: if the customer has already declined a replacement, the fallback applies now.
    if replacement and request.declines_replacement:
        decision = apply_replacement_fallback(decision)

    return with_approval(decision, policy)


def apply_replacement_fallback(decision: Decision) -> Decision:
    """Replacement out of stock or declined: refund the item in full (credit for gifts)."""
    if not decision.replacement_line_ids:
        return decision
    amount = decision.replacement_fallback_refund_cents
    if decision.replacement_fallback_is_credit:
        return replace(
            decision,
            credit_cents=decision.credit_cents + amount,
            credit_allocation=decision.credit_allocation + decision.replacement_allocation,
            replacement_line_ids=(),
            replaced_by_fallback=True,
        )
    return replace(
        decision,
        refund_cents=decision.refund_cents + amount,
        refund_allocation=decision.refund_allocation + decision.replacement_allocation,
        replacement_line_ids=(),
        replaced_by_fallback=True,
    )


def with_approval(decision: Decision, policy: PolicyVersion) -> Decision:
    """R10: any single refund or credit strictly above the limit waits for approval."""
    biggest = max(decision.refund_cents, decision.credit_cents)
    if biggest > policy.approval_limit_cents:
        rules = set(decision.rules) | {"R10"}
        return replace(decision, needs_approval=True, approval_amount_cents=biggest, rules=_sorted_rules(rules))
    return replace(decision, needs_approval=False, approval_amount_cents=0)


def cap_to_requested(decision: Decision, requested_cents: int | None, policy: PolicyVersion) -> Decision:
    """Never refund more than the customer asked for. Only a plain refund is capped (not credit,
    replacement or an offer), and approval is re-checked on the capped amount."""
    if (
        decision.kind != "act"
        or not requested_cents
        or requested_cents >= decision.refund_cents
        or decision.credit_cents
        or decision.offer_credit_cents
        or decision.replacement_line_ids
    ):
        return decision
    left, allocation = requested_cents, []
    for line_id, cents in decision.refund_allocation:
        take = min(cents, left)
        left -= take
        if take > 0:
            allocation.append((line_id, take))
    reason = f"capped at the {requested_cents / 100:.2f} the customer asked for"
    capped = replace(
        decision,
        refund_cents=requested_cents,
        refund_allocation=tuple(allocation),
        rules=_sorted_rules(set(decision.rules) - {"R10"}),
        reason=f"{decision.reason}; {reason}" if decision.reason else reason,
    )
    return with_approval(capped, policy)
