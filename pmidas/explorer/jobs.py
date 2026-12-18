"""Shared plumbing of the collectors: time budget, month windows, bounded thread pool."""

from __future__ import annotations

import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import UTC, date, datetime, timedelta
from typing import Callable, Iterable, Iterator, TypeVar

T = TypeVar("T")
R = TypeVar("R")

DEFAULT_SINCE = date(2025, 1, 1)
FROZEN_AFTER = timedelta(days=7)  # a month whose markets ended a week before we read it is final
REREAD_AFTER = timedelta(hours=12)  # a recent month read less than this ago is not read again


class Deadline:
    """Optional wall-clock budget so long jobs can run in resumable slices (--max-minutes)."""

    def __init__(self, minutes: float | None = None) -> None:
        self._end = time.monotonic() + minutes * 60 if minutes else None

    @property
    def reached(self) -> bool:
        return self._end is not None and time.monotonic() >= self._end


def _utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def month_windows(since: date, today: date) -> list[tuple[str, datetime, datetime | None]]:
    """[(label, start, end)] per calendar month from `since` to `today`, plus an open "futuro"
    window: closed markets whose scheduled end is still ahead (closed early)."""
    out: list[tuple[str, datetime, datetime | None]] = []
    cur = date(since.year, since.month, 1)
    while cur <= today:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        out.append((cur.strftime("%Y-%m"), _utc(max(cur, since)), _utc(nxt)))
        cur = nxt
    out.append(("futuro", _utc(cur), None))
    return out


def run_parallel(
    items: Iterable[T], fn: Callable[[T], R], workers: int, deadline: Deadline | None = None
) -> Iterator[tuple[T, R | None, Exception | None]]:
    """Run fn over items in a thread pool, yielding (item, result, error) as each finishes.

    At most 2 * workers calls are in flight, so a long item list costs no memory up front.
    Stops submitting once the deadline is reached (in-flight calls still complete)."""
    it = iter(items)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="collect") as pool:
        inflight: dict[Future[R], T] = {}

        def refill() -> None:
            while len(inflight) < 2 * workers and not (deadline and deadline.reached):
                try:
                    item = next(it)
                except StopIteration:
                    return
                inflight[pool.submit(fn, item)] = item

        refill()
        while inflight:
            done, _ = wait(inflight, return_when=FIRST_COMPLETED)
            for fut in done:
                item = inflight.pop(fut)
                exc = fut.exception()
                yield item, (None if exc else fut.result()), exc  # type: ignore[misc]
            refill()
