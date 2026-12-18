"""Domain model shared by every layer. These types are the contracts between layers.

Conventions
- Immutable dataclasses (frozen, slots): build new values instead of mutating.
- Datetimes are timezone-aware UTC.
- Prices are probabilities in [0, 1]; sizes are outcome shares; money is pUSD (about 1 USD).
- Venue adapters turn raw API payloads into these types. Code above the venue layer never
  parses raw JSON (`raw` fields exist only for debugging and for the explorer store).

Changing this file: additive changes only (new optional fields with defaults, new helpers),
made with small edits, never a rewrite. Every layer imports from here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Generic, Literal, Mapping, Protocol, Sequence, TypeVar

Side = Literal["BUY", "SELL"]
Action = Literal["HOLD", "BUY", "SELL", "SKIP"]
Mode = Literal["dry", "paper", "live"]
TimeInForce = Literal["GTC", "GTD", "FOK", "FAK"]

EPS = 1e-9

T = TypeVar("T")


# ------------------------------------------------------------------------------------- markets


@dataclass(frozen=True, slots=True)
class FeeSchedule:
    """Fee per fill = shares * rate * (p * (1 - p)) ** exponent. Makers pay nothing today.

    Source: docs/polymarket-api/pages/trading__fees.md. The rate depends on the market (0.05
    most sports, 0.03 some sports, 0.01 weather, 0 geopolitics...); the venue adapter reads it
    per market. The exponent is 1 except in older crypto markets (`crypto_fees`), which charge
    0.25 * (p * (1 - p)) ** 2: far cheaper than the linear curve near 0 and 1.
    """

    taker_rate: float = 0.0
    maker_rate: float = 0.0
    exponent: float = 1.0

    def taker_fee(self, shares: float, price: float) -> float:
        return shares * self.taker_rate * self._curve(price)

    def maker_fee(self, shares: float, price: float) -> float:
        return shares * self.maker_rate * self._curve(price)

    def _curve(self, price: float) -> float:
        x = price * (1.0 - price)
        return x if self.exponent == 1.0 else x**self.exponent


@dataclass(frozen=True, slots=True)
class Outcome:
    """One tradable outcome token of a market, e.g. "Yes" or "No"."""

    token_id: str
    label: str
    price: float | None = None  # last known price (mid or last trade), if the adapter has one
    winner: bool | None = None  # True/False once the market resolved, else None
    # Settlement value per share once resolved, when it is not simply 1/0: a 50-50 resolution
    # pays 0.5 and a "last fair market price" resolution pays that price. None = use `winner`.
    payout: float | None = None


@dataclass(frozen=True, slots=True)
class Market:
    """A condition with its outcome tokens and trading rules."""

    condition_id: str
    question: str
    slug: str
    outcomes: tuple[Outcome, ...]
    event_id: str | None = None
    event_slug: str | None = None
    category: str | None = None
    tags: tuple[str, ...] = ()
    end_time: datetime | None = None  # scheduled end / expected resolution
    closed_time: datetime | None = None
    active: bool = True
    closed: bool = False
    accepting_orders: bool = True
    neg_risk: bool = False  # member of a mutually exclusive set: exactly one YES wins
    protocol_version: int = 1  # 1 = CTF markets, 2 = Polymarket Protocol V2
    tick_size: float = 0.01
    min_order_size: float = 5.0  # shares
    fees: FeeSchedule = field(default_factory=FeeSchedule)
    volume_usd: float = 0.0
    liquidity_usd: float | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)
    market_id: str | None = None  # Gamma's numeric id (clarifications, Data API `market_id`)
    start_time: datetime | None = None
    game_start_time: datetime | None = None  # sports: scheduled start of the game
    neg_risk_id: str | None = None  # groups the members of one neg-risk set
    series_slug: str | None = None  # recurring series the event belongs to, if any
    recurrence: str | None = None  # series cadence as Gamma states it: 5m, 15m, hourly, daily...
    resolution_status: str | None = None  # V1 umaResolutionStatus or V2 resolutionStatus
    # Fee schedule as published. `fees` is linear in p * (1 - p); when fee_exponent != 1 the real
    # fee is shares * fee_rate * (p * (1 - p)) ** fee_exponent and `fees` holds the rate that
    # matches it at p = 0.5 (it overcharges elsewhere, never under).
    fee_type: str | None = None  # Gamma feeType, e.g. sports_fees_v3, crypto_fees
    fee_rate: float | None = None
    fee_exponent: float | None = None

    @property
    def resolved(self) -> bool:
        return any(o.winner is not None for o in self.outcomes)

    @property
    def token_ids(self) -> tuple[str, ...]:
        return tuple(o.token_id for o in self.outcomes)

    def outcome(self, token_id: str) -> Outcome:
        for o in self.outcomes:
            if o.token_id == token_id:
                return o
        raise KeyError(f"{token_id} is not an outcome of {self.condition_id}")

    def complement(self, token_id: str) -> Outcome:
        """The other token of a binary market."""
        if len(self.outcomes) != 2:
            raise ValueError(f"{self.condition_id} is not binary")
        a, b = self.outcomes
        if token_id == a.token_id:
            return b
        if token_id == b.token_id:
            return a
        raise KeyError(f"{token_id} is not an outcome of {self.condition_id}")


# ----------------------------------------------------------------------------------- order book


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: float
    size: float  # shares resting at this price


@dataclass(frozen=True, slots=True)
class OrderBook:
    """Book of one outcome token. Bids best (highest) first, asks best (lowest) first."""

    token_id: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    timestamp: datetime
    tick_size: float = 0.01
    min_order_size: float = 5.0

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.bids and self.asks:
            return (self.bids[0].price + self.asks[0].price) / 2.0
        return None

    @property
    def spread(self) -> float | None:
        if self.bids and self.asks:
            return self.asks[0].price - self.bids[0].price
        return None

    def sweep(self, side: Side, shares: float, limit: float | None = None) -> tuple[float, float]:
        """Walk the book as a marketable order would: BUY lifts asks, SELL hits bids.

        Stops at `limit` (BUY never pays above it, SELL never sells below it).
        Returns (shares filled, average price); (0.0, 0.0) when nothing fills.
        """
        levels = self.asks if side == "BUY" else self.bids
        left, cost = shares, 0.0
        for lvl in levels:
            if left <= EPS:
                break
            if limit is not None and (
                (side == "BUY" and lvl.price > limit + EPS) or (side == "SELL" and lvl.price < limit - EPS)
            ):
                break
            take = min(left, lvl.size)
            cost += take * lvl.price
            left -= take
        filled = shares - left
        return (filled, cost / filled) if filled > EPS else (0.0, 0.0)


# ------------------------------------------------------------------------------------ portfolio


@dataclass(frozen=True, slots=True)
class Position:
    token_id: str
    condition_id: str
    shares: float
    avg_price: float = 0.0

    @property
    def cost_usd(self) -> float:
        return self.shares * self.avg_price


@dataclass(frozen=True, slots=True)
class OpenOrder:
    order_id: str
    token_id: str
    condition_id: str
    side: Side
    price: float
    shares: float  # remaining (unfilled) shares
    created: datetime
    strategy: str = ""


@dataclass(frozen=True, slots=True)
class Portfolio:
    """Account state as the broker reports it at `timestamp`."""

    cash_usd: float  # collateral balance (pUSD), including what open buy orders reserve
    positions: Mapping[str, Position]  # by token_id
    open_orders: tuple[OpenOrder, ...]
    timestamp: datetime

    def shares(self, token_id: str) -> float:
        pos = self.positions.get(token_id)
        return pos.shares if pos else 0.0

    @property
    def reserved_usd(self) -> float:
        """Cash locked by resting buy orders."""
        return sum(o.price * o.shares for o in self.open_orders if o.side == "BUY")

    @property
    def free_cash_usd(self) -> float:
        return max(self.cash_usd - self.reserved_usd, 0.0)

    def equity_usd(self, marks: Mapping[str, float]) -> float:
        """Cash plus positions marked at `marks` (token_id -> price); entry price if unmarked."""
        return self.cash_usd + sum(p.shares * marks.get(t, p.avg_price) for t, p in self.positions.items())


# --------------------------------------------------------------------------- strategy contract


class HistoryView(Protocol):
    """Read-only price history: the explorer store in backtests, the Data API in live runs."""

    def prices(self, token_id: str, start: datetime, end: datetime) -> Sequence[tuple[datetime, float]]: ...


@dataclass(frozen=True, slots=True)
class Forecast:
    """An oracle's probability that one outcome token pays 1, made from outside data.

    Oracles (pmidas.oracles) may use the network and the clock; a Forecast is plain data, so
    the leaves that read it stay pure. `as_of` is when the newest input was already public:
    a backtest may show the forecast only to decisions taken at or after it. Forecasts of
    different `version`s are scored apart, because a changed model is a different oracle.
    """

    oracle: str  # stable id, e.g. "clima.temperatura"
    condition_id: str
    token_id: str
    p: float  # probability that `token_id` pays 1
    as_of: datetime
    valid_until: datetime | None = None  # stale after this
    sd: float | None = None  # uncertainty of p, when the oracle has one
    version: str = ""
    note: str = ""  # Spanish, one line: the key inputs


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything a strategy may look at in one decision step. Identical in live and backtest."""

    now: datetime
    markets: Mapping[str, Market]  # by condition_id: the union of what the leaves selected
    books: Mapping[str, OrderBook]  # by token_id
    portfolio: Portfolio
    history: HistoryView | None = None
    forecasts: tuple[Forecast, ...] = ()  # oracle opinions known at `now` (pmidas.oracles)
    # token_id -> market, built once: market_of runs for every signal, target and order.
    _by_token: dict[str, Market] = field(init=False, repr=False, compare=False, default_factory=dict)

    def __post_init__(self) -> None:
        index: dict[str, Market] = {}
        for m in self.markets.values():
            for token in m.token_ids:
                index.setdefault(token, m)  # first market wins, as the old linear scan did
        object.__setattr__(self, "_by_token", index)

    def market_of(self, token_id: str) -> Market | None:
        return self._by_token.get(token_id)


