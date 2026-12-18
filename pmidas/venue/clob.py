"""CLOB public reads: order books in batches.

POST /books takes a JSON list of {"token_id": ...} and returns one summary per token that has a
book (docs/polymarket-api/clob-openapi.yaml). The CLOB serves bids ascending and asks descending;
parse_book re-sorts them best-first. Works for V1 token ids and V2 position ids alike.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Sequence

from pmidas.models import OrderBook
from pmidas.venue.http import CLOB_URL, ApiError, HttpClient
from pmidas.venue.parse import parse_book, parse_dt

log = logging.getLogger(__name__)

BOOKS_PER_REQUEST = 100  # no documented maximum; 100 keeps each response small


class ClobClient:
    def __init__(self, http: HttpClient, base_url: str = CLOB_URL) -> None:
        self._http = http
        self._base = base_url.rstrip("/")

    def books(self, token_ids: Sequence[str], chunk: int = BOOKS_PER_REQUEST) -> dict[str, OrderBook]:
        """Books by token id. Tokens without a book (closed, unknown) are left out."""
        ids = list(dict.fromkeys(t for t in token_ids if t))
        out: dict[str, OrderBook] = {}
        for i in range(0, len(ids), chunk):
            part = ids[i : i + chunk]
            try:
                rows = self._http.post_json(f"{self._base}/books", [{"token_id": t} for t in part])
            except ApiError as exc:
                if exc.status not in (400, 404) or len(part) == 1:
                    if exc.status in (400, 404):
                        continue  # a single unknown token: no book
                    raise
                # One bad id fails the whole batch: fall back to one request per token.
                log.info("Lote de libros rechazado (%s); se piden uno por uno", exc.message[:80])
                for t in part:
                    out.update(self.books([t], chunk=1))
                continue
            for row in rows or ():
                book = parse_book(row)
                if book.token_id:
                    out[book.token_id] = book
        return out

    def server_time(self) -> datetime | None:
        return parse_dt(self._http.get_json(f"{self._base}/time"))
