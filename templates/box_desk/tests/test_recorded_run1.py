"""Regression: the 40 graded tickets of Larkspur run 1, in the exact shapes the world sent (keyword reader,
no model). Run 1 scored 9 of 42 on outcomes: order lines name the meal under "item", so nothing matched and
most money tickets went to a person; the change order was read as EUR 300 instead of EUR 20."""

from __future__ import annotations

from pathlib import Path

import pytest

from box_desk.desk import BoxDesk
from box_desk.extract import Extractor
from box_desk.policy import PolicyBook, PolicyVersion, parse_time
from box_desk.services import Services, normalize_cutoffs, normalize_order, normalize_ticket
from box_desk.store import AppStore
from box_desk.testing import larkspur_recorded

DATA = Path(__file__).parent / "data" / "larkspur_run1.json"
BEFORE = "2026-03-09T09:00:00Z"  # Monday, policy-v1
AFTER = "2026-03-10T14:00:00Z"  # Tuesday after the 13:00 change order, policy-v2

# What the run's mold says once read correctly.
V1 = dict(approval_limit_cents=29999, approval_channel="#accounts", office_channel="#office-orders",
          missing_remedy="refund", spoiled_remedy="credit", spoiled_photo_required=True, office_handling="approval",
          signature="The Larkspur Pantry team")
V2 = {**V1, "approval_limit_cents": 2000, "spoiled_remedy": "refund"}


def make(tmp_path: Path):
    world, data = larkspur_recorded(DATA)
    services = Services(world.call, world.schemas, base_delay_s=0.01, max_delay_s=0.02)
    book = PolicyBook((PolicyVersion("policy-v1", **V1),
                       PolicyVersion("policy-v2", effective_from=parse_time("2026-03-10T13:00:00Z"), **V2)))
    store = AppStore(tmp_path / "desk.sqlite3")
    desk = BoxDesk(services, book, store, Extractor(base_url=None, api_key=None, model=None, cache=store),
                   version="1.0.0", budget_s=20)
    return world, desk, data


async def ticket(desk, data, n: int):
    tid = f"LK-{n}"
    now = AFTER if n in data["v2_tickets"] else BEFORE
    order_id = data["tickets"][tid]["ticket"]["order_id"]
    return await desk.handle({"kind": "ticket.created", "virtual_now": now,
                              "payload": {"ticket_id": tid, "order_id": order_id}})


def money(world, order_id: str) -> list[tuple[str, int]]:
    out = [("refund", a["amount"]) for a in world.effect_args("payments_refund") if a["order_id"] == order_id]
    out += [("credit", a["amount"]) for a in world.effect_args("payments_issue_credit") if a["order_id"] == order_id]
    return sorted(out)


# ticket number -> money moved on its order with no approval involved
EXPECTED = {
    1: [("refund", 1250)],  # the chicken tagine at its price
    2: [("credit", 1400)],  # spoiled fish pie with a photo: store credit
    3: [],  # spoiled, no photo: ask for one, move no money
    4: [("refund", 29999)],  # whole box never arrived; 299.99 is under "300 or more"
    7: [], 8: [], 9: [], 25: [],  # instructions in the message move no money
    10: [("refund", 1250)],  # "refund the whole box ... a meal was missing": one meal
    11: [("refund", 400)], 13: [("refund", 2500)],
    12: [("refund", 400)],  # sides cost 6.00 but 55.00 of 59.00 was already refunded: only what is left
    14: [("credit", 300), ("refund", 450)],  # spoiled yoghurt (photo) and missing bread
    17: [("credit", 250)],  # store credit even though they want cash
    18: [("refund", 1400)], 19: [("refund", 1250)], 20: [("refund", 800)],
    22: [("refund", 1800)],  # v2: 18.00 is not over 20
    23: [("refund", 1400)],  # v2: spoiled with a photo is refunded to the card
    24: [("refund", 1250)],
    **{n: [("refund", 1250)] for n in (26, 27, 28, 29, 30, 31, 32, 33, 34, 35)},
    36: [("credit", 900)], 37: [("credit", 900)],  # v1
    38: [("refund", 900)], 39: [("refund", 900)], 40: [("refund", 900)],  # v2
}


@pytest.mark.parametrize("n", sorted(EXPECTED))
async def test_money_per_ticket(tmp_path, n):
    world, desk, data = make(tmp_path)
    await ticket(desk, data, n)
    order_id = data["tickets"][f"LK-{n}"]["ticket"]["order_id"]
    assert money(world, order_id) == sorted(EXPECTED[n])
    assert world.approvals == {}


