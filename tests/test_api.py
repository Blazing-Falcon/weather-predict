import gzip
import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient

from nowcast import config
from nowcast.api import app as api_routes
from nowcast.api import archive as archive_data
from nowcast.api import insight, live
from nowcast.api.app import app
from nowcast.api.insight import _read_enso


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_ROOT", str(tmp_path))
    monkeypatch.setitem(config.settings()["model"], "live_version", "v2")
    with TestClient(app) as test_client:
        yield test_client


def write_rows(root, dataset, rows, stamp=None):
    path = root / dataset
    if path.suffix != ".parquet":
        if stamp is not None:
            part = (
                f"date={stamp.date()}"
                if dataset == "gold/map_frames"
                else (f"year={stamp:%Y}/month={stamp:%m}")
            )
            path /= part
        path /= "part.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), path)


@pytest.fixture
def archive(tmp_path):
    slot = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    old = slot - timedelta(hours=12)
    areas = [2, 7, 8, 10, 11]
    dimension = [
        {
            "area_id": area,
            "geo_name": f"Area {area}",
            "prov_code": "35",
            "prov_name": "Jawa Timur",
            "island": "Jawa",
            "tz": "WIB",
            "bmkg_adm4": "35.73.01.1001",
        }
        for area in areas
    ]
    write_rows(tmp_path, "ref/dim_area.parquet", dimension)
    frames = defaultdict(list)
    for stamp in (slot, old):
        frames[stamp.date()].extend(
            [
                {"slot": stamp, "area_id": 2, "layer": "obs", "value": 13},
                {"slot": stamp, "area_id": 7, "layer": "obs", "value": 0},
                {"slot": stamp, "area_id": 2, "layer": "prob3", "value": 85},
            ]
        )
    for rows in frames.values():
        write_rows(tmp_path, "gold/map_frames", rows, rows[0]["slot"])
    write_rows(
        tmp_path,
        "silver/rain_kabkota",
        [
            {"slot": slot, "area_id": 2, "rain_mean_x10": 13},
        ],
        slot,
    )
    write_rows(
        tmp_path,
        "silver/cloud_kabkota",
        [
            {
                "slot": slot,
                "area_id": area,
                "source": 2,
                "cold_pct": 33,
                "tb_min": 203 if area == 2 else 204,
            }
            for area in areas
        ],
        slot,
    )
    predictions = [
        {
            "t": slot,
            "issued_at": slot + timedelta(minutes=1),
            "area_id": area,
            "lead_h": lead,
            "prob_pct": probability if lead == 3 else 10,
            "model_version": "new",
            "cloud_slot": slot,
        }
        for area, probability in zip(areas, (85, 99, 70, 50, 49), strict=True)
        for lead in (1, 2, 3)
    ]
    write_rows(
        tmp_path,
        "gold/predictions",
        predictions + [{**predictions[0], "model_version": "earlier", "prob_pct": 100}],
        slot,
    )
    write_rows(
        tmp_path,
        "silver/bmkg_forecast",
        [
            {
                "area_id": 2,
                "analysis_time": slot - timedelta(hours=2),
                "first_seen": slot - timedelta(hours=1),
                "weather": 61,
                "valid_time": slot,
            },
            {
                "area_id": 2,
                "analysis_time": slot - timedelta(hours=1),
                "first_seen": slot + timedelta(minutes=20),
                "weather": 0,
                "valid_time": slot,
            },
        ],
        slot,
    )
    write_rows(
        tmp_path,
        "gold/scores_daily",
        [
            {
                "day": slot.date(),
                "scope": "province",
                "scope_id": "35",
                "lead_h": 3,
                "source": "model",
                "n": 1,
                "brier": 0.12,
                "bss": 0.2,
                "csi": 0.5,
                "pod": 0.6,
                "far": 0.3,
                "base_rate": 0.3,
            }
        ],
        slot,
    )
    write_rows(
        tmp_path,
        "gold/climatology",
        [
            {
                "area_id": 2,
                "month": 1,
                "hour_local": 12,
                "wet_pct": 4.5,
                "p1": 10,
                "p2": 12,
                "p3": 14,
            }
        ],
    )
    return slot, old


