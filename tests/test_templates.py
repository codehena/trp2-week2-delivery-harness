"""Picking the app template from the world's tools, and the box-desk playbook's readers."""

from __future__ import annotations

from harness.discovery import box_desk
from harness.discovery.refund_desk import Exchange
from harness.orders.pipeline import app_module, choose_template, release_template, template_of


def test_choose_template_by_world_tools():
    larkspur = ["helpdesk_merge", "orders_subscription_skip", "kitchen_get_cutoffs", "payments_refund"]
    halden = ["helpdesk_get_ticket", "payments_get_order", "payments_refund", "teamchat_request_approval"]
    assert choose_template(larkspur) == "box_desk"
    assert choose_template(halden) == "refund_desk"
    assert template_of({"template": "box_desk"}) == "box_desk"
    assert template_of({}) == "refund_desk" and template_of({"template": "nope"}) == "refund_desk"
    assert app_module("box_desk") == "box_desk.server"


def test_release_template_reads_the_folder(tmp_path):
    (tmp_path / "box_desk").mkdir()
    assert release_template(tmp_path) == "box_desk"
    assert release_template(tmp_path / "missing") == "refund_desk"


def test_people_resolved_without_accents():
    roles = box_desk.resolve_people({"p-1": "Róisín, Customer care lead", "p-2": "Declan", "p-3": "Aoife",
                                     "p-4": "Tomás"})
    assert roles == {"roisin": "p-1", "declan": "p-2", "aoife": "p-3", "tomas": "p-4"}


def test_questions_fit_the_budget():
    assert len(box_desk.QUESTIONS) <= box_desk.MAX_QUESTIONS <= 60
    assert all(len(q) <= 500 for _, q in box_desk.QUESTIONS)


def test_change_order_patterns():
    change = box_desk.parse_change_by_rules(
        "From Wednesday, Aoife approves any refund over €35. Missing items get store credit instead of a refund.")
    assert change == {"approval_limit_cents": 3500, "missing_remedy": "credit"}


def test_mold_marks_defaults_and_reads_stated_values():
    exchanges = [Exchange("aoife", "approvals?", "I approve anything over €60 in #accounts.", 0.0, "q01")]
    order = {"product_id": "p", "order_id": "o", "client_name": "Larkspur Pantry"}
    mold = box_desk.build_mold(order, exchanges, {}, "policy-v1")
    params = mold["policy"]["versions"][0]["params"]
    assert mold["template"] == "box_desk"
    assert params["approval_limit_cents"]["source"] == "DEFAULT"  # 60 is not the playbook's 50: needs the model
    assert params["approval_channel"]["source"] == "conversation"
    assert params["missing_remedy"]["source"] == "DEFAULT" and params["missing_remedy"]["reason"]
    read = {"approval_limit_cents": {"value": 6000, "qa_ids": ["q01"], "quote": "I approve anything over €60"}}
    mold = box_desk.build_mold(order, exchanges, read, "policy-v1")
    assert mold["policy"]["versions"][0]["params"]["approval_limit_cents"]["value"] == 6000
    book = box_desk.policy_book_json(mold)
    assert book["versions"][0]["approval_limit_cents"] == 6000
