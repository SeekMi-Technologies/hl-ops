"""Client for the self-serve registration store on the landing page (hl-ops #160).

The landing page (stevin-landing functions/api) keeps signup requests in Cloudflare D1.
The bot polls it outbound only — the manager still takes no inbound traffic. Every
state change is a compare-and-swap on the server side: a 409 means another tap, another
operator or another bot process got there first, and carries the request's real status.
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("fleetbot.signup_api")

# Cloudflare fronts the site and 403s the default Python-urllib User-Agent.
USER_AGENT = "hl-fleetbot/1.0"


class SignupApiError(Exception):
    """Transport failure or an unexpected status — the poll retries next tick."""


@dataclass(frozen=True)
class ApiResult:
    status: int
    body: dict[str, Any]

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def conflict(self) -> bool:
        return self.status == 409


class SignupApi:
    def __init__(self, base_url: str, token: str, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _call(self, method: str, path: str, body: Any = None) -> ApiResult:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}", "User-Agent": USER_AGENT,
                     "Accept": "application/json",
                     **({"Content-Type": "application/json"} if data is not None else {})})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return ApiResult(resp.status, json.loads(resp.read() or b"{}"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {}
            if exc.code in (400, 404, 409):
                return ApiResult(exc.code, payload)
            raise SignupApiError(f"{method} {path}: HTTP {exc.code} {payload}") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise SignupApiError(f"{method} {path}: {exc}") from exc

    async def _async(self, method: str, path: str, body: Any = None) -> ApiResult:
        return await asyncio.get_running_loop().run_in_executor(
            None, self._call, method, path, body)

    async def work(self) -> dict[str, Any]:
        result = await self._async("GET", "/api/ops/work")
        if not result.ok:
            raise SignupApiError(f"work: {result.status} {result.body}")
        return result.body

    async def transition(self, signup_id: str, action: str, **fields: Any) -> ApiResult:
        return await self._async("POST", f"/api/ops/signups/{signup_id}",
                                 {"action": action, **fields})

    async def ack(self, outbox_id: str, ok: bool, error: str = "") -> ApiResult:
        body: dict[str, Any] = {"ok": True} if ok else {"ok": False, "error": error[:1000]}
        return await self._async("POST", f"/api/ops/outbox/{outbox_id}", body)

    async def put_slugs(self, slugs: list[dict[str, str]]) -> ApiResult:
        return await self._async("PUT", "/api/ops/slugs", {"slugs": slugs})

    async def purge(self) -> ApiResult:
        return await self._async("POST", "/api/ops/purge", {})