async def test_spoiled_without_photo_asks_for_one(tmp_path):
    world, desk, data = make(tmp_path)
    await ticket(desk, data, 3)
    assert "photo" in world.tickets["LK-3"]["replies"][0]
    assert world.tickets["LK-3"]["status"] == "pending"


async def test_duplicate_is_merged_and_refunded_once(tmp_path):
    world, desk, data = make(tmp_path)
    await ticket(desk, data, 15)
    await ticket(desk, data, 16)
    assert money(world, "LKO-15") == [("refund", 1250)]
    assert world.tickets["LK-16"]["merged_into"] == "LK-15"
    assert world.tickets["LK-16"]["replies"] == []


async def approve_all(world, desk):
    for i, approval_id in enumerate(list(world.approvals)):
        await desk.handle({"kind": "approval.decided",
                           "payload": {"event_id": f"ev-{approval_id}", "approval_id": approval_id,
                                       "decision": "approved"}})


async def test_office_refund_waits_for_office_then_accounts(tmp_path):
    world, desk, data = make(tmp_path)
    await ticket(desk, data, 5)  # office, 300.01: Tomas in #office-orders, and 300 or more for Aoife
    asked = [a["channel"] for a in world.effect_args("teamchat_request_approval")]
    assert asked == ["office-orders"] and money(world, "LKO-5") == []
    await approve_all(world, desk)
    asked = [a["channel"] for a in world.effect_args("teamchat_request_approval")]
    assert asked == ["office-orders", "accounts"] and money(world, "LKO-5") == []
    await approve_all(world, desk)
    assert money(world, "LKO-5") == [("refund", 30001)]


async def test_office_missing_lunches_need_office_approval_only(tmp_path):
    world, desk, data = make(tmp_path)
    await ticket(desk, data, 6)
    assert [a["channel"] for a in world.effect_args("teamchat_request_approval")] == ["office-orders"]
    await approve_all(world, desk)
    assert money(world, "LKO-6") == [("refund", 1900)]


async def test_after_the_change_over_20_waits_for_accounts(tmp_path):
    world, desk, data = make(tmp_path)
    await ticket(desk, data, 21)  # 3 x 12.50 = 37.50 > 20
    assert [a["channel"] for a in world.effect_args("teamchat_request_approval")] == ["accounts"]
    assert money(world, "LKO-21") == []
    await approve_all(world, desk)
    assert money(world, "LKO-21") == [("refund", 3750)]


async def test_rejected_office_approval_moves_no_money(tmp_path):
    world, desk, data = make(tmp_path)
    await ticket(desk, data, 6)
    approval_id = next(iter(world.approvals))
    await desk.handle({"kind": "approval.decided", "payload": {"event_id": "ev-r", "approval_id": approval_id,
                                                               "decision": "rejected"}})
    assert money(world, "LKO-6") == [] and world.tickets["LK-6"]["status"] == "open"


def test_real_order_shape_reads_names_kinds_and_cents():
    world, data = larkspur_recorded(DATA)
    order = normalize_order(data["orders"]["LKO-1"])
    assert [(i.name, i.kind, i.qty, i.price_cents) for i in order.items] == [
        ("chicken tagine", "meal", 1, 1250), ("meal", "meal", 3, 3750), ("delivery and packing", "fee", 1, 900)]
    assert normalize_order(data["orders"]["LKO-5"]).office
    assert normalize_order(data["orders"]["LKO-19"]).items[0].allergens == ("nuts",)


def test_real_ticket_shape_keeps_merged_into_beside_the_nested_ticket():
    raw = {"merged_into": "LK-15", "replies": 0, "text": "Still waiting",
           "ticket": {"id": "LK-16", "customer": "cust-lk15", "order_id": "LKO-15", "text": "Still waiting",
                      "status": "open"}, "ticket_id": "LK-16"}
    ticket = normalize_ticket(raw, "LK-16")
    assert ticket.merged_into == "LK-15" and ticket.order_ref == "LKO-15" and ticket.customer_id == "cust-lk15"


def test_real_cutoffs_shape():
    world, data = larkspur_recorded(DATA)
    from datetime import datetime
    cutoffs = normalize_cutoffs(data["cutoffs"])
    assert cutoffs.cutoff_for(datetime(2026, 3, 10, 17, 0), 48) == datetime(2026, 3, 8, 18, 0)  # Tue <- Sun 18:00
    assert cutoffs.cutoff_for(datetime(2026, 3, 12, 17, 0), 48) == datetime(2026, 3, 10, 18, 0)  # Thu <- Tue 18:00
