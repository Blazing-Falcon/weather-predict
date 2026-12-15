from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from nowcast import config, paths, storage
from nowcast.locks import file_lock
from nowcast.log import get_logger
from nowcast.model.bmkg_baseline import bmkg_result, read_runs
from nowcast.model.cards import model_card
from nowcast.model.score import KEY
from nowcast.model.score import SCHEMA as PREDICTION_SCHEMA
from nowcast.storage import read_rows, read_slots
from nowcast.timeslots import LOCAL_OFFSETS, SLOT, UTC_US

SCHEMA = PREDICTION_SCHEMA.append(pa.field("verified_at", UTC_US))
for field, dtype in (
    ("observed", pa.bool_()),
    ("clim_pct", pa.uint8()),
    ("persist_pct", pa.uint8()),
    ("motion_pct", pa.uint8()),
    ("bmkg_rain", pa.bool_()),
    ("bmkg_analysis_time", UTC_US),
):
    SCHEMA = SCHEMA.append(pa.field(field, dtype))

# Verification keys stay in Arrow; only pending rows are ever materialised as dicts.
KEYS = ["t", "area_id", "lead_h", "model_version"]


def reference_data(root):
    areas = {
        row["area_id"]: LOCAL_OFFSETS[row["tz"]]
        for row in read_rows(
            root / "ref" / "dim_area.parquet", columns=["area_id", "is_admin", "tz"]
        )
        if row["is_admin"]
    }
    climate = {
        (row["area_id"], row["month"], row["hour_local"]): row
        for row in read_rows(root / "gold" / "climatology" / "part.parquet")
    }
    return areas, climate


def climate_percent(row, references):
    areas, climate = references
    local = row["t"] + timedelta(hours=areas[row["area_id"]])
    return climate.get((row["area_id"], local.month, local.hour), {}).get(f"p{row['lead_h']}")


def fill_climatology(previous, references):
    """Fill null climatology rows; only those rows are read as dicts."""
    column = previous["clim_pct"].combine_chunks()
    if not column.null_count:
        return previous, 0
    missing = pc.is_null(column)
    rows = previous.take(pc.indices_nonzero(missing)).to_pylist()
    values = [climate_percent(row, references()) for row in rows]
    filled = sum(value is not None for value in values)
    if not filled:
        return previous, 0
    replaced = pc.replace_with_mask(column, missing, pa.array(values, type=column.type))
    index = previous.schema.get_field_index("clim_pct")
    return previous.set_column(index, "clim_pct", replaced), filled


def load_verification(path):
    if not path.is_file():
        return SCHEMA.empty_table()
    table = pq.read_table(path, partitioning=None)
    return pa.Table.from_arrays([table[name] for name in SCHEMA.names], schema=SCHEMA)


def day_windows(part):
    """One-day UTC windows covering every prediction time in the part."""
    bounds = pc.min_max(pq.read_table(part, columns=["t"], partitioning=None)["t"]).as_py()
    if bounds["min"] is None:
        return
    day = bounds["min"].astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    while day <= bounds["max"]:
        yield day, day + timedelta(days=1)
        day += timedelta(days=1)


def pending_predictions(part, verification, window):
    """Prediction rows in the [lo, hi) window whose verification key is not recorded yet."""
    filters = [("t", ">=", window[0]), ("t", "<", window[1])]
    predictions = pq.read_table(part, filters=filters, partitioning=None)
    if verification.is_file():
        verified = pq.read_table(verification, columns=KEYS, filters=filters, partitioning=None)
    else:
        verified = SCHEMA.empty_table().select(KEYS)
    indexed = predictions.select(KEYS).append_column(
        "__row", pa.array(range(predictions.num_rows), type=pa.int32())
    )
    pending = indexed.join(verified, keys=KEYS, join_type="left anti")
    return predictions.take(pending.sort_by("__row")["__row"])


