"""Short-lived public market data for the local, unsigned matching model."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Lock
from time import monotonic

from monitoring.contracts import HOUR
from monitoring.market import current_rate, funding_period

from .public_depth import (
    FxQuote, load_depth_with_fx, plan_markets, selected_books, selection_from_market,
)


def funding_view(row, now):
    point = row.get("funding")
    if not point:
        return None
    period = funding_period(point)
    received = point.get("observed_at")
    source = point.get("source_at")
    observed = min(received, source) if type(received) is int and type(source) is int else received
    next_at = point.get("next_at")
    return {"rate": point.get("value"), "interval_hours": period / HOUR if period else None,
            "next_at": next_at / 1000 if type(next_at) is int else None,
            "observed_at": observed / 1000 if type(observed) is int else None,
            "stale": current_rate(point, now) is None,
            "source": point.get("source"), "quality": point.get("quality")}


class PublicPaperMarket:
    """Fetch outside the terminal ledger lock, with bounded and deduplicated requests."""

    def __init__(self, monitor, clock, *, loader=load_depth_with_fx):
        self.monitor, self.clock, self.loader = monitor, clock, loader
        self._cache = OrderedDict()
        self._lock = Lock()
        self._active = 0
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper-public")

    @staticmethod
    def key(legs):
        return tuple((leg, info["venue"], info["product"], info["symbol"])
                     for leg, info in sorted(legs.items()))

    def request(self, legs):
        key = self.key(legs)
        with self._lock:
            entry = self._cache.get(key)
            if self._active >= 2 or (entry and (entry[0] is None or monotonic() < entry[0])):
                return
            self._active += 1
            self._cache[key] = (None, entry[1] if entry else {}, entry[2] if entry else None)
            self._cache.move_to_end(key)
            if len(self._cache) > 256:
                del self._cache[next(item for item, value in self._cache.items() if value[0] is not None)]
            self._executor.submit(self._refresh, key, legs)

    def _refresh(self, key, legs):
        books = {}
        reason = "公开盘口读取暂不可用"
        try:
            books = self.fetch(legs)
            reason = None
        except (ValueError, OSError) as error:
            reason = str(error) if isinstance(error, ValueError) else reason
        finally:
            with self._lock:
                self._cache[key] = (monotonic() + (2 if books else 5), books, reason)
                self._active -= 1

    def fetch(self, legs):
        rows = plan_markets(self.monitor, legs, self.monitor.clock())
        try:
            selections = {leg: selection_from_market(row) for leg, row in rows.items()}
        except ValueError:
            raise ValueError("两腿缺少可验证的线性公开合约") from None
        currencies = {row["quote"] for row in rows.values()} - {"USDT"}
        received, fx_results = self.loader(selections, currencies)
        at = self.monitor.clock()
        fx = {asset: result["quote"] for asset, result in fx_results.items() if result["quote"] is not None}
        if currencies - fx.keys():
            for asset, raw in self.monitor.book.exchange_rates(at).items():
                source = raw["source_at"]
                observed = raw["observed_at"]
                if (asset in currencies - fx.keys() and type(source) is int and type(observed) is int
                        and 0 <= at - source <= 5000 and 0 <= at - observed <= 5000):
                    fx[asset] = FxQuote(asset, Decimal(raw["rate"]), Decimal(observed) / 1000,
                                        raw["source"], Decimal(source) / 1000)
        return selected_books(rows, received, fx, Decimal(str(self.clock())), strict=True)

    def funding(self, legs, now):
        at = int(now * 1000)
        try:
            rows = plan_markets(self.monitor, legs, at)
        except ValueError:
            return {}
        return {leg: funding_view(row, at) for leg, row in rows.items() if row["kind"] == "PERP"}

    def books(self, legs, now):
        with self._lock:
            _, books, reason = self._cache.get(self.key(legs), (None, {}, None))
        try:
            for book in books.values():
                book.validate(now)
        except ValueError:
            return {}, "公开盘口已过期，等待下一份有效盘口"
        return books, reason or (None if books else "等待两腿可用的公开盘口")

    def close(self):
        self._executor.shutdown(wait=True, cancel_futures=True)
