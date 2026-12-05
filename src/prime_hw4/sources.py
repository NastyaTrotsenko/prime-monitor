from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from time import perf_counter
from typing import Any

from sqlalchemy import create_engine, text

from prime_hw4.config import Settings, validate_backend
from prime_hw4.model import Variant, variant_from_number, week_days


def _log_source_failure(settings: Settings, backend: str, exc: Exception) -> None:
    path = settings.db_path.parent / "hw4-errors.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"{stamp} backend={backend} error={type(exc).__name__}\n")

PG_WEEK_SQL = text("""
    SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
           COUNT(*)::bigint AS attempts,
           COUNT(*) FILTER (WHERE status = 'success')::bigint AS successful,
           COALESCE(SUM(amount) FILTER (WHERE status = 'success'), 0)::numeric AS revenue
    FROM prime.payments
    WHERE paid_at >= :start_ts AND paid_at < :end_ts
    GROUP BY (paid_at AT TIME ZONE 'UTC')::date
    ORDER BY day
""")

CH_WEEK_SQL = """
    SELECT toDate(toTimeZone(paid_at, 'UTC')) AS day,
           count() AS attempts,
           countIf(status = 'success') AS successful,
           sumIf(amount, status = 'success') AS revenue
    FROM prime.payments
    WHERE paid_at >= {start_ts:DateTime64(6, 'UTC')}
      AND paid_at < {end_ts:DateTime64(6, 'UTC')}
    GROUP BY day
    ORDER BY day
"""


def _to_daily(rows: list[dict[str, Any]], variant: Variant) -> list[dict[str, Any]]:
    by_day = {}
    for row in rows:
        value = row["day"]
        if isinstance(value, datetime):
            value = value.date()
        elif not isinstance(value, date):
            value = date.fromisoformat(str(value))
        by_day[value] = row
    result = []
    for day in week_days(variant):
        row = by_day.get(day, {})
        amount = row.get("revenue", 0) or 0
        kopecks = int((Decimal(str(amount)) * 100).quantize(Decimal("1")))
        result.append({
            "day": day,
            "attempts": int(row.get("attempts", 0) or 0),
            "successful": int(row.get("successful", 0) or 0),
            "revenue_kopecks": kopecks,
        })
    return result