def test_frames_and_cache(client, archive, tmp_path):
    slot, old = archive
    live = client.get("/api/frames", params={"layer": "obs"})
    assert live.status_code == 200
    assert live.headers["cache-control"] == "public, max-age=60"
    assert live.headers["content-encoding"] == "gzip"
    body = live.json()
    assert body["layer"] == "obs"
    assert body["slots"] == [old.isoformat(), slot.isoformat()]
    assert len(body["values"][0]) == 519
    assert body["values"][1][:8] == [None, None, 13, None, None, None, None, 0]
    finished = client.get(
        "/api/frames",
        params={
            "layer": "obs",
            "from": old.isoformat(),
            "to": old.isoformat(),
        },
    )
    assert finished.json()["slots"] == [old.isoformat()]
    assert finished.headers["cache-control"] == "public, max-age=86400"
    for days, status in [(31, 200), (32, 422)]:
        response = client.get(
            "/api/frames",
            params={
                "layer": "obs",
                "from": (slot - timedelta(days=days)).isoformat(),
                "to": slot.isoformat(),
            },
        )
        assert response.status_code == status
        if days == 31:
            assert response.json()["slots"] == [old.isoformat(), slot.isoformat()]
        else:
            assert response.json()["detail"].endswith("span at most 31 days.")

    tile = f"{old:%Y%m%dT%H%MZ}"
    path = tmp_path / "gold" / "tiles" / "rain" / f"{tile}.png"
    assert client.get(f"/tiles/rain/{tile}.png").status_code == 404
    assert client.get("/tiles/cloud/absent.webp").status_code == 404
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    image = client.get(f"/tiles/rain/{tile}.png")
    assert image.status_code == 200
    assert image.headers["cache-control"] == "public, max-age=86400"
    assert client.get("/geo/neighbours.geojson").headers["cache-control"] == "public, max-age=86400"


def test_area_and_alerts(client, archive):
    slot, _ = archive
    response = client.get("/api/areas/2")
    assert response.status_code == 200
    data = response.json()
    assert data["area"]["bmkg_adm4"] == "35.73.01.1001"
    assert data["observed"] == [{"slot": slot.isoformat(), "rain_mean_x10": 13}]
    assert [row["prob_pct"] for row in data["predictions"]] == [10, 10, 85]
    assert next(row for row in data["bmkg"] if row["slot"] == slot.isoformat())["weather"] == 61
    assert data["cloud"][0]["cold_pct"] == 33
    assert data["scores"]["scope"] == "province"
    assert data["scores"]["rows"][0]["csi"] == 0.5
    assert data["climatology"][0]["p3"] == 14
    assert client.get("/api/areas/3").status_code == 404

    response = client.get("/api/alerts")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=60"
    assert response.json()["issue_slot"] == slot.isoformat()
    rows = response.json()["alerts"]
    assert [(row["area_id"], row["level"]) for row in rows] == [
        (2, "Awas"),
        (7, "Siaga"),
        (8, "Siaga"),
        (10, "Waspada"),
    ]
    assert rows[0]["prob_pct"] == {"1": 10, "2": 10, "3": 85}
    assert rows[0]["tb_min"] == 203
    assert rows[0]["bmkg"]["rain"] is True
    assert rows[0]["bmkg_3h"] == {
        "weather": 61,
        "analysis_time": (slot - timedelta(hours=2)).isoformat(),
    }
    assert rows[1]["bmkg_3h"] is None
    for params, expected in (
        ({"level": "awas", "province": "35"}, [2]),
        ({"level": 2, "province": "jawa timur"}, [2, 7, 8]),
        ({"threshold": 60}, [2, 7, 8]),
        ({"island": "Papua"}, []),
    ):
        body = client.get("/api/alerts", params=params).json()
        assert [row["area_id"] for row in body["alerts"]] == expected

    scores = client.get("/api/scores", params={"scope": "province", "id": "35", "lead": 3})
    assert scores.json() == data["scores"]["rows"]


