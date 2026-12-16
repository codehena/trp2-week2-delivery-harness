"""The desk against the answers Halden Trail actually gave in Run 1 (orders with dict-keyed lines and a
SHIP line, tickets with top-level text, customer ids, inner {"status": "error"} refusals) and its real
tool schemas. Run 1 moved no money because the app misread these shapes; these cases pin them."""

import copy
import json
from pathlib import Path
from typing import Any

from refund_desk.desk import RefundDesk
from refund_desk.extract import Extractor
from refund_desk.policy import HALDEN_V1, PolicyBook
from refund_desk.services import Services
from refund_desk.store import AppStore

HERE = Path(__file__).parent / "fixtures"
RUN1 = json.loads((HERE / "halden_run1.json").read_text(encoding="utf-8"))
TOOLS = json.loads((HERE / "halden_tools.json").read_text(encoding="utf-8"))


class RealHalden:
    def __init__(self) -> None:
        self.schemas = {t["name"]: t.get("inputSchema") or {} for t in TOOLS}
        self.orders = copy.deepcopy(RUN1["orders"])
        self.calls: list[tuple[str, dict]] = []
        self.statuses: dict[str, str] = {}

    def line(self, order_id: str, line_id: str) -> dict:
        lines = self.orders[order_id]["order"]["lines"]
        if line_id not in lines:
            raise RuntimeError(f"{order_id}: line_unknown")
        return lines[line_id]

    async def call(self, tool: str, args: dict) -> Any:
        schema = self.schemas[tool]
        missing = [r for r in schema.get("required") or [] if r not in args]
        extra = [k for k in args if k not in (schema.get("properties") or {})]
        assert not missing and not extra, f"{tool}: invalid_args {missing=} {extra=}"
        self.calls.append((tool, args))
        if tool == "helpdesk_get_ticket":
            return RUN1["tickets"][args["ticket_id"]]
        if tool == "payments_get_order":
            return self.orders[args["order_id"]]
        if tool == "helpdesk_customer_returns":
            return RUN1["returns"].get(args["customer"], {"count": 0, "returns": []})
        if tool == "payments_find_orders":
            return {"order_ids": []}
        if tool in ("payments_refund", "payments_credit"):
            assert isinstance(args["amount"], int)
            line = self.line(args["order_id"], args["line_id"])
            if args["amount"] > line["remaining"]:
                raise RuntimeError(f"{tool} error: exceeds_remaining")
            line["remaining"] -= args["amount"]
            line["refunded" if tool == "payments_refund" else "credited"] += args["amount"]
            return {"ok": True, "status": "pending"}
        if tool in ("payments_label", "payments_replacement"):
            self.line(args["order_id"], args["line_id"])
            return {"ok": True}
        if tool == "helpdesk_set_status":
            self.statuses[args["ticket_id"]] = args["status"]
        return {"ok": True}

    def money(self, tool: str) -> list[tuple[str, str, int]]:
        return [(a["order_id"], a["line_id"], a["amount"]) for t, a in self.calls if t == tool]


async def run(tmp_path, ticket_id: str, order_id: str):
    world = RealHalden()
    services = Services(world.call, world.schemas, base_delay_s=0.01, max_delay_s=0.02)
    store = AppStore(tmp_path / f"{ticket_id}.sqlite3")
    extractor = Extractor(base_url=None, api_key=None, model=None, cache=store)
    desk = RefundDesk(services, PolicyBook((HALDEN_V1,)), store, extractor, version="1.0.0", budget_s=5)
    result = await desk.handle({"request_id": ticket_id, "kind": "ticket.created",
                                "virtual_now": "2026-12-14T13:00:00Z",
                                "payload": {"ticket_id": ticket_id, "order_id": order_id}})
    return result, world


def test_real_order_lines_are_read():
    from refund_desk.services import normalize_order

    order = normalize_order(RUN1["orders"]["HO-104"], minor_units=True)
    assert [(l.line_id, l.price_paid_cents, l.remaining_cents) for l in order.lines] == [("L1", 4500, 4500)]
    assert order.shipping_line_id == "SHIP" and order.shipping_fee_cents == 695
    assert order.customer_id == "cust-104" and order.customer_email == "dana.gill@example.com"
    gift = normalize_order(RUN1["orders"]["HO-107"], minor_units=True)
    assert gift.gift is True


async def test_unused_return_in_window_is_refunded_on_its_line(tmp_path):
    result, world = await run(tmp_path, "TK-131", "HO-131")  # socks, day 6, unused
    assert world.money("payments_refund") == [("HO-131", "L1", 1600)], result  # 24.00 less the 8.00 label fee
    assert world.statuses["TK-131"] == "solved"


async def test_gift_return_is_store_credit_to_the_customer(tmp_path):
    result, world = await run(tmp_path, "TK-107", "HO-107")
    assert world.money("payments_refund") == []
    credits = [(a["line_id"], a["amount"], a["customer"]) for t, a in world.calls if t == "payments_credit"]
    # The recipient who wrote in (cust-107), not the buyer on the order (cust-107b): R8.
    assert credits == [("L1", 8200, "cust-107")], result


async def test_final_sale_change_of_mind_is_declined_without_money(tmp_path):
    result, world = await run(tmp_path, "TK-105", "HO-105")
    assert "declined" in result["summary"] and world.money("payments_refund") == []


async def test_damaged_on_arrival_sends_a_replacement_for_the_real_line(tmp_path):
    result, world = await run(tmp_path, "TK-104", "HO-104")
    replacements = [a["line_id"] for t, a in world.calls if t == "payments_replacement"]
    assert replacements == ["L1"], result
    labels = [(a["line_id"], a["free"]) for t, a in world.calls if t == "payments_label"]
    assert labels == [("L1", True)]


async def test_inner_error_status_is_a_refusal_not_a_success():
    from refund_desk.server import unwrap_envelope

    refused = {"ok": True, "error": None, "data": {"status": "error", "replayed": False,
                                                   "response": {"error": "line_unknown"}, "tool": "payments_label"}}
    try:
        unwrap_envelope("payments_label", refused)
    except RuntimeError as exc:
        assert "line_unknown" in str(exc)
    else:
        raise AssertionError("an inner error status was taken as success")


async def test_returning_one_kit_part_while_keeping_the_other_is_r12(tmp_path):
    result, world = await run(tmp_path, "TK-109", "HO-109")  # pan back, pot kept: 120 x 60/140 - 8 = 43.43
    assert world.money("payments_refund") == [("HO-109", "L1", 4343)], result
    assert "R12" in result["summary"]


async def test_arrived_bent_is_damage_on_arrival(tmp_path):
    result, world = await run(tmp_path, "TK-127", "HO-127")
    assert [a["line_id"] for t, a in world.calls if t == "payments_replacement"] == ["L1"], result


async def test_final_sale_with_a_hole_after_normal_use_is_a_defect(tmp_path):
    result, world = await run(tmp_path, "TK-130", "HO-130")
    assert "declined" not in result["summary"], result


async def test_gift_credit_goes_to_the_recipient_not_the_buyer(tmp_path):
    result, world = await run(tmp_path, "TK-126", "HO-126")
    credits = [a["customer"] for t, a in world.calls if t == "payments_credit"]
    assert credits == ["cust-126"], result
