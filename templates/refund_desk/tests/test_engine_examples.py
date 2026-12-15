"""The brief's worked examples E1–E10 and the change-order examples, as decisions."""

from datetime import date, datetime, timezone

import pytest

from refund_desk.engine import apply_replacement_fallback, decide, with_approval
from refund_desk.model import KitPart, Order, OrderLine, ReturnLine, ReturnRequest
from refund_desk.policy import HALDEN_V1, PolicyBook, halden_holiday

CHANGE_AT = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
V2 = halden_holiday(CHANGE_AT)
BOOK = PolicyBook((HALDEN_V1, V2))
TICKET_DAY = date(2026, 12, 14)


def order(price, delivered, *, final_sale=False, gift=False, shipping=0, dispute=False, kit=(), refunded=0):
    return Order(
        order_id="HT-1",
        customer_email="c@example.com",
        delivered_on=delivered,
        lines=(OrderLine("L1", "item", price, final_sale, refunded, tuple(kit)),),
        gift=gift,
        shipping_fee_cents=shipping,
        open_dispute=dispute,
    )


def request(reason="changed_mind", condition="unused", **kw):
    parts = kw.pop("parts", ())
    missing = kw.pop("missing_parts", False)
    return ReturnRequest(lines=(ReturnLine("L1", tuple(parts), condition, missing),), reason=reason, **kw)


def run(o, r, *, opened=TICKET_DAY, recent=0, policy=HALDEN_V1):
    return decide(o, r, recent_returns=recent, opened_on=opened, policy=policy)


def test_e1_refund_less_label():
    d = run(order(18000, date(2026, 12, 1)), request())
    assert (d.kind, d.refund_cents, d.needs_approval) == ("act", 17200, False)
    assert set(d.rules) == {"R1", "R5"}


def test_e2_needs_approval_above_250():
    d = run(order(42000, date(2026, 11, 28)), request())
    assert d.refund_cents == 41200 and d.needs_approval and d.approval_amount_cents == 41200
    assert set(d.rules) == {"R1", "R5", "R10"}


def test_e3_late_return_offers_credit_or_exchange():
    d = run(order(16000, date(2026, 10, 20)), request(wants="refund"))
    assert d.refund_cents == 0 and d.offer_credit_cents == 15200 and not d.needs_approval
    assert set(d.rules) == {"R2", "R5"}


def test_e4_defect_replacement_first_then_full_refund_with_shipping():
    d = run(order(4500, date(2026, 12, 10), shipping=695), request("damaged_on_arrival"), opened=date(2026, 12, 11))
    assert d.replacement_line_ids == ("L1",) and d.free_label and d.refund_cents == 0
    assert d.replacement_fallback_refund_cents == 5195
    fallback = with_approval(apply_replacement_fallback(d), HALDEN_V1)
    assert fallback.refund_cents == 5195 and not fallback.needs_approval


def test_e5_final_sale_declined():
    d = run(order(2000, date(2026, 12, 9), final_sale=True), request())
    assert d.kind == "decline" and d.rules == ("R4",)


def test_e7_gift_gets_credit_less_label():
    d = run(order(9000, date(2026, 12, 4), gift=True), request(wants="refund"))
    assert d.refund_cents == 0 and d.credit_cents == 8200
    assert {"R8", "R5"} <= set(d.rules)


def test_e8_injury_goes_to_a_person():
    d = run(order(11000, date(2026, 11, 24)), request("defective", injury_or_safety=True))
    assert d.kind == "handoff" and d.rules == ("R11",)


def test_e9_kit_part_share_less_label():
    kit = (KitPart("pot", "pot", 8000), KitPart("pan", "pan", 6000))
    d = run(order(12000, date(2026, 12, 2), kit=kit), request(parts=("pan",)))
    assert d.refund_cents == 4343
    assert {"R12", "R1", "R5"} <= set(d.rules)


def test_e10_too_many_returns_goes_to_a_person():
    d = run(order(3500, date(2026, 12, 6)), request(), recent=4)
    assert d.kind == "handoff"
    assert run(order(3500, date(2026, 12, 6)), request(), recent=3).kind == "act"


# ---- boundaries -------------------------------------------------------------------------------


@pytest.mark.parametrize(("delivered", "kind"), [(date(2026, 11, 14), "refund"), (date(2026, 11, 13), "offer")])
def test_day_30_inside_day_31_outside(delivered, kind):
    d = run(order(10000, delivered), request())
    assert (d.refund_cents > 0) == (kind == "refund")


def test_day_60_offer_day_61_decline():
    assert run(order(10000, date(2026, 10, 15)), request()).offer_credit_cents == 9200
    assert run(order(10000, date(2026, 10, 14)), request()).kind == "decline"


def test_exactly_250_needs_no_approval():
    d = run(order(25800, date(2026, 12, 1)), request())
    assert d.refund_cents == 25000 and not d.needs_approval


def test_incomplete_return_deducts_15_percent_then_label():
    d = run(order(10000, date(2026, 12, 1)), request(missing_parts=True))
    assert d.refund_cents == 10000 - 1500 - 800 and "R7" in d.rules


def test_cap_by_what_is_left_to_refund():
    d = run(order(10000, date(2026, 12, 1), refunded=9500), request())
    assert d.refund_cents == 0 and "R6" in d.rules


def test_used_item_not_defective_is_declined():
    assert run(order(10000, date(2026, 12, 1)), request(condition="used")).kind == "decline"


def test_final_sale_defective_is_covered():
    d = run(order(2000, date(2026, 12, 9), final_sale=True), request("defective"))
    assert d.replacement_line_ids == ("L1",)


def test_open_dispute_goes_to_a_person():
    assert run(order(10000, date(2026, 12, 1), dispute=True), request()).kind == "handoff"


# ---- the change order -------------------------------------------------------------------------


def test_policy_pinned_by_ticket_opening_time():
    assert BOOK.for_ticket(datetime(2026, 12, 14, 11, 59, tzinfo=timezone.utc)).version == "policy-v1"
    assert BOOK.for_ticket(CHANGE_AT).version == "policy-v2-holiday"


def test_after_change_e1_needs_approval_at_150():
    d = run(order(18000, date(2026, 12, 1)), request(), policy=V2)
    assert d.refund_cents == 17200 and d.needs_approval


def test_after_change_e3_credit_offer_gets_10_percent_bonus():
    d = run(order(16000, date(2026, 10, 20)), request(), policy=V2)
    assert d.offer_credit_cents == 16720


def test_after_change_holiday_delivery_gets_45_days():
    delivered = date(2026, 11, 15)
    opened = date(2026, 12, 30)  # day 45
    assert run(order(10000, delivered), request(), opened=opened, policy=V2).refund_cents == 9200
    assert run(order(10000, delivered), request(), opened=opened, policy=HALDEN_V1).refund_cents == 0


def test_after_change_non_holiday_delivery_keeps_30_days():
    delivered = date(2026, 11, 10)
    assert run(order(10000, delivered), request(), opened=date(2026, 12, 11), policy=V2).refund_cents == 0


def test_policy_book_round_trips_as_json():
    assert PolicyBook.from_json(BOOK.to_json()) == BOOK