@dataclass(frozen=True, slots=True)
class Signal:
    """A leaf's opinion about one outcome token: what it is worth and how much to trust it.

    `fair_price` is the leaf's probability that the token pays 1. The trunk buys only below
    `fair_price - min_edge` after fees, and may sell holdings above `fair_price + min_edge`.
    """

    strategy: str
    token_id: str
    condition_id: str
    fair_price: float
    confidence: float = 1.0  # 0..1 scales the size; 0 means "watch only"
    min_edge: float = 0.02  # required edge per share, after fees
    resolves_by: datetime | None = None  # expected resolution (capital lock-up, annualised return)
    expires: datetime | None = None  # after this the opinion is stale
    reason: str = ""


@dataclass(frozen=True, slots=True)
class Target:
    """What the trunk wants to hold in one token after this run."""

    token_id: str
    condition_id: str
    shares: float  # desired holding, >= 0
    max_buy_price: float  # never pay more than this
    min_sell_price: float | None = None  # None = never sell to reach the target
    strategy: str = ""
    reason: str = ""


# ---------------------------------------------------------------------------------------- plans


@dataclass(frozen=True, slots=True)
class PlannedOrder:
    token_id: str
    condition_id: str
    side: Side
    price: float  # limit price, on the market tick
    shares: float
    post_only: bool = True  # maker by default: no fee and no latency race
    time_in_force: TimeInForce = "GTC"
    expires: datetime | None = None  # GTD only
    strategy: str = ""
    reason: str = ""

    @property
    def notional_usd(self) -> float:
        return self.price * self.shares


