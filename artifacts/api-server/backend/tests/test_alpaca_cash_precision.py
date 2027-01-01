from copy import deepcopy

import pytest

from app.services.alpaca_activity_v2 import observed_baseline
from app.services.alpaca_cash_precision import diagnose


def evidence():
    baseline = observed_baseline([], "100000", {}, "2026-09-29T19:00:00Z")
    rows = [{"id": side, "activity_type": "FILL", "symbol": "SPY", "order_id": side,
             "side": side, "qty": "0.013060394", "price": price,
             "transaction_time": "2026-09-29T19:07:49Z"}
            for side, price in [("buy", "764.908"), ("sell", "764.902")]]
    orders = [{"id": r["order_id"], "symbol": "SPY", "side": r["side"], "status": "filled",
               "filled_qty": r["qty"], "filled_avg_price": r["price"]} for r in rows]
    return baseline, rows, orders


def run(baseline, rows, orders, cash="100000", positions=None):
    return diagnose(baseline, rows, orders, cash, positions or {}, currency="USD", broker="alpaca_paper")


def test_observed_roundtrip_explained_without_qualification_or_mutation():
    data = evidence()
    original = deepcopy(data)
    report = run(*data)
    assert report["status"] == "consistent"
    assert report["rounding_adjustment_since_baseline"] == "0.000078362364"
    assert report["cash_residual_after_rounding"] == "0.000000000000"
    assert not report["costs_verified"] and not report["qualifying"] and not report["launch_authorized"]
    assert data == original


def test_cannot_hide_a_cent_or_inventory_difference():
    assert run(*evidence(), cash="99999.99")["status"] == "mismatch"
    assert run(*evidence(), positions={"SPY": "0.000000001"})["status"] == "mismatch"


@pytest.mark.parametrize("change", [{"status": "partially_filled"}, {"filled_qty": "0.013"},
                                    {"symbol": "QQQ"}, {"side": "sell"}, {"filled_avg_price": "700"}])
def test_missing_or_conflicting_order_evidence_rejected(change):
    baseline, rows, orders = evidence()
    orders[0].update(change)
    assert run(baseline, rows, orders)["status"] == "unavailable"


def test_missing_duplicate_orders_and_conflicting_activities_rejected():
    baseline, rows, orders = evidence()
    assert run(baseline, rows, orders[1:])["status"] == "unavailable"
    assert run(baseline, rows, orders + orders)["status"] == "unavailable"
    assert run(baseline, rows + [{**rows[0], "price": "700"}], orders)["status"] == "unavailable"
    assert run(baseline, rows + rows, orders) == run(baseline, rows, orders)


@pytest.mark.parametrize("price", ["1.005", "1.015"])
def test_half_cent_rounding_ambiguity_rejected(price):
    baseline, rows, orders = evidence()
    rows = [{**rows[0], "qty": "1", "price": price}]
    orders = [{**orders[0], "filled_qty": "1", "filled_avg_price": price}]
    assert run(baseline, rows, orders)["status"] == "unavailable"


def test_missing_fill_for_reported_filled_order_rejected():
    baseline, rows, orders = evidence()
    assert run(baseline, rows[:1], orders)["status"] == "unavailable"


def test_partial_fill_rounding_ambiguity_rejected():
    baseline, rows, orders = evidence()
    orders = orders[:1]
    rows = [{**rows[0], "id": name, "qty": "1", "price": "1.004"} for name in ("a", "b")]
    orders[0].update(filled_qty="2", filled_avg_price="1.004")
    report = run(baseline, rows, orders)
    assert report["status"] == "unavailable" and "Per-fill" in report["reason"]


def test_frozen_baseline_adjustment_is_subtracted_and_cash_fees_preserved():
    _, rows, orders = evidence()
    baseline = observed_baseline(rows[:1], "99990.01", {"SPY": "0.013060394"}, "2026-09-29T19:07:49Z")
    rows.append({"id": "fee", "activity_type": "FEE", "date": "2026-09-29", "net_amount": "-0.01"})
    assert run(baseline, rows, orders, cash="99999.99")["status"] == "consistent"
    assert run(baseline, rows, orders)["status"] == "mismatch"


@pytest.mark.parametrize("currency,broker", [("EUR", "alpaca_paper"), ("USD", "tradier_sandbox"), ("USD", "live")])
def test_only_paper_usd_scope(currency, broker):
    baseline, rows, orders = evidence()
    assert diagnose(baseline, rows, orders, "100000", {}, currency=currency, broker=broker)["status"] == "unavailable"


