import httpx
import pytest

from investbot.data.kraken_public import KrakenAPIError, KrakenPublicClient
from investbot.data.markets import resolve_pairs, to_kraken_wsname


def make_client(handler, max_retries=3):
    sleeps: list[float] = []
    client = KrakenPublicClient(
        transport=httpx.MockTransport(handler),
        max_retries=max_retries,
        min_request_interval_s=0,
        sleep=sleeps.append,
    )
    return client, sleeps


def test_ohlc_parses_rows_and_last():
    def handler(req: httpx.Request):
        assert req.url.path == "/0/public/OHLC"
        assert req.url.params["pair"] == "XBTEUR"
        assert req.url.params["interval"] == "240"
        return httpx.Response(200, json={"error": [], "result": {
            "XXBTZEUR": [[1700000000, "1", "2", "0.5", "1.5", "1.2", "10", 5]], "last": 1700000000}})

    client, _ = make_client(handler)
    rows, last = client.ohlc("XBTEUR", 240)
    assert last == 1700000000 and rows[0][4] == "1.5"


def test_only_public_endpoints_are_called():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={"error": [], "result": {"unixtime": 1}})

    client, _ = make_client(handler)
    client.server_time()
    assert all(p.startswith("/0/public/") for p in seen)
    assert "API-Key" not in str(client._http.headers)


def test_non_retryable_error_raises():
    client, sleeps = make_client(lambda r: httpx.Response(200, json={"error": ["EQuery:Unknown asset pair"]}))
    with pytest.raises(KrakenAPIError, match="Unknown asset pair"):
        client.ohlc("NOPE", 240)
    assert sleeps == []


def test_rate_limit_is_retried_then_succeeds():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(200, json={"error": ["EGeneral:Too many requests"]})
        return httpx.Response(200, json={"error": [], "result": {"unixtime": 42}})

    client, sleeps = make_client(handler)
    assert client.server_time() == 42
    assert calls["n"] == 3 and len(sleeps) == 2 and sleeps[1] > sleeps[0]


def test_server_errors_give_up_after_max_retries():
    client, sleeps = make_client(lambda r: httpx.Response(503), max_retries=2)
    with pytest.raises(KrakenAPIError, match="giving up"):
        client.server_time()
    assert len(sleeps) == 2


def test_resolve_pairs_maps_btc_to_xbt():
    assets = {
        "XXBTZEUR": {"altname": "XBTEUR", "wsname": "XBT/EUR", "ordermin": "0.0001", "costmin": "0.5",
                     "pair_decimals": 1, "lot_decimals": 8},
        "XETHZEUR": {"altname": "ETHEUR", "wsname": "ETH/EUR", "ordermin": "0.002",
                     "pair_decimals": 2, "lot_decimals": 8},
    }
    client, _ = make_client(lambda r: httpx.Response(200, json={"error": [], "result": assets}))
    infos = resolve_pairs(client, ["BTC/EUR", "ETH/EUR"])
    assert infos["BTC/EUR"].altname == "XBTEUR" and infos["BTC/EUR"].costmin == 0.5
    assert infos["ETH/EUR"].ordermin == 0.002 and infos["ETH/EUR"].costmin is None
    with pytest.raises(ValueError, match="DOGE/EUR"):
        resolve_pairs(client, ["DOGE/EUR"])
    assert to_kraken_wsname("btc/eur") == "XBT/EUR"
