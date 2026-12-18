"""The box-desk decision: plain code, no model. Same facts, same decision.

Inputs: the order (with its delivery time and zone), the subscription, the order's money, the kitchen's
packing cutoffs, what the customer asked for (from extraction), when the ticket was opened and the
policy version pinned to it. Output: a Decision with the steps to take (each with an idempotency key
from the business action), the reply sentences and the rules it rests on.

Defaults taken where the client has not said otherwise are marked DEFAULT.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta

from box_desk.model import (
    MONEY_ACTIONS,
    SUBSCRIPTION_ACTIONS,
    Cutoffs,
    Decision,
    Item,
    Money,
    Order,
    Reading,
    RequestedAction,
    Step,
    Subscription,
    format_week,
    to_local,
    week_start,
)
from box_desk.money import fmt
from box_desk.policy import PolicyVersion

WORD = re.compile(r"[a-z0-9]+")


def _sorted_rules(rules: set[str]) -> tuple[str, ...]:
    return tuple(sorted(rules, key=lambda r: int(r[1:]) if r[1:].isdigit() else 99))


def _tokens(text: str) -> set[str]:
    return {t for t in WORD.findall(text.lower()) if len(t) > 2}


def _slug(*parts: str) -> str:
    text = "|".join(p.strip().lower() for p in parts if p)
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def match_items(order: Order, names: tuple[str, ...]) -> list[Item]:
    """The order's lines (never fees) the customer named: the exact catalogue name, else the best word
    overlap. With one non-fee line on the order and no name given, that line."""
    lines = [i for i in order.items if not i.is_fee]
    if not names:
        return lines if len(lines) == 1 else []
    found: list[Item] = []
    for name in names:
        exact = [i for i in lines if i.name.strip().lower() == name.strip().lower()]
        best = exact[0] if exact else None
        if best is None:
            words, score = _tokens(name), 0
            for item in lines:
                overlap = len(_tokens(item.name) & words)
                if overlap > score:
                    best, score = item, overlap
        if best is not None and best not in found:
            found.append(best)
    return found


def menu_meal(sub: Subscription | None, meal: str) -> str | None:
    """The menu's own name for the meal the customer asked for (best word overlap), if the menu lists it."""
    words = _tokens(meal)
    best, score = None, 0
    for name in (sub.meals if sub else {}):
        overlap = len(_tokens(name) & words)
        if overlap > score:
            best, score = name, overlap
    return best


def meal_allergens(sub: Subscription, meal: str) -> tuple[str, ...] | None:
    """The allergens of a meal when the subscription's menu lists it; None when we cannot tell."""
    name = menu_meal(sub, meal)
    return sub.meals[name] if name is not None else None


def ask_identification(policy: PolicyVersion) -> Decision:
    return Decision(
        kind="ask", rules=("B11",), policy_version=policy.version, status="pending",
        lines=("To help with this we need your order number or the email address on your account. "
               "Please reply with either and we will take it from there.",),
        reason="no order number and no email matching an order",
    )


def handoff(policy: PolicyVersion, reasons: list[str], channel: str | None = None) -> Decision:
    return Decision(
        kind="handoff", rules=("B9",), policy_version=policy.version, status="open",
        lines=("Thanks for letting us know. A member of our team will look at this personally and get back "
               "to you soon.",),
        reason="; ".join(reasons), handoff_channel=channel or policy.ops_channel,
    )