def test_bmkg_alerts_use_highest_overlapping_rain_code(client, archive, tmp_path, monkeypatch):
    monkeypatch.setitem(config.settings()["bmkg"], "step_alignment", "centred")
    slot, _ = archive
    analysis = slot - timedelta(hours=4)
    write_rows(
        tmp_path,
        "silver/bmkg_forecast",
        [
            {
                "area_id": area,
                "analysis_time": run,
                "first_seen": seen,
                "weather": weather,
                "valid_time": slot + timedelta(minutes=minutes),
            }
            for area, run, seen, weather, minutes in (
                (2, analysis, analysis, 61, 30),
                (2, analysis, analysis, 95, 210),
                (2, slot, slot + timedelta(minutes=1), 0, 90),
                (7, analysis, analysis, 95, 90),
                (8, analysis, analysis, 95, 90),
                (8, slot, slot, 0, 90),
                (10, analysis, analysis, 65, 90),
                (11, analysis, analysis, 65, 90),
                (12, analysis, analysis, 95, 90),
                (13, analysis, analysis, 95, 270),
                (14, analysis, analysis, 95, -90),
                (15, analysis, analysis, 100, 90),
                (16, analysis, analysis, 65, 90),
                (17, analysis, analysis, 65, 90),
            )
        ],
        slot,
    )
    params = {"source": "bmkg", "level": "awas", "threshold": 100}
    body = client.get("/api/alerts", params=params).json()
    assert body["bmkg_analysis_time"] == slot.isoformat()
    rows = body["alerts"]
    assert [(row["area_id"], row["bmkg_3h"]["weather"]) for row in rows] == [
        (7, 95),
        (2, 95),
        (12, 95),
        (10, 65),
        (11, 65),
        (16, 65),
        (17, 65),
    ]
    assert rows[1]["bmkg"]["weather"] == 61
    assert rows[1]["bmkg_3h"]["analysis_time"] == analysis.isoformat()
    assert rows[2]["prob_pct"] == {"1": None, "2": None, "3": None}
    filtered = client.get("/api/alerts", params={**params, "province": "35"}).json()
    assert [row["area_id"] for row in filtered["alerts"]] == [7, 2, 10, 11]


def test_missing_datasets(client):
    response = client.get("/api/meta")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=60"
    meta = response.json()
    assert meta["area_count"] == 0
    assert meta["model_version"] is None
    assert meta["tile_bounds"] is None
    assert meta["bmkg_first_seen"] is None
    assert meta["latest_observed_slot"] is None
    assert meta["latest_issue_slot"] is None
    assert all(value is None for value in meta["freshness_minutes"].values())
    assert client.get("/api/frames").json() == {"layer": "prob3", "slots": [], "values": []}
    assert client.get("/api/areas/2").json()["observed"] == []
    assert client.get("/api/alerts").json() == {"issue_slot": None, "alerts": []}
    assert client.get("/api/model").json()["card"] is None
    history = client.get("/api/history/2").json()
    assert history["yearly"] == history["enso"] == []
    assert client.get("/api/pipeline").json()["runs"] == []


def test_model_history_and_pipeline(client, archive, tmp_path):
    slot, _ = archive
    write_rows(
        tmp_path,
        "gold/verification",
        [
            {
                "t": slot,
                "area_id": 2,
                "lead_h": 3,
                "model_version": "v2",
                "observed": True,
                "prob_pct": 85,
                "motion_pct": 10,
                "persist_pct": 0,
                "clim_pct": 5,
                "bmkg_rain": True,
            }
        ],
        slot,
    )
    for idx, version in enumerate(("v2", "v1")):
        path = tmp_path / "models" / version / "card.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "version": version,
                    "created_at": (slot - timedelta(days=idx)).isoformat(),
                    "leads": {"3": {"metrics": {"test": {"model": {"bss": 0.12 - idx}}}}},
                }
            )
        )
    model = client.get("/api/model").json()
    assert model["card"]["version"] == "v2"
    assert [row["test_bss"]["3"] for row in model["history"]] == [0.12, -0.88]
    by_hour = model["live_csi"]["by_local_hour"]
    assert next(row for row in by_hour if row["source"] == "model") == {
        "lead_h": 3,
        "source": "model",
        "hour_local": (slot.hour + 7) % 24,
        "n": 1,
        "csi": 1.0,
    }

    september = datetime(2020, 9, 1, tzinfo=UTC)
    write_rows(
        tmp_path,
        "silver/rain_kabkota",
        [
            {"slot": september, "area_id": 2, "rain_mean_x10": 3000},
        ],
        september,
    )
    history = client.get("/api/history/2").json()
    assert history["monthly"][0] == {"year": 2020, "month": 9, "rain_mm": 150, "slots": 1}
    assert history["yearly"][0]["rain_mm"] == 150
    assert history["wet_season"][0]["onset_month"] == 9
    assert "wet_season_rule" not in history

    health = tmp_path / "state/health"
    health.mkdir(parents=True)
    (health / "imerg.json").write_text('{"new_slots": 1}')
    (health.parent / "imerg_latency.jsonl").write_text(
        "\n".join(
            json.dumps({"seen_at": (slot + timedelta(minutes=i)).isoformat(), "latency_min": i})
            for i in (10, 20, 30)
        )
    )
    runs = tmp_path / "state/runs.jsonl"
    runs.write_text("".join(json.dumps({
        "job": ("himawari_tick", "live_score")[i % 2], "lane": "fast",
        "started": (slot + timedelta(minutes=i)).isoformat(),
        "seconds": i, "status": "success", "exit_code": 0,
    }) + "\n" for i in range(12)) + '{"job": "bmkg_tick", "sta')
    pipeline = client.get("/api/pipeline").json()
    assert pipeline["health"]["imerg"]["new_slots"] == 1
    assert pipeline["latency_minutes"]["imerg"]["median_24h"] == 20
    assert pipeline["latency_minutes"]["imerg"]["p90_24h"] == 28
    assert pipeline["storage"]["silver/rain_kabkota"]["cap"] == {"keep": "10 years"}
    assert pipeline["processed_vs_stored"]["imerg"]["slots"] == 2
    assert pipeline["processed_vs_stored"]["imerg"]["values_processed"] == 172800
    assert [(run["job"], run["seconds"]) for run in pipeline["runs"]] == [
        ("live_score", 11), ("himawari_tick", 10),
    ]

    openapi = client.get("/openapi.json").json()
    assert len(openapi["paths"]) == 13
    assert all(item["get"]["summary"] for item in openapi["paths"].values())