def _bounds(variant: Variant) -> tuple[datetime, datetime]:
    start = datetime.combine(variant.first_day, time.min, tzinfo=timezone.utc)
    end = datetime.combine(variant.last_day + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return start, end


def query_postgres(settings: Settings, variant: Variant) -> tuple[list[dict[str, Any]], float]:
    validate_backend(settings, "postgres")
    dsn = settings.postgres_dsn
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+psycopg://" + dsn.removeprefix("postgresql://")
    engine = create_engine(dsn, pool_pre_ping=True, connect_args={"connect_timeout": 10})
    start, end = _bounds(variant)
    try:
        with engine.connect() as conn:
            started = perf_counter()
            raw = conn.execute(PG_WEEK_SQL, {"start_ts": start, "end_ts": end}).mappings().all()
            elapsed_ms = (perf_counter() - started) * 1000
        return _to_daily([dict(row) for row in raw], variant), elapsed_ms
    except Exception as exc:
        _log_source_failure(settings, "postgres", exc)
        raise RuntimeError(f"PostgreSQL недоступен ({type(exc).__name__}); см. локальный журнал") from None
    finally:
        engine.dispose()


def discover_variant(settings: Settings) -> Variant:
    """Read the course-assigned variant for the authenticated PostgreSQL login."""
    validate_backend(settings, "postgres")
    dsn = settings.postgres_dsn
    if dsn.startswith("postgresql://"):
        dsn = "postgresql+psycopg://" + dsn.removeprefix("postgresql://")
    engine = create_engine(dsn, pool_pre_ping=True, connect_args={"connect_timeout": 10})
    try:
        with engine.connect() as conn:
            row = conn.execute(text("SELECT variant FROM prime.hw3_variants WHERE login = current_user")).first()
        if row is None:
            raise ValueError("В таблице prime.hw3_variants не найден вариант для текущего логина")
        return variant_from_number(int(row[0]))
    finally:
        engine.dispose()


def _clickhouse_client(settings: Settings):
    validate_backend(settings, "clickhouse")
    import clickhouse_connect

    return clickhouse_connect.get_client(
        host=settings.ch_host,
        port=settings.ch_port,
        username=settings.ch_user,
        password=settings.ch_password,
        database=settings.ch_database,
        secure=True,
    )


def query_clickhouse(settings: Settings, variant: Variant) -> tuple[list[dict[str, Any]], float]:
    client = _clickhouse_client(settings)
    start, end = _bounds(variant)
    params = {"start_ts": start, "end_ts": end}
    try:
        started = perf_counter()
        result = client.query(CH_WEEK_SQL, parameters=params)
        raw = [dict(zip(result.column_names, row)) for row in result.result_rows]
        elapsed_ms = (perf_counter() - started) * 1000
        return _to_daily(raw, variant), elapsed_ms
    except Exception as exc:
        _log_source_failure(settings, "clickhouse", exc)
        raise RuntimeError(f"ClickHouse недоступен ({type(exc).__name__}); см. локальный журнал") from None
    finally:
        client.close()


def benchmark_backend(settings: Settings, backend: str, variant: Variant, repeats: int = 3) -> list[float]:
    """Warm and time repeated reads over one open backend connection/client."""
    start, end = _bounds(variant)
    if backend == "postgres":
        validate_backend(settings, backend)
        dsn = settings.postgres_dsn
        if dsn.startswith("postgresql://"):
            dsn = "postgresql+psycopg://" + dsn.removeprefix("postgresql://")
        engine = create_engine(dsn, pool_pre_ping=True, connect_args={"connect_timeout": 10})
        try:
            with engine.connect() as conn:
                conn.execute(PG_WEEK_SQL, {"start_ts": start, "end_ts": end}).mappings().all()
                durations = []
                for _ in range(repeats):
                    before = perf_counter()
                    rows = conn.execute(PG_WEEK_SQL, {"start_ts": start, "end_ts": end}).mappings().all()
                    durations.append((perf_counter() - before) * 1000)
                    _to_daily([dict(row) for row in rows], variant)
                return durations
        except Exception as exc:
            _log_source_failure(settings, backend, exc)
            raise RuntimeError(f"PostgreSQL недоступен ({type(exc).__name__}); см. локальный журнал") from None
        finally:
            engine.dispose()
    if backend == "clickhouse":
        client = _clickhouse_client(settings)
        params = {"start_ts": start, "end_ts": end}
        try:
            client.query(CH_WEEK_SQL, parameters=params).result_rows
            durations = []
            for _ in range(repeats):
                before = perf_counter()
                result = client.query(CH_WEEK_SQL, parameters=params)
                raw = [dict(zip(result.column_names, row)) for row in result.result_rows]
                durations.append((perf_counter() - before) * 1000)
                _to_daily(raw, variant)
            return durations
        except Exception as exc:
            _log_source_failure(settings, backend, exc)
            raise RuntimeError(f"ClickHouse недоступен ({type(exc).__name__}); см. локальный журнал") from None
        finally:
            client.close()
    raise ValueError(f"Неизвестная база: {backend}")


def compare_daily(postgres: list[dict[str, Any]], clickhouse: list[dict[str, Any]]) -> None:
    fields = ("attempts", "successful", "revenue_kopecks")
    for pg, ch in zip(postgres, clickhouse, strict=True):
        if pg["day"] != ch["day"]:
            raise ValueError(f"Даты в результатах не совпали: PostgreSQL {pg['day']}, ClickHouse {ch['day']}")
        for field in fields:
            if pg[field] != ch[field]:
                raise ValueError(
                    f"Расхождение за {pg['day']}: {field}; PostgreSQL={pg[field]}, ClickHouse={ch[field]}. Сверка остановлена."
                )
