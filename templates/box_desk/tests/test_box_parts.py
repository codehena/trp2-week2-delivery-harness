"""Time zones, cutoffs, week formats and the shapes worlds return."""

from __future__ import annotations

from datetime import date, datetime, timezone

from box_desk.engine import decide
from box_desk.model import Cutoffs, Item, Order, Reading, RequestedAction, Subscription, format_week, to_local, zone
from box_desk.policy import PolicyVersion
from box_desk.services import normalize_cutoffs, normalize_money, normalize_order, normalize_subscription, ServiceError

POLICY = PolicyVersion("policy-v1")
CUTOFFS = normalize_cutoffs({"tz": "Europe/Dublin", "cutoffs": [
    {"delivery_day": "Thursday", "cutoff_day": "Tuesday", "cutoff_time": "18:00"}]})


def order(tz="Europe/Dublin", when=datetime(2026, 12, 24, 17, 0)):
    return Order("O1", "c1", "", "S1", when, tz, (Item("Granola", 450),))


def skip(opened: datetime, o: Order | None = None):
    return decide(o or order(), Subscription("S1", week_sample="2026-W52"), None, CUTOFFS,
                  Reading((RequestedAction("skip"),)), opened_at=opened, policy=POLICY)


def test_dublin_is_utc_in_winter_and_utc_plus_one_in_summer():
    assert to_local(datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc), "Europe/Dublin") == datetime(2026, 12, 22, 18, 0)
    assert to_local(datetime(2026, 7, 1, 17, 0, tzinfo=timezone.utc), "Europe/Dublin") == datetime(2026, 7, 1, 18, 0)
    assert zone("Not/AZone") is not None


def test_cutoff_exactly_at_the_minute_is_in_time_and_a_minute_later_is_not():
    assert skip(datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)).steps
    late = skip(datetime(2026, 12, 22, 18, 1, tzinfo=timezone.utc))
    assert not late.steps and "B1" in late.rules


def test_cutoff_uses_the_orders_zone():
    # 17:30 UTC is 18:30 in Paris (past a Tuesday 18:00 cutoff) but 17:30 in Dublin (in time).
    paris = skip(datetime(2026, 12, 22, 17, 30, tzinfo=timezone.utc), order(tz="Europe/Paris"))
    dublin = skip(datetime(2026, 12, 22, 17, 30, tzinfo=timezone.utc), order(tz="Europe/Dublin"))
    assert not paris.steps and dublin.steps


def test_week_format_follows_the_world():
    d = date(2026, 12, 24)
    assert format_week(d, "2026-W52") == "2026-W52"
    assert format_week(d, "2026-12-14") == "2026-12-21"
    assert format_week(d, None) == "2026-W52"
    assert format_week(date(2027, 1, 7), "2026-W52") == "2027-W01"


def test_cutoff_shapes():
    for raw in (
        {"tz": "Europe/Dublin", "cutoffs": [{"delivery_day": "Thursday", "cutoff": "Tuesday 18:00"}]},
        {"Thursday": "Tue 18:00"},
        {"cutoffs": {"thursday": {"day": "tuesday", "time": "6pm"}}},
        [{"day": "Thursday", "cutoff_local": "Tuesday 18:00"}],
        {"cutoffs": [{"delivery_day": "Thursday", "days_before": 2, "time": "18:00"}]},
    ):
        cut = normalize_cutoffs(raw).by_delivery_day[3]
        assert (cut.cutoff_day, cut.cutoff_time.hour) == (1, 18), raw


def test_unknown_cutoff_falls_back_to_hours_before():
    when = datetime(2026, 12, 24, 17, 0)
    assert Cutoffs("Europe/Dublin").cutoff_for(when, 48) == datetime(2026, 12, 22, 17, 0)


def test_order_shapes_and_minor_units():
    o = normalize_order({"order": {"id": "LP-1", "customer": "c9", "subscription": {"id": "S9"},
                                   "delivery_at": "2026-12-24T17:00:00Z", "tz": "Europe/Dublin",
                                   "lines": {"L1": {"meal": "Granola", "quantity": 2, "unit_price_minor": 450}},
                                   "customer_type": "office"}})
    assert (o.order_id, o.customer_id, o.subscription_id, o.office) == ("LP-1", "c9", "S9", True)
    assert o.items[0].price_cents == 900 and o.items[0].unit_cents == 450
    assert o.delivery_at == datetime(2026, 12, 24, 17, 0)
    m = normalize_money({"paid_minor": 5200, "refunded_minor": 1000})
    assert (m.paid_cents, m.remaining_cents) == (5200, 4200)


def test_subscription_week_sample_and_allergens():
    s = normalize_subscription({"subscription": {"id": "S1", "allergies": "Peanut, sesame",
                                                 "skipped_weeks": ["2026-W50"],
                                                 "menu": [{"name": "Satay", "contains": ["peanut"]}]}})
    assert s.allergens == ("peanut", "sesame") and s.week_sample == "2026-W50" and s.meals["Satay"] == ("peanut",)


def test_exceeds_remaining_is_recognised():
    assert ServiceError("payments_refund", "exceeds_remaining: too much").exceeds_remaining


def test_count_only_when_the_customer_states_one():
    from box_desk.extract import to_reading

    raw = {"actions": [{"type": "missing", "items": ["Salmon teriyaki"], "count": 1}]}
    assert to_reading(raw, "The salmon teriyaki was missing.", "model").actions[0].count is None
    assert to_reading(raw, "One of the two salmon teriyaki was missing.", "model").actions[0].count == 1
