"""Map human pair symbols (BTC/EUR) to Kraken's pair metadata."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from investbot.data.kraken_public import KrakenPublicClient

# Kraken's legacy asset codes in websocket names.
_TO_KRAKEN = {"BTC": "XBT", "DOGE": "XDG"}


@dataclass(frozen=True)
class PairInfo:
    symbol: str          # BTC/EUR (what the user writes and what we store)
    altname: str         # XBTEUR (what we send to REST endpoints)
    rest_key: str        # XXBTZEUR (key Kraken uses in REST responses)
    wsname: str          # XBT/EUR
    ordermin: float      # minimum order size, in base currency
    costmin: float | None  # minimum order cost, in quote currency
    pair_decimals: int   # price precision
    lot_decimals: int    # volume precision


def to_kraken_wsname(symbol: str) -> str:
    base, quote = symbol.upper().split("/")
    return f"{_TO_KRAKEN.get(base, base)}/{_TO_KRAKEN.get(quote, quote)}"


def parse_pair(symbol: str, rest_key: str, meta: dict[str, Any]) -> PairInfo:
    costmin = meta.get("costmin")
    return PairInfo(
        symbol=symbol,
        altname=meta["altname"],
        rest_key=rest_key,
        wsname=meta["wsname"],
        ordermin=float(meta["ordermin"]),
        costmin=float(costmin) if costmin is not None else None,
        pair_decimals=int(meta["pair_decimals"]),
        lot_decimals=int(meta["lot_decimals"]),
    )


def resolve_pairs(client: KrakenPublicClient, symbols: list[str]) -> dict[str, PairInfo]:
    all_pairs = client.asset_pairs()
    by_ws = {m.get("wsname"): (k, m) for k, m in all_pairs.items() if m.get("wsname")}
    out: dict[str, PairInfo] = {}
    missing = []
    for sym in symbols:
        hit = by_ws.get(to_kraken_wsname(sym))
        if hit is None:
            missing.append(sym)
            continue
        out[sym] = parse_pair(sym, *hit)
    if missing:
        raise ValueError(f"Pairs not found on Kraken: {', '.join(missing)}")
    return out
