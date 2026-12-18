"""clima.temperatura: questions, rules, METAR truth, point-in-time runs and bucket probabilities."""

from __future__ import annotations

import gzip
import json
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from pmidas import oracles
from pmidas.models import Market, Outcome
from pmidas.oracles import clima, clima_data as D, clima_model as M, clima_weather as W
from pmidas.oracles.clima_live import nearest_label

FIX = Path(__file__).parent / "fixtures" / "oracles" / "clima"


# ------------------------------------------------------------------------------- questions


@pytest.mark.parametrize("question, expected", [
    ("Will the highest temperature in London be 12°C on January 15?", ("max", "London", "C", 12, 12, 1, 15)),
    ("Will the highest temperature in Seoul (Incheon) be -1°C or below on November 20?",
     ("max", "Seoul (Incheon)", "C", None, -1, 11, 20)),
    ("Will the highest temperature in New York City be between 56-57°F on November 20?",
     ("max", "New York City", "F", 56, 57, 11, 20)),
    ("Will the highest temperature in Tel Aviv be 23°C or higher on December 11?", ("max", "Tel Aviv", "C", 23, None, 12, 11)),
    ("Will the highest temperature in Dallas be 45 °F or below on February 2?", ("max", "Dallas", "F", None, 45, 2, 2)),
    ("Will the lowest temperature in Hong Kong be 15°C on March 3?", ("min", "Hong Kong", "C", 15, 15, 3, 3)),
])
def test_parse_question_reads_every_bucket_shape(question, expected):
    b = D.parse_question(question)
    assert (b.kind, b.city, b.unit, b.lo, b.hi, b.month, b.day) == expected


def test_parse_question_rejects_other_markets_and_finds_the_year():
    assert D.parse_question("Will global temperature increase by more than 1.54°C in November 2026?") is None
    b = D.parse_question("Will the highest temperature in London be 5°C on December 31?")
    assert D.question_date(b, datetime(2025, 12, 31, 12, tzinfo=UTC)) == date(2025, 12, 31)
    b = D.parse_question("Will the highest temperature in London be 5°C on January 1?")
    assert D.question_date(b, datetime(2026, 1, 1, 12, tzinfo=UTC)) == date(2026, 1, 1)
    assert b.contains(5) and not b.contains(6)


def test_parse_rules_finds_station_and_source_in_each_era():
    fx = json.loads((FIX / "rules.json").read_text(encoding="utf-8"))
    got = {k: D.parse_rules(v["description"], v["resolutionSource"]) for k, v in fx.items()}
    assert (got["metar_eglc"].station, got["metar_eglc"].source, got["metar_eglc"].unit) == ("EGLC", "metar", "C")
    assert (got["wunderground_rksi"].station, got["wunderground_rksi"].source) == ("RKSI", "wunderground")
    assert (got["noaa_klga"].station, got["noaa_klga"].source, got["noaa_klga"].unit) == ("KLGA", "noaa", "F")
    assert got["wunderground_lfpg"].station == "LFPG"
    assert got["hko"].station is None and got["hko"].source == "hko"


# ------------------------------------------------------------------------------ METAR truth


@pytest.mark.parametrize("metar, expected", [
    ("KLGA 120351Z 29011G23KT 10SM FEW080 08/M01 A2989 RMK AO2 SLP120 T00781006 $", (78, True)),
    ("KLGA 120351Z 29011G23KT 10SM M02/M05 A2989 RMK AO2 T10171022", (-17, True)),
    ("EGLC 150020Z AUTO 22011KT 9999 SCT014 BKN024 10/09 Q1005", (100, False)),
    ("RKSI 010000Z 12007KT CAVOK M11/M17 Q1022 NOSIG", (-110, False)),
    ("EGLC 150020Z AUTO 22011KT 1/2SM R27/1200 Q1005", (None, False)),
])
def test_metar_temperature_follows_the_rule(metar, expected):
    assert W.metar_temp_tenths(metar) == expected


def test_rounding_matches_the_examples_in_the_rules():
    celsius = W.to_unit(np.array([139, 174, 165, -17, -85]), "C")
    assert celsius.tolist() == [14, 17, 17, -2, -8]
    fahrenheit = W.to_unit(np.array([183, 178, 190, -225]), "F")
    assert fahrenheit.tolist() == [65, 64, 66, -8]


