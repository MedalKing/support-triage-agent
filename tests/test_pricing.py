import pytest

from support_agent.erp import ERP
from support_agent.proposal import Proposal, check_policy
from test_agent import proposal


def check(erp, amount=60, category="pricing_error", order="SO-5003"):
    action = {"type": "issue_credit", "order_id": order, "amount_eur": amount, "reason": "review"}
    return check_policy(Proposal.model_validate(proposal(category=category, actions=[action])), "C-203", erp)


@pytest.mark.parametrize("field", ["order_date", "lines", "price_list", "invoice_id", "invoice_total_eur"])
def test_missing_order_facts(field):
    erp = ERP()
    del erp._data["orders"]["SO-5003"][field]
    assert check(erp)


@pytest.mark.parametrize("field,value", [
    ("qty", 0), ("qty", -1), ("qty", 200.5), ("qty", True), ("sku", "missing"),
    ("unit_price_eur", None), ("unit_price_eur", 2.351), ("unit_price_eur", float("nan")),
])
def test_bad_line(field, value):
    erp = ERP()
    erp._data["orders"]["SO-5003"]["lines"][0][field] = value
    assert check(erp)


@pytest.mark.parametrize("change", [
    {"valid_from": "2026-10-15"}, {"valid_from": "invalid"},
    {"BOX-HD-500": None}, {"BOX-HD-500": 2.06},
])
def test_missing_invalid_or_conflicting_list(change):
    erp = ERP()
    erp._data["price_lists"]["PL-2026-Q4"].update(change)
    assert check(erp)


def test_overlap_is_ambiguous():
    erp = ERP()
    erp._data["price_lists"]["PL-2026-Q3"]["valid_until"] = "2026-10-14"
    assert check(erp)


def test_new_catalog_and_multiple_lines_on_inclusive_date_boundaries():
    erp = ERP()
    order = erp._data["orders"]["SO-5003"]
    del order["quoted_unit_price_eur"]
    order.update(order_date="2027-01-01", invoice_total_eur=474.2)
    order["lines"].append({"sku": "BOX-A4-200", "unit_price_eur": 0.42, "qty": 10})
    erp._data["price_lists"]["PL-2026-Q4"]["valid_until"] = "2026-12-31"
    erp._data["price_lists"]["winter"] = {
        "valid_from": "2027-01-01", "BOX-HD-500": 2.34, "BOX-A4-200": 0.41,
    }
    assert not check(erp, 2.10)
    assert check(erp, 2.09, category="other")
    order["order_date"] = "2026-12-31"
    assert not check(erp, 60)
    order["invoice_total_eur"] = 474.21
    assert check(erp, 60)


def test_nonpricing_credit_on_correctly_priced_order_still_allowed():
    erp = ERP()
    assert check(erp, 5, order="SO-5006")
    assert not check(erp, 5, category="transport_damage", order="SO-5006")
    assert check(erp, 26, category="transport_damage", order="SO-5006")


def test_exact_overcharge_above_cap_still_needs_manager():
    action = {"type": "issue_credit", "order_id": "SO-5009", "amount_eur": 500, "reason": "review"}
    p = Proposal.model_validate(proposal(category="pricing_error", actions=[action]))
    assert any("25%" in problem for problem in check_policy(p, "C-202", ERP()))


def test_discount_does_not_block_unrelated_damage_credit_or_offset_an_overcharge():
    erp = ERP()
    order = erp._data["orders"]["SO-5006"]
    order["lines"][0]["unit_price_eur"] = 2
    order["invoice_total_eur"] = 100
    assert not check(erp, 5, category="transport_damage", order="SO-5006")
    assert check(erp, 5, order="SO-5006")
    order["lines"].append({"sku": "BOX-A4-200", "unit_price_eur": 0.52, "qty": 100})
    order.update(invoice_id="INV-TEST", invoice_total_eur=152)
    assert check(erp, 7.50, order="SO-5006")
    assert check(erp, 10, order="SO-5006")


def test_negotiated_quote_preserves_damage_credit_but_cannot_hide_overcharge():
    erp = ERP()
    order = erp._data["orders"]["SO-5006"]
    order["lines"][0]["unit_price_eur"] = 2
    order.update(quoted_unit_price_eur=2, invoice_total_eur=100)
    assert not check(erp, 5, category="transport_damage", order="SO-5006")
    assert check(erp, 5, order="SO-5006")
    order["quoted_unit_price_eur"] = 1.99
    assert check(erp, 5, category="other", order="SO-5006")
