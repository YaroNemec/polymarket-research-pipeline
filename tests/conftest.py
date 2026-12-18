"""Shared fixtures. Safety first: no test can arm live mode, build the real SDK client or reach
the network, whatever the developer's environment holds.

- PMIDAS_LIVE, PMIDAS_HOME, PMIDAS_MODE, SAFETY_* and POLYMARKET_* are removed from the process
  environment for every test.
- The real SDK client factory of the LiveBroker is replaced by one that fails the test.
- Sockets may only connect to loopback, unless the test is marked `network` (and those are
  deselected by default in pyproject.toml).
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
from datetime import timedelta
from pathlib import Path

import pytest

from pmidas.models import OpenOrder
from pmidas.venue.fake import FAKE_NOW, FakeMarketData, binary_market, make_book

REPO = Path(__file__).resolve().parents[1]

SAFE_ENV = {
    "SAFETY_MAX_ORDER_USD": "10",
    "SAFETY_MAX_MARKET_USD": "25",
    "SAFETY_MAX_EVENT_USD": "50",
    "SAFETY_MAX_TOTAL_USD": "200",
    "SAFETY_MAX_DAILY_LOSS_USD": "20",
    "SAFETY_MAX_DRAWDOWN_PCT": "20",
    "SAFETY_MAX_ORDERS_PER_RUN": "20",
    "SAFETY_MIN_EDGE": "0.02",
}


@pytest.fixture(autouse=True)
def _no_live_no_network(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    for key in list(os.environ):
        if key.startswith(("SAFETY_", "POLYMARKET_")) or key in ("PMIDAS_LIVE", "PMIDAS_HOME", "PMIDAS_MODE"):
            monkeypatch.delenv(key, raising=False)

    import pmidas.venue.live as live

    def _forbidden(*_a, **_k):
        raise AssertionError("una prueba intentó construir el cliente real del SDK")

    monkeypatch.setattr(live, "sdk_client_factory", _forbidden)

    if request.node.get_closest_marker("network") is None:
        real_connect = socket.socket.connect

        def guarded(self, address):  # type: ignore[no-untyped-def]
            host = address[0] if isinstance(address, tuple) else address
            if isinstance(host, str) and host not in ("127.0.0.1", "::1", "localhost"):
                raise AssertionError(f"una prueba intentó conectarse a la red: {address!r}")
            return real_connect(self, address)

        monkeypatch.setattr(socket.socket, "connect", guarded)
    yield


@pytest.fixture(autouse=True)
def _logs_stay_out_of_the_repo(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    """The explorer CLI appends to logs/explorer.log: in tests that file lives in a temp folder, and
    any file handler a test leaves on the `pmidas` logger is removed, so the operator's log only
    ever holds real runs."""
    import pmidas.explorer.cli as explorer_cli

    monkeypatch.setattr(explorer_cli, "LOGS_DIR", tmp_path_factory.mktemp("logs"))
    pm = logging.getLogger("pmidas")
    before = list(pm.handlers)
    yield
    for handler in [h for h in pm.handlers if h not in before]:
        pm.removeHandler(handler)
        handler.close()


def write_env(root: Path, values: dict[str, str] | None = None, extra: str = "") -> None:
    env = SAFE_ENV if values is None else values
    text = "".join(f"{k}={v}\n" for k, v in env.items()) + extra
    (root / ".env").write_text(text, encoding="utf-8")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    """A project root with the repo's example config and a .env with sane caps."""
    (tmp_path / "config").mkdir()
    shutil.copy(REPO / "config" / "pmidas.toml", tmp_path / "config" / "pmidas.toml")
    write_env(tmp_path)
    return tmp_path


def near_market(cid: str = "c1", *, hours: float = 10.0, event_id: str | None = "e1", now=FAKE_NOW, **kw):
    return binary_market(cid, end=now + timedelta(hours=hours), event_id=event_id, **kw)


def demo_world(*, ask: float = 0.93, bid: float = 0.91, hours: float = 10.0, cid: str = "c1",
               now=FAKE_NOW) -> FakeMarketData:
    """One market the demo leaf likes: YES ask 0.93 ten hours before the end."""
    m = near_market(cid, hours=hours, now=now)
    books = {
        f"{cid}-Y": make_book(f"{cid}-Y", bids=[(bid, 500)], asks=[(ask, 500)], ts=now),
        f"{cid}-N": make_book(f"{cid}-N", bids=[(round(1 - ask, 2), 500)], asks=[(round(1 - bid, 2), 500)], ts=now),
    }
    return FakeMarketData([m], books, now=now)


def order(oid: str, token: str, side: str, price: float, shares: float, *, cid: str = "c1", strategy: str = "s"):
    return OpenOrder(oid, token, cid, side, price, shares, FAKE_NOW - timedelta(minutes=5), strategy)  # type: ignore[arg-type]
