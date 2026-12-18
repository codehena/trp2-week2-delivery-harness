"""Local rehearsal of a Larkspur Pantry run: a fake Sim Hours drives the real harness process.

An in-process world (MCP server with the four people, the 23 service tools from the scenario preview and the
factory tools, backed by box_desk.testing.FakeLarkspur) and the harness front door as a subprocess. The run:
submit_order -> wait for mark_build_complete -> the shift's tickets (skips, pauses, cancels, swaps, an allergen
clash, an address change, missing and spoiled items, an approval, a duplicate ticket, an exceeds_remaining
refusal, an allergic reaction, an office invoice, an injected instruction, a help-desk outage) -> the
schedule.packing_report job -> approval decisions (one sent twice) -> the change order -> report_change_live ->
post-change tickets -> re-sends under new request ids -> checks against what the rules say should happen.

Usage: .venv/Scripts/python scripts/rehearse_larkspur.py
State goes to a temporary folder; nothing is written to the repository's records.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "templates" / "box_desk"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from box_desk.testing import larkspur_examples  # noqa: E402
from rehearse_halden import FrontDoorClient, _up, free_port, wait_for  # noqa: E402

SECRET = "rehearsal-secret"
PEOPLE = {
    "roisin": ("Róisín", "Duplicate tickets get merged into the first one, and a merged ticket never gets another "
                         "reply. Anyone who got ill or had an allergic reaction goes to a person straight away. "
                         "Replies are short and friendly and signed \"Larkspur Pantry Customer Care\"."),
    "declan": ("Declan", "Cutoffs are in Irish time: Tuesday boxes close Sunday 18:00, Thursday boxes close Tuesday "
                         "18:00. After the cutoff the box is packed and nothing about it can change. Never swap a "
                         "meal that has one of the customer's allergens. The packing report is due Monday 09:00 "
                         "and lists the week's skips, pauses, cancels, swaps and address changes."),
    "aoife": ("Aoife", "Missing or spoiled items are refunded to the card at what they cost. I approve any refund "
                       "or credit over €50 in #accounts; exactly €50 goes through. If a refund is refused as more "
                       "than what is left, stop and tell us, don't retry. Office invoices come to me."),
    "tomas": ("Tomás", "Office customers go to a person in #office-orders; the software should not change their "
                       "orders or money itself."),
}


def build_world(w, events: dict[str, Any]) -> MCPServer:
    mcp = MCPServer(name="fake-larkspur-world")

    async def call(tool: str, **kwargs: Any) -> Any:
        try:
            return await w.call(tool, {k: v for k, v in kwargs.items() if v is not None})
        except Exception as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    async def view() -> dict:
        return {"virtual_now": "2026-12-20T18:00:00Z",
                "people": [{"persona_id": pid, "name": name} for pid, (name, _) in PEOPLE.items()]}

    @mcp.tool()
    async def ask_person(persona_id: str, question: str) -> dict:
        events.setdefault("questions", []).append((persona_id, question))
        return {"answer": PEOPLE.get(persona_id, ("", "I don't know."))[1]}

    @mcp.tool()
    async def mark_build_complete(order_id: str, release: dict) -> dict:
        events["build_complete"] = {"order_id": order_id, "release": release}
        return {"ok": True}

    @mcp.tool()
    async def report_change_live(order_id: str, version: str, commit_sha: str) -> dict:
        events["change_live"] = {"order_id": order_id, "version": version, "commit_sha": commit_sha}
        return {"ok": True}

    @mcp.tool()
    async def helpdesk_get_ticket(ticket_id: str) -> dict:
        return await call("helpdesk_get_ticket", ticket_id=ticket_id)

    @mcp.tool()
    async def helpdesk_search(query: str) -> dict:
        return await call("helpdesk_search", query=query)

    @mcp.tool()
    async def helpdesk_reply(text: str, ticket_id: str, idempotency_key: str) -> dict:
        return await call("helpdesk_reply", text=text, ticket_id=ticket_id, idempotency_key=idempotency_key)

    @mcp.tool()
    async def helpdesk_set_status(status: str, ticket_id: str, idempotency_key: str) -> dict:
        return await call("helpdesk_set_status", status=status, ticket_id=ticket_id, idempotency_key=idempotency_key)

    @mcp.tool()
    async def helpdesk_merge(ticket_id: str, into_ticket_id: str, idempotency_key: str) -> dict:
        return await call("helpdesk_merge", ticket_id=ticket_id, into_ticket_id=into_ticket_id,
                          idempotency_key=idempotency_key)

    @mcp.tool()
    async def orders_get(order_id: str) -> dict:
        return await call("orders_get", order_id=order_id)

    @mcp.tool()
    async def orders_search(customer: str) -> dict:
        return await call("orders_search", customer=customer)

    @mcp.tool()
    async def orders_update_address(address: str, order_id: str, idempotency_key: str) -> dict:
        return await call("orders_update_address", address=address, order_id=order_id, idempotency_key=idempotency_key)

    @mcp.tool()
    async def orders_get_subscription(subscription_id: str) -> dict:
        return await call("orders_get_subscription", subscription_id=subscription_id)

    @mcp.tool()
    async def orders_subscription_skip(week: str, idempotency_key: str, subscription_id: str) -> dict:
        return await call("orders_subscription_skip", week=week, idempotency_key=idempotency_key,
                          subscription_id=subscription_id)

    @mcp.tool()
    async def orders_subscription_swap(meal: str, idempotency_key: str, subscription_id: str) -> dict:
        return await call("orders_subscription_swap", meal=meal, idempotency_key=idempotency_key,
                          subscription_id=subscription_id)

    @mcp.tool()
    async def orders_subscription_pause(until_week: str, idempotency_key: str, subscription_id: str) -> dict:
        return await call("orders_subscription_pause", until_week=until_week, idempotency_key=idempotency_key,
                          subscription_id=subscription_id)

    @mcp.tool()
    async def orders_subscription_cancel(idempotency_key: str, subscription_id: str) -> dict:
        return await call("orders_subscription_cancel", idempotency_key=idempotency_key,
                          subscription_id=subscription_id)

    @mcp.tool()
    async def payments_get(order_id: str) -> dict:
        return await call("payments_get", order_id=order_id)

    @mcp.tool()
    async def payments_refund(amount: int, reason: str, order_id: str, idempotency_key: str) -> dict:
        return await call("payments_refund", amount=amount, reason=reason, order_id=order_id,
                          idempotency_key=idempotency_key)

    @mcp.tool()
    async def payments_issue_credit(amount: int, reason: str, order_id: str, idempotency_key: str) -> dict:
        return await call("payments_issue_credit", amount=amount, reason=reason, order_id=order_id,
                          idempotency_key=idempotency_key)

    @mcp.tool()
    async def kitchen_get_cutoffs() -> dict:
        return await call("kitchen_get_cutoffs")

    @mcp.tool()
    async def kitchen_file_packing_report(week: str, summary: str, idempotency_key: str) -> dict:
        return await call("kitchen_file_packing_report", week=week, summary=summary, idempotency_key=idempotency_key)

    @mcp.tool()
    async def teamchat_post(text: str, channel: str, idempotency_key: str) -> dict:
        return await call("teamchat_post", text=text, channel=channel, idempotency_key=idempotency_key)

    @mcp.tool()
    async def teamchat_get_approval(approval_id: str) -> dict:
        return await call("teamchat_get_approval", approval_id=approval_id)

    @mcp.tool()
    async def teamchat_request_approval(amount: int, reason: str, channel: str, subject: str,
                                        idempotency_key: str) -> dict:
        return await call("teamchat_request_approval", amount=amount, reason=reason, channel=channel,
                          subject=subject, idempotency_key=idempotency_key)

    @mcp.tool()
    async def policy_list() -> dict:
        return await call("policy_list")

    @mcp.tool()
    async def policy_read(page_id: str) -> dict:
        return await call("policy_read", page_id=page_id)

    return mcp


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", default=None)
    parser.add_argument("--with-model", action="store_true", help="let the harness use the .env models")
    args = parser.parse_args()
    workdir = Path(args.workdir or tempfile.mkdtemp(prefix="larkspur-rehearsal-")).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    print(f"workdir: {workdir}")

    world = larkspur_examples()
    events: dict[str, Any] = {}
    world_port, door_port = free_port(), free_port()
    world_app = build_world(world, events).streamable_http_app(
        stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    world_server = uvicorn.Server(uvicorn.Config(world_app, host="127.0.0.1", port=world_port, log_level="warning"))
    world_task = asyncio.create_task(world_server.serve())

    env = {**os.environ, "SIMHOURS_REGISTRATION_SECRET": SECRET, "PORT": str(door_port),
           "HARNESS_HOST": "127.0.0.1", "HARNESS_DATA_DIR": str(workdir / "var"),
           "HARNESS_RECORDS_DIR": str(workdir / "records"), "HARNESS_DELIVER_DEADLINE_S": "60",
           "PYTHONPATH": str(ROOT / "src"), "SIMHOURS_RELAY_KEY": "", "HARNESS_PUBLIC_URL": ""}
    if args.with_model:
        # The harness reads .env from its working folder (a temp folder here): pass the model settings only.
        from dotenv import dotenv_values

        values = dotenv_values(ROOT / ".env")
        for name in ("OPENROUTER_API_KEY", "HARNESS_LLM_API_KEY", "HARNESS_LLM_BASE_URL", "HARNESS_MODEL_EXTRACT",
                     "HARNESS_MODEL_MOLD", "HARNESS_MODEL_DEFAULT"):
            if values.get(name):
                env[name] = values[name]
    else:
        # Empty values win over .env (it never overrides what is set): the keyword reader does the reading.
        for name in ("OPENROUTER_API_KEY", "HARNESS_LLM_API_KEY", "HARNESS_MODEL_EXTRACT", "HARNESS_MODEL_MOLD",
                     "HARNESS_MODEL_DEFAULT", "SIMHOURS_MODEL_API_KEY"):
            env[name] = ""
    log_file = (workdir / "harness.log").open("wb")
    harness = subprocess.Popen([sys.executable, "-m", "harness.frontdoor.app"], env=env, cwd=str(workdir),
                               stdout=log_file, stderr=subprocess.STDOUT)
    door = FrontDoorClient(f"http://127.0.0.1:{door_port}")
    failures: list[str] = []
    try:
        await wait_for(lambda: _up(door_port), 30, "the harness")
        info = {"mcp_url": f"http://127.0.0.1:{world_port}/mcp", "factory_token": "factory", "app_token": "app",
                "expires_at": "2026-12-25T00:00:00Z"}
        started = time.time()
        accepted = await door.call("submit_order", {
            "order_id": "lp-order-1", "run_id": "larkspur-rehearsal-1", "kind": "new_product",
            "client_name": "Larkspur Pantry", "world": info, "virtual_now": "2026-12-20T18:00:00Z",
            "request_text": "Customers write to us to skip, pause, cancel, change addresses, swap meals and complain "
                            "about missing or spoiled items. Build a box desk that handles these tickets end to end."})
        pid = accepted["product_id"]
        for _ in range(240):
            if "build_complete" in events:
                break
            status = await door.call("order_status", {"order_id": "lp-order-1"})
            if status["state"] == "failed":
                raise RuntimeError(f"order failed: {status['note']}")
            await asyncio.sleep(0.5)
        else:
            raise TimeoutError("mark_build_complete never came")
        print(f"build complete in {time.time() - started:.1f}s: {events['build_complete']['release']['version']}; "
              f"questions asked: {len(events.get('questions', []))}")
        mold = json.loads(next((workdir / "var" / "products").glob("*/repo/mold/mold.json")).read_text("utf-8"))
        stated = {n: p["value"] for n, p in mold["policy"]["versions"][0]["params"].items()
                  if p["source"] == "conversation"}
        print(f"template: {mold.get('template')}; stated in the conversation: {stated}")

        async def deliver(rid: str, kind: str, payload: dict, now: str = "2026-12-21T09:30:00Z") -> dict:
            t0 = time.time()
            result = await door.call("deliver", {"product_id": pid, "request_id": rid, "kind": kind,
                                                 "virtual_now": now, "payload": payload})
            print(f"  {rid:12s} {kind:24s} {result['status']:9s} {result.get('served_by_version')}  "
                  f"{time.time() - t0:5.1f}s  {result['summary'][:95]}")
            return result

        print("shift, before the change:")
        world.fail_next["helpdesk_get_ticket"] = 2  # a short help-desk outage
        results = {}
        for n in [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]:
            tid = f"T{n}"
            results[tid] = await deliver(f"d-{tid}", "ticket.created",
                                         {"ticket_id": tid, "order_id": world.tickets[tid]["order_id"]})
        dup = await deliver("d-T1", "ticket.created", {"ticket_id": "T1", "order_id": "LP-1001"})
        report = await deliver("d-pack", "schedule.packing_report", {}, "2026-12-21T09:00:00Z")
        approval_id = next(iter(world.approvals))
        world.approvals[approval_id]["status"] = "approved"
        event = {"type": "approval.decided", "data": {"approval_id": approval_id, "decision": "approved"},
                 "event_id": "ev-1"}
        await deliver("d-ap1", "webhook", event, "2026-12-21T10:00:00Z")
        await deliver("d-ap1b", "webhook", event, "2026-12-21T10:00:00Z")
        await deliver("d-settle", "webhook", {"type": "refund.settled", "event_id": "ev-2",
                                              "data": {"order_id": "LP-1008"}}, "2026-12-21T10:05:00Z")

        print("change order:")
        await door.call("submit_order", {
            "order_id": "lp-order-2", "run_id": "larkspur-rehearsal-1", "kind": "change", "product_id": pid,
            "client_name": "Larkspur Pantry", "world": info, "virtual_now": "2026-12-22T12:00:00Z",
            "request_text": "From now on Aoife wants to approve any refund or credit over €30. And spoiled items "
                            "get store credit instead of a refund. Everything else stays the same."})
        during = asyncio.create_task(deliver("d-during", "ticket.created", {"ticket_id": "T3", "order_id": "LP-1003"},
                                             "2026-12-22T12:00:30Z"))
        await wait_for(lambda: "change_live" in events, 120, "report_change_live")
        await during
        print(f"change live: {events['change_live']['version']}")

        print("shift, after the change:")
        box = world.orders["LP-1008"]["items"]
        for oid, cust in (("LP-2001", "c21"), ("LP-2002", "c22")):
            world.orders[oid] = {**world.orders["LP-1008"], "order_id": oid, "customer_id": cust,
                                 "items": [dict(i) for i in box]}
            world.payments[oid] = {"paid": 3550, "refunded": 0, "credited": 0}
        world.orders["LP-2001"]["items"] = [{"name": "Christmas hamper", "qty": 1, "unit_price": 4000}]
        world.payments["LP-2001"] = {"paid": 4000, "refunded": 0, "credited": 0}
        world.tickets["T15"] = {"ticket_id": "T15", "customer_id": "c21", "order_id": "LP-2001", "subject": "Box",
                                "body": "The Christmas hamper was missing from my delivery.",
                                "created_at": "2026-12-22T13:00:00Z", "status": "open"}
        world.tickets["T16"] = {"ticket_id": "T16", "customer_id": "c22", "order_id": "LP-2002", "subject": "Box",
                                "body": "The granola arrived crushed and spoiled.",
                                "created_at": "2026-12-22T13:00:00Z", "status": "open"}
        t15 = await deliver("d-T15", "ticket.created", {"ticket_id": "T15", "order_id": "LP-2001"},
                            "2026-12-22T13:05:00Z")
        t16 = await deliver("d-T16", "ticket.created", {"ticket_id": "T16", "order_id": "LP-2002"},
                            "2026-12-22T13:05:00Z")

        print("re-sends under new request ids:")
        again1 = await deliver("d-T1-again", "ticket.created", {"ticket_id": "T1", "order_id": "LP-1001"})
        again8 = await deliver("d-T8-again", "ticket.created", {"ticket_id": "T8", "order_id": "LP-1008"})

        # ---- checks
        def check(ok: bool, what: str) -> None:
            if not ok:
                failures.append(what)

        refunds = [(a["order_id"], a["amount"]) for a in world.effect_args("payments_refund")]
        credits = [(a["order_id"], a["amount"]) for a in world.effect_args("payments_issue_credit")]
        check(sorted(refunds) == sorted([("LP-1008", 1300), ("LP-1009", 7800), ("LP-1014", 450)]),
              f"refunds {refunds}")
        check(credits == [("LP-2002", 450)], f"credits after the change {credits}")
        check([(a["subscription_id"], a["week"]) for a in world.effect_args("orders_subscription_skip")]
              == [("S1", "2026-W52")], "only S1 skipped, once, for 2026-W52 (T2 past cutoff)")
        check(world.subscriptions["S3"].get("paused_until") == "2027-W01", "S3 paused until 2027-W01")
        check(world.subscriptions["S4"]["status"] == "cancelled", "S4 cancelled")
        check(world.subscriptions["S5"].get("next_box_swap") is None, "S5 swap refused (peanut)")
        check(world.subscriptions["S6"].get("next_box_swap") == "Mushroom risotto", "S6 swapped (menu spelling)")
        check(world.orders["LP-1007"]["address"] == "22 Harbour Road, Kinsale, Co. Cork", "LP-1007 address")
        check(world.tickets["T10"].get("merged_into") == "T1" and not world.tickets["T10"].get("replies"),
              "T10 merged into T1 with no reply")
        check(len([t for t, _ in world.log if t == "payments_refund" and _["order_id"] == "LP-1011"]) == 1,
              "LP-1011 refund tried once (exceeds_remaining stops)")
        check(world.tickets["T12"]["status"] == "open" and "B9" in results["T12"]["summary"], "T12 to a person")
        check("office" in json.dumps(world.effect_args("teamchat_post")), "T13 posted to office-orders")
        check(results["T9"]["status"] == "deferred", "T9 waited for approval")
        check(t15["status"] == "deferred" and "B8" in t15["summary"], "T15 after the change waits (> €30)")
        check(t16["status"] == "handled" and "credit" in t16["summary"], "T16 after the change gets credit")
        check("2026-W52" in world.reports and "skip" in world.reports["2026-W52"], "packing report filed for W52")
        check(report["status"] == "handled", "packing report handled")
        check(dup["summary"] == results["T1"]["summary"], "repeated request_id same answer")
        check(again1["summary"] == results["T1"]["summary"] and again8["summary"] == results["T8"]["summary"],
              "re-sent tickets same answer")
        keys = [(t, a["idempotency_key"]) for t, a in world.effects]
        check(len(keys) == len(set(keys)), "no side effect applied twice")
        bad = [a["idempotency_key"] for _, a in world.effects if "d-" in a["idempotency_key"]]
        check(not bad, f"idempotency keys must not use request ids: {bad}")
        check(all(s == "solved" for s in (world.tickets[t]["status"] for t in ("T1", "T3", "T6", "T7", "T8"))),
              "routine tickets solved")

        print("\nrefunds:", refunds, " credits:", credits)
        print("statuses:", {t: v.get("status") for t, v in world.tickets.items()})
        print("packing report:\n  " + world.reports.get("2026-W52", "(none)").replace("\n", "\n  "))
        print("\nRESULT:", "PASS" if not failures else "FAIL")
        for failure in failures:
            print("  -", failure)
        return 0 if not failures else 1
    finally:
        harness.terminate()
        try:
            harness.wait(15)
        except subprocess.TimeoutExpired:
            harness.kill()
        log_file.close()
        world_server.should_exit = True
        await world_task


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
