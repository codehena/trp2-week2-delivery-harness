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
    assert params["approval_limit_cents"]["value"] == 6000  # read straight from the answer, no model needed
    assert params["approval_limit_cents"]["read_by"] == "pattern"
    assert params["approval_channel"]["source"] == "conversation"
    assert params["missing_remedy"]["source"] == "DEFAULT" and params["missing_remedy"]["reason"]
    read = {"approval_limit_cents": {"value": 6000, "qa_ids": ["q01"], "quote": "I approve anything over €60"}}
    mold = box_desk.build_mold(order, exchanges, read, "policy-v1")
    assert mold["policy"]["versions"][0]["params"]["approval_limit_cents"]["value"] == 6000
    book = box_desk.policy_book_json(mold)
    assert book["versions"][0]["approval_limit_cents"] == 6000


# ---- Larkspur run 1 regressions (2026-12-18) --------------------------------------------------------------

RUN1_CHANGE = ("Two changes from now: refunds for missing items over €20 need Aoife's approval in #accounts (no "
               "approval was needed below €300 before), and spoiled items with a photo are refunded to the card "
               "instead of credited. Thursday's packing cutoff moves to Tuesday 12:00.")


def test_run1_change_order_reads_the_new_limit_not_the_old_one():
    # Run 1 read this as 30000 (the bracketed old figure) and missed the spoiled-items change.
    assert box_desk.parse_change_by_rules(RUN1_CHANGE) == {"approval_limit_cents": 2000, "spoiled_remedy": "refund"}


def test_or_more_is_inclusive():
    assert box_desk.parse_change_by_rules("Refunds of €300.00 or more need my approval.") == {
        "approval_limit_cents": 29999}


def test_run1_answers_make_the_right_mold():
    exchanges = [
        Exchange("aoife", "approvals?", "Refunds of €300.00 or more need my approval in #accounts before money "
                 "moves.", 0.0, "q26"),
        Exchange("aoife", "spoiled?", "Missing items are refunded to the card at the meal's price. Spoiled items get "
                 "store credit for the meal, and only with a photo; without a photo ask for one and move no money.",
                 0.0, "q24"),
        Exchange("tomas", "office?", "Office customers (customer ids starting office-) are mine: any refund or change "
                 "on an office order needs my approval in #office-orders first.", 0.0, "q35"),
    ]
    order = {"product_id": "p", "order_id": "o", "client_name": "Larkspur Pantry"}
    read = {  # what the model returned in run 1
        "approval_limit_cents": {"value": 30000, "qa_ids": ["q26"],
                                 "quote": "Refunds of €300.00 or more need my approval in #accounts before money moves."},
        "office_handling": {"value": "person", "qa_ids": ["q35"], "quote": "Office customers (customer ids starting "
                            "office-) are mine: any refund or change on an office order needs my approval"},
    }
    params = box_desk.build_mold(order, exchanges, read, "policy-v1")["policy"]["versions"][0]["params"]
    assert params["approval_limit_cents"]["value"] == 29999  # 300.00 itself needs approval
    assert params["office_handling"]["value"] == "approval"
    assert params["spoiled_photo_required"]["value"] is True and params["spoiled_photo_required"]["read_by"] == "pattern"


def test_run3_approval_limit_is_read_without_the_model():
    # Run 3: the model's reading of Aoife's limit was dropped and the EUR 50 default sent LK-4 (299.99) for approval.
    exchanges = [Exchange("aoife", "approvals?", "Refunds of €300.00 or more need my approval in #accounts before "
                          "money moves.", 0.0, "q26")]
    order = {"product_id": "p", "order_id": "o", "client_name": "Larkspur Pantry"}
    params = box_desk.build_mold(order, exchanges, {}, "policy-v1")["policy"]["versions"][0]["params"]
    assert params["approval_limit_cents"]["value"] == 29999 and params["approval_limit_cents"]["source"] == "conversation"