@pytest.fixture()
def iem_dir(tmp_path, monkeypatch):
    d = tmp_path / "iem"
    d.mkdir()
    for name in ("EGLC_2026_3.csv", "EGLC_2026_4.csv"):
        with open(FIX / name, "rb") as src, gzip.open(d / f"{name}.gz", "wb") as dst:
            shutil.copyfileobj(src, dst)
    monkeypatch.setattr(W, "CLIMA_DIR", tmp_path)
    return tmp_path


def test_local_day_truth_counts_specials_only_when_the_rule_does(iem_dir):
    obs = W.load_obs("EGLC", [2026])
    assert len(obs) == 12  # the report without temperature is dropped
    assert obs.loc[obs["valid"].dt.minute == 37, "routine"].tolist() == [False]  # off schedule: a SPECI
    assert obs.loc[obs["valid"].dt.minute == 20, "routine"].all()  # half-hourly METARs are routine
    start, end = W.day_bounds(date(2026, 3, 29), "Europe/London")
    assert (end - start) == pd.Timedelta(hours=23)  # spring forward
    every = W.daily_truth(obs, "Europe/London", routine_only=False).set_index("obs_date")["max_tenths"]
    routine = W.daily_truth(obs, "Europe/London", routine_only=True).set_index("obs_date")["max_tenths"]
    assert every[date(2026, 3, 29)] == 180 and routine[date(2026, 3, 29)] == 170
    assert every[date(2026, 3, 30)] == 190  # 23:50 UTC is already 00:50 BST next day


