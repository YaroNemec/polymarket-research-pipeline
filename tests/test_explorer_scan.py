"""Live scans, offline: grouping, negRisk and ladder arithmetic, lifetimes, and one fake round."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from pmidas.explorer import scan as S
from pmidas.venue.fake import make_book
from polymarket_fakes import FEE_OPEN, FakeApi, make_http, market_raw

NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


def _raw(i: int, label: str, *, fees: bool = False, other: bool = False) -> dict:
    raw = market_raw(FEE_OPEN)
    raw.update(conditionId=f"0x{i:064x}", slug=f"m{i}", question=f"Will it be {label}?", groupItemTitle=label,
               clobTokenIds=json.dumps([f"y{i}", f"n{i}"]), active=True, closed=False, acceptingOrders=True,
               negRiskOther=other)
    raw.pop("positionIds", None)
    raw["version"] = "v1"
    if not fees:
        raw["feesEnabled"] = False
    return raw


def _event(eid: str, markets: list[dict], *, neg_risk: bool, augmented: bool = False) -> dict:
    return {"id": eid, "title": f"evento {eid}", "negRisk": neg_risk, "negRiskAugmented": augmented,
            "markets": copy.deepcopy(markets)}


def _books(asks: dict[str, float], size: float = 100.0):
    return {t: make_book(t, bids=[(max(p - 0.01, 0.001), size)], asks=[(p, size)], ts=NOW) for t, p in asks.items()}


@pytest.mark.parametrize("text, expected", [
    ("↑ $120,000", ("up", 120_000.0)), ("Above 4.5%", ("up", 4.5)), ("below $80k", ("down", 80_000.0)),
    ("market cap above $1.8T?", ("up", 1.8e12)), ("110k+", None), ("between 100k and 110k", None),
    ("$100,000-$110,000", None), ("Lakers", None), ("Will approval hit 30%?", None),
    ("Trump impeached over Nvidia by June 30?", None),
])
def test_threshold_parsing(text, expected):
    assert S.threshold(text) == expected


def test_groups_split_negrisk_and_ladders():
    events = [
        _event("1", [_raw(1, "Alice"), _raw(2, "Bob"), _raw(3, "Carol")], neg_risk=True),
        _event("2", [_raw(4, "Alice"), _raw(5, "Other", other=True)], neg_risk=True, augmented=True),
        _event("3", [_raw(6, "↑ 100k"), _raw(7, "↑ 110k"), _raw(8, "↓ 80k"), _raw(9, "Lakers")], neg_risk=False),
    ]
    groups = S.groups_from_events(events)
    kinds = sorted((g.kind, g.event_id, len(g.markets), g.exhaustive) for g in groups)
    assert kinds == [("ladder_up", "3", 2, True), ("negrisk", "1", 3, True), ("negrisk", "2", 2, False)]
    up = next(g for g in groups if g.kind == "ladder_up")
    assert up.thresholds == (100_000.0, 110_000.0)


def test_ladders_need_the_same_question_template():
    a, b = _raw(6, "x"), _raw(7, "y")
    a["question"], b["question"] = "Will Le Pen get more than 23.15%?", "Will Zemmour get more than 7.07%?"
    assert S.groups_from_events([_event("4", [a, b], neg_risk=False)]) == []
    b["question"] = "Will Le Pen get more than 30%?"
    assert S.groups_from_events([_event("4", [a, b], neg_risk=False)])[0].thresholds == (23.15, 30.0)


def test_negrisk_with_a_paused_outcome_is_not_exhaustive():
    paused = _raw(3, "C")
    paused["acceptingOrders"] = False
    g = S.groups_from_events([_event("1", [_raw(1, "A"), _raw(2, "B"), paused], neg_risk=True)])[0]
    assert not g.exhaustive and len(g.markets) == 2


def test_negrisk_buy_all_yes_and_all_no():
    g = S.groups_from_events([_event("1", [_raw(1, "A"), _raw(2, "B"), _raw(3, "C")], neg_risk=True)])[0]
    books = _books({"y1": 0.30, "y2": 0.30, "y3": 0.35, "n1": 0.72, "n2": 0.72, "n3": 0.67})
    yes, no = S.evaluate_negrisk(g, books)
    assert yes.kind == "negrisk_yes" and yes.edge_per_set == pytest.approx(0.05) and yes.size_sets == 100
    assert no.payout_per_set == 2.0 and no.edge_per_set == pytest.approx(2 - 2.11)
    assert S.evaluate_negrisk(g, {k: v for k, v in books.items() if k != "y2"})[0].kind == "negrisk_no"


def test_negrisk_fees_reduce_the_edge():
    g = S.groups_from_events([_event("1", [_raw(1, "A", fees=True), _raw(2, "B", fees=True)], neg_risk=True)])[0]
    yes = S.evaluate_negrisk(g, _books({"y1": 0.48, "y2": 0.48, "n1": 0.6, "n2": 0.6}))[0]
    assert yes.fees_per_set > 0 and yes.edge_per_set == pytest.approx(0.04 - yes.fees_per_set)


def test_ladder_violation_pays_at_least_one():
    g = S.groups_from_events([_event("3", [_raw(6, "↑ 100k"), _raw(7, "↑ 110k")], neg_risk=False)])[0]
    # P(>110k) priced above P(>100k): buy YES 100k at 0.40 and NO 110k at 0.52.
    opp = S.evaluate_ladder(g, _books({"y6": 0.40, "n6": 0.62, "y7": 0.47, "n7": 0.52}))[0]
    assert opp.legs == ("y6", "n7") and opp.edge_per_set == pytest.approx(0.08)
    assert opp.extra["k_yes"] == 100_000 and opp.extra["k_no"] == 110_000
    fair = S.evaluate_ladder(g, _books({"y6": 0.60, "n6": 0.42, "y7": 0.40, "n7": 0.62}))[0]
    assert fair.edge_per_set < 0


def test_lifetimes_follow_consecutive_rounds():
    def opp(edge: float) -> S.Opportunity:
        return S.Opportunity("ladder", "e", "t", ("a", "b"), 0.9, 0.0, 1.0, edge, 10.0, True)

    rounds = [(NOW, [opp(0.05)]), (NOW + timedelta(minutes=2), [opp(0.03)]), (NOW + timedelta(minutes=4), [opp(-0.01)]),
              (NOW + timedelta(minutes=6), [opp(0.02)])]
    life = S.lifetimes(rounds)
    assert [(r["rounds"], r["minutes_seen"], r["open_at_end"]) for r in life] == [(2, 2.0, False), (1, 0.0, True)]
    assert life[0]["max_edge"] == pytest.approx(0.05)


def test_one_fake_round_writes_json(tmp_path, monkeypatch):
    events = [_event("1", [_raw(1, "A"), _raw(2, "B")], neg_risk=True)]
    books = [{"asset_id": t, "bids": [{"price": "0.40", "size": "50"}], "asks": [{"price": str(p), "size": "50"}],
              "timestamp": "1765454400000"} for t, p in {"y1": 0.45, "y2": 0.5, "n1": 0.56, "n2": 0.51}.items()]
    api = FakeApi({("GET", "/events/keyset"): {"events": events, "next_cursor": None}, ("POST", "/books"): books})
    monkeypatch.setattr(S, "HttpClient", lambda **_k: make_http(api))
    out = tmp_path / "scan.json"
    assert S.main(["--rounds", "1", "--out", str(out)]) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["rounds"][0]["positive"] == 1
    assert saved["lifetimes"][0]["kind"] == "negrisk_yes"
    assert all(r.method == "GET" or r.url.path == "/books" for r in api.requests)  # read only


def test_edges_are_annualized_over_the_wait():
    a, b = _raw(1, "A"), _raw(2, "B")
    a["endDate"] = b["endDate"] = (NOW + timedelta(days=365)).isoformat().replace("+00:00", "Z")
    g = S.groups_from_events([_event("1", [a, b], neg_risk=True)])[0]
    books = _books({"y1": 0.47, "y2": 0.48, "n1": 0.6, "n2": 0.6})
    yes = next(o for o in S.evaluate([g], books, NOW) if o.kind == "negrisk_yes")
    assert yes.extra["days_to_end"] == pytest.approx(365, abs=0.01)
    assert yes.extra["edge_annualized"] == pytest.approx(0.05 / 0.95, rel=1e-3)
    summary = S._summary([yes])
    assert summary["best_exhaustive"][0]["key"] == yes.key
    assert summary["edge_usd_exhaustive"] == pytest.approx(0.05 * 100)


def test_structural_lens_turns_saved_scans_into_cards(tmp_path):
    from pmidas.explorer.lenses import discover
    from pmidas.explorer.lenses import structural as ST

    a, b, c = _raw(1, "A"), _raw(2, "B"), _raw(3, "C")
    for m in (a, b, c):
        m["endDate"] = (NOW + timedelta(days=30)).isoformat().replace("+00:00", "Z")
    g = S.groups_from_events([_event("1", [a, b, c], neg_risk=True)])[0]
    cheap = _books({"y1": 0.30, "y2": 0.30, "y3": 0.35, "n1": 0.9, "n2": 0.9, "n3": 0.9})
    fair = _books({"y1": 0.34, "y2": 0.34, "y3": 0.34, "n1": 0.9, "n2": 0.9, "n3": 0.9})
    t = [NOW + timedelta(minutes=2 * i) for i in range(3)]
    rounds = [(t[0], S.evaluate([g], cheap, t[0])), (t[1], S.evaluate([g], cheap, t[1])),
              (t[2], S.evaluate([g], fair, t[2]))]
    scan = {"params": {"every_minutes": 2.0},
            "rounds": [S._summary(o) | {"at": ts.isoformat()} for ts, o in rounds],
            "lifetimes": S.lifetimes(rounds)}
    (tmp_path / "scan_20261211T1200Z.json").write_text(json.dumps(scan), encoding="utf-8")
    res = ST.LENS.run(None, scans_dir=str(tmp_path))
    card = res.cards[0]
    assert card.name == "estructurales.negrisk" and card.trades == 1
    assert card.edge_per_dollar.value == pytest.approx(0.05 / 0.95)
    assert card.details["minutes_seen_median"] == pytest.approx(2.0)
    assert card.annualized_return.value == pytest.approx(0.05 / 0.95 * 365 / 30, rel=1e-2)
    assert "estructurales" in discover(strict=True)


def test_events_past_their_end_are_not_annualized():
    a, b = _raw(1, "A"), _raw(2, "B")
    a["endDate"] = b["endDate"] = (NOW - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    g = S.groups_from_events([_event("1", [a, b], neg_risk=True)])[0]
    yes = next(o for o in S.evaluate([g], _books({"y1": 0.47, "y2": 0.48, "n1": 0.6, "n2": 0.6}), NOW)
               if o.kind == "negrisk_yes")
    assert yes.extra["past_end"] and yes.extra["days_to_end"] is None and yes.extra["edge_annualized"] is None