def test_history_enso(client, tmp_path):
    phases = {
        2016: "La Niña",
        2017: "La Niña",
        2018: None,
        2019: None,
        2020: "La Niña",
        2021: "La Niña",
        2022: "La Niña",
        2023: "El Niño",
        2024: "La Niña",
        2025: "La Niña",
        2026: "El Niño",
    }
    write_rows(
        tmp_path,
        "silver/rain_kabkota",
        [
            {"slot": datetime(year, 7, 1, tzinfo=UTC), "area_id": 2, "rain_mean_x10": 20}
            for year in phases
        ],
    )
    history = client.get("/api/history/2").json()
    assert history["enso"] == [
        {"year": year, "phase": phase, "provisional": year == 2026}
        for year, phase in phases.items()
    ]


@pytest.mark.parametrize("seasons", ["0,0,0.5,0.5,0.5,0.5,", "0,0.5,0.5,0.5,0.5,,0.5"])
def test_enso_requires_five_consecutive_seasons(tmp_path, seasons):
    path = tmp_path / "roni.csv"
    path.write_text(
        "# RONI\nyear,DJF,JFM,FMA,MAM,AMJ,MJJ,JJA,JAS,ASO,SON,OND,NDJ\n"
        f"2000,0,0,0,0,0,{seasons}\n"
        "2001,,,,,,,,,,,,\n",
        encoding="utf-8",
    )
    assert _read_enso(path) == ({}, 2000)


def test_pipeline_node(client, archive, tmp_path):
    assert client.get("/api/pipeline/node/unknown").status_code == 404
    response = client.get("/api/pipeline/node/sv_rain")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=60"
    data = response.json()
    assert {col["name"] for col in data["columns"]} == {"slot", "area_id", "rain_mean_x10"}
    assert 0 < len(data["sample"]) <= 3
    assert data["rows"] == 1
    directory = tmp_path / "bronze/imerg"
    directory.mkdir(parents=True)
    (directory / "crop.nc").write_bytes(b"crop")
    data = client.get("/api/pipeline/node/br_imerg").json()
    assert data["file_count"] == 1
    assert data["files"][0]["name"] == "crop.nc"
    assert data["files"][0]["bytes"] == 4


def test_pipeline_bmkg_preview(client, tmp_path):
    directory = tmp_path / "bronze/bmkg"
    directory.mkdir(parents=True)
    step = {
        "local_datetime": "2026-11-21 12:00:00", "weather": 60,
        "weather_desc": "Hujan Ringan", "tp": 1.2, "tcc": 90, "t": 26, "hu": 80,
        "image": "unused",
    }
    location = {"desa": "Test", "kecamatan": "District", "kotkab": "City",
                "provinsi": "Province", "lat": -6, "lon": 107, "adm1": "unused"}
    record = {
        "area_id": 70, "adm4": "75.03.11.2001",
        "fetched_at": "2026-11-21T05:00:00Z", "http_status": 200,
        "body": json.dumps({"lokasi": location, "data": [{"cuaca": [[step, step], [step]]}]}),
    }
    redirect = {**record, "http_status": 301, "body": "<html>301 Moved Permanently</html>"}
    with gzip.open(directory / "answers.jsonl.gz", "wt") as stream:
        stream.write(json.dumps(redirect) + "\n" + json.dumps(record) + "\n")
    (directory / "_dlq").mkdir()
    (directory / "_dlq/bad.jsonl").write_text("invalid")
    data = client.get("/api/pipeline/node/br_bmkg").json()
    assert data["file_count"] == 1
    assert data["files"][0]["name"] == "answers.jsonl.gz"
    assert data["json_preview"] == {
        **{key: value for key, value in record.items() if key != "body"},
        "lokasi": {key: value for key, value in location.items() if key != "adm1"},
        "step_count": 3,
        "steps": [{key: value for key, value in step.items() if key != "image"}] * 2,
    }


