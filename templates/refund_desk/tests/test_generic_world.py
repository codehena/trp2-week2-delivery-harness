"""The desk against a world that is not Halden: the factory-contract-check world's published schemas
(payments_get / payments_refund(amount, reason) / payments_issue_credit, helpdesk statuses
open|pending|solved|closed, teamchat_request_approval(subject, reason), no helpdesk_note)."""

import json
from pathlib import Path

from refund_desk.desk import RefundDesk
from refund_desk.extract import Extractor
from refund_desk.policy import HALDEN_V1, PolicyBook
from refund_desk.services import Services, map_arguments
from refund_desk.store import AppStore

TOOLS = json.loads((Path(__file__).parent / "fixtures" / "contract_check_tools.json").read_text(encoding="utf-8"))
SCHEMAS = {t["name"]: t.get("inputSchema") or {} for t in TOOLS}
NOW = "2026-01-05T09:01:00Z"


class SchemaWorld:
    """Checks every call against the published schema (required fields, enums, integer amounts),
    the way Sim Hours answers invalid_args, and keeps state for a few orders and tickets."""

    def __init__(self) -> None:
        self.schemas = SCHEMAS
        self.calls: list[tuple[str, dict]] = []
        self.orders = {"CKO-1": {"order_id": "CKO-1", "customer_id": "c1", "paid": 4500, "refunded": 0,
                                 "credited": 0, "remaining": 4500}}
        self.tickets = {"CK-1": {"ticket_id": "CK-1", "ticket": {"ticket_id": "CK-1", "customer_id": "c1",
                                                                 "order_id": "CKO-1", "text": "", "status": "open",
                                                                 "created_at": NOW},
                                 "text": "Hi, the kettle arrived broken. Please refund it.", "replies": [],
                                 "merged_into": None}}
        self.refunds: list[dict] = []
        self.statuses: dict[str, str] = {}

    async def call(self, tool: str, args: dict) -> object:
        schema = self.schemas[tool]
        props = schema.get("properties") or {}
        missing = [r for r in schema.get("required") or [] if r not in args]
        extra = [k for k in args if k not in props]
        bad_enum = [k for k, v in args.items() if isinstance((props.get(k) or {}).get("enum"), list)
                    and v not in props[k]["enum"]]
        bad_int = [k for k, v in args.items() if (props.get(k) or {}).get("type") == "integer"
                   and not isinstance(v, int)]
        if missing or extra or bad_enum or bad_int:
            raise RuntimeError(f"{tool} error: invalid_args: {missing=} {extra=} {bad_enum=} {bad_int=}")
        self.calls.append((tool, args))
        if tool == "helpdesk_get_ticket":
            return self.tickets[args["ticket_id"]]
        if tool == "payments_get":
            return self.orders[args["order_id"]]
        if tool == "payments_refund":
            order = self.orders[args["order_id"]]
            if args["amount"] > order["remaining"]:
                raise RuntimeError("payments_refund error: exceeds_remaining")
            order["refunded"] += args["amount"]
            order["remaining"] -= args["amount"]
            self.refunds.append(args)
            return {"refund_id": "rf1", "status": "pending"}
        if tool == "helpdesk_set_status":
            self.statuses[args["ticket_id"]] = args["status"]
        return {"ok": True}


def make_desk(tmp_path):
    world = SchemaWorld()
    services = Services(world.call, world.schemas, base_delay_s=0.01, max_delay_s=0.02)
    store = AppStore(tmp_path / "app.sqlite3")
    extractor = Extractor(base_url=None, api_key=None, model=None, cache=store)
    return RefundDesk(services, PolicyBook((HALDEN_V1,)), store, extractor, version="1.0.0", budget_s=5), world


