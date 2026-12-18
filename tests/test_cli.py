"""The command line, end to end, with fake market data. Deliberately never passes --live:
the live refusal is covered at the LiveBroker level (tests/test_venue_live.py)."""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timezone

import pytest
from conftest import demo_world, write_env

import pmidas.cli as cli
from pmidas.cli import main


@pytest.fixture
def world(home, monkeypatch):
    monkeypatch.setenv("PMIDAS_HOME", str(home))
    md = demo_world(now=datetime.now(timezone.utc))
    monkeypatch.setattr(cli, "market_data_factory", lambda _s: md)
    return md


def test_plain_run_is_a_dry_run(world, home, capsys):
    assert main(["run"]) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN, no se opera" in out and "BUY 10.52 @ 0.92" in out and "por qué:" in out
    assert (home / "logs" / "last_dry_run.json").exists()
    assert not (home / "logs" / "last_run.json").exists() and not (home / "state" / "paper.json").exists()


def test_paper_run_then_status(world, home, capsys):
    assert main(["run", "--paper"]) == 0
    assert json.loads((home / "state" / "paper.json").read_text(encoding="utf-8"))["ledger"]["orders"]
    capsys.readouterr()
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "configuración: OK" in out and "KILL: no" in out
    assert "última corrida (paper/live)" in out and "paper-1" in out and "OK" in out


def test_bad_config_exits_2_with_reasons(world, home, capsys):
    write_env(home, {})
    assert main(["run"]) == 2
    out = capsys.readouterr().out
    assert "NO se opera" in out and "SAFETY_MAX_ORDER_USD" in out


def test_kill_and_unkill(world, home, capsys):
    assert main(["run", "--paper"]) == 0
    assert main(["kill", "--motivo", "prueba de pánico"]) == 0
    assert "prueba de pánico" in (home / "state" / "KILL").read_text(encoding="utf-8")
    capsys.readouterr()
    assert main(["run", "--paper"]) == 0
    out = capsys.readouterr().out
    assert "KILL activo" in out and "cancelar paper-1 OK" in out
    assert not json.loads((home / "state" / "paper.json").read_text(encoding="utf-8"))["ledger"]["orders"]
    assert main(["unkill"]) == 0
    assert not (home / "state" / "KILL").exists()


def test_log_file_gets_the_same_lines_in_utf8(world, home):
    log = home / "logs" / "run.log"
    assert main(["--log-file", str(log), "run"]) == 0
    text = log.read_text(encoding="utf-8")
    assert "DRY-RUN, no se opera" in text and "señales" in text


def test_loop_wiring(world, home, capsys):
    assert main(["loop", "--every", "15m", "--paper", "--max-runs", "1"]) == 0
    assert "bucle: una corrida cada 0:15:00" in capsys.readouterr().out


def test_explore_is_delegated(monkeypatch, capsys):
    seen = {}
    fake = types.ModuleType("pmidas.explorer.cli")
    fake.main = lambda argv: seen.setdefault("argv", argv) and 0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pmidas.explorer.cli", fake)
    assert main(["explore", "markets", "--limit", "5"]) == 0
    assert seen["argv"] == ["markets", "--limit", "5"]


def test_explore_missing_is_explained(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "pmidas.explorer.cli", None)
    assert main(["explore"]) == 2
    assert "explorador todavía no está disponible" in capsys.readouterr().out


def test_no_command_prints_help(capsys):
    assert main([]) == 2
