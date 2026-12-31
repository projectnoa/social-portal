"""Client for Meta's Instagram API.

Two kinds of access token work:
  * Instagram Login (older apps): an Instagram User token ("IGAA..."), called on
    graph.instagram.com, valid 60 days and refreshable.
  * Unified Login (every app created since late October 2026): a Business Integration System
    User token ("EAA..."), called on graph.facebook.com, usually set never to expire.
The endpoints the portal uses have the same paths and shapes on both hosts, addressed with
the Instagram account's ID: account info, the Conversations API, the Send API (text replies)
and content publishing.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from . import __version__

GRAPH_HOST = "https://graph.instagram.com"          # Instagram Login tokens
FACEBOOK_GRAPH_HOST = "https://graph.facebook.com"  # Unified Login (system user) tokens
API_MODES = ("instagram", "facebook")


def api_mode_for(token: str) -> str:
    """Instagram Login tokens start with IG; Facebook-issued ones (Unified Login) with EAA."""
    return "facebook" if token.startswith("EAA") else "instagram"

# Error subcodes Meta documents as temporary ("try again") for content publishing.
TRANSIENT_SUBCODES = frozenset({2207001, 2207003, 2207008, 2207027, 2207051})
RATE_LIMIT_CODES = frozenset({4, 17, 32, 613})

MESSAGE_FIELDS_BASIC = "id,created_time,from,to,message"
MESSAGE_FIELDS_EXTENDED = MESSAGE_FIELDS_BASIC + ",attachments,shares,story,is_unsupported"


class GraphError(Exception):
    def __init__(self, message: str, *, status: int = 0, code: int | None = None,
                 subcode: int | None = None, kind: str | None = None, fbtrace: str | None = None,
                 user_message: str | None = None, network: bool = False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.subcode = subcode
        self.kind = kind
        self.fbtrace = fbtrace
        self.user_message = user_message
        self.network = network

    @classmethod
    def from_response(cls, status: int, data: Any, text: str = "") -> GraphError:
        err = data.get("error") if isinstance(data, dict) else None
        if not isinstance(err, dict):
            return cls(f"HTTP {status}: {text[:300] or 'no details'}", status=status)
        return cls(
            str(err.get("message") or f"HTTP {status}"),
            status=status,
            code=err.get("code"),
            subcode=err.get("error_subcode"),
            kind=err.get("type"),
            fbtrace=err.get("fbtrace_id"),
            user_message=err.get("error_user_msg") or err.get("error_user_title"),
        )

    @property
    def token_invalid(self) -> bool:
        return self.code in (190, 102)

    @property
    def rate_limited(self) -> bool:
        return self.code in RATE_LIMIT_CODES

    @property
    def transient(self) -> bool:
        return (self.network or self.status >= 500 or self.rate_limited
                or self.code in (1, 2, -1, -2) or self.subcode in TRANSIENT_SUBCODES)

    def __str__(self) -> str:
        detail = self.user_message or self.message
        codes = "/".join(str(c) for c in (self.code, self.subcode) if c is not None)
        return f"{detail} (error {codes})" if codes else detail


class InstagramClient:
    """Async client. One instance is shared so the per-account rate limit is respected."""

    def __init__(self, token: str, version: str = "v26.0", *, ig_id: str = "me", mode: str = "",
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 30.0,
                 min_interval: float = 0.55):
        self.token = token
        self.version = version
        self.mode = mode if mode in API_MODES else api_mode_for(token)
        self.ig_id = ig_id or "me"
        self.min_interval = min_interval
        self.extended_message_fields = True
        self._lock = asyncio.Lock()
        self._last_call = 0.0
        self._http = httpx.AsyncClient(
            base_url=FACEBOOK_GRAPH_HOST if self.unified else GRAPH_HOST, timeout=timeout, transport=transport,
            headers={"User-Agent": f"social-portal/{__version__}"},
        )

    @property
    def unified(self) -> bool:
        return self.mode == "facebook"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, *, params: dict | None = None,
                       json: dict | None = None, versioned: bool = True, bearer: bool = True) -> Any:
        url = f"/{self.version}/{path.lstrip('/')}" if versioned else f"/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.token}"} if bearer else None
        async with self._lock:  # Conversations API allows 2 calls/second per account
            wait = self._last_call + self.min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                response = await self._http.request(method, url, params=params, json=json, headers=headers)
            except httpx.TransportError as exc:
                raise GraphError(f"network error talking to Instagram: {exc}", network=True) from exc
            finally:
                self._last_call = time.monotonic()
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code >= 400 or (isinstance(data, dict) and "error" in data):
            raise GraphError.from_response(response.status_code, data, response.text)
        return data

    # --- account --------------------------------------------------------------------
    async def assigned_accounts(self) -> list[dict]:
        """Unified Login: the Instagram accounts the configuration gave this token access to."""
        data = await self._request("GET", "me/assigned_instagram_accounts",
                                   params={"fields": "id,username,name"})
        return [a for a in (data.get("data") or []) if isinstance(a, dict) and a.get("id")]

    async def me(self) -> dict:
        """user_id, username, name and (Instagram Login only) account_type of the account."""
        if not self.unified:
            return await self._request("GET", "me", params={
                "fields": "user_id,username,name,account_type,profile_picture_url"})
        if self.ig_id == "me":
            accounts = await self.assigned_accounts()
            if not accounts:
                raise GraphError("this token has no Instagram account - add your account as an asset "
                                 "in the app's Unified login configuration, then generate the token again")
            self.ig_id = str(accounts[0]["id"])
        info = await self._request("GET", self.ig_id, params={"fields": "id,username,name,profile_picture_url"})
        info["user_id"] = str(info.get("id") or self.ig_id)
        return info

    async def stats(self) -> dict:
        return await self._request("GET", self.ig_id if self.unified else "me", params={
            "fields": "followers_count,follows_count,media_count"})

    async def refresh_token(self) -> tuple[str, int]:
        if self.unified:
            raise GraphError("Unified login tokens are renewed in the Meta App Dashboard, not through the API")
        data = await self._request("GET", "refresh_access_token", versioned=False, bearer=False,
                                   params={"grant_type": "ig_refresh_token", "access_token": self.token})
        return data["access_token"], int(data.get("expires_in") or 0)

    # --- conversations ------------------------------------------------------------------
    async def conversations(self, limit: int = 25, after: str | None = None) -> tuple[list[dict], str | None]:
        params = {"platform": "instagram", "fields": "id,updated_time", "limit": str(limit)}
        if after:
            params["after"] = after
        data = await self._request("GET", f"{self.ig_id}/conversations", params=params)
        paging = data.get("paging") or {}
        cursor = (paging.get("cursors") or {}).get("after") if paging.get("next") else None
        return list(data.get("data") or []), cursor

    async def conversation_messages(self, conversation_id: str) -> list[dict]:
        """Message ids + created_time, newest first."""
        data = await self._request("GET", conversation_id, params={"fields": "messages"})
        return list(((data.get("messages") or {}).get("data")) or [])

    async def message(self, message_id: str) -> dict:
        if self.extended_message_fields:
            try:
                return await self._request("GET", message_id, params={"fields": MESSAGE_FIELDS_EXTENDED})
            except GraphError as exc:
                if exc.code != 100 or "field" not in exc.message.lower():
                    raise
                self.extended_message_fields = False  # this API version doesn't know some fields
        return await self._request("GET", message_id, params={"fields": MESSAGE_FIELDS_BASIC})

    async def send_text(self, recipient_id: str, text: str, *, human_agent: bool = False) -> str:
        body: dict[str, Any] = {"recipient": {"id": recipient_id}, "message": {"text": text}}
        if human_agent:
            body["messaging_type"] = "MESSAGE_TAG"
            body["tag"] = "HUMAN_AGENT"
        data = await self._request("POST", f"{self.ig_id}/messages", json=body)
        return str(data.get("message_id") or "")

    # --- publishing -----------------------------------------------------------------------
    async def create_container(self, params: dict[str, Any]) -> str:
        data = await self._request("POST", f"{self.ig_id}/media", json=params)
        return str(data["id"])

    async def container_status(self, container_id: str) -> tuple[str, str]:
        data = await self._request("GET", container_id, params={"fields": "status_code,status"})
        return str(data.get("status_code") or ""), str(data.get("status") or "")

    async def publish(self, creation_id: str) -> str:
        data = await self._request("POST", f"{self.ig_id}/media_publish", json={"creation_id": creation_id})
        return str(data["id"])

    async def media(self, media_id: str) -> dict:
        return await self._request("GET", media_id, params={
            "fields": "id,permalink,media_type,media_product_type,timestamp"})

    async def recent_media(self, limit: int = 5) -> list[dict]:
        data = await self._request("GET", f"{self.ig_id}/media", params={
            "fields": "id,caption,permalink,timestamp", "limit": str(limit)})
        return list(data.get("data") or [])

    async def publishing_limit(self) -> tuple[int, int]:
        data = await self._request("GET", f"{self.ig_id}/content_publishing_limit",
                                   params={"fields": "quota_usage,config"})
        entry = (data.get("data") or [{}])[0]
        total = int((entry.get("config") or {}).get("quota_total") or 50)
        return int(entry.get("quota_usage") or 0), total
