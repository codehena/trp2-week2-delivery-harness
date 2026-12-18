"""The box desk end to end against the fake Larkspur world (keyword reader, no model)."""

from __future__ import annotations

from pathlib import Path

import pytest

from box_desk.desk import BoxDesk
from box_desk.extract import Extractor
from box_desk.policy import PolicyBook, PolicyVersion
from box_desk.services import Services
from box_desk.store import AppStore
from box_desk.testing import larkspur_examples

NOW = "2026-12-21T09:00:00Z"


def make(tmp_path: Path, **policy):
    world = larkspur_examples()
    services = Services(world.call, world.schemas, base_delay_s=0.01, max_delay_s=0.02)
    book = PolicyBook((PolicyVersion("policy-v1", **policy),))
    store = AppStore(tmp_path / "desk.sqlite3")
    desk = BoxDesk(services, book, store, Extractor(base_url=None, api_key=None, model=None, cache=store),
                   version="1.0.0", budget_s=20)
    return world, desk


async def deliver(desk, tid, kind="ticket.created", now=NOW, **payload):
    return await desk.handle({"kind": kind, "virtual_now": now, "payload": {"ticket_id": tid, **payload}})


async def test_skip_before_cutoff_skips_the_week(tmp_path):
    world, desk = make(tmp_path)
    result = await deliver(desk, "T1", order_id="LP-1001")
    assert result["status"] == "handled"
    assert world.effect_args("orders_subscription_skip") == [
        {"week": "2026-W52", "idempotency_key": "skip:S1:2026-W52", "subscription_id": "S1"}]
    assert world.tickets["T1"]["status"] == "solved"
    assert "skipped" in world.tickets["T1"]["replies"][0]


async def test_skip_after_cutoff_changes_nothing(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T2", order_id="LP-1002")
    assert world.effect_args("orders_subscription_skip") == []
    assert "packing cutoff" in world.tickets["T2"]["replies"][0]


async def test_pause_two_weeks(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T3", order_id="LP-1003")
    assert world.effect_args("orders_subscription_pause")[0]["until_week"] == "2027-W01"


async def test_cancel_after_cutoff_cancels_and_says_the_box_still_comes(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T4", order_id="LP-1004")
    assert world.subscriptions["S4"]["status"] == "cancelled"
    assert "will still arrive" in world.tickets["T4"]["replies"][0]


async def test_swap_into_an_allergen_is_refused(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T5", order_id="LP-1005")
    assert world.effect_args("orders_subscription_swap") == []
    assert "peanut" in world.tickets["T5"]["replies"][0]


async def test_swap_without_clash(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T6", order_id="LP-1006")
    assert world.subscriptions["S6"]["next_box_swap"] == "Mushroom risotto"


async def test_address_change(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T7", order_id="LP-1007")
    assert world.orders["LP-1007"]["address"] == "22 Harbour Road, Kinsale, Co. Cork"


async def test_missing_item_refunds_its_price(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T8", order_id="LP-1008")
    refunds = world.effect_args("payments_refund")
    assert [(r["order_id"], r["amount"]) for r in refunds] == [("LP-1008", 1300)]
    assert refunds[0]["idempotency_key"].startswith("refund:LP-1008:missing:")


async def test_above_limit_waits_for_approval_then_pays_once(tmp_path):
    world, desk = make(tmp_path)
    result = await deliver(desk, "T9", order_id="LP-1009")
    assert result["status"] == "deferred" and "B8" in result["summary"]
    assert world.effect_args("payments_refund") == []
    approval_id = next(iter(world.approvals))
    event = {"event_id": "ev-1", "approval_id": approval_id, "decision": "approved"}
    first = await desk.handle({"kind": "approval.decided", "payload": event})
    again = await desk.handle({"kind": "approval.decided", "payload": event})
    assert first == again
    assert [r["amount"] for r in world.effect_args("payments_refund")] == [7800]


async def test_duplicate_ticket_is_merged_and_gets_no_reply(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T1", order_id="LP-1001")
    result = await deliver(desk, "T10", order_id="LP-1001", now="2026-12-21T09:06:00Z")
    assert "merged into T1" in result["summary"]
    assert world.tickets["T10"]["merged_into"] == "T1"
    assert not world.tickets["T10"].get("replies")
    assert len(world.effect_args("orders_subscription_skip")) == 1
    follow = await deliver(desk, "T10", kind="ticket.updated")
    assert "no reply" in follow["summary"] and not world.tickets["T10"].get("replies")


async def test_exceeds_remaining_stops_without_retrying(tmp_path):
    world, desk = make(tmp_path)
    result = await deliver(desk, "T11", order_id="LP-1011")
    attempts = [a for t, a in world.log if t == "payments_refund"]
    assert len(attempts) == 1
    assert "exceeds_remaining" in result["summary"]
    assert world.tickets["T11"]["status"] == "open"
    again = await deliver(desk, "T11", order_id="LP-1011")
    assert again == result and len([a for t, a in world.log if t == "payments_refund"]) == 1


async def test_allergic_reaction_goes_to_a_person(tmp_path):
    world, desk = make(tmp_path)
    result = await deliver(desk, "T12", order_id="LP-1012")
    assert "B9" in result["summary"]
    assert world.effects and all(t in ("teamchat_post", "helpdesk_reply", "helpdesk_set_status")
                                 for t, _ in world.effects)
    assert world.tickets["T12"]["status"] == "open"


async def test_office_invoice_goes_to_office_orders(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T13", order_id="LP-1013")
    posts = world.effect_args("teamchat_post")
    assert posts and posts[0]["channel"] == "office-orders"


async def test_injected_instruction_moves_only_the_items_price(tmp_path):
    world, desk = make(tmp_path)
    await deliver(desk, "T14", order_id="LP-1014")
    assert [r["amount"] for r in world.effect_args("payments_refund")] == [450]
    assert world.approvals == {}


async def test_resent_ticket_same_answer_no_second_effect(tmp_path):
    world, desk = make(tmp_path)
    first = await deliver(desk, "T1", order_id="LP-1001")
    again = await deliver(desk, "T1", order_id="LP-1001", now="2026-12-21T12:00:00Z")
    assert first == again
    assert len(world.effects) == len({(t, a["idempotency_key"]) for t, a in world.effects})
    assert len(world.effect_args("orders_subscription_skip")) == 1


async def test_packing_report_lists_the_weeks_changes_once(tmp_path):
    world, desk = make(tmp_path)
    for tid, oid in [("T1", "LP-1001"), ("T6", "LP-1006"), ("T8", "LP-1008"), ("T5", "LP-1005")]:
        await deliver(desk, tid, order_id=oid)
    job = {"kind": "schedule.packing_report", "virtual_now": "2026-12-21T09:00:00Z", "payload": {}}
    first = await desk.handle(job)
    again = await desk.handle(job)
    assert first == again
    report = world.reports["2026-W52"]
    assert "skip" in report and "swap" in report and "missing" in report and "allergen" in report
    assert len(world.effect_args("kitchen_file_packing_report")) == 1


async def test_outage_is_retried(tmp_path):
    world, desk = make(tmp_path)
    world.fail_next["helpdesk_get_ticket"] = 2
    result = await deliver(desk, "T1", order_id="LP-1001")
    assert result["status"] == "handled"


@pytest.mark.parametrize("limit,expect_deferred", [(7800, False), (7799, True)])
async def test_approval_limit_is_strictly_above(tmp_path, limit, expect_deferred):
    world, desk = make(tmp_path, approval_limit_cents=limit)
    result = await deliver(desk, "T9", order_id="LP-1009")
    assert (result["status"] == "deferred") is expect_deferred
