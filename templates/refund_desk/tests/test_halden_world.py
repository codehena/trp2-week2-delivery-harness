"""The desk against Halden Trail's real operation names and arguments (from the world viewer):
payments_refund_line / payments_credit_line / helpdesk_set_ticket_status / payments_label(line_id) /
helpdesk_customer_returns(days, customer) / payments_find_orders(query), amounts in US cents.
The worked examples must move the same money as against the guide-named fake world."""

from typing import Any

from refund_desk.desk import RefundDesk
from refund_desk.extract import Extractor
from refund_desk.money import cents_from_dollars
from refund_desk.policy import HALDEN_V1, PolicyBook
from refund_desk.services import Services
from refund_desk.store import AppStore
from refund_desk.testing import FakeWorld, halden_examples

S, I, B = {"type": "string"}, {"type": "integer", "description": "US cents"}, {"type": "boolean"}
KEY = {"type": "string"}


def op(required: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": required, "required": sorted(required)}


HALDEN_SCHEMAS = {
    "helpdesk_note": op({"text": S, "ticket_id": S, "idempotency_key": KEY}),
    "helpdesk_reply": op({"text": S, "ticket_id": S, "idempotency_key": KEY}),
    "helpdesk_get_ticket": op({"ticket_id": S}),
    "helpdesk_customer_returns": op({"days": {"type": "integer"}, "customer": S}),
    "helpdesk_set_ticket_status": op({"status": {"type": "string", "enum": ["open", "waiting_on_customer",
                                                                            "with_person", "solved"]},
                                      "ticket_id": S, "idempotency_key": KEY}),
    "payments_label": op({"free": B, "line_id": S, "order_id": S, "idempotency_key": KEY}),
    "payments_exchange": op({"sku": S, "line_id": S, "order_id": S, "idempotency_key": KEY}),
    "payments_get_order": op({"order_id": S}),
    "payments_credit_line": op({"amount": I, "reason": S, "line_id": S, "customer": S, "order_id": S,
                                "idempotency_key": KEY}),
    "payments_find_orders": op({"query": S}),
    "payments_refund_line": op({"amount": I, "reason": S, "line_id": S, "order_id": S, "idempotency_key": KEY}),
    "payments_replacement": op({"line_id": S, "order_id": S, "idempotency_key": KEY}),
    "teamchat_post": op({"text": S, "channel": S, "idempotency_key": KEY}),
    "teamchat_get_approval": op({"approval_id": S}),
    "teamchat_request_approval": op({"amount": I, "reason": S, "channel": S, "subject": S, "idempotency_key": KEY}),
    "policy_list": op({}),
    "policy_read": op({"page_id": S}),
}


class HaldenWorld:
    """Checks every call against Halden's published arguments, then plays it on the guide-named fake."""

    def __init__(self, inner: FakeWorld):
        self.inner = inner
        self.schemas = HALDEN_SCHEMAS
        self.calls: list[tuple[str, dict]] = []

    async def call(self, tool: str, args: dict) -> Any:
        schema = self.schemas[tool]
        props, required = schema["properties"], schema["required"]
        missing = [r for r in required if r not in args]
        extra = [k for k in args if k not in props]
        bad = [k for k, v in args.items() if props.get(k, {}).get("type") == "integer" and not isinstance(v, int)]
        enum = [k for k, v in args.items() if "enum" in props.get(k, {}) and v not in props[k]["enum"]]
        assert not (missing or extra or bad or enum), f"{tool}: invalid_args {missing=} {extra=} {bad=} {enum=}"
        self.calls.append((tool, args))
        w, a = self.inner, dict(args)
        if tool == "helpdesk_set_ticket_status":
            return await w.call("helpdesk_set_status", a)
        if tool == "helpdesk_customer_returns":
            return await w.call("helpdesk_customer_returns", {"email": a["customer"], "days": a["days"]})
        if tool == "payments_find_orders":
            return await w.call("payments_find_orders", {"email": a["query"]})
        if tool == "payments_refund_line":
            shipping = a["line_id"] == "shipping"
            return await w.call("payments_refund", {
                "order_id": a["order_id"], "amount": a["amount"] / 100, "idempotency_key": a["idempotency_key"],
                "reason": a["reason"], **({"include_shipping": True} if shipping else {"line_id": a["line_id"]})})
        if tool == "payments_credit_line":
            return await w.call("payments_credit", {"order_id": a["order_id"], "amount": a["amount"] / 100,
                                                    "idempotency_key": a["idempotency_key"], "reason": a["reason"]})
        if tool == "payments_label":
            return await w.call("payments_label", {"order_id": a["order_id"], "free": a["free"],
                                                   "idempotency_key": a["idempotency_key"]})
        if tool == "teamchat_request_approval":
            return await w.call("teamchat_request_approval", {"channel": a["channel"], "amount": a["amount"] / 100,
                                                              "summary": a["reason"],
                                                              "idempotency_key": a["idempotency_key"]})
        return await w.call(tool, a)


def make(tmp_path, world):
    services = Services(world.call, world.schemas, base_delay_s=0.01, max_delay_s=0.02)
    store = AppStore(tmp_path / "app.sqlite3")
    extractor = Extractor(base_url=None, api_key=None, model=None, cache=store)
    return RefundDesk(services, PolicyBook((HALDEN_V1,)), store, extractor, version="1.0.0", budget_s=5)


async def run_examples(tmp_path, world) -> dict[str, Any]:
    desk = make(tmp_path, world)
    out = {}
    for n in range(1, 11):
        result = await desk.handle({"request_id": f"r-T{n}", "kind": "ticket.created",
                                    "virtual_now": "2026-12-14T09:00:00Z", "payload": {"ticket_id": f"T{n}"}})
        out[f"T{n}"] = (result["status"], result["summary"])
    return out


def money(fake: FakeWorld) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for tool, args in fake.effects:
        kind = {"payments_refund": "refund", "payments_credit": "credit"}.get(tool)
        if kind:
            entry = totals.setdefault(args["order_id"], {"refund": 0, "credit": 0})
            entry[kind] += cents_from_dollars(args["amount"])
    return totals


async def test_worked_examples_move_the_same_money_with_haldens_real_tools(tmp_path):
    guide = halden_examples()
    expected = await run_examples(tmp_path / "guide", guide)
    real_fake = halden_examples()
    real = HaldenWorld(real_fake)
    got = await run_examples(tmp_path / "real", real)
    assert got == expected
    assert money(real_fake) == money(guide)
    used = {tool for tool, _ in real.calls}
    assert {"payments_refund_line", "helpdesk_set_ticket_status", "helpdesk_reply"} <= used
    assert "payments_credit_line" in used  # E7: the gift return is store credit
    labels = [args for tool, args in real.calls if tool == "payments_label"]
    assert labels and all(args["line_id"] for args in labels)


async def test_capabilities_resolve_to_haldens_names():
    services = Services(lambda *_: None, HALDEN_SCHEMAS)
    assert services.tool_for("refund") == "payments_refund_line"
    assert services.tool_for("credit") == "payments_credit_line"
    assert services.tool_for("set_status") == "helpdesk_set_ticket_status"
    assert services.tool_for("get_order") == "payments_get_order"
    assert services.tool_for("find_orders") == "payments_find_orders"
    assert services.tool_for("customer_returns") == "helpdesk_customer_returns"
    assert services.minor_units is True


def test_shipping_line_is_read_as_shipping():
    from refund_desk.services import normalize_order

    order = normalize_order({"order_id": "HT-9", "delivered_on": "2026-12-01", "lines": [
        {"line_id": "L1", "name": "Tent", "price_paid": 18000, "list_price": 18000, "remaining": 18000},
        {"line_id": "S1", "kind": "shipping", "name": "Shipping", "price_paid": 995},
    ]}, minor_units=True)
    assert [line.line_id for line in order.lines] == ["L1"]
    assert order.shipping_fee_cents == 995 and order.shipping_line_id == "S1"
    order2 = normalize_order({"order_id": "HT-9", "lines": [], "shipping_line": {"line_id": "S2", "price_paid": 500}},
                             minor_units=True)
    assert order2.shipping_line_id == "S2" and order2.shipping_fee_cents == 500
