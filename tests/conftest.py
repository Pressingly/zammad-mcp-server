from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from zammad_mcp.config import Settings

Handler = Callable[[httpx.Request], httpx.Response]

AGENT_ME = {
    "id": 7,
    "login": "agent@example.com",
    "firstname": "Ada",
    "lastname": "Agent",
    "email": "agent@example.com",
    "roles": ["Agent"],
    "role_ids": [2],
    "organization": "Example",
    "active": True,
    "preferences": {"locale": "en-us"},
}
CUSTOMER_ME = {**AGENT_ME, "id": 9, "login": "cara@example.com", "roles": ["Customer"], "role_ids": [3]}
ROLES = {
    2: {"id": 2, "name": "Agent", "permissions": ["ticket.agent", "user_preferences"]},
    3: {"id": 3, "name": "Customer", "permissions": ["ticket.customer", "user_preferences"]},
}


@pytest.fixture
def settings() -> Settings:
    return Settings(zammad_url="https://zammad.test", http_token="secret-token")


@pytest.fixture
def shared_settings(settings) -> Settings:
    """HTTP settings that opt in to serving ``/mcp`` with the static token."""
    return dataclasses.replace(settings, http_shared_token_route=True)


@pytest.fixture
def api_key_settings(settings) -> Settings:
    """HTTP settings with no static token: only ``/http/api-key/mcp`` is served."""
    return dataclasses.replace(settings, http_token=None)


class RecordingTransport(httpx.MockTransport):
    def __init__(self, handler: Handler) -> None:
        self.requests: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        super().__init__(record)


@pytest.fixture
def recording_transport() -> Callable[[Handler], RecordingTransport]:
    return RecordingTransport


Route = httpx.Response | Callable[[httpx.Request], httpx.Response] | Any


class FakeZammad(RecordingTransport):
    """A routed fake: ``fake.on("GET", "/tickets/1", json={...})``; unknown routes answer 404."""

    def __init__(self, me: dict[str, Any] | None = None) -> None:
        self.routes: dict[tuple[str, str], Route] = {}
        super().__init__(self._dispatch)
        self.on("GET", "/users/me", json=me or AGENT_ME)
        for role_id, role in ROLES.items():
            self.on("GET", f"/roles/{role_id}", json=role)
        self.on("POST", "/tickets/mass_update", json={"ticket_ids": [4], "assets": {}})

    def customer_access_only(self) -> FakeZammad:
        """Zammad 6.1+ refusing agent change access on every ticket, as for a ticket the caller reaches as customer."""
        return self.on("POST", "/tickets/mass_update", status=422, json={"error": True, "ticket_id": 4})

    def on(self, method: str, path: str, *, json: Any = None, status: int = 200, handler: Handler | None = None):
        self.routes[(method, f"/api/v1{path}")] = handler or httpx.Response(status, json=json)
        return self

    def _dispatch(self, request: httpx.Request) -> httpx.Response:
        route = self.routes.get((request.method, request.url.path))
        if route is None:
            return httpx.Response(404, json={"error": "Not Found"})
        if callable(route):
            return route(request)
        return httpx.Response(route.status_code, content=route.content, headers=route.headers)

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == f"/api/v1{path}"]

    def last_json(self, method: str, path: str) -> Any:
        return json.loads(self.calls(method, path)[-1].content)


def unknown_role_fake() -> FakeZammad:
    """A customer whose role lookup fails, so the server cannot tell their tier."""
    fake = FakeZammad(me=CUSTOMER_ME)
    fake.on("GET", "/roles/3", status=403, json={"error": "Not authorized"})
    return fake


def admin_only_fake() -> FakeZammad:
    fake = FakeZammad(me={**CUSTOMER_ME, "role_ids": [1]})
    fake.on("GET", "/roles/1", json={"id": 1, "name": "Admin", "permissions": ["admin", "report"]})
    return fake


@pytest.fixture
def fake() -> FakeZammad:
    return FakeZammad()


@pytest.fixture
def customer_fake() -> FakeZammad:
    return FakeZammad(me=CUSTOMER_ME)


@pytest.fixture
def restore_loggers() -> Iterator[None]:
    """Put back what ``configure_logging`` changes, so levels and handlers do not leak into later tests."""
    from zammad_mcp.platform import http as platform_http

    names = ("root", *platform_http.LOGGERS, platform_http.AUDIT_LOGGER, *platform_http.PAYLOAD_LOGGERS)
    saved = {name: _logger_state(logging.getLogger(name)) for name in names}
    yield
    for name, (level, handlers, propagate) in saved.items():
        target = logging.getLogger(name)
        target.setLevel(level)
        target.handlers = handlers
        target.propagate = propagate


def _logger_state(target: logging.Logger) -> tuple[int, list[logging.Handler], bool]:
    return target.level, list(target.handlers), target.propagate
