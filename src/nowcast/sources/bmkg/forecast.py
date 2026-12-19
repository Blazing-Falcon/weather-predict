import gzip
import json
import math
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated

import pyarrow as pa
import typer

from nowcast import paths, storage
from nowcast.log import get_logger
from nowcast.sources.bmkg import payload
from nowcast.storage import atomic_write, month_path
from nowcast.timeslots import UTC_US, parse_month

SCHEMA = pa.schema(
    [
        ("analysis_time", UTC_US),
        ("first_seen", UTC_US),
        ("area_id", pa.int16()),
        ("adm4", pa.string()),
        ("valid_time", UTC_US),
        ("lead_h", pa.int16()),
        ("weather", pa.int16()),
        ("tp_x10", pa.int16()),
        ("tcc_pct", pa.uint8()),
        ("t", pa.int8()),
        ("hu_pct", pa.uint8()),
        ("ws_x10", pa.int16()),
        ("wd_deg", pa.int16()),
    ]
)
WEATHER_CODES = {0, 1, 2, 3, 4, 5, 10, 17, 45, 60, 61, 63, 65, 80, 95, 97}
RANGES = {
    "t": (-10, 45),
    "hu": (0, 100),
    "tcc": (0, 100),
    "ws": (0, 200),
    "wd_deg": (0, 360),
    "tp": (0, 500),
    "weather": (-32768, 32767),
}