def decide(
    order: Order,
    sub: Subscription | None,
    money: Money | None,
    cutoffs: Cutoffs,
    reading: Reading,
    *,
    opened_at: datetime,
    policy: PolicyVersion,
) -> Decision:
    # B9: what a person must decide.
    reasons = []
    channel = policy.ops_channel
    if reading.injury_or_reaction:
        reasons.append("illness, injury or allergic reaction reported")
    if reading.legal_threat:
        reasons.append("legal threat")
    if reading.invoice_question:
        reasons.append("office invoice question")
        channel = policy.office_channel
    if order.office and policy.office_handling == "person":
        reasons.append("office customer (handled by the office accounts team)")
        channel = policy.office_channel
    if not reading.actions:
        reasons.append("request not recognised as a skip, pause, cancel, swap, address change or missing/spoiled item")
    if reasons:
        return handoff(policy, reasons, channel)

    tz = order.tz or policy.default_tz
    opened_local = to_local(opened_at, tz)
    delivery = order.delivery_at
    cutoff = cutoffs.cutoff_for(delivery, policy.cutoff_hours_before_delivery) if delivery else None
    # B1: a change made after the cutoff cannot change that delivery's box (exactly at the cutoff is in time).
    past_cutoff = cutoff is not None and opened_local > cutoff
    sample = sub.week_sample if sub else None
    next_week = format_week(delivery.date(), sample) if delivery else None
    sub_id = (sub.subscription_id if sub else None) or order.subscription_id

    steps: list[Step] = []
    lines: list[str] = []
    rules: set[str] = set()
    asks = declines = 0
    exceptions: list[str] = []
    sym = policy.currency_symbol

    def week_for(action: RequestedAction) -> tuple[str | None, bool]:
        """(week value, is it the delivery's own week)."""
        if action.week:
            try:
                named = date.fromisoformat(action.week[:10])
            except ValueError:
                named = None
            if named is not None:
                value = format_week(named, sample)
                return value, value == next_week
        return next_week, True

    for action in reading.actions:
        kind = action.type
        if kind in SUBSCRIPTION_ACTIONS and not sub_id:
            return handoff(policy, [f"{kind} asked for, but the order has no subscription"])

        if kind == "skip":
            week, this_box = week_for(action)
            rules.add("B2")
            if week is None:
                asks += 1
                lines.append("Which week's box would you like to skip? Please reply with the delivery date.")
                continue
            if this_box and past_cutoff:
                rules.add("B1")
                declines += 1
                lines.append(f"The box for the week of {week} was already past its packing cutoff when you wrote, "
                             "so it will still be delivered; we could not skip it.")
                continue
            steps.append(Step("skip", f"skip:{sub_id}:{week}", {"subscription_id": sub_id, "week": week},
                              ("B2",), week=week, label=f"skip {week}"))
            lines.append(f"Your box for the week of {week} is skipped.")

        elif kind == "pause":
            rules.add("B3")
            base = delivery.date() if delivery else opened_local.date()
            until_date = None
            if action.until:
                try:
                    until_date = date.fromisoformat(action.until[:10])
                except ValueError:
                    until_date = None
            weeks = action.pause_weeks
            if until_date is None and weeks:
                if policy.max_pause_weeks and weeks > policy.max_pause_weeks:
                    weeks = policy.max_pause_weeks
                    lines.append(f"Pauses can be up to {policy.max_pause_weeks} weeks, so we paused for that long.")
                # Paused for n boxes: the first box back is n weeks after the next one (or the one after it).
                start = base + timedelta(days=7) if past_cutoff else base
                until_date = start + timedelta(days=7 * weeks)
            if until_date is None:
                asks += 1
                lines.append("Until which week would you like to pause your deliveries?")
                continue
            until = format_week(until_date, sample)
            steps.append(Step("pause", f"pause:{sub_id}:{until}", {"subscription_id": sub_id, "until_week": until},
                              ("B3",), week=next_week, label=f"pause until {until}"))
            if past_cutoff and delivery:
                rules.add("B1")
                lines.append(f"Your deliveries are paused until the week of {until}. The box for the week of "
                             f"{next_week} was already past its packing cutoff, so it will still arrive.")
            else:
                lines.append(f"Your deliveries are paused until the week of {until}.")

        elif kind == "cancel":
            rules.add("B4")
            steps.append(Step("cancel", f"cancel:{sub_id}", {"subscription_id": sub_id}, ("B4",), week=next_week,
                              label="cancel"))
            if past_cutoff and delivery:
                rules.add("B1")
                lines.append(f"Your subscription is cancelled. The box for the week of {next_week} was already past "
                             "its packing cutoff, so it will still arrive and be charged as usual.")
            else:
                lines.append("Your subscription is cancelled; no further boxes will be sent.")

        elif kind == "swap":
            rules.add("B5")
            if not action.meal:
                asks += 1
                lines.append("Which meal would you like instead? Please reply with its name.")
                continue
            week, this_box = week_for(action)
            if this_box and past_cutoff:
                rules.add("B1")
                declines += 1
                lines.append(f"The box for the week of {week} was already past its packing cutoff when you wrote, "
                             "so we could not change its meals.")
                continue
            customer_allergens = {a.lower() for a in (sub.allergens if sub else ())}
            allergens = meal_allergens(sub, action.meal) if sub else None
            if allergens is not None and customer_allergens & {a.lower() for a in allergens}:
                declines += 1
                clash = ", ".join(sorted(customer_allergens & {a.lower() for a in allergens}))
                lines.append(f"We can't swap in {action.meal}: it contains {clash}, which is on your allergy list.")
                exceptions.append(f"swap refused (allergen {clash}) on subscription {sub_id}")
                continue
            if allergens is None and customer_allergens and policy.swap_unknown_allergens == "person":
                return handoff(policy, [f"swap to {action.meal!r} for a customer with allergens "
                                        f"({', '.join(sorted(customer_allergens))}); the meal's allergens are unknown"])
            meal = menu_meal(sub, action.meal) or action.meal  # the menu's own spelling when it lists the meal
            steps.append(Step("swap", f"swap:{sub_id}:{week}:{_slug(meal)}",
                              {"subscription_id": sub_id, "meal": meal, "week": week},
                              ("B5",), week=week, label=f"swap to {meal}"))
            lines.append(f"Your box for the week of {week} will have {meal}.")

        elif kind == "address":
            rules.add("B6")
            if not action.address:
                asks += 1
                lines.append("What is the new delivery address? Please reply with the full address.")
                continue
            if past_cutoff:
                rules.add("B1")
                declines += 1
                lines.append("Your box was already past its packing cutoff when you wrote, so it is going to the "
                             "address on the order; please reply if you need help with this delivery.")
                exceptions.append(f"address change after cutoff on order {order.order_id}")
                continue
            steps.append(Step("address", f"address:{order.order_id}:{_slug(action.address)}",
                              {"order_id": order.order_id, "address": action.address}, ("B6",), week=next_week,
                              label="address change"))
            lines.append(f"Your delivery address is updated to: {action.address}.")

        elif kind in MONEY_ACTIONS:
            rules.add("B7")
            if kind == "allergen":
                rules.add("B5")
            if action.whole_order:
                items = list(order.items)  # the whole box never arrived: every line, fees included
            else:
                items = match_items(order, action.items)
            if not items:
                what = "a meal with a declared allergen" if kind == "allergen" else f"{kind} items"
                return handoff(policy, [f"{what} not matched to the order's items"])
            names = ", ".join(i.name for i in items)
            if kind == "spoiled" and policy.spoiled_photo_required and not reading.photo:
                asks += 1
                lines.append(f"We're sorry about the spoiled {names}. Could you reply with a photo of it? As soon as "
                             "we have it we'll put this right.")
                continue
            amount = 0
            for item in items:
                if action.count and item.qty > 1 and len(items) == 1:
                    amount += item.unit_cents * min(action.count, item.qty)
                else:
                    amount += item.price_cents
            remedy = policy.spoiled_remedy if kind == "spoiled" else policy.missing_remedy
            if reading.wants == "credit":
                remedy = "credit"
            left = money.remaining_cents if money is not None else amount
            if left <= 0:
                declines += 1
                lines.append("This order has already been fully refunded or credited, so there is nothing more "
                             "to refund.")
                continue
            if amount > left:
                amount = left
            label = "the whole order (never arrived)" if action.whole_order else names
            exceptions.append(f"{kind}: {label} (order {order.order_id})")
            op = "credit" if remedy == "credit" else "refund"
            steps.append(Step(op, f"{op}:{order.order_id}:{kind}:"
                                  f"{'whole' if action.whole_order else _slug(*sorted(i.name for i in items))}",
                              {"order_id": order.order_id, "amount": amount,
                               "reason": f"{kind} items: {label}"[:200]},
                              ("B7",), money_cents=amount, label=f"{op} {fmt(amount, sym)}"))
            if action.whole_order:
                what = "Sorry your box never arrived."
            elif kind == "allergen":
                what = f"We're sorry your box had {names}, which contains an allergen you told us about."
            else:
                what = f"We're sorry about the {'missing' if kind == 'missing' else 'spoiled'} {names}."
            if op == "credit":
                cash = " Store credit can't be paid out as cash." if reading.wants == "refund" else ""
                lines.append(f"{what} We've added {fmt(amount, sym)} store credit to your account.{cash}")
            else:
                lines.append(f"{what} We've refunded {fmt(amount, sym)} to the card you paid with; it can take a "
                             "few days to show.")

    money_total = sum(s.money_cents for s in steps)
    channels: list[str] = []
    gate_all = False
    if steps and order.office and policy.office_handling == "approval":
        channels.append(policy.office_channel)  # office orders: any refund or change waits for the office team
        gate_all = True
    if money_total > policy.approval_limit_cents:
        channels.append(policy.approval_channel)
    needs_approval = bool(channels)
    if needs_approval:
        rules.add("B8")
    if steps:
        kind = "act"
    elif asks:
        kind = "ask"
    else:
        kind = "decline"
    return Decision(
        kind=kind, rules=_sorted_rules(rules), policy_version=policy.version, steps=tuple(steps),
        lines=tuple(lines), needs_approval=needs_approval,
        approval_amount_cents=money_total if needs_approval else 0,
        status="pending" if asks else "solved",
        reason="; ".join(s.label for s in steps) or "; ".join(lines)[:200],
        exceptions=tuple(exceptions), approval_channels=tuple(dict.fromkeys(channels)), gate_all=gate_all,
    )