def test_capabilities_resolve_to_this_worlds_tools():
    services = Services(lambda *_: None, SCHEMAS)
    assert services.tool_for("get_order") == "payments_get"
    assert services.tool_for("credit") == "payments_issue_credit"
    assert services.tool_for("refund") == "payments_refund"
    assert services.tool_for("note") is None and services.tool_for("label") is None
    assert services.tool_for("customer_returns") is None
    assert services.minor_units is True


def test_arguments_fit_this_worlds_schemas():
    approval = map_arguments(SCHEMAS["teamchat_request_approval"], {
        "channel": "approvals", "amount": 30000, "summary": "Refund $300 on CKO-1", "reason": "Refund $300 on CKO-1",
        "subject": "CKO-1", "idempotency_key": "k"})
    assert approval == {"channel": "approvals", "subject": "CKO-1", "amount": 30000,
                        "reason": "Refund $300 on CKO-1", "idempotency_key": "k"}
    status = map_arguments(SCHEMAS["helpdesk_set_status"], {"ticket_id": "T", "status": "waiting_on_customer",
                                                           "idempotency_key": "k"})
    assert status["status"] == "pending"
    assert map_arguments(SCHEMAS["helpdesk_set_status"], {"status": "solved"})["status"] == "solved"


async def test_ticket_with_order_in_payload_is_refunded_in_minor_units(tmp_path):
    desk, world = make_desk(tmp_path)
    delivery = {"request_id": "CK-1", "kind": "ticket.created", "virtual_now": NOW,
                "payload": {"ticket_id": "CK-1", "order_id": "CKO-1"}}
    result = await desk.handle(delivery)
    assert result["status"] == "handled", result
    assert len(world.refunds) == 1
    refund = world.refunds[0]
    assert isinstance(refund["amount"], int) and 0 < refund["amount"] <= 4500 and refund["reason"]
    assert world.statuses.get("CK-1") in {"solved", "closed", "pending"}
    assert any(tool == "helpdesk_reply" for tool, _ in world.calls)
    again = await desk.handle({**delivery, "request_id": "CK-1-again"})
    assert again["status"] == "handled" and len(world.refunds) == 1


async def test_a_refusal_that_cannot_be_retried_stops(tmp_path):
    desk, world = make_desk(tmp_path)
    world.orders["CKO-1"]["remaining"] = 0  # every refund is refused: exceeds_remaining
    world.orders["CKO-1"]["paid"] = 4500
    result = await desk.handle({"request_id": "CK-1", "kind": "ticket.created", "virtual_now": NOW,
                                "payload": {"ticket_id": "CK-1", "order_id": "CKO-1"}})
    assert result["status"] in {"rejected", "handled"}
    assert desk.store.tickets_in_state("retrying") == []


def test_nested_order_totals_and_ticket_fields_are_found():
    from refund_desk.services import normalize_order, normalize_ticket

    order = normalize_order({"order_id": "CKO-9", "customer": {"id": "c9"},
                             "amounts": {"paid_minor": 4500, "refunded_minor": 500, "remaining_minor": 4000}},
                            minor_units=True)
    assert len(order.lines) == 1
    assert order.lines[0].price_paid_cents == 4500 and order.lines[0].remaining_cents == 4000
    ticket = normalize_ticket({"ticket_id": "T9", "ticket": {"ticket_id": "T9", "text": ""},
                               "customer": {"email": "Ana@Example.com", "id": "c9"}, "order": {"id": "x"},
                               "text": "Please refund the kettle."}, "T9")
    assert ticket.customer_email == "ana@example.com" and "kettle" in ticket.text