def forecast(body: str) -> tuple[datetime | None, list]:
    try:
        days = json.loads(body)["data"][0]["cuaca"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None, []
    if not isinstance(days, list) or not all(isinstance(day, list) for day in days):
        return None, []
    steps = [step for day in days for step in day]
    for step in steps:
        try:
            stamp = payload.analysis_time(step["analysis_date"])
        except (ValueError, KeyError, TypeError):
            continue
        return stamp, steps
    return None, steps


def forecast_values(step: dict, lead: float) -> dict:
    if not -12 <= lead <= 96:
        raise ValueError("lead_h out of range")
    if not lead.is_integer():
        raise ValueError("lead_h must be an integer")
    for field, (minimum, maximum) in RANGES.items():
        value = step.get(field)
        # BMKG can omit the rain amount; the weather code still says whether it rains.
        if field == "tp" and value is None:
            continue
        if type(value) not in (int, float) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            raise ValueError(f"{field} missing or non-numeric")
        if not minimum <= value <= maximum:
            raise ValueError(f"{field} out of range")
        if field in ("hu", "tcc", "wd_deg", "weather") and value != int(value):
            raise ValueError(f"{field} must be an integer")
    return {
        "lead_h": int(lead),
        "weather": int(step["weather"]),
        "tp_x10": None if step.get("tp") is None else round(step["tp"] * 10),
        "tcc_pct": int(step["tcc"]),
        "t": round(step["t"]),
        "hu_pct": int(step["hu"]),
        "ws_x10": round(step["ws"] * 10),
        "wd_deg": int(step["wd_deg"]),
    }


def bronze_files(bronze: Path) -> list[Path]:
    return sorted(
        path
        for pattern in ("sentinel", "sweep")
        for path in bronze.glob(f"run=*/{pattern}=*.jsonl.gz")
    )


def scan_bronze(files: list[Path], months: set[str] | None) -> tuple[dict, dict]:
    """First pass: locate the earliest usable fetch per run and area without keeping its steps."""
    picks = defaultdict(dict)
    first_seen = {}
    skipped = 0
    for path in files:
        with gzip.open(path, "rt", encoding="utf-8") as source:
            for number, raw in enumerate(source):
                line = json.loads(raw)
                analysis_time, _ = forecast(line["body"])
                usable = line["http_status"] == 200 and analysis_time is not None
                skipped += not usable
                if analysis_time is None:
                    continue
                if months is not None and analysis_time.strftime("%Y-%m") not in months:
                    continue
                fetched_at = datetime.fromisoformat(line["fetched_at"]).astimezone(UTC)
                first_seen[analysis_time] = min(
                    first_seen.get(analysis_time, fetched_at), fetched_at
                )
                if usable:
                    points = picks[analysis_time]
                    area_id = line["area_id"]
                    if area_id not in points or fetched_at < points[area_id][0]:
                        points[area_id] = (fetched_at, path, number)
    get_logger(__name__).info("BMKG skipped bronze lines=%d", skipped)
    return picks, first_seen


class RunStats:
    """Per-run summary and dead letters, collected while rows stream into Arrow tables."""

    def __init__(self) -> None:
        self.rows_per_point = []
        self.lead_range = None
        self.reasons = Counter()
        self.unknown_weather = Counter()
        self.letters = []

    def add(self, rows: list, letters: list, leads: list) -> None:
        self.rows_per_point.append(len(rows))
        self.letters.extend(letters)
        self.reasons.update(letter["reason"] for letter in letters)
        self.unknown_weather.update(
            row["weather"] for row in rows if row["weather"] not in WEATHER_CODES
        )
        if leads:
            low, high = self.lead_range or (min(leads), max(leads))
            self.lead_range = (min(low, *leads), max(high, *leads))

    def log(self, analysis_time: datetime, seen_at: datetime) -> None:
        get_logger(__name__).info(
            "BMKG run=%s points=%d rows=%d rows_per_point=%s dead_letters=%s "
            "lead_range=%s first_seen=%s unknown_weather=%s",
            analysis_time.isoformat(),
            len(self.rows_per_point),
            sum(self.rows_per_point),
            (min(self.rows_per_point), max(self.rows_per_point)),
            dict(sorted(self.reasons.items())),
            self.lead_range,
            seen_at.isoformat(),
            dict(sorted(self.unknown_weather.items())),
        )


def read_points(picks: dict, first_seen: dict) -> tuple[dict, dict]:
    """Second pass: turn only the picked lines into Arrow tables, one batch per file."""
    wanted = defaultdict(dict)
    for analysis_time, points in picks.items():
        for area_id, (_, path, number) in points.items():
            wanted[path][number] = (analysis_time, area_id)
    tables = defaultdict(list)
    stats = defaultdict(RunStats)
    for path in sorted(wanted):
        batch = defaultdict(list)
        with gzip.open(path, "rt", encoding="utf-8") as source:
            for number, raw in enumerate(source):
                if number not in wanted[path]:
                    continue
                analysis_time, area_id = wanted[path][number]
                line = json.loads(raw)
                rows, letters, leads = point_rows(
                    analysis_time, first_seen[analysis_time], area_id,
                    line["adm4"], forecast(line["body"])[1],
                )
                stats[analysis_time].add(rows, letters, leads)
                batch[analysis_time.strftime("%Y-%m")].extend(rows)
        for run_month, rows in batch.items():
            tables[run_month].append(pa.Table.from_pylist(rows, schema=SCHEMA))
    return tables, stats


def point_rows(analysis_time, seen_at, area_id: int, adm4: str, steps: list) -> tuple[list, list, list]:
    rows = []
    dead_letters = []
    leads = []
    valid_times = set()
    for step in steps:
        try:
            valid_time = datetime.fromisoformat(step["datetime"])
            if valid_time.tzinfo is None:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            reason = "invalid datetime"
        else:
            valid_time = valid_time.astimezone(UTC)
            lead = (valid_time - analysis_time).total_seconds() / 3600
            leads.append(lead)
            try:
                values = forecast_values(step, lead)
            except ValueError as error:
                reason = str(error)
            else:
                assert valid_time not in valid_times, (
                    f"Duplicate BMKG key: {(analysis_time, area_id, valid_time)}"
                )
                valid_times.add(valid_time)
                rows.append({
                    "analysis_time": analysis_time,
                    "first_seen": seen_at,
                    "area_id": area_id,
                    "adm4": adm4,
                    "valid_time": valid_time,
                    **values,
                })
                continue
        dead_letters.append({
            "reason": reason,
            "area_id": area_id,
            "analysis_time": analysis_time.isoformat(),
            "step": step,
        })
    return rows, dead_letters, leads


def write_month(
    bronze: Path, silver: Path, month: str, tables: list, stats: dict, first_seen: dict
) -> dict:
    dead_letters = defaultdict(list)
    for analysis_time, run in sorted(stats.items()):
        if analysis_time.strftime("%Y-%m") != month:
            continue
        run.log(analysis_time, first_seen[analysis_time])
        run.letters.sort(key=lambda letter: letter["area_id"])
        dead_letters[analysis_time.strftime("date=%Y-%m-%d/run=%H.jsonl.gz")].extend(run.letters)
    target = month_path(silver, parse_month(month), "part.parquet")
    target.parent.mkdir(parents=True, exist_ok=True)
    table = pa.concat_tables(tables).combine_chunks()
    table = table.sort_by(
        [(key, "ascending") for key in ("area_id", "analysis_time", "valid_time")]
    )
    storage.write_table(table, target)
    report = {"rows": table.num_rows, "bytes": target.stat().st_size}
    for name, letters in sorted(dead_letters.items()):
        target = bronze / "_dlq" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with (
            atomic_write(target) as file,
            gzip.GzipFile(filename="", fileobj=file, mode="wb", mtime=0) as output,
        ):
            for letter in letters:
                output.write((json.dumps(letter, ensure_ascii=False) + "\n").encode("utf-8"))
    return report


def parse(
    month: Annotated[str | None, typer.Option(help="Rebuild only this YYYY-MM partition.")] = None,
    recent: Annotated[
        bool,
        typer.Option(help="Rebuild only the previous and current month, which bronze retention keeps whole."),
    ] = False,
) -> dict:
    """Rebuild BMKG forecast partitions from bronze."""
    if month is not None and recent:
        raise typer.BadParameter("Use either --month or --recent.")
    if month is not None:
        try:
            date.fromisoformat(f"{month}-01")
        except ValueError:
            raise typer.BadParameter("Month must be in YYYY-MM format.") from None
    bronze = paths.zone("bronze") / "bmkg"
    silver = paths.zone("silver") / "bmkg_forecast"
    months = {month} if month is not None else None
    if recent:
        today = datetime.now(UTC)
        months = {today.strftime("%Y-%m"), (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")}
    picks, first_seen = scan_bronze(bronze_files(bronze), months)
    tables, stats = read_points(picks, first_seen)
    report = {"rows": 0, "bytes": 0}
    for run_month, month_tables in sorted(tables.items()):
        written = write_month(bronze, silver, run_month, month_tables, stats, first_seen)
        report["rows"] += written["rows"]
        report["bytes"] += written["bytes"]
    return report