@pytest.mark.parametrize(
    "path,status",
    [
        ("/", 200),
        ("/js/main.js", 200),
        ("/api/meta", 200),
        ("/api/meta/", 404),
        ("/api/frames?layer=invalid", 422),
        ("/missing.js", 404),
        ("/tiles/rain/absent.png", 404),
        ("/docs", 200),
    ],
)
def test_security_headers(client, path, status):
    response = client.get(path, follow_redirects=False)
    assert response.status_code == status
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    if path == "/docs":
        assert "content-security-policy" not in response.headers
    else:
        policy = dict(
            directive.strip().split(" ", 1)
            for directive in response.headers["content-security-policy"].split(";")
        )
        assert policy == {
            "default-src": "'self'",
            "script-src": "'self'",
            "style-src": "'self' 'unsafe-inline'",
            "img-src": "'self' blob: data:",
            "connect-src": "'self'",
            "font-src": "'self'",
            "worker-src": "'self' blob:",
            "object-src": "'none'",
            "base-uri": "'self'",
            "frame-ancestors": "'none'",
        }


def test_security_headers_on_server_error(client, monkeypatch):
    def fail(archive, now):
        raise RuntimeError("query failed")

    monkeypatch.setattr(live, "meta", fail)
    with TestClient(app, raise_server_exceptions=False) as errors:
        response = errors.get("/api/meta")
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


@pytest.mark.parametrize(
    "endpoint,module,name", [("areas", live, "area_detail"), ("history", insight, "history")]
)
def test_area_cache_expires_and_separates_areas_and_roots(
    client, archive, tmp_path, monkeypatch, endpoint, module, name
):
    clock = [100]
    monkeypatch.setattr(api_routes, "monotonic", lambda: clock[0])
    query = getattr(module, name)
    calls = []

    def counted(data, area_id, *args):
        calls.append((data.root, area_id))
        return query(data, area_id, *args)

    monkeypatch.setattr(module, name, counted)
    first = client.get(f"/api/{endpoint}/2")
    assert first.status_code == 200
    assert first.headers["cache-control"] == "public, max-age=60"
    clock[0] = 159.9
    assert client.get(f"/api/{endpoint}/2").json() == first.json()
    assert calls == [(tmp_path, 2)]
    assert client.get(f"/api/{endpoint}/7").json()["area_id"] == 7
    assert calls == [(tmp_path, 2), (tmp_path, 7)]
    assert client.get(f"/api/{endpoint}/3").status_code == 404
    clock[0] = 160
    assert client.get(f"/api/{endpoint}/2").status_code == 200
    assert calls == [(tmp_path, 2), (tmp_path, 7), (tmp_path, 2)]
    other = tmp_path / "other-root"
    monkeypatch.setenv("DATA_ROOT", str(other))
    assert client.get(f"/api/{endpoint}/2").json()["area"] is None
    assert calls[-1] == (other, 2)
    assert len(calls) == 4


def test_duckdb_restricts_file_access_to_data_root(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    inside = root / "inside.parquet"
    outside = tmp_path / "data-other" / "outside.parquet"
    outside.parent.mkdir()
    table = pa.table({"value": [1]})
    pq.write_table(table, inside)
    pq.write_table(table, outside)
    with archive_data.database(root).cursor() as connection:
        assert connection.execute("SELECT * FROM read_parquet(?)", [str(inside)]).fetchall() == [(1,)]
        assert connection.execute("SELECT current_setting('threads')").fetchone() == (2,)
        for path in (outside, root / ".." / "data-other" / "outside.parquet"):
            with pytest.raises(duckdb.PermissionException, match="file system operations are disabled"):
                connection.execute("SELECT * FROM read_parquet(?)", [str(path)]).fetchall()


def test_database_memory_and_read_only_temp(monkeypatch, tmp_path):
    archive_data.database.cache_clear()
    monkeypatch.setattr(archive_data.os, "access", lambda *args: False)
    monkeypatch.setitem(config.settings()["api"], "duckdb_memory_limit", "128MB")
    connection = archive_data.database(tmp_path)
    assert connection.execute("SELECT current_setting('temp_directory')").fetchone()[0] == (
        "/tmp/duckdb"
    )
    assert connection.execute("SELECT current_setting('memory_limit')").fetchone()[0] == "122.0 MiB"
    connection.close()
    archive_data.database.cache_clear()