async def test_two_unreadable_tickets_are_not_one_request(tmp_path):
    desk, world = make_desk(tmp_path)
    world.tickets["CK-2"] = {**world.tickets["CK-1"], "ticket_id": "CK-2", "text": ""}
    world.tickets["CK-1"]["text"] = ""
    world.tickets["CK-2"]["ticket"] = {**world.tickets["CK-1"]["ticket"], "ticket_id": "CK-2"}
    first = await desk.handle({"request_id": "a", "kind": "ticket.created", "virtual_now": NOW,
                               "payload": {"ticket_id": "CK-1", "order_id": "CKO-1"}})
    second = await desk.handle({"request_id": "b", "kind": "ticket.created", "virtual_now": NOW,
                                "payload": {"ticket_id": "CK-2", "order_id": "CKO-1"}})
    import json
    context = json.loads(desk.store.ticket("CK-2")["context_json"] or "{}")
    assert "repeat_of" not in context, (first, second)


def test_requested_amount_is_read_only_when_plain():
    from refund_desk.extract import requested_amount_cents

    assert requested_amount_cents("Please refund order CKO-1, 10.00.") == 1000
    assert requested_amount_cents("Refund 5.00 on CKO-2 please.") == 500
    assert requested_amount_cents("Please refund the $1,250.00 tent") == 125000
    assert requested_amount_cents("I paid $180, refund $172 please") is None  # two amounts: not plain
    assert requested_amount_cents("The tent cost $180 and arrived torn") is None  # no refund asked


def test_refund_is_capped_at_the_amount_asked():
    from refund_desk.engine import cap_to_requested
    from refund_desk.model import Decision

    decision = Decision(kind="act", rules=("R1",), policy_version="v", refund_cents=1000,
                        refund_allocation=(("order", 1000),))
    capped = cap_to_requested(decision, 500, HALDEN_V1)
    assert capped.refund_cents == 500 and capped.refund_allocation == (("order", 500),)
    assert cap_to_requested(decision, 2000, HALDEN_V1) is decision


async def test_contract_check_tickets_refund_what_they_ask(tmp_path):
    from refund_desk.policy import PolicyVersion

    world = SchemaWorld()
    world.orders["CKO-1"] = {"order_id": "CKO-1", "paid": 1000, "refunded": 0, "credited": 0, "remaining": 1000}
    world.tickets["CK-1"]["text"] = "Refund 5.00 on CKO-1 please."
    services = Services(world.call, world.schemas, base_delay_s=0.01, max_delay_s=0.02)
    store = AppStore(tmp_path / "app.sqlite3")
    extractor = Extractor(base_url=None, api_key=None, model=None, cache=store)
    neutral = PolicyVersion(version="policy-v1", label_fee_cents=0, incomplete_deduction_pct=0)
    desk = RefundDesk(services, PolicyBook((neutral,)), store, extractor, version="1.0.0", budget_s=5)
    result = await desk.handle({"request_id": "CK-1", "kind": "ticket.created", "virtual_now": NOW,
                                "payload": {"ticket_id": "CK-1", "order_id": "CKO-1"}})
    assert result["status"] == "handled", result
    assert [r["amount"] for r in world.refunds] == [500]


async def test_no_fee_means_no_fee_sentence_and_no_r5(tmp_path):
    from refund_desk.policy import PolicyVersion

    world = SchemaWorld()
    world.tickets["CK-1"]["text"] = "Please refund order CKO-1, 45.00."
    services = Services(world.call, world.schemas, base_delay_s=0.01, max_delay_s=0.02)
    store = AppStore(tmp_path / "app.sqlite3")
    extractor = Extractor(base_url=None, api_key=None, model=None, cache=store)
    neutral = PolicyVersion(version="policy-v1", label_fee_cents=0, incomplete_deduction_pct=0, signature="Shop Support")
    desk = RefundDesk(services, PolicyBook((neutral,)), store, extractor, version="1.0.0", budget_s=5)
    result = await desk.handle({"request_id": "CK-1", "kind": "ticket.created", "virtual_now": NOW,
                                "payload": {"ticket_id": "CK-1", "order_id": "CKO-1"}})
    assert "R5" not in result["summary"]
    reply = next(args["text"] for tool, args in world.calls if tool == "helpdesk_reply")
    assert "label fee" not in reply and reply.rstrip().endswith("Shop Support")
