"""Backtest engine: the same Leaf and Trunk the live runner uses, replayed over the store.

    data = load_data(store, start, end)            # bulk: markets open in the window + paths
    res = run_backtest(data, BacktestParams(...))  # step loop on the live decision path
    m = metrics(res, data); c = card(res, data, m) # edge per dollar by event, drawdown, card
    save(...)                                      # reports/backtests/<hoja>_<fecha>.json

Pieces: data.py (loading, look-ahead-free views, HistoryView clipped at now), market_data.py
(MarketData at a simulated clock, synthetic books), broker.py (fills and redemption on the
venue Ledger), engine.py (the loop), metrics.py (numbers, StrategyCard, JSON), walkforward.py
(grid on a train period, chosen parameters on a later test period). docs/BACKTEST.md explains
it for people. Read only: nothing here signs or reaches the network.
"""

from pmidas.explorer.backtest.data import ClippedHistory, HistoricalData, PathHistory, load_data
from pmidas.explorer.backtest.engine import BacktestParams, BacktestResult, run_backtest, with_overrides
from pmidas.explorer.backtest.market_data import BookModel, HistoricalMarketData, synthetic_book
from pmidas.explorer.backtest.metrics import card, metrics, save

__all__ = [
    "BacktestParams", "BacktestResult", "BookModel", "ClippedHistory", "HistoricalData", "HistoricalMarketData",
    "PathHistory", "card", "load_data", "metrics", "run_backtest", "save", "synthetic_book", "with_overrides",
]
