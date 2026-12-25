"""WATA: платёжная ссылка (оплата на странице WATA) и транзакции терминала.

Подтверждение оплаты — ТОЛЬКО транзакция со статусом `Paid`, прочитанная у
WATA по API (`GET /v2/transactions`). Возврат человека из браузера и ответ
клиента ничего не подтверждают. Вебхуков нет: адрес Mini App — временный
туннель, а WATA шлёт уведомления на один постоянный адрес из кабинета, и её
предоплатный вебхук без ответа за 10 секунд отклоняет сам платёж. Поэтому
статус опрашивается фоном из бота (`webapp.server._wata_lifecycle`).

GET у WATA — не чаще раза в 45 секунд на адрес, и другие параметры запроса
лимит не обходят (проверено 13.12.2026: второй запрос списка с иным
`MaxResultCount` получил 429). Поэтому опрос — ОДИН список транзакций на все
открытые заказы за проход, а не запрос на каждый заказ.

Документация: https://api.wata.pro (OpenAPI — ссылка «Скачать спецификацию»).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from src.core.config import Settings

log = logging.getLogger(__name__)

# WATA держит запрос до минуты; дольше ждать нет смысла.
TIMEOUT_S = 60.0
# Больше WATA за один запрос списка не отдаёт. В доке написано 1000, живой
# API 13.12.2026 ответил 400 «должно быть меньше или равно 500».
MAX_PAGE = 500


class WataError(Exception):
    """WATA отказала или не ответила. `code` — её код ошибки, `http_NNN` или
    `network`; `retry_after` — сколько секунд ждать после 429."""

    def __init__(self, code: str, message: str = "", *, retry_after: float = 0.0) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class Link:
    link_id: str
    url: str


@dataclass(frozen=True)
class Transaction:
    id: str
    order_id: str
    status: str  # Created, Pending, Paid, Declined
    kind: str  # Payment или Refund
    amount_minor: int
    currency: str
    error_code: str | None = None  # safe WATA error identifier, not errorDescription


def normalize_error_code(value: Any) -> str | None:
    # WATA publishes identifiers such as Payment:TRA_2999. Never retain the
    # arbitrary provider description, payer data, or response body in audit.
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{1,20}:[A-Za-z]{2,10}_[0-9]{1,8}", value):
        code = "wata." + value.lower().replace(":", ".")
        if len(code) <= 48:
            return code
    return None


def enabled(cfg: Settings) -> bool:
    return bool(cfg.wata_token.strip())


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _minor(amount: Any) -> int:
    """Рубли с копейками (WATA отдаёт число, в доке местами строку) → копейки."""
    return round(float(amount) * 100)


def _retry_after(resp: httpx.Response) -> float:
    """«Too many requests. Retry after 45s» — секунды из текста или заголовка."""
    raw = resp.headers.get("retry-after") or ""
    if raw.strip().isdigit():
        return float(raw)
    m = re.search(r"(\d+)\s*s", resp.text or "")
    return float(m.group(1)) if m else 45.0


class WataClient:
    def __init__(self, *, base_url: str, token: str,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT_S,
            transport=transport,
        )

    @classmethod
    def from_settings(cls, cfg: Settings) -> "WataClient":
        return cls(base_url=cfg.wata_base_url, token=cfg.wata_token.strip())

    async def __aenter__(self) -> "WataClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        try:
            resp = await self._http.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise WataError("network", str(e)) from e
        if resp.status_code == 429:
            raise WataError("http_429", "лимит запросов", retry_after=_retry_after(resp))
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400:
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict) and (err.get("code") or err.get("message")):
                raise WataError(str(err.get("code") or f"http_{resp.status_code}"),
                                str(err.get("details") or err.get("message") or ""))
            raise WataError(f"http_{resp.status_code}")
        return data if isinstance(data, dict) else {}

    async def create_link(
        self, *, order_id: str, amount_minor: int, description: str, return_url: str,
        expires_at: datetime,
    ) -> Link:
        """Одноразовая ссылка на оплату заказа. `orderId` — наш номер заказа: по
        нему, а не по id ссылки, потом ищется оплата (ссылка после истечения у
        WATA не хранится)."""
        body = {
            "type": "OneTime",
            "amount": round(amount_minor / 100, 2),
            "currency": "RUB",
            "description": description,
            "orderId": order_id,
            "successRedirectUrl": return_url,
            "failRedirectUrl": return_url,
            "expirationDateTime": _iso(expires_at),
        }
        data = await self._call("POST", "/links", json=body)
        if not data.get("id") or not data.get("url"):
            raise WataError("bad_response", "нет id ссылки или адреса оплаты")
        return Link(link_id=str(data["id"]), url=str(data["url"]))

    async def transactions(self, *, since: datetime) -> list[Transaction]:
        """Транзакции терминала, созданные после `since`, — с номером заказа.

        Транзакция появляется, когда человек нажал «Оплатить»; у заказа их
        может быть несколько (отказ банка, потом вторая попытка).
        """
        data = await self._call("GET", "/v2/transactions", params={
            "CreationTimeFrom": _iso(since), "MaxResultCount": str(MAX_PAGE),
        })
        out: list[Transaction] = []
        for item in data.get("items") or []:
            if not isinstance(item, dict) or not item.get("orderId"):
                continue
            try:
                out.append(Transaction(
                    id=str(item["id"]), order_id=str(item["orderId"]),
                    status=str(item["status"]), kind=str(item.get("kind") or "Payment"),
                    amount_minor=_minor(item["amount"]), currency=str(item["currency"]),
                    error_code=normalize_error_code(item.get("errorCode")),
                ))
            except (KeyError, TypeError, ValueError) as e:
                raise WataError("bad_response", f"транзакция без полей: {e}") from e
        if data.get("hasNextPage"):
            # Пятьсот транзакций за окно опроса — не наш масштаб. Если это
            # случилось, часть заказов в этот проход не увидена — человек
            # должен знать, а увиденное зачисляется как обычно.
            log.warning("wata: больше %d транзакций с %s — часть не прочитана", MAX_PAGE, _iso(since))
        return out
