from __future__ import annotations

import argparse
import csv
import json
import statistics
import subprocess
import sys
from datetime import date
from pathlib import Path

from prime_hw4.cbr import RateStore, enrich_with_rates
from prime_hw4.config import ROOT, get_settings
from prime_hw4.model import Variant, variant_from_number
from prime_hw4.sources import benchmark_backend, compare_daily, discover_variant, query_clickhouse, query_postgres


def _variant(number: int | None) -> Variant:
    return discover_variant(get_settings()) if number is None else variant_from_number(number)


def _fmt(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, date):
        return value.strftime("%d.%m.%Y")
    if hasattr(value, "quantize"):
        return f"{value:,.2f}".replace(",", " ")
    return f"{value:,}".replace(",", " ") if isinstance(value, int) else str(value)


def print_report(rows: list[dict], variant: Variant) -> None:
    print(f"Вариант {variant.number} · {variant.first_day:%d.%m.%Y}—{variant.last_day:%d.%m.%Y} · {variant.currency}")
    print("Дата       | Попытки | Успешные | Выручка, ₽ | Курс, ₽/ед. | Выручка, валюта")
    print("-----------|---------|----------|------------|-------------|----------------")
    for row in rows:
        rubles = row["revenue_kopecks"] / 100
        print(f"{row['day']:%d.%m.%Y} | {_fmt(row['attempts']):>7} | {_fmt(row['successful']):>8} | "
              f"{_fmt(round(rubles, 2)):>10} | {_fmt(row['rubles_per_unit']):>11} | {_fmt(row['revenue_currency']):>14}")
        if row["rate_note"]:
            print(f"           └ {row['rate_note']}")


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ("day", "attempts", "successful", "revenue_kopecks", "currency", "rate_date",
              "rubles_per_unit", "revenue_currency", "rate_note")
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key) for key in fields})


def run_report(number: int | None, output: Path | None) -> None:
    settings = get_settings()
    variant = _variant(number)
    postgres_rows, _ = query_postgres(settings, variant)
    clickhouse_rows, _ = query_clickhouse(settings, variant)
    compare_daily(postgres_rows, clickhouse_rows)
    rows = enrich_with_rates(postgres_rows, variant.currency, RateStore(settings.db_path),
                             settings.cbr_timeout, settings.cbr_attempts)
    print_report(rows, variant)
    if output:
        write_csv(rows, output)
        print(f"\nCSV сохранён: {output}")


def run_benchmark_worker(backend: str, number: int) -> None:
    settings = get_settings()
    variant = variant_from_number(number)
    elapsed = benchmark_backend(settings, backend, variant, repeats=3)
    import sys as platform_sys
    if platform_sys.platform == "win32":
        import psutil
        peak_mib = psutil.Process().memory_info().peak_wset / 2**20
    else:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak_mib = peak / (2**20 if platform_sys.platform == "darwin" else 2**10)
    print(json.dumps({"backend": backend, "repeats_ms": elapsed, "median_ms": statistics.median(elapsed),
                      "peak_rss_mib": peak_mib}, ensure_ascii=False))


def run_benchmark(number: int | None) -> None:
    variant = _variant(number)
    results = {}
    for backend in ("postgres", "clickhouse"):
        process = subprocess.run(
            [sys.executable, "-m", "prime_hw4.cli", "_bench-worker", "--backend", backend,
             "--variant", str(variant.number)],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        if process.returncode:
            # Avoid echoing driver output: it can include connection metadata.
            raise RuntimeError(f"Замер {backend} не выполнен; код завершения {process.returncode}. Проверьте доступ и .env.")
        results[backend] = json.loads(process.stdout.strip().splitlines()[-1])
    from datetime import datetime, timezone
    print(f"Замер UTC: {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    print(f"Период: {variant.first_day:%d.%m.%Y}—{variant.last_day:%d.%m.%Y}; 1 прогрев + 3 повтора")
    print("База        | Повторы, мс                          | Медиана, мс | Пик RSS Python, МиБ")
    for backend, label in (("postgres", "PostgreSQL"), ("clickhouse", "ClickHouse")):
        result = results[backend]
        repeats = ", ".join(f"{v:.2f}" for v in result["repeats_ms"])
        print(f"{label:<11} | {repeats:<36} | {result['median_ms']:>11.2f} | {result['peak_rss_mib']:>18.2f}")
    print("\nRSS — пиковая резидентная память процесса Python вместе с драйвером, не память сервера.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hw4", description="ДЗ-4: утренняя выручка ПРАЙМ")
    sub = parser.add_subparsers(dest="command", required=True)
    variant = sub.add_parser("variant", help="Узнать назначенный варианту номер и период")
    report = sub.add_parser("report", help="Сверить базы, загрузить курсы ЦБ и вывести недельный отчёт")
    benchmark = sub.add_parser("benchmark", help="Сравнить время и память PostgreSQL и ClickHouse")
    for item in (report, benchmark):
        item.add_argument("--variant", type=int, help="Номер варианта; без него читается из учебной БД")
    report.add_argument("--output", type=Path, help="Дополнительно сохранить отчёт в CSV")
    worker = sub.add_parser("_bench-worker", help=argparse.SUPPRESS)
    worker.add_argument("--backend", choices=("postgres", "clickhouse"), required=True)
    worker.add_argument("--variant", type=int, required=True)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    try:
        if args.command == "variant":
            value = discover_variant(get_settings())
            print(f"Вариант {value.number}: {value.first_day:%d.%m.%Y}—{value.last_day:%d.%m.%Y}, {value.currency}")
        elif args.command == "report":
            run_report(args.variant, args.output)
        elif args.command == "benchmark":
            run_benchmark(args.variant)
        else:
            run_benchmark_worker(args.backend, args.variant)
    except Exception as exc:
        print(f"Ошибка: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
