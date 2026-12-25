"""WATA: клиент API и включение способа из настроек. Сеть не трогается.

Форма запросов и ответов — по OpenAPI WATA (`payment-api.json`) и по живому
API 13.12.2026: GET-лимит раз в 45 секунд на адрес, 429 отдаётся текстом.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from src.core.config import Settings
from src.payments import wata
from src.payments.wata import WataClient, WataError

TOKEN = "eyJ.test.token"


def client_with(handler) -> WataClient:
    return WataClient(
        base_url="https://api.wata.pro/api/h2h/", token=TOKEN,
        transport=httpx.MockTransport(handler),
    )


async def test_a_link_is_created_one_time_in_rubles_for_our_order():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "3fa85f64-5717-4562-b3fc-2c963f66afa6", "amount": 1099.0, "currency": "RUB",
            "status": "Opened", "url": "https://payment.wata.pro/pay-form/3fa85f64",
            "orderId": "ord-1", "type": "OneTime",
        })

    async with client_with(handler) as c:
        got = await c.create_link(
            order_id="ord-1", amount_minor=109900, description="ClipLy: 240 токенов",
            return_url="https://t.me/ClipLy_app",
            expires_at=datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc),
        )
    assert got == wata.Link(link_id="3fa85f64-5717-4562-b3fc-2c963f66afa6",
                            url="https://payment.wata.pro/pay-form/3fa85f64")
    assert seen["url"] == "https://api.wata.pro/api/h2h/links"
    assert seen["auth"] == f"Bearer {TOKEN}"
    assert seen["body"] == {
        "type": "OneTime", "amount": 1099.0, "currency": "RUB", "description": "ClipLy: 240 токенов",
        "orderId": "ord-1", "successRedirectUrl": "https://t.me/ClipLy_app",
        "failRedirectUrl": "https://t.me/ClipLy_app", "expirationDateTime": "2026-12-13T19:00:00Z",
    }


async def test_kopecks_go_as_rubles_with_two_decimals():
    seen = {}

    def handler(request):
        seen["amount"] = json.loads(request.content)["amount"]
        return httpx.Response(200, json={"id": "l", "url": "https://payment.wata.pro/x"})

    async with client_with(handler) as c:
        await c.create_link(order_id="o", amount_minor=105050, description="d", return_url="https://t.me/x",
                            expires_at=datetime.now(timezone.utc))
    assert seen["amount"] == 1050.5


async def test_transactions_are_read_in_one_request_since_a_moment():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"hasNextPage": False, "items": [
            {"id": "t1", "orderId": "ord-1", "status": "Paid", "kind": "Payment", "type": "SBP",
             "amount": 1099.0, "currency": "RUB", "creationTime": "2026-12-13T18:01:00Z"},
            # Строкой сумма тоже бывает (так она записана в таблице доки).
            {"id": "t2", "orderId": "ord-2", "status": "Declined", "kind": "Payment",
             "amount": "2799.00", "currency": "RUB", "errorCode": "Payment:TRA_2999",
             "errorDescription": "private provider text"},
            # Чужая оплата без номера заказа (ссылка из кабинета) — не наша.
            {"id": "t3", "orderId": None, "status": "Paid", "kind": "Payment", "amount": 10, "currency": "RUB"},
        ]})

    async with client_with(handler) as c:
        got = await c.transactions(since=datetime(2026, 12, 13, 17, 55, tzinfo=timezone.utc))
    assert seen["path"] == "/api/h2h/v2/transactions"
    assert seen["params"] == {"CreationTimeFrom": "2026-12-13T17:55:00Z", "MaxResultCount": "500"}
    assert got == [
        wata.Transaction(id="t1", order_id="ord-1", status="Paid", kind="Payment",
                         amount_minor=109900, currency="RUB"),
        wata.Transaction(id="t2", order_id="ord-2", status="Declined", kind="Payment",
                         amount_minor=279900, currency="RUB", error_code="wata.payment.tra_2999"),
    ]


async def test_the_rate_limit_says_how_long_to_wait():
    """Так WATA отвечала 13.12.2026: 429 и простой текст, без JSON."""
    async with client_with(lambda r: httpx.Response(429, text="Too many requests. Retry after 45s")) as c:
        with pytest.raises(WataError) as e:
            await c.transactions(since=datetime.now(timezone.utc))
    assert e.value.code == "http_429" and e.value.retry_after == 45.0


@pytest.mark.parametrize("status, body, code", [
    (400, {"error": {"code": "Payment:TRA_1013", "message": "СБП не подключён"}}, "Payment:TRA_1013"),
    (400, {"error": {"code": None, "message": "Ваш запрос недействителен!",
                     "details": "Баланс может быть запрошен только за сегодня"}}, "http_400"),
    (401, {}, "http_401"),
    (503, {}, "http_503"),
])
async def test_a_refusal_carries_its_code(status, body, code):
    async with client_with(lambda r: httpx.Response(status, json=body)) as c:
        with pytest.raises(WataError) as e:
            await c.create_link(order_id="o", amount_minor=109900, description="d",
                                return_url="https://t.me/x", expires_at=datetime.now(timezone.utc))
    assert e.value.code == code


async def test_a_link_without_an_address_is_an_error():
    async with client_with(lambda r: httpx.Response(200, json={"id": "l"})) as c:
        with pytest.raises(WataError) as e:
            await c.create_link(order_id="o", amount_minor=109900, description="d",
                                return_url="https://t.me/x", expires_at=datetime.now(timezone.utc))
    assert e.value.code == "bad_response"


async def test_a_network_failure_is_a_wata_error():
    def handler(request):
        raise httpx.ConnectError("нет сети", request=request)

    async with client_with(handler) as c:
        with pytest.raises(WataError) as e:
            await c.transactions(since=datetime.now(timezone.utc))
    assert e.value.code == "network"


def test_wata_is_on_only_with_a_token():
    assert wata.enabled(Settings(_env_file=None, wata_token=TOKEN)) is True
    assert wata.enabled(Settings(_env_file=None, wata_token="  ")) is False


def test_a_poll_faster_than_the_wata_limit_is_a_config_error():
    with pytest.raises(ValueError):
        Settings(_env_file=None, wata_poll_s=30)
    assert Settings(_env_file=None, wata_poll_s=0).wata_poll_s == 0


def test_an_http_return_url_is_a_config_error():
    with pytest.raises(ValueError):
        Settings(_env_file=None, wata_return_url="http://example.com")

def test_wata_error_code_validation():
    assert wata.normalize_error_code("Payment:TRA_1019") == "wata.payment.tra_1019"
    assert wata.normalize_error_code("unsafe arbitrary description") is None
    assert wata.normalize_error_code(None) is None