def test_floor_uses_only_reports_public_at_the_decision(iem_dir):
    obs = W.load_obs("EGLC", [2026])
    valid = ((obs["valid"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy()
    start, end = W.day_bounds(date(2026, 3, 29), "Europe/London")
    t = int(pd.Timestamp("2026-03-29 13:45", tz="UTC").timestamp())
    floor, at = M.observed_floor(valid, obs["tenths"].to_numpy(), int(start.timestamp()), t)
    assert floor == 170 and at <= t  # the 13:37 report becomes public at 13:47
    rest = M.remaining_truth(valid, obs["tenths"].to_numpy(), int(start.timestamp()), t, int(end.timestamp()))
    assert rest == 180


# ------------------------------------------------------------------------- point-in-time runs


def _runs(day: date) -> M.RunArrays:
    times = pd.date_range(pd.Timestamp(day, tz="UTC") - pd.Timedelta(days=3), periods=24 * 6, freq="h")
    secs = ((times - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).to_numpy(dtype=np.int64)
    vals = np.full((2, W.MAX_DAYS_BACK, len(times)), 7.0)
    late = np.asarray(times.hour >= 18)
    vals[:, 0, :] = np.where(late, 100.0, 5.0)  # day-1 runs say 100 for evening hours
    return M.RunArrays(secs, vals, ("a", "b"))


def test_window_uses_only_runs_published_before_the_decision():
    day = date(2026, 1, 15)
    ra = _runs(day)
    start, end = W.day_bounds(day, "Europe/London")
    t = int((end - M.LABELS["24h"]).timestamp())  # midnight that starts the day
    f, spread, as_of, n = M.window_features(ra, int(start.timestamp()), int(end.timestamp()), t)
    # Evening hours of the day-1 run were initialised after 15:00 UTC the day before: too late.
    assert f == 7.0 and spread == 0.0 and n == 2
    assert as_of <= t and as_of == int(pd.Timestamp("2026-01-14 21:00", tz="UTC").timestamp())
    later = t + 6 * 3600  # by 06:00 the 18 UTC run of the day before is public
    assert M.window_features(ra, int(start.timestamp()), int(end.timestamp()), later)[0] == 100.0


def test_bucket_probabilities_partition_and_respect_the_floor():
    lo = np.array([np.nan, *range(11, 20), 20.0])
    hi = np.array([10.0, *range(11, 20), np.nan])
    n = len(lo)
    p = M.bucket_probability(np.full(n, 15.2), np.full(n, 1.5), np.full(n, np.nan), ["C"] * n, lo, hi)
    assert abs(p.sum() - 1.0) < 0.02 and p.argmax() == list(range(11, 20)).index(15) + 1
    floored = M.bucket_probability(np.full(n, 15.2), np.full(n, 1.5), np.full(n, 164.0), ["C"] * n, lo, hi)
    assert (floored[:6] <= 0.001 + 1e-12).all()  # 16.4 °C already seen: nothing below 16 can win
    assert floored[6] > p[6]  # 16 °C gains the mass of the lower buckets
    f = M.bucket_probability(np.array([10.0]), np.array([1.0]), np.array([np.nan]), ["F"], np.array([50.0]),
                             np.array([51.0]))
    assert 0.3 < f[0] < 0.45  # 10 °C = 50 °F, sd 1.8 °F, bucket 49.5-51.5


def test_error_model_recovers_bias_and_sigma_and_round_trips():
    rng = np.random.default_rng(1)
    n = 4000
    fit = pd.DataFrame({"station": "EGLC", "label": "24h", "month": rng.integers(1, 13, n), "f": 10.0,
                        "spread": 0.0, "rem_tenths": np.round((10.0 + 1.0 + 2.0 * rng.standard_normal(n)) * 10)})
    m = M.ErrorModel.fit(fit)
    b, s = m.params(["EGLC"], ["24h"], [7], [0.0])
    assert abs(b[0] - 1.0) < 0.15 and abs(s[0] - 2.0) < 0.15
    back = M.ErrorModel.from_json(json.loads(json.dumps(m.to_json())))
    assert back.params(["EGLC"], ["24h"], [7], [0.0])[1][0] == pytest.approx(s[0])
    assert np.isnan(m.params(["XXXX"], ["24h"], [7], [0.0])[0][0])


# ---------------------------------------------------------------------------------- oracle


def _market(question: str, description: str = "") -> Market:
    return Market(condition_id="c1", question=question, slug="s", outcomes=(Outcome("y", "Yes"), Outcome("n", "No")),
                  raw={"description": description} if description else {})


def test_oracle_applies_only_to_airport_highs_it_knows():
    assert oracles.discover()["clima.temperatura"] is clima.ORACLE  # strict mode is the scoring test's job
    o = clima.ORACLE
    assert o.applies(_market("Will the highest temperature in London be 12°C on January 15?"))
    assert not o.applies(_market("Will the lowest temperature in London be 2°C on January 15?"))
    assert not o.applies(_market("Will the highest temperature in Hong Kong be 20°C on March 3?"))
    fx = json.loads((FIX / "rules.json").read_text(encoding="utf-8"))
    assert o.station_of(_market("Will the highest temperature in Paris be 12°C on April 1?",
                                fx["wunderground_lfpg"]["description"])) == "LFPG"
    assert nearest_label(31) == "30h" and nearest_label(23) == "24h" and nearest_label(3) == "6h"
    assert nearest_label(-1) is None and nearest_label(80) is None


def test_backtest_params_from_the_command_line_are_coerced():
    got = clima._coerce({"cutoff": "2026-07-01", "cities": "london, nyc", "min_volume": "1000",
                         "align_information": "false"})
    assert got["cutoff"] == datetime(2026, 7, 1, tzinfo=UTC) and got["cities"] == ("london", "nyc")
    assert got["min_volume"] == 1000.0 and got["align_information"] is False


@pytest.mark.network
def test_previous_runs_day1_is_the_run_24_hours_older():
    """Open-Meteo's previous_day1 at hour T equals the run initialised at floor_6h(T - 24 h)."""
    with W._client() as c:
        st = W.STATIONS["EGLC"]
        day = (datetime.now(UTC) - timedelta(days=5)).date()
        prev = c.get(W.PREVIOUS_RUNS_URL, params={"latitude": st.lat, "longitude": st.lon, "models": "gfs_global",
                                                  "hourly": "temperature_2m_previous_day1", "timezone": "GMT",
                                                  "start_date": day.isoformat(), "end_date": day.isoformat()}).json()
        run = f"{(day - timedelta(days=1)).isoformat()}T06:00"
        single = c.get("https://single-runs-api.open-meteo.com/v1/forecast",
                       params={"latitude": st.lat, "longitude": st.lon, "models": "gfs_global", "run": run,
                               "hourly": "temperature_2m", "forecast_days": 3, "timezone": "GMT"}).json()
    by_time = dict(zip(single["hourly"]["time"], single["hourly"]["temperature_2m"]))
    for hour in range(6, 12):
        t = f"{day.isoformat()}T{hour:02d}:00"
        assert prev["hourly"]["temperature_2m_previous_day1"][hour] == by_time[t]
