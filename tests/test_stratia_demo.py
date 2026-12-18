from __future__ import annotations

import pytest
from conftest import demo_world, near_market

from pmidas.config import ConfigError, load_settings
from pmidas.models import Portfolio, Snapshot
from pmidas.stratia.leaves import demo_near_certainty as demo
from pmidas.stratia.registry import build_strategies
from pmidas.venue.fake import FAKE_NOW


def snap_of(md):
    markets = {m.condition_id: m for m in md.markets()}
    tokens = [t for m in markets.values() for t in m.token_ids]
    return Snapshot(FAKE_NOW, markets, md.books(tokens), Portfolio(1000, {}, (), FAKE_NOW))


def test_demo_is_marked_not_validated():
    assert demo.VALIDATED is False
    assert "NO VALIDADA" in (demo.__doc__ or "").upper() or "NOT VALIDATED" in (demo.__doc__ or "")


def test_select_filters():
    leaf = demo.build({})
    ok = near_market("ok", hours=10)
    far = near_market("far", hours=200)
    soon = near_market("soon", hours=0.5)
    sports = near_market("sp", hours=10, category="Sports")
    thin = near_market("thin", hours=10, volume_usd=10)
    negrisk = near_market("nr", hours=10, neg_risk=True)
    chosen = leaf.select([far, soon, sports, thin, negrisk, ok], FAKE_NOW)
    assert [m.condition_id for m in chosen] == ["ok"]


def test_signal_on_near_certain_outcome():
    leaf = demo.build({})
    sigs = leaf.signals(snap_of(demo_world(ask=0.93)))
    (s,) = sigs
    assert s.token_id == "c1-Y" and s.fair_price == 0.97 and s.strategy == "demo_near_certainty"
    assert "NO VALIDADA" in s.reason


def test_no_signal_without_edge_or_out_of_band():
    leaf = demo.build({})
    assert leaf.signals(snap_of(demo_world(ask=0.96, bid=0.95))) == []  # 0.97 - 0.96 < 0.02
    assert leaf.signals(snap_of(demo_world(ask=0.80, bid=0.78))) == []  # below min_price


def test_bad_params():
    with pytest.raises(ValueError):
        demo.build({"min_price": 0.99, "max_price": 0.90})
    with pytest.raises(ValueError):
        demo.build({"inventado": 1})


def test_registry_builds_from_config(home):
    s = load_settings(home, environ={})
    strat = build_strategies(s, mode="paper")
    assert [leaf.name for leaf in strat.leaves] == ["demo_near_certainty"]
    assert strat.budgets == {"demo_near_certainty": 200.0}
    assert strat.trunk.name == "kelly"


def test_registry_refuses_unvalidated_leaf_in_live(home):
    s = load_settings(home, environ={})
    strat = build_strategies(s, mode="live")
    assert strat.leaves == ()
    assert any("no está validada" in w for w in strat.warnings)


def test_registry_reports_bad_leaf(home):
    cfg = home / "config" / "pmidas.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\n[leaves.no_existe]\nenabled = true\n", encoding="utf-8")
    s = load_settings(home, environ={})
    with pytest.raises(ConfigError) as e:
        build_strategies(s, mode="paper")
    assert any("no_existe" in p for p in e.value.problems)
