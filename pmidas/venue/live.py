"""LiveBroker: real money through the official SDK (`polymarket-client`, `SecureClient`).

Arming
- The constructor refuses to build unless PMIDAS_LIVE=1 is in the process environment.
  The CLI also requires `--live`, and the runner refuses unvalidated leaves in live mode.
- The SDK is imported lazily and the client is created on the first call that needs it, so
  importing this module (tests, dry runs) never touches the SDK, the keys or the network.
- The client factory is injectable: tests pass a mock and never reach the network.

Authentication (docs/polymarket-api/pages/trading__wallets-auth.md)
- POLYMARKET_PRIVATE_KEY: the signer. Best practice is a Session Key of a Deposit Wallet
  (trading__session-keys.md): it can trade but cannot withdraw funds.
- POLYMARKET_WALLET_ADDRESS: the account wallet that holds the funds (the address shown in the
  polymarket.com profile menu).
- POLYMARKET_RELAYER_API_KEY and POLYMARKET_RELAYER_API_KEY_ADDRESS (optional): gasless
  wallet operations (approvals, redemptions). Orders do not need them.

Markets V1 (CTF) and V2 (Protocol V2): orders go out by `asset_id` and the SDK picks the
exchange, signing domain and approval route itself. The adapter must therefore put the
trading id in `Outcome.token_id`: the CTF token id for V1, the position id for V2.

Orders: post-only limit orders, GTC or GTD. GTD orders expire one minute before the stated
expiration and must be at least 3 minutes out (trading__place-orders.md), so a planned
`expires` is sent as `expires + 60 s`. Prices and sizes go out as decimal strings.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Mapping

from pmidas.config import LIVE_ENV, Secrets
from pmidas.models import EPS, OpenOrder, OrderResult, PlannedOrder, Portfolio, Position

log = logging.getLogger(__name__)

COLLATERAL_DECIMALS = 6  # pUSD base units
GTD_EARLY_EXPIRY_S = 60
GTD_MIN_LIFETIME_S = 180


class LiveNotArmed(RuntimeError):
    """PMIDAS_LIVE=1 is missing from the process environment."""


class LiveConfigError(RuntimeError):
    """Credentials missing from .env (names only, never values)."""


@dataclass(frozen=True)
class LiveCredentials:
    private_key: str = field(repr=False)
    wallet: str
    relayer_key: str | None = field(default=None, repr=False)
    relayer_address: str | None = None

    @classmethod
    def from_secrets(cls, secrets: Secrets) -> "LiveCredentials":
        missing = [k for k in ("POLYMARKET_PRIVATE_KEY", "POLYMARKET_WALLET_ADDRESS") if not secrets.has(k)]
        if missing:
            raise LiveConfigError("faltan en .env: " + ", ".join(missing))
        relayer_key = secrets.get("POLYMARKET_RELAYER_API_KEY")
        relayer_addr = secrets.get("POLYMARKET_RELAYER_API_KEY_ADDRESS")
        if bool(relayer_key) != bool(relayer_addr):
            raise LiveConfigError("POLYMARKET_RELAYER_API_KEY y POLYMARKET_RELAYER_API_KEY_ADDRESS van juntas")
        return cls(secrets.get("POLYMARKET_PRIVATE_KEY") or "", secrets.get("POLYMARKET_WALLET_ADDRESS") or "",
                   relayer_key, relayer_addr)


ClientFactory = Callable[[LiveCredentials], Any]


def sdk_client_factory(creds: LiveCredentials) -> Any:
    """The real SDK client. Only LiveBroker calls this, and only after the arming check."""
    from polymarket import RelayerApiKey, SecureClient  # lazy: heavy, and it signs

    api_key = RelayerApiKey(key=creds.relayer_key, address=creds.relayer_address) if creds.relayer_key else None
    return SecureClient.create(private_key=creds.private_key, wallet=creds.wallet, api_key=api_key)


def _is_venue_error(e: BaseException) -> bool:
    try:
        from polymarket import PolymarketError
    except ImportError:  # pragma: no cover - the SDK is a declared dependency
        return False
    return isinstance(e, PolymarketError)


def describe_venue_error(e: BaseException) -> str:
    """One line for the run report. Restrictions matter: restarting, post-only mode, cancel-only."""
    parts = [type(e).__name__]
    for attr, label in (("status", "HTTP"), ("code", "código"), ("restriction", "restricción"),
                        ("retry_after", "reintentar en s")):
        value = getattr(e, attr, None)
        if value is not None:
            parts.append(f"{label} {value}")
    return f"{' · '.join(parts)}: {e}"


def price_str(price: float) -> str:
    return format(Decimal(str(round(price, 6))).normalize(), "f")


def size_str(shares: float) -> str:
    return f"{math.floor(shares * 100 + 1e-6) / 100:.2f}"


def _items(paginator: Any):
    """SDK paginators expose iter_items(); plain iterables (mocks) are accepted too."""
    it = getattr(paginator, "iter_items", None)
    return it() if callable(it) else iter(paginator)


class LiveBroker:
    mode = "live"

    def __init__(self, credentials: LiveCredentials, *, client_factory: ClientFactory | None = None,
                 environ: Mapping[str, str] | None = None):
        env = os.environ if environ is None else environ
        if env.get(LIVE_ENV) != "1":
            raise LiveNotArmed(
                "LiveBroker se niega a construirse: falta PMIDAS_LIVE=1 en el entorno del proceso "
                "(y la corrida además necesita --live)"
            )
        self._creds = credentials
        self._factory = client_factory or sdk_client_factory
        self._client: Any = None

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = self._factory(self._creds)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()
            self._client = None

    # ------------------------------------------------------------------------------ reads

    def preflight(self) -> list[str]:
        """Account-level conditions worth a warning before sending anything."""
        warnings: list[str] = []
        try:
            if self.client.get_closed_only_mode():
                warnings.append("la cuenta está en modo solo-cierre (closed-only): las compras que abren "
                                "posición serán rechazadas")
        except Exception as e:  # noqa: BLE001 - a failed check is a warning, not a stop
            if not _is_venue_error(e):
                raise
            warnings.append(f"no se pudo consultar el modo solo-cierre ({describe_venue_error(e)})")
        return warnings

    def portfolio(self) -> Portfolio:
        c = self.client
        bal = c.get_balance_allowance(asset_type="COLLATERAL")
        cash = int(bal.balance) / 10 ** COLLATERAL_DECIMALS
        positions: dict[str, Position] = {}
        for p in _items(c.list_positions()):
            shares = float(p.current_size)
            if shares <= EPS:
                continue
            token = str(p.asset_id)
            positions[token] = Position(token, str(p.condition_id), shares, float(p.avg_price))
        orders: list[OpenOrder] = []
        for o in _items(c.list_open_orders()):
            remaining = float(Decimal(str(o.original_size)) - Decimal(str(o.size_matched)))
            if remaining <= EPS:
                continue
            created = o.created_at if isinstance(o.created_at, datetime) else datetime.now(timezone.utc)
            orders.append(OpenOrder(str(o.id), str(o.asset_id), str(o.condition_id), str(o.side),
                                    float(o.price), remaining, created))
        return Portfolio(cash_usd=cash, positions=positions, open_orders=tuple(orders),
                         timestamp=datetime.now(timezone.utc))

    # ----------------------------------------------------------------------------- writes

    def place(self, order: PlannedOrder) -> OrderResult:
        if order.time_in_force not in ("GTC", "GTD"):
            return OrderResult(order, ok=False, status="rejected",
                               error=f"LiveBroker solo envía órdenes limitadas GTC/GTD (pidió {order.time_in_force})")
        expiration: int | None = None
        if order.time_in_force == "GTD":
            if order.expires is None:
                return OrderResult(order, ok=False, status="rejected", error="GTD sin vencimiento")
            expiration = int(order.expires.timestamp()) + GTD_EARLY_EXPIRY_S
            if expiration - datetime.now(timezone.utc).timestamp() < GTD_MIN_LIFETIME_S + GTD_EARLY_EXPIRY_S:
                return OrderResult(order, ok=False, status="rejected",
                                   error="GTD vence demasiado pronto (Polymarket exige al menos 3 minutos)")
        try:
            resp = self.client.place_limit_order(
                asset_id=order.token_id, side=order.side, price=price_str(order.price),
                size=size_str(order.shares), post_only=order.post_only, expiration=expiration,
            )
        except Exception as e:  # noqa: BLE001
            if not _is_venue_error(e):
                raise  # a bug: let the executor record it with its traceback
            return OrderResult(order, ok=False, status="error", error=describe_venue_error(e))
        if getattr(resp, "ok", False):
            status = str(resp.status)
            filled = 0.0
            if status == "matched":  # BUY receives shares (taking); SELL gives shares (making)
                filled = float(resp.taking_amount if order.side == "BUY" else resp.making_amount)
            return OrderResult(order, ok=True, order_id=str(resp.order_id), status=status, filled_shares=filled)
        return OrderResult(order, ok=False, status="rejected",
                           error=f"{getattr(resp, 'code', 'unknown')}: {getattr(resp, 'message', '')}")

    def cancel(self, order_id: str) -> bool:
        try:
            resp = self.client.cancel_order(order_id=order_id)
        except Exception as e:  # noqa: BLE001
            if not _is_venue_error(e):
                raise
            log.warning("No se pudo cancelar %s: %s", order_id, describe_venue_error(e))
            return False
        if order_id in tuple(resp.canceled):
            return True
        why = dict(getattr(resp, "not_canceled", {}) or {}).get(order_id, "sin motivo")
        log.warning("El venue no canceló %s: %s", order_id, why)
        return False

    def redeem(self, condition_id: str) -> bool:
        """Redeem a resolved market's holdings (gasless, needs the Relayer key). Never called automatically."""
        try:
            handle = self.client.redeem_positions(condition_id=condition_id)
            wait = getattr(handle, "wait", None)
            if callable(wait):
                wait()
            return True
        except Exception as e:  # noqa: BLE001
            if not _is_venue_error(e):
                raise
            log.warning("No se pudo redimir %s: %s", condition_id, describe_venue_error(e))
            return False
