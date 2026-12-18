"""The zero-skill null model: how many "consistent winners" would luck alone make?

Used by the consistency lens (its PRE-REGISTERED DEFINITIONS are in that lens's docstring).

- A wallet's resolved positions are grouped by month into a panel. A month is active with
  `Rules.min_positions` positions; a consistent winner has `min_months` active months,
  `min_share` of them positive, a positive total and a monthly t-statistic >= `min_t`.
- Null: the same positions (count, month, shares, entry price), but each one wins with
  probability equal to its entry price and pays the market's taker fee once. Replayed
  N_SIMS times; also without fees (more generous to luck) and with a small true edge.
- Skill per wallet: a p-value for its total (replays plus a Bernstein bound) and for its
  monthly t-statistic, combined with Bonferroni, refined with more replays near the floor.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

__all__ = [
    "END_MONTH", "N_SIMS", "PRIMARY", "SENSITIVITY", "Panel", "Rules", "bernstein_pvalues", "build_panel",
    "classify", "combined_pvalues", "null_pvalues", "observed_wm_pnl", "refine_pvalues", "simulate",
]

END_MONTH = "2026-11"
N_SIMS = 400


@dataclass(frozen=True)
class Rules:
    min_positions: int = 5
    min_months: int = 6
    min_share: float = 0.75
    min_t: float = 2.0


PRIMARY = Rules()
SENSITIVITY = (
    Rules(3, 6, 0.75, 2.0), Rules(10, 6, 0.75, 2.0), Rules(5, 4, 0.75, 2.0), Rules(5, 9, 0.75, 2.0),
    Rules(5, 6, 0.6, 2.0), Rules(5, 6, 0.9, 2.0), Rules(5, 6, 0.75, 0.0), Rules(5, 6, 0.75, 3.0),
)


# ------------------------------------------------------------------------------ the panel


@dataclass(frozen=True)
class Panel:
    """Resolved positions with wallet-month groups, ready for vectorised classification."""

    pos: pd.DataFrame  # one row per position: wallet, month, p, shares, fee, pnl, cost, wm
    wm_wallet: np.ndarray  # wallet index of each wallet-month group
    wm_month: np.ndarray  # month label of each group
    wm_n: np.ndarray  # positions in each group
    wallets: np.ndarray  # wallet ids, indexed by wallet index


def build_panel(pos: pd.DataFrame, start_month: dict[str, str] | None = None, end_month: str = END_MONTH,
                all_wallets: Any = None) -> Panel:
    """pos needs wallet, month ('YYYY-MM'), avg_price, shares, pnl and optionally fee_rate,
    fee_exp. Rows outside each wallet's covered months are dropped. `all_wallets` adds sampled
    wallets without any covered position (they count, as non-winners)."""
    df = pos.dropna(subset=["avg_price", "shares", "pnl", "month"]).copy()
    df = df[(df["month"] <= end_month) & (df["shares"] > 0)]
    if start_month:
        df = df[df["month"] >= df["wallet"].map(start_month).fillna("0000-00")]
    df["p"] = df["avg_price"].clip(0.005, 0.995)
    rate = df["fee_rate"].fillna(0.0) if "fee_rate" in df else 0.0
    expo = df["fee_exp"].fillna(1.0) if "fee_exp" in df else 1.0
    df["fee"] = df["shares"] * rate * (df["p"] * (1 - df["p"])) ** expo
    df["cost"] = df["avg_price"] * df["shares"]
    # Value per share at exit: ~0 or ~1 when held to resolution, in between when sold before.
    df["x"] = df["avg_price"] + df["pnl"] / df["shares"]
    df["exited"] = (df["x"] > 0.02) & (df["x"] < 0.98)
    wallets = np.array(sorted(set(df["wallet"]) | set(all_wallets if all_wallets is not None else ())), dtype=object)
    w_idx = np.searchsorted(wallets, df["wallet"].to_numpy())
    keys = pd.MultiIndex.from_arrays([w_idx, df["month"].to_numpy()])
    codes, uniq = pd.factorize(keys)
    df["w"], df["wm"] = w_idx, codes
    wm_wallet = np.asarray(uniq.get_level_values(0), dtype=int)
    wm_month = np.asarray(uniq.get_level_values(1), dtype=object)
    wm_n = np.bincount(codes, minlength=len(uniq))
    return Panel(df.reset_index(drop=True), wm_wallet, wm_month, wm_n, wallets)


def classify(panel: Panel, wm_pnl: np.ndarray, rules: Rules) -> dict[str, np.ndarray]:
    """Per-wallet monthly statistics and the consistent-winner flag, vectorised."""
    k = len(panel.wallets)
    active = panel.wm_n >= rules.min_positions
    a = active.astype(float)
    n = np.bincount(panel.wm_wallet, a, minlength=k)
    pos_m = np.bincount(panel.wm_wallet, a * (wm_pnl > 0), minlength=k)
    s1 = np.bincount(panel.wm_wallet, a * wm_pnl, minlength=k)
    s2 = np.bincount(panel.wm_wallet, a * wm_pnl * wm_pnl, minlength=k)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = s1 / n
        var = (s2 - n * mean * mean) / (n - 1)
        t = np.where(var > 1e-12, mean / np.sqrt(np.maximum(var, 1e-300)) * np.sqrt(n),
                     np.where(mean > 0, np.inf, 0.0))
        share = pos_m / n
    ok = (n >= rules.min_months) & (share >= rules.min_share) & (s1 > 0) & (t >= rules.min_t)
    return {"n_active": n, "share_pos": share, "total": s1, "t": t, "consistent": ok}


def observed_wm_pnl(panel: Panel) -> np.ndarray:
    return np.bincount(panel.pos["wm"], panel.pos["pnl"], minlength=len(panel.wm_n))


def simulate(panel: Panel, rules_list: tuple[Rules, ...], *, n_sims: int = N_SIMS, edge: float = 0.0,
             fees: bool = True, seed: int = 0, mixed: bool = False) -> dict[str, np.ndarray]:
    """Zero-skill (or small-edge) replays of the panel's positions.

    Pre-registered null: every position is held to resolution and wins with prob = entry price.
    `mixed=True` (added after the pilot, reported as secondary): positions that were sold before
    resolution keep the size of their realized move but get a random sign, since under fair
    prices the direction of a move after entry is unpredictable; the resolution null makes a
    scalper who earns 1c on a 0.50 entry look like a coin flip on the whole stake.

    Returns `consistent` (rules x sims x wallets, bool), `totals` and `t` (sims x wallets: PnL
    over the active months of the first rule set, and its monthly t-statistic), from which
    per-wallet p-values follow."""
    rng = np.random.default_rng(seed)
    p = panel.pos["p"].to_numpy()
    q = np.clip(p + edge, 0.0, 0.999)
    sh = panel.pos["shares"].to_numpy()
    fee = panel.pos["fee"].to_numpy() if fees else np.zeros(len(p))
    wm = panel.pos["wm"].to_numpy()
    k, m = len(panel.wallets), len(panel.wm_n)
    cons = np.zeros((len(rules_list), n_sims, k), dtype=bool)
    totals = np.zeros((n_sims, k))
    tstats = np.zeros((n_sims, k))
    exited = panel.pos["exited"].to_numpy() if mixed else np.zeros(len(p), dtype=bool)
    move = (panel.pos["x"].to_numpy() - p) * sh
    for s in range(n_sims):
        win = rng.random(len(p)) < q
        pnl = sh * (win - p) - fee
        if mixed:
            sign = np.where(rng.random(len(p)) < 0.5, 1.0, -1.0)
            pnl = np.where(exited, sign * np.abs(move) - fee, pnl)
        wm_pnl = np.bincount(wm, pnl, minlength=m)
        for r, rules in enumerate(rules_list):
            c = classify(panel, wm_pnl, rules)
            cons[r, s] = c["consistent"]
            if r == 0:
                totals[s], tstats[s] = c["total"], c["t"]
    return {"consistent": cons, "totals": totals, "t": tstats}


def null_pvalues(observed_total: np.ndarray, sim_totals: np.ndarray) -> np.ndarray:
    """One-sided p-value of each wallet's total PnL against its own null replays."""
    ge = (sim_totals >= observed_total[None, :]).sum(axis=0)
    return (ge + 1.0) / (sim_totals.shape[0] + 1.0)


