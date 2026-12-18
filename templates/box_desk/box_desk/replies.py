"""Customer replies from templates, not a model: the same decision always gets the same words."""

from __future__ import annotations

from box_desk.model import Decision
from box_desk.policy import PolicyVersion


def sign(body: str, policy: PolicyVersion) -> str:
    return f"Hello,\n\n{body}\n\n{policy.signature}"


def for_decision(decision: Decision, policy: PolicyVersion) -> str:
    return sign("\n\n".join(decision.lines) or "Thanks for getting in touch.", policy)


def awaiting_approval(policy: PolicyVersion) -> str:
    return sign("Thanks for letting us know. Our accounts team needs to approve this before we can complete it; "
                "we will confirm as soon as that is done.", policy)


def approval_rejected(policy: PolicyVersion) -> str:
    return sign("Thanks for your patience. A member of our team will review your request personally and get back "
                "to you soon.", policy)


def refused(policy: PolicyVersion) -> str:
    return sign("Thanks for getting in touch. We couldn't complete this automatically, so a member of our team "
                "will look at it personally and get back to you soon.", policy)
