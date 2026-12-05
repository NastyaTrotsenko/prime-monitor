from datetime import date
from decimal import Decimal
import sqlite3

import pytest

from prime_hw4.cbr import RateStore, enrich_with_rates, fetch_rate, parse_cbr_xml
from prime_hw4.model import variant_from_number, week_days
from prime_hw4.sources import _to_daily, compare_daily


def test_variant_rules_and_seven_day_calendar():
    value = variant_from_number(3)
    assert value.first_day == date(2025, 4, 9)
    assert value.last_day == date(2025, 4, 15)
    assert value.currency == "JPY"
    assert len(week_days(value)) == 7


def test_empty_days_are_zeros_and_revenue_is_kopecks():
    variant = variant_from_number(1)
    rows = _to_daily([{"day": date(2025, 4, 7), "attempts": 2,
                       "successful": 1, "revenue": Decimal("12.34")}], variant)
    assert len(rows) == 7
    assert rows[0]["revenue_kopecks"] == 1234
    assert rows[1]["attempts"] == rows[1]["successful"] == rows[1]["revenue_kopecks"] == 0


def test_daily_comparison_stops_at_first_mismatch():
    pg = [{"day": date(2025, 4, 7), "attempts": 1, "successful": 1, "revenue_kopecks": 100}]
    ch = [{"day": date(2025, 4, 7), "attempts": 1, "successful": 1, "revenue_kopecks": 101}]
    with pytest.raises(ValueError, match="2025-04-07"):
        compare_daily(pg, ch)


def test_cbr_uses_value_divided_by_nominal():
    xml = b'<ValCurs Date="12.04.2025"><Valute><CharCode>JPY</CharCode><Nominal>100</Nominal><Value>58,25</Value></Valute></ValCurs>'
    actual_date, rate = parse_cbr_xml(xml, "JPY")
    assert actual_date == date(2025, 4, 12)
    assert rate == Decimal("0.5825")


def test_503_retries_at_most_three_times(monkeypatch):
    calls = []
    class Response:
        status_code = 503
        def raise_for_status(self):
            pass
    def fake_get(*args, **kwargs):
        calls.append(kwargs)
        return Response()
    monkeypatch.setattr("prime_hw4.cbr.time.sleep", lambda _: None)
    result, attempts, error = fetch_rate(date(2025, 4, 13), "USD", attempts=9, get=fake_get)
    assert result is None and attempts == 3 and error == "HTTP503"
    assert len(calls) == 3
    assert calls[0]["params"] == {"date_req": "13/04/2025"}
    assert all(call["timeout"] == 5 for call in calls)


def test_403_is_not_retried():
    calls = []
    class Response:
        status_code = 403
    def fake_get(*args, **kwargs):
        calls.append(kwargs)
        return Response()
    result, attempts, error = fetch_rate(date(2025, 4, 13), "USD", get=fake_get)
    assert result is None and attempts == 1 and error == "HTTP403"
    assert len(calls) == 1


def test_403_keeps_ruble_amount_and_leaves_foreign_amount_blank(tmp_path, monkeypatch):
    store = RateStore(tmp_path / "rates.sqlite")
    monkeypatch.setattr("prime_hw4.cbr.fetch_rate", lambda *args: (None, 1, "HTTP403"))
    result = enrich_with_rates(
        [{"day": date(2025, 4, 13), "revenue_kopecks": 12345}], "USD", store, 5, 3
    )[0]
    assert result["revenue_kopecks"] == 12345
    assert result["revenue_currency"] is None
    assert "HTTP403" in result["rate_note"]


def test_failed_day_is_the_only_day_retried_then_cached(tmp_path, monkeypatch):
    store = RateStore(tmp_path / "rates.sqlite")
    rows = [{"day": date(2025, 4, 12), "revenue_kopecks": 10000},
            {"day": date(2025, 4, 13), "revenue_kopecks": 20000}]
    calls = []
    def fake_fetch(day, currency, timeout, attempts):
        calls.append(day)
        if day == date(2025, 4, 12):
            return None, 3, "HTTP503"
        return (date(2025, 4, 11), Decimal("90")), 1, None
    monkeypatch.setattr("prime_hw4.cbr.fetch_rate", fake_fetch)
    first = enrich_with_rates(rows, "USD", store, 5, 3)
    assert first[0]["revenue_currency"] is None
    assert first[1]["revenue_currency"] == Decimal("2.22")
    calls.clear()
    def next_attempt(day, currency, timeout, attempts):
        calls.append(day)
        return (day, Decimal("100")), 1, None
    monkeypatch.setattr("prime_hw4.cbr.fetch_rate", next_attempt)
    second = enrich_with_rates(rows, "USD", store, 5, 3)
    assert calls == [date(2025, 4, 12)]
    assert second[0]["revenue_currency"] == Decimal("1.00")
    with sqlite3.connect(store.path) as conn:
        saved_before = conn.execute("SELECT COUNT(*) FROM rates").fetchone()[0]
    calls.clear()
    enrich_with_rates(rows, "USD", store, 5, 3)
    assert calls == []
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM rates").fetchone()[0] == saved_before == 2
