"""Shapes from the Sim Hours Factory guide: top-level ticket text, channel names without '#'."""

from refund_desk.services import normalize_ticket


def test_ticket_text_at_top_level_is_read():
    raw = {
        "ticket_id": "T1",
        "ticket": {"ticket_id": "T1", "subject": "Return", "text": "", "customer_email": "a@b.c"},
        "text": "Hi, I'd like to return the tent from order HT-1001.",
        "replies": [],
        "merged_into": None,
    }
    ticket = normalize_ticket(raw, "T1")
    assert "return the tent" in ticket.text
    assert ticket.ticket_id == "T1" and ticket.customer_email == "a@b.c"


def test_ticket_text_inside_ticket_still_read_once():
    raw = {"ticket_id": "T2", "ticket": {"text": "inside"}, "text": "inside"}
    assert normalize_ticket(raw, "T2").text == "inside"


async def test_approval_channel_sent_without_hash():
    from refund_desk.services import Services

    calls = []

    class World:
        schemas = {"teamchat_request_approval": {"properties": {
            "channel": {"type": "string"}, "amount": {"type": "integer"}, "summary": {"type": "string"},
            "idempotency_key": {"type": "string"}}}}

        async def call(self, tool, arguments):
            calls.append((tool, arguments))
            return {"approval_id": "ap1"}

    world = World()
    services = Services(world.call, world.schemas)
    assert await services.request_approval("#refund-approvals", 30000, "s", "k") == "ap1"
    assert calls[0][1]["channel"] == "refund-approvals"
