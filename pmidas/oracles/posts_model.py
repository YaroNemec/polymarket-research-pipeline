"""Model of a post count: P(final count in a range | count the tracker showed at t).

final = partial(t) + R, where partial(t) counts the posts created in the window and imported by
t, and R (the rest of the window plus the few late imports) is negative binomial:

    mean  mu = recent rate x remaining time   (rate from the last k days, all known at t;
                                               optionally shaped by an hour-of-day or
                                               hour-of-week profile of the last 4 weeks)
    var   mu + alpha(tau) mu^2,  alpha(tau) = exp(c0 + c1 log(tau / 24 h))

(c0, c1) is fitted by maximum likelihood on *synthetic* windows of the same account (2-day,
7-day and calendar-month windows starting every day) whose count was settled before t, so a
forecast at t never sees data from after t, and no market outcome is used. Which rate rule
(k, profile) to use is chosen by the log-likelihood on synthetic windows that ended before the
cutoff (discovery), every one of them scored with (c0, c1) fitted before its own decision time.
Times inside the model are float hours since 1970 (UTC).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from typing import Iterable

import numpy as np
import pandas as pd
from scipy.special import gammaln

from pmidas.oracles.posts_data import ET, INF

__all__ = [
    "CONFIGS", "DEFAULT_ALPHA", "DispersionFit", "RateConfig", "UserPosts", "coverage", "decision_offsets",
    "expected_remaining", "hours", "nb_cdf", "range_probs", "samples", "synthetic_windows",
]

SETTLE_H = 48.0  # a window's count is taken as known two days after it ends (late imports)
DEFAULT_ALPHA = (math.log(0.05), 0.0)  # (c0, c1) until an account has enough settled windows
MIN_SAMPLES = 40
C0_GRID = np.log(np.geomspace(0.001, 2.0, 34))
C1_GRID = np.array([-1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0])
# Per-sample log-likelihood floor: a window over a tracker gap (mu near 0, then a bulk import)
# would otherwise drag alpha to the edge of the grid for the whole account.
LL_FLOOR = -20.0
PERIOD = {"hod": 24, "how": 168}
OFFSET_H = {"hod": 0, "how": 72}  # epoch hour 0 is a Thursday: +72 h puts Monday 00:00 UTC in bin 0


@dataclass(frozen=True)
class RateConfig:
    """How the remaining mean is made: rate over the last `k_days`, shaped by `profile`, and
    optionally mixed with the rate of the last `short_days` (weight `short_w`): bursts and lulls."""

    k_days: float = 7.0
    profile: str = "flat"  # flat | hod (hour of day) | how (hour of week)
    profile_days: float = 28.0
    short_days: float = 0.0
    short_w: float = 0.0

    @property
    def label(self) -> str:
        mix = f"+{self.short_days:g}d×{self.short_w:g}" if self.short_w > 0 else ""
        return f"k={self.k_days:g}d/{self.profile}{mix}"

    @property
    def complexity(self) -> int:
        return {"flat": 0, "hod": 1, "how": 2}[self.profile] + (1 if self.short_w > 0 else 0)


CONFIGS: tuple[RateConfig, ...] = (
    tuple(RateConfig(k, p) for p in ("flat", "hod", "how") for k in (3.0, 7.0, 14.0, 28.0))
    + tuple(RateConfig(k, "flat", short_days=sd, short_w=w) for k in (7.0, 14.0, 28.0) for sd in (2.0, 3.0)
            for w in (0.25, 0.5))
)


_ZERO, _HOUR = pd.Timestamp(0, tz="UTC"), pd.Timedelta(hours=1)


def hours(t: object) -> float:
    """A timestamp as float hours since 1970 UTC (the same arithmetic as UserPosts, so that a
    post imported exactly at t counts at t)."""
    ts = pd.Timestamp(t)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return float((ts - _ZERO) / _HOUR)


class UserPosts:
    """One account's posts as sorted arrays (hours): created, and imported in the same order.

    `frontier`: sorted import times of every account the tracker polls on the same platform.
    The last of them before t is when the tracker was last seen working: posts created after
    it cannot be in the count yet, whatever happened (an outage, or nothing to import).
    `live_since`: when the tracker began following the account (earlier posts were backfilled)."""

    def __init__(self, posts: pd.DataFrame, frontier: np.ndarray | None = None, live_since: float | None = None) -> None:
        p = posts.sort_values("created_at")
        self.created = ((pd.to_datetime(p["created_at"], utc=True) - _ZERO) / _HOUR).to_numpy(dtype=float)
        self.imported = ((pd.to_datetime(p["imported_at"], utc=True) - _ZERO) / _HOUR).to_numpy(dtype=float)
        self.frontier = np.sort(self.imported if frontier is None else np.asarray(frontier, dtype=float))
        first = float(self.created[0]) if len(self.created) else math.inf
        self.first = max(first, live_since) if live_since is not None else first
        self.last_import = float(self.imported.max()) if len(self.imported) else -math.inf

    def known(self, a: float, b: float, at: float) -> np.ndarray:
        """Created hours of the posts created in [a, min(b, at)) and imported by `at`."""
        lo, hi = np.searchsorted(self.created, [a, min(b, at)], side="left")
        if hi <= lo:
            return self.created[:0]
        sl = slice(int(lo), int(hi))
        return self.created[sl][self.imported[sl] <= at]

    def count(self, a: float, b: float, at: float) -> int:
        return int(len(self.known(a, b, at)))

    def seen_until(self, at: float) -> float:
        """Last time before `at` the tracker imported anything on this platform (at most `at`)."""
        i = int(np.searchsorted(self.frontier, at, side="right"))
        return min(at, float(self.frontier[i - 1])) if i else at


def coverage(start: float, end: float, period: int, offset: int) -> np.ndarray:
    """Hours of [start, end) falling in each bin of a periodic clock (hour of day or of week)."""
    out = np.zeros(period)
    if end <= start:
        return out
    full = math.floor((end - start) / period)
    out += full
    s = start + full * period
    if end <= s:
        return out
    idx = np.arange(math.floor(s), math.ceil(end))
    w = np.minimum(end, idx + 1) - np.maximum(s, idx)
    np.add.at(out, (idx.astype(np.int64) + offset) % period, np.clip(w, 0.0, 1.0))
    return out


def expected_remaining(up: UserPosts, at: float, end: float, cfg: RateConfig) -> float:
    """Mean of the posts not yet in the count at `at`: those created from the tracker's last
    sign of life (`seen_until`) to the window's end, at the rate known then. NaN when the account
    has less than a day of live history."""
    if end <= at:
        return 0.0
    s = up.seen_until(at)
    span = min(cfg.k_days * 24.0, s - up.first)
    if span < 24.0:
        return math.nan
    rate = up.count(s - span, s, at) / span
    if cfg.short_w > 0:
        sspan = min(cfg.short_days * 24.0, s - up.first)
        rate = (1.0 - cfg.short_w) * rate + cfg.short_w * up.count(s - sspan, s, at) / sspan
    if cfg.profile == "flat":
        return rate * (end - s)
    period, off = PERIOD[cfg.profile], OFFSET_H[cfg.profile]
    pspan = min(cfg.profile_days * 24.0, s - up.first)
    created = up.known(s - pspan, s, at)
    counts = np.bincount((np.floor(created).astype(np.int64) + off) % period, minlength=period).astype(float)
    expo = coverage(s - pspan, s, period, off)
    total, texpo = counts.sum(), expo.sum()
    if total <= 0 or texpo <= 0:
        return rate * (end - s)
    prior = 0.5 * texpo / period  # half a bin's exposure of pseudo-data at the mean rate
    rel = ((counts + prior * total / texpo) / (expo + prior)) / (total / texpo)
    rel *= period / rel.sum()
    return rate * float(rel @ coverage(s, end, period, off))


# ------------------------------------------------------------------------------- distribution


def _nb_logpmf(r: np.ndarray, mu: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """log P(R = r) for R ~ NB(mean mu, var mu + alpha mu^2), broadcast."""
    n = 1.0 / alpha
    mu = np.maximum(mu, 1e-9)
    return (gammaln(r + n) - gammaln(n) - gammaln(r + 1) + n * np.log(n / (n + mu)) + r * np.log(mu / (n + mu)))


def nb_cdf(x: np.ndarray, mu: float, alpha: float) -> np.ndarray:
    """P(R <= x) for integer x (x < 0 gives 0)."""
    from scipy.stats import nbinom

    x = np.asarray(x, dtype=float)
    if mu <= 0:
        return (x >= 0).astype(float)
    n = 1.0 / alpha
    return np.where(x < 0, 0.0, nbinom.cdf(np.maximum(x, 0), n, n / (n + mu)))


def range_probs(partial: int, mu: float, alpha: float, lows: Iterable[int], highs: Iterable[int]) -> np.ndarray:
    """P(low <= partial + R <= high) for each range; an open top (INF) is P(partial + R >= low)."""
    lo = np.asarray(list(lows), dtype=float) - partial
    hi = np.asarray(list(highs), dtype=float) - partial
    top = np.where(np.asarray(list(highs)) >= INF, 1.0, nb_cdf(np.minimum(hi, 1e7), mu, alpha))
    return np.clip(top - nb_cdf(lo - 1, mu, alpha), 0.0, 1.0)


def alpha_of(tau_h: np.ndarray | float, c0: float, c1: float) -> np.ndarray:
    return np.exp(c0 + c1 * np.log(np.maximum(np.asarray(tau_h, dtype=float), 1.0) / 24.0))


# -------------------------------------------------------------------------- synthetic windows


def decision_offsets(start: float, end: float, kind: str) -> list[tuple[str, float]]:
    """The fixed decision times of a window: 25/50/75 % elapsed and 24 h before the end; a
    month adds 7 d and 3 d before the end. Duplicates (a 2-day window's 50 % is its 24 h) kept once."""
    length = end - start
    out = [("25%", start + 0.25 * length), ("50%", start + 0.5 * length), ("75%", start + 0.75 * length),
           ("24h", end - 24.0)]
    if kind == "month":
        out += [("7d", end - 168.0), ("3d", end - 72.0)]
    seen: set[float] = set()
    res = []
    for lab, t in out:
        key = round(t, 6)
        if start < t < end and key not in seen:
            seen.add(key)
            res.append((lab, t))
    return res


def synthetic_windows(first: float, last: float) -> list[tuple[float, float, str]]:
    """2-day and 7-day windows from every noon ET, and calendar months (ET), within [first, last]."""
    out: list[tuple[float, float, str]] = []
    day = pd.Timestamp(pd.Timestamp(first * 3600, unit="s", tz="UTC").tz_convert(ET).date()) + pd.Timedelta(days=1)
    stop = pd.Timestamp(last * 3600, unit="s", tz="UTC").tz_convert(ET).tz_localize(None)
    while day <= stop:
        s = pd.Timestamp(day.to_pydatetime().replace(hour=12, tzinfo=ET))
        for days, kind in ((2, "short"), (7, "week")):
            e = pd.Timestamp((day + timedelta(days=days)).to_pydatetime().replace(hour=12, tzinfo=ET))
            out.append((hours(s), hours(e), kind))
        if day.day == 1:
            nxt = (day + pd.offsets.MonthBegin(1)).to_pydatetime().replace(tzinfo=ET)
            out.append((hours(pd.Timestamp(day.to_pydatetime().replace(tzinfo=ET))), hours(pd.Timestamp(nxt)), "month"))
        day += pd.Timedelta(days=1)
    return [w for w in out if w[0] >= first and w[1] <= last]


def samples(up: UserPosts, cfg: RateConfig, *, until: float | None = None) -> pd.DataFrame:
    """One row per (synthetic window, decision): mu at t, realized rest r, tau and the time the
    row became known (`avail` = window end + SETTLE_H). Only windows settled by `until`."""
    last = (up.last_import if until is None else until) - SETTLE_H
    rows = []
    for s, e, kind in synthetic_windows(up.first + 7 * 24.0, last):
        final = up.count(s, e, e + SETTLE_H)
        for lab, t in decision_offsets(s, e, kind):
            mu = expected_remaining(up, t, e, cfg)
            if not math.isfinite(mu):
                continue
            rows.append((kind, lab, t, e - t, mu, final - up.count(s, e, t), e + SETTLE_H))
    return pd.DataFrame(rows, columns=["kind", "h", "t", "tau", "mu", "r", "avail"])


class DispersionFit:
    """Rolling maximum-likelihood (c0, c1), each sample's log-likelihood floored at LL_FLOOR:
    `at(t)` uses only samples settled by t."""

    def __init__(self, smp: pd.DataFrame) -> None:
        s = smp[(smp["r"] >= 0) & np.isfinite(smp["mu"])].sort_values("avail")
        self.avail = s["avail"].to_numpy(dtype=float)
        if len(s):
            r, mu, tau = (s[c].to_numpy(dtype=float)[:, None, None] for c in ("r", "mu", "tau"))
            alpha = alpha_of(tau, C0_GRID[None, :, None], C1_GRID[None, None, :])
            ll = np.maximum(_nb_logpmf(r, mu, alpha), LL_FLOOR).reshape(len(s), -1)
            self.cum = np.cumsum(ll, axis=0)
        else:
            self.cum = np.zeros((0, len(C0_GRID) * len(C1_GRID)))

    def at(self, t: float) -> tuple[float, float]:
        n = int(np.searchsorted(self.avail, t, side="right"))
        if n < MIN_SAMPLES:
            return DEFAULT_ALPHA
        g = int(np.argmax(self.cum[n - 1]))
        i, j = divmod(g, len(C1_GRID))
        return float(C0_GRID[i]), float(C1_GRID[j])

    def n_at(self, t: float) -> int:
        return int(np.searchsorted(self.avail, t, side="right"))


def oos_loglik(smp: pd.DataFrame, fit: DispersionFit) -> np.ndarray:
    """Each sample's log-likelihood with (c0, c1) fitted on samples settled before its own t."""
    out = np.full(len(smp), np.nan)
    for k, (t, tau, mu, r) in enumerate(smp[["t", "tau", "mu", "r"]].itertuples(index=False)):
        if r < 0 or not math.isfinite(mu):
            continue
        c0, c1 = fit.at(t)
        out[k] = float(_nb_logpmf(np.array([r], float), np.array([mu]), alpha_of(tau, c0, c1))[0])
    return out