def split_order(average, *, quantities=("126.634397", "66.317603"), prices=("100.54", "100.72"), side="buy"):
    """One order filled in two pieces. Together and one by one they come to $19,411.33."""
    baseline = observed_baseline([], "100000", {}, "2026-09-29T19:00:00Z") if side == "buy" else \
        observed_baseline([], "100000", {"SGOV": "192.952"}, "2026-09-29T19:00:00Z")
    rows = [{"id": f"piece-{n}", "activity_type": "FILL", "symbol": "SGOV", "order_id": "split", "side": side,
             "qty": qty, "price": price, "transaction_time": f"2026-09-29T19:0{n + 1}:00Z"}
            for n, (qty, price) in enumerate(zip(quantities, prices))]
    return baseline, rows, [{"id": "split", "symbol": "SGOV", "side": side, "status": "filled",
                             "filled_qty": "192.952", "filled_avg_price": average}]


# The exact average is 100.60186600...; times 192.952 shares the four-decimal one gives $19,411.34.
@pytest.mark.parametrize("average", ["100.6019", "100.6018", "100.60187", "100.601866"])
def test_the_brokers_rounded_average_does_not_leave_a_split_fill_unexplained(average):
    bought = run(*split_order(average), cash="80588.67", positions={"SGOV": "192.952"})
    assert (bought["status"], bought["cash_residual_after_rounding"].rstrip("0")) == ("consistent", "0.")
    assert run(*split_order(average, side="sell"), cash="119411.33")["status"] == "consistent"


@pytest.mark.parametrize("cash", ["80588.66", "80588.68"])
def test_a_rounded_average_does_not_hide_a_cent(cash):
    assert run(*split_order("100.6019"), cash=cash, positions={"SGOV": "192.952"})["status"] == "mismatch"


@pytest.mark.parametrize("average", ["100.6021", "100.6016", "100.602", "100.60", "100.63", "0", "-100.6019"])
def test_an_average_of_other_fills_is_still_refused(average):
    report = run(*split_order(average), cash="80588.67", positions={"SGOV": "192.952"})
    assert (report["status"], report["reason"]) == ("unavailable", "Order average price does not corroborate fill proceeds")


def test_a_tie_made_by_the_rounded_average_alone_is_not_a_tie():
    # 50 x 20.0001 = $1,000.005, but the fills come to $1,000.003, which is no tie.
    baseline, rows, orders = split_order("20.0001", quantities=("49.9", "0.1"), prices=("20", "20.03"))
    orders[0]["filled_qty"] = "50"
    assert run(baseline, rows, orders, cash="99000", positions={"SGOV": "50"})["status"] == "consistent"


def half_cent_order(identifier, *, average="1.005"):
    """One share for $1.005: the broker may have taken $1.00 or $1.01."""
    return ({"id": identifier, "activity_type": "FILL", "symbol": "SPY", "order_id": identifier, "side": "buy",
             "qty": "1", "price": "1.005", "transaction_time": "2026-09-29T19:07:49Z"},
            {"id": identifier, "symbol": "SPY", "side": "buy", "status": "filled",
             "filled_qty": "1", "filled_avg_price": average})


@pytest.mark.parametrize("cash,status", [("99998.99", "consistent"), ("99998.98", "mismatch"), ("99999.00", "mismatch")])
def test_an_order_from_before_the_baseline_is_in_the_opening_cash_and_explains_nothing(cash, status):
    row, order = half_cent_order("old")
    baseline = observed_baseline([row], "99998.99", {"SPY": "1"}, "2026-09-29T19:07:49Z")
    report = diagnose(baseline, [row], [order], cash, {"SPY": "1"}, currency="USD", broker="alpaca_paper", allow_ambiguous=True)
    assert report["status"] == status, report
    assert "ambiguous_rounding" not in report


@pytest.mark.parametrize("average,status", [("1.005", "consistent"), ("1.05", "unavailable"), ("0", "unavailable"),
                                            ("-1.005", "unavailable")])
def test_an_order_that_rounds_two_ways_still_needs_its_own_average_price(average, status):
    row, order = half_cent_order("new", average=average)
    baseline = observed_baseline([], "100000", {}, "2026-09-29T19:00:00Z")
    report = diagnose(baseline, [row], [order], "99998.99", {"SPY": "1"}, currency="USD", broker="alpaca_paper", allow_ambiguous=True)
    assert report["status"] == status, report
