"""向控制面借用商业盈余席位（账本合并 · M2）。

## 它解决的问题

公益号池和商业号池原本是两份账。合并之后，控制面是**唯一的容量权威**：
它同时看得见商业租约和公益租约，知道每个大类（档位 × 人数）还剩几个可借的
位置。公益站不再自己判断"我这边还有没有空位"——它问控制面。

## 失败时怎么办

**回落本地选号，不把公益站拖死。** 公益不承诺可用性，但"控制面抖一下，
所有人都进不去"是不可接受的失败。所以：

* 借位失败（超时、5xx）→ 记一条 warning，返回 None，调用方走原来的本地
  选号路径；
* 控制面明确说没有位置（409/403）→ 返回 None，但这是**真的没有**，
  调用方不能再从本地池里捞一个商业号出来；
* 凭据取不到 → 返回 None。镜像拿不到凭据就相当于这个号不存在，
  这是它与业务站之间已有的约定。

## 为什么不在这里写数据库

本模块只做一次 HTTP 往返。租约落在公益自己的 `pb_leases` 里（那是运营账），
容量落在控制面的 `pool_leases` 里（那是分配账）。每张表仍然只有一个写者。
"""
from __future__ import annotations

import logging

import httpx

from . import tracecontext

log = logging.getLogger("carpool.alloc")

#: 一跳内网调用。3 秒足够；再长就会把用户的可感知延迟拖出来。
TIMEOUT = 3.0


class AllocUnavailable(RuntimeError):
    """控制面够不到。调用方应回落本地选号，而不是报错给用户。"""


class ControlAlloc:
    def __init__(self, origin: str, key: str) -> None:
        self._origin = origin.rstrip("/")
        self._key = key
        self._client: httpx.AsyncClient | None = None

    def _headers(self) -> dict:
        # 控制面和公益站各认一个头名；两个都发，切换期间不用改配置。
        return {"x-mirror-internal-key": self._key, "x-carpool-key": self._key}

    async def _post(self, path: str, body: dict, *, request_id: str = "") -> httpx.Response:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=TIMEOUT)
        try:
            headers = self._headers()
            if tracecontext.REQUEST_ID.fullmatch(request_id):
                headers.update(tracecontext.outbound_headers(request_id))
            return await self._client.post(f"{self._origin}{path}",
                                           json=body, headers=headers)
        except httpx.HTTPError as error:
            raise AllocUnavailable(type(error).__name__) from error

    async def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=TIMEOUT)
        try:
            return await self._client.get(f"{self._origin}{path}",
                                          params=params, headers=self._headers())
        except httpx.HTTPError as error:
            raise AllocUnavailable(type(error).__name__) from error

    async def directory(self, site: str = "public") -> dict:
        """合并号池的目录视图：每个大类的水位，以及**所有**可服务的账号。

        ``borrowable`` 只返回还有余量的号；水位一到位，整个大类就从页面上
        消失，用户看到「暂无账号」而其实号还在、席位也被占着。目录视图把
        满号也带回来，并用 ``can_enter`` 区分「可进入/已满」，页面才能同时
        显示已用/总数和每一行。

        返回 ``{'site','categories':[...],'accounts':[...]}``；控制面不可达
        或回了不认识的正文时抛 `AllocUnavailable`——调用方必须显示明确的
        「席位数据暂不可用」，不能拿本地算术补。
        """
        response = await self._get("/internal/alloc/directory",
                                   params={"site": site})
        if response.status_code != 200:
            raise AllocUnavailable(f"directory answered {response.status_code}")
        try:
            body = response.json()
        except ValueError as error:
            raise AllocUnavailable("directory answered invalid JSON") from error
        if not isinstance(body, dict) or not isinstance(body.get("accounts"), list):
            raise AllocUnavailable("directory answered an unexpected body")
        return body

    async def reserve(self, request_id: str, *, preferred: str = "", reserve_before: int) -> dict | None:
        """借一个席位。

        `preferred` 是用户在目录里点的那个号；留空表示"随便给一个"。
        返回 `{'lease_id','account_id','tier','seat','expires_at'}`；控制面明确说没有位置
        时返回 None；够不到时抛 `AllocUnavailable`。
        """
        if not request_id:
            raise ValueError("request_id is required")
        body = {"site": "public", "request_id": request_id, "qualified": True,
                "reserve_before": reserve_before}
        if preferred:
            body["preferred"] = preferred
        response = await self._post("/internal/alloc/reserve", body, request_id=request_id)
        if response.status_code in (403, 409):
            log.info("alloc refused request %s status %s", request_id, response.status_code)
            return None
        if response.status_code != 200:
            raise AllocUnavailable(f"reserve answered {response.status_code}")
        try:
            grant = response.json()
        except ValueError as exc:
            raise AllocUnavailable("reserve response was not JSON") from exc
        if (not isinstance(grant, dict) or grant.get('lease_id') != 'public-'+request_id
                or (preferred and grant.get('account_id') != preferred)
                or grant.get('tier') not in ('free', 'plus', 'pro')
                or type(grant.get('expires_at')) is not int):
            raise AllocUnavailable("reserve response did not confirm lease deadline or identity")
        return grant

    async def public_deadline(self, lease_id: str, account_id: str) -> int | None:
        response = await self._get('/internal/alloc/public-deadline',
                                   {'lease_id':lease_id, 'account_id':account_id})
        if response.status_code != 200:
            raise AllocUnavailable(f"deadline answered {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise AllocUnavailable("deadline response was not JSON") from exc
        if not isinstance(body,dict) or 'expires_at' not in body:
            raise AllocUnavailable("deadline response missing result")
        deadline = body['expires_at']
        if deadline is not None and type(deadline) is not int:
            raise AllocUnavailable("deadline response was invalid")
        return deadline

    async def release(self, lease_id: str) -> None:
        """An explicit absent/released receipt is terminal; failures stay queued."""
        response = await self._post("/internal/alloc/release",
                                    {"site": "public", "lease_id": lease_id})
        if response.status_code != 200:
            raise AllocUnavailable(f"release answered {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise AllocUnavailable("release response was not JSON") from exc
        if not isinstance(body, dict) or type(body.get('released')) is not bool:
            raise AllocUnavailable("release response did not confirm outcome")

    async def credentials(self, account_id: str) -> dict | None:
        """取一个号的凭据包。控制面不认识这个号时返回 None。"""
        response = await self._post("/internal/account/credentials",
                                    {"account_id": account_id})
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise AllocUnavailable(f"credentials answered {response.status_code}")
        return response.json()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