def bernstein_pvalues(panel: Panel, observed_total: np.ndarray, rules: Rules = PRIMARY,
                      mixed: bool = False) -> np.ndarray:
    """Upper bound on each wallet's null p-value (Bernstein's inequality for a sum of independent
    bounded terms). Replays cannot resolve p below 1 / (n_sims + 1), and with thousands of
    wallets Benjamini-Hochberg needs far smaller ones; the bound is valid in any tail."""
    pos = panel.pos
    act = (panel.wm_n >= rules.min_positions)[pos["wm"].to_numpy()].astype(float)
    p, sh, fee = pos["p"].to_numpy(), pos["shares"].to_numpy(), pos["fee"].to_numpy()
    var, bound = sh * sh * p * (1 - p), sh * np.maximum(p, 1 - p)
    if mixed:
        ex, mv = pos["exited"].to_numpy(), np.abs((pos["x"].to_numpy() - p) * sh)
        var, bound = np.where(ex, mv * mv, var), np.where(ex, mv, bound)
    k, w = len(panel.wallets), pos["w"].to_numpy()
    v = np.bincount(w, var * act, minlength=k)
    mu = np.bincount(w, -fee * act, minlength=k)
    b = np.zeros(k)
    np.maximum.at(b, w, bound * act)
    gap = observed_total - mu
    with np.errstate(invalid="ignore", divide="ignore", over="ignore"):
        out = np.exp(-gap * gap / (2 * v + 2 * b * gap / 3))
    return np.where((gap > 0) & (v > 0), out, 1.0)


