"""Minimal client for Kraken's *public* REST API.

Only unauthenticated GET endpoints exist here. There is deliberately no code
for signing requests or calling private endpoints.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from investbot import __version__

log = logging.getLogger(__name__)

# Kraken error prefixes that are worth retrying.
_RETRYABLE_ERRORS = (
    "EAPI:Rate limit",
    "EGeneral:Too many requests",
    "EService:Unavailable",
    "EService:Busy",
    "EService:Market in cancel_only mode",
)


class KrakenAPIError(RuntimeError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


class KrakenPublicClient:
    def __init__(
        self,
        base_url: str = "https://api.kraken.com",
        timeout_s: float = 10.0,
        max_retries: int = 5,
        min_request_interval_s: float = 1.0,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=timeout_s,
            transport=transport,
            headers={"User-Agent": f"investbot/{__version__} (paper trading)"},
        )
        self.max_retries = max_retries
        self.min_interval = min_request_interval_s
        self._sleep = sleep
        self._clock = clock
        self._last_call: float | None = None

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "KrakenPublicClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- low level -------------------------------------------------------

    def _throttle(self) -> None:
        if self._last_call is not None and self.min_interval > 0:
            wait = self.min_interval - (self._clock() - self._last_call)
            if wait > 0:
                self._sleep(wait)
        self._last_call = self._clock()

    def _get(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        path = f"/0/public/{endpoint}"
        attempt = 0
        while True:
            self._throttle()
            retry_reason: str | None = None
            try:
                resp = self._http.get(path, params=params)
                if resp.status_code == 429 or resp.status_code >= 500:
                    retry_reason = f"HTTP {resp.status_code}"
                else:
                    resp.raise_for_status()
                    body = resp.json()
                    errors = body.get("error") or []
                    if not errors:
                        return body["result"]
                    if any(e.startswith(_RETRYABLE_ERRORS) for e in errors):
                        retry_reason = "; ".join(errors)
                    else:
                        raise KrakenAPIError(errors)
            except httpx.TransportError as exc:
                retry_reason = f"{type(exc).__name__}: {exc}"

            if attempt >= self.max_retries:
                raise KrakenAPIError([f"giving up on {endpoint} after {attempt + 1} attempts: {retry_reason}"])
            delay = min(2 ** attempt * max(self.min_interval, 1.0), 60.0)
            log.warning("Kraken %s failed (%s); retry %d in %.0fs", endpoint, retry_reason, attempt + 1, delay)
            self._sleep(delay)
            attempt += 1

    # -- endpoints -------------------------------------------------------

    def server_time(self) -> int:
        return int(self._get("Time")["unixtime"])

    def asset_pairs(self) -> dict[str, dict[str, Any]]:
        return self._get("AssetPairs")

    def ohlc(self, pair: str, interval: int, since: int | None = None) -> tuple[list[list[Any]], int]:
        """Return (rows, last). Kraken returns at most the latest 720 candles.

        Row: [time, open, high, low, close, vwap, volume, count]. The final
        row is the candle still in progress.
        """
        params: dict[str, Any] = {"pair": pair, "interval": interval}
        if since is not None:
            params["since"] = since
        result = self._get("OHLC", params)
        last = int(result.pop("last"))
        (rows,) = result.values()
        return rows, last

    def trades(self, pair: str, since_ns: int | None = None, count: int = 1000) -> tuple[list[list[Any]], int]:
        """Return (rows, last_ns). Row: [price, volume, time, side, type, misc, trade_id]."""
        params: dict[str, Any] = {"pair": pair, "count": count}
        if since_ns is not None:
            params["since"] = since_ns
        result = self._get("Trades", params)
        last = int(result.pop("last"))
        (rows,) = result.values()
        return rows, last

    def ticker(self, pairs: list[str]) -> dict[str, float]:
        """Last trade price per pair. Keys are Kraken REST keys (e.g. XXBTZEUR)."""
        result = self._get("Ticker", {"pair": ",".join(pairs)})
        return {key: float(info["c"][0]) for key, info in result.items()}
