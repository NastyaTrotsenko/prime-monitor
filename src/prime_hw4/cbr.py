from __future__ import annotations

import sqlite3
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import requests

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class RateStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS rates (
                    request_date TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    actual_date TEXT NOT NULL,
                    rubles_per_unit TEXT NOT NULL,
                    PRIMARY KEY(request_date, currency)
                );
                CREATE TABLE IF NOT EXISTS cbr_failures (
                    request_date TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    error_type TEXT NOT NULL,
                    logged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
            """)

    def get(self, day: date, currency: str) -> dict | None:
        with sqlite3.connect(self.path) as conn:
            row = conn.execute(
                "SELECT actual_date, rubles_per_unit FROM rates WHERE request_date=? AND currency=?",
                (day.isoformat(), currency),
            ).fetchone()
        return {"actual_date": date.fromisoformat(row[0]), "rate": Decimal(row[1])} if row else None

    def save(self, day: date, currency: str, actual_date: date, rate: Decimal) -> None:
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "INSERT INTO rates(request_date,currency,actual_date,rubles_per_unit) VALUES(?,?,?,?) "
                "ON CONFLICT(request_date,currency) DO UPDATE SET actual_date=excluded.actual_date, rubles_per_unit=excluded.rubles_per_unit",
                (day.isoformat(), currency, actual_date.isoformat(), str(rate)),
            )

    def log_failure(self, day: date, currency: str, attempts: int, error_type: str) -> None:
        with sqlite3.connect(self.path) as conn:
            conn.execute(
                "INSERT INTO cbr_failures(request_date,currency,attempts,error_type) VALUES(?,?,?,?)",
                (day.isoformat(), currency, attempts, error_type),
            )


def parse_cbr_xml(content: bytes, currency: str) -> tuple[date, Decimal]:
    root = ET.fromstring(content)
    actual_date = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
    item = next((node for node in root.findall("Valute") if node.findtext("CharCode") == currency), None)
    if item is None:
        raise ValueError(f"В ответе ЦБ нет валюты {currency}")
    value = Decimal(item.findtext("Value", "").replace(",", "."))
    nominal = Decimal(item.findtext("Nominal", "1").replace(",", "."))
    if nominal <= 0:
        raise ValueError("Номинал валюты должен быть положительным")
    return actual_date, value / nominal


def fetch_rate(day: date, currency: str, timeout: float = 5, attempts: int = 3, get=requests.get):
    attempts = max(1, min(int(attempts), 3))
    params = {"date_req": day.strftime("%d/%m/%Y")}
    for attempt in range(1, attempts + 1):
        try:
            response = get(CBR_URL, params=params, timeout=timeout)
            if response.status_code == 403:
                return None, 1, "HTTP403"
            if response.status_code in RETRYABLE_STATUS:
                if attempt < attempts:
                    time.sleep(min(2 ** (attempt - 1), 4))
                    continue
                return None, attempt, f"HTTP{response.status_code}"
            response.raise_for_status()
            actual, rate = parse_cbr_xml(response.content, currency)
            return (actual, rate), attempt, None
        except requests.RequestException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 403:
                return None, 1, "HTTP403"
            if status is not None and status not in RETRYABLE_STATUS:
                return None, attempt, f"HTTP{status}"
            if attempt < attempts:
                time.sleep(min(2 ** (attempt - 1), 4))
                continue
            return None, attempt, type(exc).__name__
        except (ET.ParseError, KeyError, ValueError, ArithmeticError) as exc:
            return None, attempt, type(exc).__name__
    return None, attempts, "UnknownError"


def enrich_with_rates(rows: list[dict], currency: str, store: RateStore, timeout: float, attempts: int) -> list[dict]:
    enriched = []
    for source_row in rows:
        row = dict(source_row)
        cached = store.get(row["day"], currency)
        if cached is None:
            result, tries, error = fetch_rate(row["day"], currency, timeout, attempts)
            if result is None:
                store.log_failure(row["day"], currency, tries, error or "UnknownError")
                row.update({"currency": currency, "rate_date": None, "rubles_per_unit": None,
                            "revenue_currency": None, "rate_note": f"Курс недоступен ({error}); выручка в рублях сохранена."})
                enriched.append(row)
                continue
            actual_date, rate = result
            store.save(row["day"], currency, actual_date, rate)
            cached = {"actual_date": actual_date, "rate": rate}
        rubles = Decimal(row["revenue_kopecks"]) / 100
        foreign = (rubles / cached["rate"]).quantize(Decimal("0.01"))
        note = "" if cached["actual_date"] == row["day"] else "Применён последний доступный курс ЦБ."
        row.update({"currency": currency, "rate_date": cached["actual_date"],
                    "rubles_per_unit": cached["rate"], "revenue_currency": foreign, "rate_note": note})
        enriched.append(row)
    return enriched