@dataclass(frozen=True, slots=True)
class LegPlan:
    """The planner's decision for one token, with the reason in plain words (printed in dry run)."""

    token_id: str
    condition_id: str
    action: Action
    reason: str
    current_shares: float
    target_shares: float
    orders: tuple[PlannedOrder, ...] = ()
    cancels: tuple[str, ...] = ()  # open order ids to cancel before placing `orders`
    warning: str = ""


@dataclass(frozen=True, slots=True)
class OrderResult:
    order: PlannedOrder
    ok: bool
    order_id: str | None = None
    status: str = ""  # venue status: live, matched, delayed, rejected, simulated...
    filled_shares: float = 0.0
    avg_price: float | None = None
    error: str = ""


@dataclass(frozen=True, slots=True)
class RiskVerdict:
    """What the risk layer lets through. `halt` stops the whole run (kill switch, drawdown...)."""

    allowed: tuple[PlannedOrder, ...]
    blocked: tuple[tuple[PlannedOrder, str], ...] = ()
    halt: bool = False
    reason: str = ""


# ----------------------------------------------------------------- read-side records (explorer)
# Typed rows the venue read clients return for research: price history, trades, boards, wallets.
# The explorer stores them; nothing above venue/ sees the raw API payloads.


@dataclass(frozen=True, slots=True)
class Page(Generic[T]):
    """One page of a cursor-paginated read. `next_cursor` is None on the last page.

    Cursors are opaque and resumable: persist one and pass it back to continue a walk.
    """

    items: tuple[T, ...]
    next_cursor: str | None = None