def observed_windows(root, pending):
    """Observed rain per slot, and the pending rows whose whole window is observed."""
    lookups = pending.select(["t", "lead_h", "area_id", "imerg_slot"]).to_pylist()
    first = min(row["t"] for row in lookups)
    stop = max(row["t"] + timedelta(hours=row["lead_h"]) for row in lookups)
    # Only the slots the pending rows look at are kept; a backlog can span months.
    needed = {
        (row["t"] + i * SLOT, row["area_id"])
        for row in lookups
        for i in range(2 * row["lead_h"])
    } | {(row["imerg_slot"], row["area_id"]) for row in lookups}
    rain = {
        (row["slot"], row["area_id"]): row["rain_mean_x10"]
        for row in read_slots(
            root / "silver" / "rain_kabkota",
            min(first, min(row["imerg_slot"] for row in lookups)),
            stop,
            ["slot", "area_id", "rain_mean_x10"],
        )
        if (row["slot"], row["area_id"]) in needed
    }
    indices, peaks = [], []
    for index, row in enumerate(lookups):
        window = [
            rain.get((row["t"] + i * SLOT, row["area_id"]))
            for i in range(2 * row["lead_h"])
        ]
        if None not in window:
            indices.append(index)
            peaks.append(max(window))
    return rain, list(zip(pending.take(pa.array(indices, pa.int64())).to_pylist(), peaks))


def motion_values(root, first, stop):
    return {
        (row["slot"], row["area_id"]): max(
            (row[name] for name in ("adv1_pct", "adv2_pct", "adv3_pct") if row[name] is not None),
            default=-1,
        )
        for row in read_slots(
            root / "silver" / "cloud_kabkota", first, stop,
            ["slot", "area_id", "adv1_pct", "adv2_pct", "adv3_pct"],
            "part-himawari.parquet", [("source", "=", 2)],
        )
    }


def verified_rows(root, ready, rain, references, card_for):
    first = min(row["t"] for row, _ in ready)
    stop = max(row["t"] + timedelta(hours=row["lead_h"]) for row, _ in ready)
    settings = config.settings()["bmkg"]
    runs = read_runs(
        root, first, stop, settings["step_alignment"],
        as_of=max(row["issued_at"] for row, _ in ready),
    )
    motion = motion_values(root, first, max(row["t"] for row, _ in ready) + SLOT)
    verified_at = datetime.now(UTC)
    new = []
    for row, peak in ready:
        t, area, lead, version = KEY(row)
        card = card_for(root, version)
        threshold = card["threshold_mm_h"] * 10
        motion_cutoff = card["leads"][str(lead)]["csi_thresholds"]["motion_adv_max_pct"]
        persist = rain.get((row["imerg_slot"], area))
        wet, analysis = bmkg_result(
            runs.get(area, {}), row["issued_at"], t, t + timedelta(hours=lead),
            settings["rain_codes_min"],
        )
        new.append(
            {
                **row,
                "verified_at": verified_at,
                "observed": peak >= threshold,
                "clim_pct": climate_percent(row, references()),
                "persist_pct": 100 * (persist >= threshold) if persist is not None else None,
                "motion_pct": 100 * (motion.get((t, area), -1) >= motion_cutoff),
                "bmkg_rain": wet,
                "bmkg_analysis_time": analysis,
            }
        )
    return new


def verify_pending(root: Path) -> int:
    predictions = root / "gold" / "predictions"
    references = cache(lambda: reference_data(root))
    card_for = cache(model_card)
    logger = get_logger(__name__)
    count = 0
    for part in sorted(predictions.glob("year=*/month=*/part.parquet")):
        output = root / "gold" / "verification" / part.relative_to(predictions)
        # Climatology depends only on area and local time, so it can be filled later.
        if output.is_file() and pq.read_table(output, columns=["clim_pct"])["clim_pct"].null_count:
            previous, refilled = fill_climatology(load_verification(output), references)
            if refilled:
                storage.write_table(previous, output)
                logger.info("Filled climatology for %d verified rows", refilled)
        # One day at a time keeps the join and the pending rows small.
        rain, ready = {}, []
        for window in day_windows(part):
            pending = pending_predictions(part, output, window)
            if pending.num_rows:
                window_rain, window_ready = observed_windows(root, pending)
                rain.update(window_rain)
                ready.extend(window_ready)
        if not ready:
            continue
        new = verified_rows(root, ready, rain, references, card_for)
        # The anti-join already excluded verified keys; this catches duplicates inside the part.
        assert len(new) == len({KEY(row) for row in new}), "Duplicate verification keys"
        table = pa.concat_tables(
            [load_verification(output), pa.Table.from_pylist(new, schema=SCHEMA)]
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        storage.write_table(table, output)
        count += len(new)
    return count


def verify() -> None:
    """Verify new forecasts when their complete IMERG windows are available."""
    root = paths.data_root()
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    with file_lock(state, "verify.lock"):
        count = verify_pending(root)
    get_logger(__name__).info("Verified %d prediction keys", count)
