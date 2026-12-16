"""Customer replies: plain, short, name the clause, signed by the team. Templates, not a model, so
the same decision always gets the same words."""

from __future__ import annotations

from refund_desk.model import Decision
from refund_desk.money import fmt
from refund_desk.policy import PolicyVersion


def _clauses(rules: tuple[str, ...]) -> str:
    rules = tuple(r for r in rules if r != "R10")
    if not rules:
        return "our returns policy"
    if len(rules) == 1:
        return f"clause {rules[0]} of our returns policy"
    return f"clauses {', '.join(rules[:-1])} and {rules[-1]} of our returns policy"


def _sign(body: str, policy: PolicyVersion) -> str:
    return f"Hello,\n\n{body}\n\n{policy.signature}"


def ask_identification(policy: PolicyVersion) -> str:
    return _sign(
        "Thanks for getting in touch. To look into your return we need your order number or the email "
        "address used for the order (clause R9 of our returns policy). Please reply with either and we "
        "will take it from there.",
        policy,
    )


def handoff(policy: PolicyVersion) -> str:
    return _sign(
        "Thanks for letting us know. A member of our team will look at this personally and get back to "
        "you soon (clause R11 of our returns policy).",
        policy,
    )


def awaiting_approval(decision: Decision, policy: PolicyVersion) -> str:
    return _sign(
        f"Thanks for your return request. Under {_clauses(decision.rules)} it qualifies for "
        f"{fmt(decision.approval_amount_cents)}. Amounts over {fmt(policy.approval_limit_cents)} need a quick "
        "approval from our team (clause R10), and we will confirm as soon as that is done.",
        policy,
    )


def decline(decision: Decision, policy: PolicyVersion) -> str:
    reasons = []
    for line in decision.lines:
        if "R4" in line.rules:
            reasons.append(f"{line.name} was a final-sale item, which cannot be returned unless defective (R4)")
        elif line.note.startswith("used"):
            reasons.append(f"{line.name} has been used, and returns need unused items in original condition (R1, R2)")
        else:
            reasons.append(f"{line.name} is outside our 60-day return period (R2)")
    return _sign(
        "Thanks for getting in touch. We're sorry, but we can't accept this return: " + "; ".join(reasons) + ".",
        policy,
    )


def completed(decision: Decision, policy: PolicyVersion, *, replacement_sent: bool, label_free: bool) -> str:
    parts = []
    if replacement_sent:
        parts.append("We're sending you a replacement")
    if decision.refund_cents:
        parts.append(f"we've refunded {fmt(decision.refund_cents)} to your original payment method")
    if decision.credit_cents:
        parts.append(f"we've issued {fmt(decision.credit_cents)} in store credit")
    if decision.offer_credit_cents:
        parts.append(
            f"as the return is after our {policy.refund_window_days}-day refund window we can offer "
            f"{fmt(decision.offer_credit_cents)} in store credit or an exchange; please reply with your choice"
        )
    if not parts:
        parts.append("we've reviewed your return")
    text = "; ".join(parts)
    text = text[0].upper() + text[1:]
    label = (
        "Your return label is free."
        if label_free
        else (f"The {fmt(policy.label_fee_cents)} return label fee has been deducted." if "R5" in decision.rules and policy.label_fee_cents > 0 else "")
    )
    body = f"{text}, under {_clauses(decision.rules)}."
    if label and (decision.refund_cents or decision.credit_cents or replacement_sent):
        body += " " + label
    return _sign(body, policy)


def approval_rejected(policy: PolicyVersion) -> str:
    return _sign(
        "Thanks for your patience. Our team has reviewed your return and a member of the team will be in "
        "touch with you directly about the next steps.",
        policy,
    )