def refine_pvalues(panel: Panel, observed_total: np.ndarray, which: np.ndarray, *, n_sims: int = 5000,
                   mixed: bool = False, rules: Rules = PRIMARY, seed: int = 0, stat: str = "total") -> np.ndarray:
    """More replays for the wallets in `which` (the candidates whose p sits at the floor of the
    first pass), of the total PnL or (stat="t") of the monthly t-statistic; `observed_total` is
    then the observed statistic. Returns a p per wallet (1.0 outside `which`)."""
    out = np.ones(len(panel.wallets))
    idx = np.flatnonzero(which)
    if not len(idx):
        return out
    pos = panel.pos
    act = (panel.wm_n >= rules.min_positions)[pos["wm"].to_numpy()]
    sel = act & np.isin(pos["w"].to_numpy(), idx)
    w = np.searchsorted(idx, pos["w"].to_numpy()[sel])
    wm_ids, wm_local = np.unique(pos["wm"].to_numpy()[sel], return_inverse=True)
    wm_w = np.searchsorted(idx, panel.wm_wallet[wm_ids])
    n_m = np.bincount(wm_w, minlength=len(idx)).astype(float)
    p, sh, fee = (pos[c].to_numpy()[sel] for c in ("p", "shares", "fee"))
    ex = pos["exited"].to_numpy()[sel] if mixed else np.zeros(len(p), dtype=bool)
    mv = np.abs((pos["x"].to_numpy()[sel] - p) * sh)
    rng = np.random.default_rng(seed)
    ge = np.zeros(len(idx))
    chunk = max(1, 2_000_000 // max(1, len(p)))
    for start in range(0, n_sims, chunk):
        s = min(chunk, n_sims - start)
        u = rng.random((s, len(p)))
        pnl = sh * ((u < p) - p) - fee
        if mixed:
            pnl = np.where(ex, np.where(rng.random((s, len(p))) < 0.5, mv, -mv) - fee, pnl)
        tot = np.zeros((s, len(idx)))
        for r in range(s):
            if stat == "t":
                mp = np.bincount(wm_local, pnl[r], minlength=len(wm_ids))
                s1 = np.bincount(wm_w, mp, minlength=len(idx))
                s2 = np.bincount(wm_w, mp * mp, minlength=len(idx))
                with np.errstate(invalid="ignore", divide="ignore"):
                    mean = s1 / n_m
                    var = (s2 - n_m * mean * mean) / (n_m - 1)
                    tot[r] = np.where(var > 1e-12, mean / np.sqrt(np.maximum(var, 1e-300)) * np.sqrt(n_m),
                                      np.where(mean > 0, np.inf, 0.0))
            else:
                tot[r] = np.bincount(w, pnl[r], minlength=len(idx))
        ge += (tot >= observed_total[idx][None, :]).sum(axis=0)
    out[idx] = (ge + 1.0) / (n_sims + 1.0)
    return out


def combined_pvalues(panel: Panel, observed_total: np.ndarray, sim_totals: np.ndarray,
                     mixed: bool = False, refine_sims: int = 5000, seed: int = 0,
                     observed_t: np.ndarray | None = None, sim_t: np.ndarray | None = None) -> np.ndarray:
    """Bonferroni over the statistics given: min(1, k * min(replay p of the total, its Bernstein
    bound[, replay p of the monthly t])). Valid, and fine-grained in the far tail. Wallets whose
    first-pass replay p is <= 0.02 get `refine_sims` more replays. The t-statistic catches the
    wallet that wins month after month with little variance (a market maker): its total is
    small next to the variance the resolution null assigns to its gross size."""
    p_rep = null_pvalues(observed_total, sim_totals)
    cand = p_rep <= 0.02
    if refine_sims and cand.any():
        p_rep = np.where(cand, refine_pvalues(panel, observed_total, cand, n_sims=refine_sims, mixed=mixed,
                                              seed=seed), p_rep)
    ps = [p_rep, bernstein_pvalues(panel, observed_total, mixed=mixed)]
    if observed_t is not None and sim_t is not None:
        p_t = null_pvalues(np.nan_to_num(observed_t, nan=-np.inf), np.nan_to_num(sim_t, nan=-np.inf))
        cand = p_t <= 0.02
        if refine_sims and cand.any():
            p_t = np.where(cand, refine_pvalues(panel, np.nan_to_num(observed_t, nan=-np.inf), cand,
                                                n_sims=refine_sims, mixed=mixed, seed=seed + 1, stat="t"), p_t)
        ps.append(p_t)
    return np.minimum(1.0, len(ps) * np.minimum.reduce(ps))
