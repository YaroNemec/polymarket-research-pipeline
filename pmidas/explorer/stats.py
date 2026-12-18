"""Statistics for the explorer: intervals that respect how prediction-market data is grouped.

Outcomes inside one event are not independent: exactly one candidate wins an election, and a
game's moneyline, spread and total move together. Counting them as separate trials makes any
edge look far more certain than it is. Every estimate here can therefore resample whole
clusters (pass the event id of each row) instead of rows.

The workhorse is `ratio_estimate`: sum(numerator) / sum(denominator) with a cluster bootstrap,
which covers profit per dollar (pnl / cost), hit rates (won / 1) and plain means.

Pure functions on arrays; no store access, no clock. Deterministic for a given seed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np

__all__ = [
    "Estimate", "annualize", "annualize_estimate", "benjamini_hochberg", "capped_portfolio", "holdout_verdict",
    "max_drawdown", "mean_estimate", "one_sided_p", "ratio_estimate", "tail_aware_estimate", "wilson", "worst_period",
]

# Bootstrap replicates are drawn in chunks so memory stays near this many cells (~16 MB).
_CHUNK_CELLS = 2_000_000


@dataclass(frozen=True)
class Estimate:
    """A point estimate with a confidence interval and the number of independent units.

    `p_value` is two-sided against zero (NaN when not computed). It is what multiple-testing
    corrections such as `benjamini_hochberg` need when a lens scans many buckets.
    """

    value: float
    ci_low: float
    ci_high: float
    n: int  # independent units behind the estimate (usually events)
    level: float = 0.95
    p_value: float = math.nan

    @property
    def significant(self) -> bool:
        """True when the interval excludes zero."""
        return self.ci_low > 0 or self.ci_high < 0

    def __str__(self) -> str:
        return f"{self.value:+.4f} [{self.ci_low:+.4f}, {self.ci_high:+.4f}] (n={self.n})"


def _groups(n_rows: int, clusters: Sequence[object] | np.ndarray | None) -> np.ndarray:
    if clusters is None:
        return np.arange(n_rows)
    labels = np.asarray(clusters)
    if len(labels) != n_rows:
        raise ValueError("clusters must have one label per row")
    return np.unique(labels, return_inverse=True)[1].ravel()


def ratio_estimate(
    numerator: Sequence[float] | np.ndarray,
    denominator: Sequence[float] | np.ndarray,
    clusters: Sequence[object] | np.ndarray | None = None,
    *,
    level: float = 0.95,
    n_boot: int = 2000,
    seed: int = 0,
) -> Estimate:
    """sum(numerator) / sum(denominator), with a percentile cluster bootstrap interval.

    Examples: profit per dollar = ratio_estimate(pnl, cost, event_ids); hit rate =
    ratio_estimate(won, ones, event_ids). `n` is the number of clusters. Resampling uses
    Poisson(1) weights per cluster (the Poisson bootstrap), which matches the classic
    bootstrap for more than a few dozen clusters and keeps memory flat for 100k+ clusters.
    Fewer than 2 clusters, or a zero denominator, give NaN bounds.
    """
    num = np.asarray(numerator, dtype=float)
    den = np.asarray(denominator, dtype=float)
    if num.shape != den.shape or num.ndim != 1:
        raise ValueError("numerator and denominator must be 1-D and the same length")
    groups = _groups(len(num), clusters)
    k = int(groups.max()) + 1 if len(groups) else 0
    g_num = np.bincount(groups, weights=num, minlength=k)
    g_den = np.bincount(groups, weights=den, minlength=k)
    total_den = g_den.sum()
    if k == 0 or total_den == 0:
        return Estimate(math.nan, math.nan, math.nan, k, level)
    value = float(g_num.sum() / total_den)
    if k < 2:
        return Estimate(value, math.nan, math.nan, k, level)
    rng = np.random.default_rng(seed)
    draws: list[np.ndarray] = []
    chunk = max(1, _CHUNK_CELLS // k)
    for start in range(0, n_boot, chunk):
        w = rng.poisson(1.0, size=(min(chunk, n_boot - start), k)).astype(float)
        d = w @ g_den
        with np.errstate(invalid="ignore", divide="ignore"):
            draws.append(np.where(d != 0, (w @ g_num) / d, np.nan))
    boot = np.concatenate(draws)
    boot = boot[np.isfinite(boot)]
    if len(boot) < 10:
        return Estimate(value, math.nan, math.nan, k, level)
    alpha = (1.0 - level) / 2.0
    lo, hi = np.quantile(boot, [alpha, 1.0 - alpha])
    p = 2.0 * min(float(np.mean(boot <= 0.0)), float(np.mean(boot >= 0.0)))
    p = min(1.0, max(p, 1.0 / len(boot)))
    return Estimate(value, float(lo), float(hi), k, level, p)


def mean_estimate(
    values: Sequence[float] | np.ndarray,
    clusters: Sequence[object] | np.ndarray | None = None,
    **kwargs: float,
) -> Estimate:
    """Mean of `values` with a cluster bootstrap interval (see ratio_estimate)."""
    v = np.asarray(values, dtype=float)
    return ratio_estimate(v, np.ones_like(v), clusters, **kwargs)  # type: ignore[arg-type]


def wilson(successes: int, trials: int, level: float = 0.95) -> tuple[float, float]:
    """Wilson score interval for a proportion of independent trials. (nan, nan) if trials == 0."""
    if trials <= 0:
        return (math.nan, math.nan)
    from scipy.stats import norm  # local: scipy is slow to import

    z = float(norm.ppf(1.0 - (1.0 - level) / 2.0))
    p = successes / trials
    denom = 1.0 + z * z / trials
    centre = (p + z * z / (2 * trials)) / denom
    half = z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def benjamini_hochberg(p_values: Sequence[float], q: float = 0.10) -> np.ndarray:
    """Which hypotheses survive a false discovery rate of `q` (Benjamini-Hochberg).

    Use it when a lens tests many buckets at once: with 100 buckets and no edge anywhere,
    about 5 still show p < 0.05 by luck. NaN p-values never survive.
    """
    p = np.asarray(p_values, dtype=float)
    keep = np.zeros(len(p), dtype=bool)
    valid = np.flatnonzero(np.isfinite(p))
    if len(valid) == 0:
        return keep
    order = valid[np.argsort(p[valid], kind="stable")]
    m = len(order)
    passed = p[order] <= q * np.arange(1, m + 1) / m
    if passed.any():
        keep[order[: int(np.flatnonzero(passed).max()) + 1]] = True
    return keep


def max_drawdown(equity: Sequence[float] | np.ndarray) -> float:
    """Largest fall from a running peak, as a fraction of that peak (0.25 = lost 25%).

    `equity` is the account value over time (capital plus cumulative PnL), all > 0.
    """
    e = np.asarray(equity, dtype=float)
    if len(e) == 0:
        return 0.0
    if (e <= 0).any():
        raise ValueError("equity must stay above zero; add the starting capital to the PnL curve")
    peaks = np.maximum.accumulate(e)
    return float(np.max(1.0 - e / peaks))


def annualize(return_per_dollar: float, hold_days: float) -> float:
    """Simple (non-compounded) annual return of redeploying capital every `hold_days`.

    Compounding is not assumed on purpose: a 1% edge over 2 days compounds to +515% a year
    only if every dollar finds an equal trade again at once, which capacity never allows.
    Holding periods under one hour are treated as one hour.
    """
    return return_per_dollar * 365.0 / max(hold_days, 1.0 / 24.0)


# ------------------------------------------------------------------ strategy-card helpers
# Appended for the lenses (calibration, near-certainty) and the report; pure like the rest.


def annualize_estimate(edge: Estimate, hold_days: float) -> Estimate:
    """`annualize` applied to an estimate and its bounds (simple, not compounded)."""
    f = lambda x: annualize(x, hold_days) if math.isfinite(x) else math.nan  # noqa: E731
    return Estimate(f(edge.value), f(edge.ci_low), f(edge.ci_high), edge.n, edge.level, edge.p_value)


def holdout_verdict(out_of_sample: Estimate, survived_discovery: bool) -> str:
    """The rule every lens uses to label a card.

    "prometedora": it survived the multiple-testing filter on the discovery period AND its
    interval on later, unseen data stays above zero. "dudosa": positive on unseen data but
    not conclusive. "descartada": everything else.
    """
    if survived_discovery and out_of_sample.ci_low > 0:
        return "prometedora"
    if math.isfinite(out_of_sample.value) and out_of_sample.value > 0:
        return "dudosa"
    return "descartada"


def worst_period(labels: Sequence[object] | np.ndarray, pnl: Sequence[float] | np.ndarray,
                 stake: Sequence[float] | np.ndarray) -> tuple[object, float]:
    """(label, return per dollar) of the worst period, e.g. labels = month of resolution."""
    lab = np.asarray(labels, dtype=object)
    if len(lab) == 0:
        return (None, math.nan)
    keys, inv = np.unique(lab.astype(str), return_inverse=True)
    num = np.bincount(inv, weights=np.asarray(pnl, dtype=float))
    den = np.bincount(inv, weights=np.asarray(stake, dtype=float))
    with np.errstate(invalid="ignore", divide="ignore"):
        r = np.where(den > 0, num / den, np.nan)
    if not np.isfinite(r).any():
        return (None, math.nan)
    i = int(np.nanargmin(r))
    return (keys[i], float(r[i]))


def capped_portfolio(
    entry: Sequence[float] | np.ndarray,
    exit: Sequence[float] | np.ndarray,
    return_per_dollar: Sequence[float] | np.ndarray,
    clusters: Sequence[object] | np.ndarray | None = None,
    *,
    capital: float = 1000.0,
    max_fraction: float = 0.05,
    min_stake: float = 1.0,
) -> dict[str, float]:
    """Follow a rule chronologically with a capped account and report what it would have lived.

    entry/exit are times in seconds (any epoch). Each trade stakes up to `max_fraction` of the
    current equity (cash + stakes at cost) per cluster (event), never more than the free cash;
    the stake comes back as stake * (1 + return) at exit. Trades that find no room are skipped:
    that is the capital lock-up a per-trade edge hides. Equity is recorded at every exit.
    """
    import heapq

    t_in = np.asarray(entry, dtype=float)
    t_out = np.asarray(exit, dtype=float)
    ret = np.asarray(return_per_dollar, dtype=float)
    groups = _groups(len(t_in), clusters)
    cash, locked = float(capital), 0.0
    exposure: dict[int, float] = {}
    book: list[tuple[float, int, float, float, int]] = []  # (exit, seq, stake, return, group)
    curve = [float(capital)]
    taken = skipped = 0
    worst = 0.0

    def settle(until: float) -> None:
        nonlocal cash, locked, worst
        while book and book[0][0] <= until:
            _, _, stake, r, g = heapq.heappop(book)
            cash += stake * (1.0 + r)
            locked -= stake
            exposure[g] -= stake
            worst = min(worst, stake * r)
            curve.append(cash + locked)

    for i in np.argsort(t_in, kind="stable"):
        settle(t_in[i])
        g = int(groups[i])
        room = max_fraction * (cash + locked) - exposure.get(g, 0.0)
        stake = min(room, cash)
        if stake < min_stake:
            skipped += 1
            continue
        heapq.heappush(book, (float(t_out[i]), int(i), stake, float(ret[i]), g))
        cash -= stake
        locked += stake
        exposure[g] = exposure.get(g, 0.0) + stake
        taken += 1
    settle(math.inf)
    final = cash + locked
    span_days = (float(np.max(t_out)) - float(np.min(t_in))) / 86400.0 if len(t_in) else 0.0
    total = final / capital - 1.0
    return {
        "capital": float(capital),
        "final": float(final),
        "total_return": float(total),
        "annual_return_simple": float(total * 365.0 / span_days) if span_days > 0 else math.nan,
        "max_drawdown": max_drawdown(curve),
        "worst_trade_usd": float(worst),
        "taken": float(taken),
        "skipped": float(skipped),
        "span_days": float(span_days),
    }


def tail_aware_estimate(
    returns: Sequence[float] | np.ndarray,
    clusters: Sequence[object] | np.ndarray | None = None,
    *,
    level: float = 0.95,
    n_boot: int = 2000,
    seed: int = 0,
) -> Estimate:
    """Mean return per dollar (equal stakes) whose lower bound and p-value respect rare losses.

    The bootstrap cannot see a loss that never happened: 30 bets at 97c that all won give an
    interval of +2% +/- 0 and p ~ 0, yet a true 3% loss rate yields zero losses in 30 bets 40%
    of the time. So, per cluster (event), count losing clusters k of n and take a Wilson upper
    bound on the loss rate; the lower bound is the worse of the bootstrap's and of "wins at the
    observed average, losses at that upper rate" (a loss costs its observed average, or the
    whole stake if none was seen). The p-value is the larger of the bootstrap's and the
    binomial probability of seeing so few losses if the true edge were zero.

    A bootstrap p-value cannot go below 1/n_boot, and Benjamini-Hochberg over m cells needs
    q/m (0.0007 for 145 cells): when the bootstrap p sits at that floor, the cluster-robust
    z-test of the mean (linearized, one term per cluster) gives the finer value instead.
    """
    r = np.asarray(returns, dtype=float)
    boot = ratio_estimate(r, np.ones_like(r), clusters, level=level, n_boot=n_boot, seed=seed)
    if boot.n < 2 or not math.isfinite(boot.value):
        return boot
    groups = _groups(len(r), clusters)
    sums, sizes = np.bincount(groups, weights=r), np.bincount(groups).astype(float)
    per = sums / sizes
    n, losers = len(per), per[per < 0]
    k = len(losers)
    winners = per[per >= 0]
    win = float(winners.mean()) if len(winners) else 0.0
    loss = float(losers.mean()) if k else -1.0
    q_hi = wilson(k, n, level)[1]
    low = min(boot.ci_low, (1.0 - q_hi) * win + q_hi * loss)
    p = boot.p_value
    if p <= 1.5 / n_boot:
        dev = sums - boot.value * sizes  # influence of each cluster on sum(r) / len(r)
        se = math.sqrt(float(np.sum(dev * dev)) * n / max(n - 1, 1)) / float(sizes.sum())
        if se > 0:
            from scipy.stats import norm

            p = max(2.0 * float(norm.sf(abs(boot.value) / se)), 1e-300)
    if win > 0 > loss:
        from scipy.stats import binom

        q0 = win / (win - loss)  # loss rate at which the edge would be exactly zero
        tail = binom.cdf(k, n, q0) if boot.value > 0 else binom.sf(k - 1, n, q0)
        p = max(p, min(1.0, 2.0 * float(tail)))
    return Estimate(boot.value, float(low), boot.ci_high, boot.n, level, p)


def one_sided_p(estimate: Estimate) -> float:
    """p-value for "the true value is above zero", from the two-sided one of `estimate`.

    Lenses look for positive edges; feeding Benjamini-Hochberg two-sided p-values would let
    strongly negative cells take the top ranks and loosen the threshold for the rest.
    """
    p = estimate.p_value
    if not math.isfinite(p) or not math.isfinite(estimate.value):
        return math.nan
    return p / 2.0 if estimate.value > 0 else 1.0 - p / 2.0
