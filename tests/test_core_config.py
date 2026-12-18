from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import SAFE_ENV, write_env

from pmidas.config import ConfigError, Settings, load_settings, parse_duration, parse_safety


def test_example_files_load_clean(home):
    s = load_settings(home, environ={})
    assert s.ok, s.problems
    assert s.safety.max_order_usd == 10 and s.safety.max_orders_per_run == 20
    assert s.trunk["name"] == "kelly"
    assert s.leaves["demo_near_certainty"]["enabled"] is True
    assert s.data.min_volume_usd == 10000
    assert s.default_mode == "dry" and not s.live_armed


def test_missing_caps_block_everything(home):
    write_env(home, {})
    s = load_settings(home, environ={})
    assert not s.ok
    assert any("SAFETY_MAX_ORDER_USD" in p for p in s.problems)
    with pytest.raises(ConfigError):
        s.require_valid()


@pytest.mark.parametrize("var,value,needle", [
    ("SAFETY_MAX_ORDER_USD", "abc", "no es un número"),
    ("SAFETY_MAX_ORDER_USD", "-1", "mayor que 0"),
    ("SAFETY_MAX_ORDER_USD", "30", "no puede superar SAFETY_MAX_MARKET_USD"),
    ("SAFETY_MAX_DRAWDOWN_PCT", "150", "entre 0 y 100"),
    ("SAFETY_MAX_ORDERS_PER_RUN", "2.5", "entero"),
    ("SAFETY_MIN_EDGE", "2", "entre 0 y 0.5"),
    ("SAFETY_MAX_TOTAL_USD", "inf", "finito"),
])
def test_absurd_caps_are_explained(var, value, needle):
    limits, problems = parse_safety({**SAFE_ENV, var: value})
    assert limits is None
    assert any(needle in p for p in problems), problems


def test_absurd_order_ceiling():
    env = {**SAFE_ENV, "SAFETY_MAX_ORDER_USD": "20000", "SAFETY_MAX_MARKET_USD": "20000",
           "SAFETY_MAX_EVENT_USD": "20000", "SAFETY_MAX_TOTAL_USD": "20000", }
    limits, problems = parse_safety(env)
    assert limits is None and any("absurdo" in p for p in problems)


def test_process_env_overrides_file(home):
    s = load_settings(home, environ={"SAFETY_MAX_ORDER_USD": "5"})
    assert s.safety.max_order_usd == 5


def test_live_flag_in_env_file_is_ignored(home):
    write_env(home, extra="PMIDAS_LIVE=1\n")
    s = load_settings(home, environ={})
    assert not s.live_armed
    assert any("PMIDAS_LIVE" in w for w in s.warnings)
    assert load_settings(home, environ={"PMIDAS_LIVE": "1"}).live_armed  # only the process env arms it


def test_mode_live_cannot_be_the_default(home):
    write_env(home, {**SAFE_ENV, "PMIDAS_MODE": "live"})
    s = load_settings(home, environ={})
    assert not s.ok and s.default_mode == "dry"


def test_secrets_are_masked(home):
    write_env(home, {**SAFE_ENV, "POLYMARKET_PRIVATE_KEY": "0xsecretvalue"})
    s = load_settings(home, environ={})
    assert s.secrets.has("POLYMARKET_PRIVATE_KEY")
    assert "0xsecretvalue" not in repr(s.secrets) and "0xsecretvalue" not in repr(s)


def test_toml_typos_are_problems(home):
    cfg = home / "config" / "pmidas.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\n[riesgo]\nx = 1\n", encoding="utf-8")
    text = cfg.read_text(encoding="utf-8").replace("max_book_age_s = 120", "max_book_age_s = \"mucho\"")
    cfg.write_text(text, encoding="utf-8")
    s = load_settings(home, environ={})
    assert any("[riesgo]" in p for p in s.problems)
    assert any("max_book_age_s" in p for p in s.problems)


def test_missing_toml_is_a_problem(tmp_path):
    write_env(tmp_path)
    s = load_settings(tmp_path, environ={})
    assert not s.ok and any("pmidas.toml" in p for p in s.problems)


def test_pmidas_home_at_call_time(home):
    s = load_settings(environ={"PMIDAS_HOME": str(home)})
    assert s.paths.root == home
    assert s.paths.journal == home / "state" / "journal.sqlite"
    assert s.paths.risk_state("paper").name == "risk_state.paper.json"


def test_parse_duration():
    assert parse_duration("15m") == timedelta(minutes=15)
    assert parse_duration("90s") == timedelta(seconds=90)
    assert parse_duration("1h") == timedelta(hours=1)
    assert parse_duration(5) == timedelta(minutes=5)
    assert parse_duration("2w") == timedelta(weeks=2)
    with pytest.raises(ValueError):
        parse_duration("pronto")


def test_settings_without_caps_refuse():
    from pmidas.config import Paths

    with pytest.raises(ConfigError):
        Settings(paths=Paths(__import__("pathlib").Path(".")), safety=None).require_valid()