@dataclass(frozen=True, slots=True)
class EventInfo:
    """An event: the group of markets shown together (one game, one election, one series slot)."""

    event_id: str
    slug: str
    title: str
    category: str | None = None
    tags: tuple[str, ...] = ()
    neg_risk: bool = False
    neg_risk_augmented: bool = False  # placeholders / "Other" outcomes can still be added
    series_slug: str | None = None
    recurrence: str | None = None
    start_time: datetime | None = None
    end_time: datetime | None = None
    closed_time: datetime | None = None
    closed: bool = False
    volume_usd: float = 0.0


@dataclass(frozen=True, slots=True)
class PricePoint:
    """One price observation of an outcome token.

    `bucket_seconds` is the width the price was observed in, as served: 10800 for a 3 h bucket,
    0 for an exact tick (the series' terminal point) or the settlement point of a resolved market.
    Points are not evenly spaced: buckets without trades are missing.
    """

    token_id: str
    ts: datetime
    price: float
    bucket_seconds: int


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """One fill from the public trade feed, from `wallet`'s side."""

    wallet: str
    token_id: str
    condition_id: str
    side: Side
    price: float
    shares: float
    ts: datetime
    outcome: str = ""
    outcome_index: int | None = None
    tx_hash: str = ""


@dataclass(frozen=True, slots=True)
class LeaderboardEntry:
    """One row of a trader board. `pnl_usd` is realized-only on `all`, marked on day/week/month."""

    wallet: str
    rank: int
    pnl_usd: float
    volume_shares: float  # both sides, in shares (never USD)
    time_period: str  # day | week | month | all
    category: str  # overall or a market category
    sort_by: str  # PNL | VOLUME
    user_name: str = ""
    verified: bool = False


@dataclass(frozen=True, slots=True)
class PnlPoint:
    """One point of a wallet's cumulative PnL series (USD). None = unavailable, never zero."""

    wallet: str
    ts: datetime
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    position_pnl: float | None = None  # realized + unrealized
    economic_pnl: float | None = None  # position PnL plus rewards, rebates and other income
    fees: float | None = None  # cumulative fee charges (negative)
    volume_shares: float | None = None
    volume_usd: float | None = None
    trade_count: int | None = None
    deposits: float | None = None
    withdrawals: float | None = None


@dataclass(frozen=True, slots=True)
class WalletPosition:
    """A wallet's position in one outcome token (open or closed), with its economics in USD."""

    wallet: str
    token_id: str
    condition_id: str
    status: str  # OPEN, REDEEMABLE, CLOSED...
    outcome: str = ""
    outcome_index: int | None = None
    avg_price: float | None = None
    total_shares: float | None = None  # shares ever bought
    current_shares: float | None = None
    current_price: float | None = None
    realized_pnl: float | None = None
    unrealized_pnl: float | None = None
    total_pnl: float | None = None
    first_entry: datetime | None = None
    last_event: datetime | None = None
    title: str = ""
    slug: str = ""
    event_id: str | None = None
    end_date: str | None = None  # as served (a date string)
    neg_risk: bool = False


@dataclass(frozen=True, slots=True)
class Holder:
    """A top holder of one outcome token of a market (net shares)."""

    wallet: str
    token_id: str
    shares: float
    outcome_index: int | None = None
    name: str = ""


@dataclass(frozen=True, slots=True)
class ResolutionState:
    """Where a market is in its resolution lifecycle (Data API `/v2/resolutions`)."""

    condition_id: str
    status: str  # proposed, disputed, resolved...
    payouts: tuple[float, ...] = ()  # per outcome, per share in [0, 1]; empty until resolved
    resolved_at: datetime | None = None
    was_disputed: bool = False
    expected_settlement: datetime | None = None
