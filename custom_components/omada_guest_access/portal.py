"""Dedicated, controller-context-bound guest portal listener."""

from __future__ import annotations

import logging
import re
import secrets
from collections import defaultdict, deque
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from ipaddress import ip_address, ip_network
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ALLOWED_NETWORKS,
    CONF_PENDING_TIMEOUT,
    CONF_PORTAL_URL,
    CONF_ROOT_PAGE_HTML,
    CONF_SITE,
    CONF_TRUSTED_PROXIES,
    DEFAULT_PENDING_TIMEOUT_MINUTES,
    PORTAL_MAX_SESSIONS,
    PORTAL_RATE_LIMIT,
    PORTAL_RATE_WINDOW_SECONDS,
    PORTAL_SESSION_TTL_SECONDS,
)
from .coordinator import OmadaGuestAccessCoordinator
from .omada_client import PortalContext
from .portal_messages import portal_messages
from .portal_render import PortalTemplateError, _page

_LOGGER = logging.getLogger(__name__)

_SESSION_COOKIE = "omada_guest_portal"
_BROWSER_KEY_MAX_AGE = 400 * 24 * 60 * 60

_MAC = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")


class GuestPortal:
    """Serve short-lived connection sessions and persistent browser credentials."""

    def __init__(self, hass: HomeAssistant, coordinator: OmadaGuestAccessCoordinator, port: int) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.port = port
        self._browser_cookie = f"omada_guest_identity_{coordinator.entry.entry_id}"
        self._runner: web.AppRunner | None = None
        self._sessions: dict[str, dict[str, Any]] = {}
        self._attempts: defaultdict[str, deque] = defaultdict(deque)
        self._trusted = parse_networks(coordinator.config.get(CONF_TRUSTED_PROXIES, ""))
        self._allowed = parse_networks(coordinator.config.get(CONF_ALLOWED_NETWORKS, ""))

    @property
    def running(self) -> bool:
        return self._runner is not None

    def create_app(self) -> web.Application:
        app = web.Application(client_max_size=8 * 1024, middlewares=[self._security_headers])
        app.router.add_get("/", self._index)
        app.router.add_post("/api/request", self._create_request)
        app.router.add_get("/api/request/{request_id}", self._request_status)
        return app

    @web.middleware
    async def _security_headers(self, request: web.Request, handler) -> web.StreamResponse:
        headers = {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
        try:
            response = await handler(request)
        except web.HTTPException as err:
            # Keep diagnostics server-side, including context/proxy/validation
            # failures. Never return exception text to the guest, even via API.
            _LOGGER.debug("Guest portal HTTP %s: %s", err.status, err.text)
            response = web.Response(
                status=err.status,
                text=portal_messages(self.coordinator.config)["portal_error_message"],
                content_type="text/plain",
                headers={key: value for key, value in err.headers.items() if key.lower() in {"retry-after", "allow"}},
            )
        except Exception:
            _LOGGER.exception("Unexpected guest portal failure")
            response = web.Response(
                status=500,
                text=portal_messages(self.coordinator.config)["portal_error_message"],
                content_type="text/plain",
            )
        response.headers.update(headers)
        return response

    async def async_start(self) -> None:
        """Start the listener after the controller connection has been verified."""
        app = self.create_app()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        try:
            await web.TCPSite(self._runner, host="0.0.0.0", port=self.port).start()
        except BaseException:
            await self._runner.cleanup()
            self._runner = None
            raise

    async def async_stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        self._sessions.clear()
        self._attempts.clear()

    async def _index(self, request: web.Request) -> web.Response:
        self._expire_sessions()
        ip = self._client_ip(request)
        session_id = request.cookies.get(_SESSION_COOKIE, "")
        session = self._sessions.get(session_id)
        if session is not None and session["ip"] != ip:
            session = None
        # Serve admin HTML literally, without backend data or a guest session.
        root_html = self.coordinator.config.get(CONF_ROOT_PAGE_HTML, "")
        if not request.query and session is None and root_html.strip():
            return web.Response(text=root_html, content_type="text/html")
        # A cookie can recover a clean URL, but must never bypass validation of
        # a supplied redirect or carry a request to a different device/context.
        context = (
            _portal_context_from_query(request.query, self.coordinator.config[CONF_SITE])
            if request.query or session is None
            else session["context"]
        )
        if session is not None and (
            replace(session["context"], redirect_url=None) != replace(context, redirect_url=None)
            or (not session["request_id"] and session["terms_version"] != self.coordinator.terms_version)
        ):
            session = None
        if session is None:
            if not self._allow(request):
                raise web.HTTPTooManyRequests(
                    text="Too many portal attempts. Please wait and try again.",
                    headers={"Retry-After": str(PORTAL_RATE_WINDOW_SECONDS)},
                )
            if len(self._sessions) >= PORTAL_MAX_SESSIONS:
                raise web.HTTPServiceUnavailable(text="Portal is busy. Please try again later.")
            session_id = uuid4().hex
            session = self._sessions[session_id] = {
                "context": context,
                "terms_version": self.coordinator.terms_version,
                "ip": ip,
                "expires_at": dt_util.utcnow()
                + timedelta(
                    seconds=max(
                        PORTAL_SESSION_TTL_SECONDS,
                        (self.coordinator.config.get(CONF_PENDING_TIMEOUT, DEFAULT_PENDING_TIMEOUT_MINUTES) + 5) * 60,
                    )
                ),
                "request_id": None,
            }
            self.coordinator.portal_connected(context, ip)
        current_item = self.coordinator.requests.get(session["request_id"], {})
        if current_item and (
            current_item.get("client_mac") != context.client_mac or current_item.get("browser_restore_pending")
        ):
            session["request_id"] = None
        if session["request_id"] is None:
            try:
                restored = await self.coordinator.async_resume_browser(
                    request.cookies.get(self._browser_cookie, ""), context
                )
            except ValueError as err:
                raise web.HTTPServiceUnavailable(text=str(err)) from err
            if restored is not None:
                session["request_id"] = restored["request_id"]
        request_id = session["request_id"]
        item = self.coordinator.requests.get(request_id) if request_id else None
        if item is None:
            session["request_id"] = None
        elif item["status"] == "revoked":
            # Cancellation ends the old authorization.  A device which is
            # redirected to the portal again needs a new request, rather than
            # being permanently tied to the cancelled request by its portal
            # session cookie.
            session["request_id"] = None
        try:
            page = await self.hass.async_add_executor_job(
                _page, session_id, self.coordinator.config, session["request_id"]
            )
        except PortalTemplateError:
            _LOGGER.exception("Unable to render guest portal template")
            raise web.HTTPServiceUnavailable(text="Portal template is invalid. Please contact your host.") from None
        response = web.Response(
            text=page,
            content_type="text/html",
            headers={
                "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{session_id}'; "
                "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
            },
        )
        public_url = self.coordinator.config.get(CONF_PORTAL_URL) or str(request.url)
        response.set_cookie(
            _SESSION_COOKIE,
            session_id,
            max_age=max(1, int((session["expires_at"] - dt_util.utcnow()).total_seconds())),
            httponly=True,
            secure=urlsplit(public_url).scheme == "https",
            samesite="Lax",
            path="/",
        )
        if request.cookies.get(self._browser_cookie) and session["request_id"]:
            item = self.coordinator.requests.get(session["request_id"], {})
            key = request.cookies[self._browser_cookie]
            if item.get("browser_key_hash") == sha256(key.encode()).hexdigest():
                self._set_browser_cookie(response, request, key)
        return response

    def _set_browser_cookie(self, response: web.Response, request: web.Request, key: str) -> None:
        public_url = self.coordinator.config.get(CONF_PORTAL_URL) or str(request.url)
        response.set_cookie(
            self._browser_cookie, key, max_age=_BROWSER_KEY_MAX_AGE,
            httponly=True, secure=urlsplit(public_url).scheme == "https", samesite="Lax", path="/",
        )

    async def _create_request(self, request: web.Request) -> web.Response:
        session = self._session_for(request)
        origin = request.headers.get("Origin")
        public_url = self.coordinator.config.get(CONF_PORTAL_URL) or f"{request.scheme}://{request.host}"
        public = urlsplit(public_url)
        if origin and origin != f"{public.scheme}://{public.netloc}":
            raise web.HTTPForbidden(text="Invalid portal origin")
        await self.coordinator.async_expire_requests()
        if session["request_id"]:
            item = self.coordinator.requests.get(session["request_id"])
            if item is not None:
                return web.json_response(_public_request(item, session["context"]))
        try:
            body: dict[str, Any] = await request.json()
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Expected JSON body") from None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="Expected a JSON object")
        name, note = body.get("guest_name", ""), body.get("note", "")
        if not isinstance(name, str) or not isinstance(note, str):
            raise web.HTTPBadRequest(text="Name and note must be text")
        name, note = name.strip(), note.strip()
        if not 1 <= len(name) <= 120 or len(note) > 500:
            raise web.HTTPBadRequest(
                text="A name of up to 120 characters and an optional 500-character note are required"
            )
        key = secrets.token_hex(32)
        digest = sha256(key.encode()).hexdigest()
        try:
            result = await self.coordinator.async_create_request(
                name,
                session["context"],
                note,
                terms_accepted=body.get("terms_accepted") is True,
                terms_version=session["terms_version"],
                browser_key_hash=digest,
            )
        except ValueError as err:
            raise web.HTTPConflict(text=str(err)) from err
        session["request_id"] = result["request_id"]
        response = web.json_response(_public_request(result, session["context"]), status=201)
        # A duplicate MAC is not proof of ownership: never issue a credential
        # for a pre-existing request to a different browser.
        if result.get("browser_key_hash") == digest:
            self._set_browser_cookie(response, request, key)
        return response

    async def _request_status(self, request: web.Request) -> web.Response:
        session = self._session_for(request)
        if session["request_id"] != request.match_info["request_id"]:
            raise web.HTTPNotFound()
        await self.coordinator.async_expire_requests()
        item = self.coordinator.requests.get(request.match_info["request_id"])
        if item is None:
            raise web.HTTPNotFound()
        return web.json_response(_public_request(item, session["context"]))

    def _session_for(self, request: web.Request) -> dict[str, Any]:
        self._expire_sessions()
        token = request.headers.get("X-Portal-Token", "")
        session = self._sessions.get(token)
        if session is None or session["ip"] != self._client_ip(request):
            raise web.HTTPUnauthorized(text="Portal session has expired. Please reconnect to Guest Wi-Fi.")
        return session

    def _allow(self, request: web.Request) -> bool:
        now = dt_util.utcnow()
        ip = self._client_ip(request)
        if ip not in self._attempts and len(self._attempts) >= PORTAL_MAX_SESSIONS * 2:
            return False
        attempts = self._attempts[ip]
        cutoff = now - timedelta(seconds=PORTAL_RATE_WINDOW_SECONDS)
        while attempts and attempts[0] < cutoff:
            attempts.popleft()
        if len(attempts) >= PORTAL_RATE_LIMIT:
            return False
        attempts.append(now)
        return True

    def _client_ip(self, request: web.Request) -> str:
        """Walk a trusted proxy chain from the socket peer toward the client."""
        try:
            peer = ip_address(request.remote or "")
            forwarded = request.headers.get("X-Forwarded-For")
            if forwarded:
                if not any(peer in net for net in self._trusted):
                    raise web.HTTPBadRequest(text="Forwarding headers from an untrusted proxy")
                chain = [ip_address(value.strip()) for value in forwarded.split(",")]
                if len(chain) > 20:
                    raise ValueError("Proxy chain too long")
                for address in reversed(chain):
                    if not any(peer in net for net in self._trusted):
                        break
                    peer = address
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid client address") from None
        if self._allowed and not any(peer in net for net in self._allowed):
            raise web.HTTPForbidden(text="Connect to the guest network to use this portal")
        return str(peer)

    def _expire_sessions(self) -> None:
        now = dt_util.utcnow()
        for token, session in list(self._sessions.items()):
            if session["expires_at"] <= now:
                del self._sessions[token]
        cutoff = now - timedelta(seconds=PORTAL_RATE_WINDOW_SECONDS)
        for ip, attempts in list(self._attempts.items()):
            while attempts and attempts[0] < cutoff:
                attempts.popleft()
            if not attempts:
                del self._attempts[ip]


def _portal_context_from_query(query: Any, expected_site: str) -> PortalContext:
    """Validate and normalize the context Omada injects into its redirect URL."""
    client_mac = str(query.get("clientMac", "")).upper().replace("-", ":")
    site = str(query.get("site", ""))
    ap_mac = _mac_or_none(query.get("apMac"))
    gateway_mac = _mac_or_none(query.get("gatewayMac"))
    if not _MAC.fullmatch(client_mac) or not site or site != expected_site or bool(ap_mac) == bool(gateway_mac):
        raise web.HTTPBadRequest(text="Missing or invalid Omada portal redirect context")
    if ap_mac and (not query.get("ssidName") or query.get("radioId") is None):
        raise web.HTTPBadRequest(text="Incomplete Omada wireless portal context")
    if gateway_mac and query.get("vid") is None:
        raise web.HTTPBadRequest(text="Incomplete Omada gateway portal context")
    return PortalContext(
        client_mac=client_mac,
        site=site,
        ap_mac=ap_mac,
        gateway_mac=gateway_mac,
        ssid_name=str(query.get("ssidName")) if query.get("ssidName") else None,
        radio_id=str(query.get("radioId")) if query.get("radioId") is not None else None,
        vlan_id=str(query.get("vid")) if query.get("vid") is not None else None,
        client_ip=_ip_or_none(query.get("clientIp")),
        redirect_url=_safe_redirect_url(query.get("redirectUrl")),
    )


def _mac_or_none(value: Any) -> str | None:
    normalized = str(value or "").upper().replace("-", ":")
    return normalized if _MAC.fullmatch(normalized) else None


def _ip_or_none(value: Any) -> str | None:
    try:
        return str(ip_address(str(value))) if value else None
    except ValueError:
        return None


def _safe_redirect_url(value: Any) -> str | None:
    text = str(value or "")
    if len(text) > 2048 or any(ord(char) < 32 for char in text) or "\\" in text:
        return None
    try:
        parsed = urlsplit(text)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
            _ = parsed.port
            return text
    except ValueError:
        pass
    return None


def _public_request(item: dict[str, Any], context: PortalContext) -> dict[str, Any]:
    result = {
        key: value.isoformat() if hasattr(value := item.get(key), "isoformat") else value
        for key in ("request_id", "status", "expires_at", "access_expires_at")
    }
    if item["status"] == "approved":
        result["redirect_url"] = context.redirect_url
    return result


def parse_networks(value: str) -> list:
    """Parse comma-separated IP addresses/CIDRs shared with the options flow."""
    return [ip_network(part.strip(), strict=False) for part in value.split(",") if part.strip()]
