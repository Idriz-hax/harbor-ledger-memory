"""LAN Web UI session boundary coverage."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from harbor_ledger_memory.api.app import create_app
from harbor_ledger_memory.config import (
    ApiSettings,
    FrontendSettings,
    McpSettings,
    NetworkSettings,
    Settings,
)
from harbor_ledger_memory.services.tokens import TokenService
from harbor_ledger_memory.services.ui_session import (
    UI_CSRF_COOKIE,
    UI_SESSION_COOKIE,
    UiSessionCapacityError,
    UiSessionService,
)

_MCP_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "lan-session-test", "version": "1"},
    },
}


_NO_VERIFIER: object = object()


def _app(
    tmp_path: Path,
    *,
    origin: str = "http://hlm.local",
    cidrs: tuple[str, ...] = (),
    api_enabled: bool = False,
    mcp_enabled: bool = True,
    ui_session_service: UiSessionService | None = None,
    password_verifier: str | None | object = _NO_VERIFIER,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    verifier: str | None = (
        PasswordHasher().hash("correct horse")
        if password_verifier is _NO_VERIFIER
        else password_verifier  # type: ignore[assignment]
    )
    settings = Settings(
        vault_path=tmp_path,
        database_url=f"sqlite:///{tmp_path / 'lan.db'}",
        frontend=FrontendSettings(
            enabled=True,
            mode="lan",
            public_origin=origin,
            password_verifier=verifier,
        ),
        network=NetworkSettings(
            enabled=True,
            insecure_http=origin.startswith("http"),
            allowed_cidrs=cidrs,
        ),
        mcp=McpSettings(enabled=mcp_enabled),
        api=ApiSettings(enabled=api_enabled),
    )
    return create_app(settings, ui_origin=origin, ui_session_service=ui_session_service)


def test_lan_login_flags_failures_and_logout_csrf(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, base_url="http://hlm.local") as client:
        assert client.get("/", follow_redirects=False).status_code == 303
        assert client.get("/login").status_code == 200
        assert (
            client.post(
                "/login",
                data={"password": "wrong"},
                headers={"Origin": "http://hlm.local"},
            ).status_code
            == 401
        )
        response = client.post(
            "/login",
            data={"password": "correct horse"},
            headers={"Origin": "http://hlm.local"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        cookies = response.headers.get_list("set-cookie")
        assert any(
            UI_SESSION_COOKIE in value and "HttpOnly" in value for value in cookies
        )
        assert any(
            UI_CSRF_COOKIE in value and "SameSite=strict" in value for value in cookies
        )
        csrf = client.cookies.get(UI_CSRF_COOKIE)
        assert csrf is not None
        assert (
            client.post("/logout", headers={"Origin": "http://hlm.local"}).status_code
            == 403
        )
        assert (
            client.post(
                "/logout",
                headers={"Origin": "http://hlm.local", "X-HLM-CSRF": csrf},
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert client.get("/", follow_redirects=False).status_code == 303


def test_lan_without_verifier_disables_ui_auth(tmp_path: Path) -> None:
    app = _app(tmp_path, password_verifier=None, cidrs=("10.0.0.0/8",))

    async def exercise() -> tuple[httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
        ) as client:
            return await client.get("/"), await client.get("/api/v1/graph/view")

    root, graph = asyncio.run(exercise())
    assert root.status_code == graph.status_code == 200
    assert UI_SESSION_COOKIE not in root.headers.get("set-cookie", "")


def test_passwordless_lan_is_graph_only_without_ui_session(tmp_path: Path) -> None:
    app = _app(tmp_path, password_verifier=None, cidrs=("10.0.0.0/8",))

    async def exercise() -> tuple[httpx.Response, httpx.Response, httpx.Response]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
        ) as client:
            return (
                await client.get("/api/v1/ui-mode"),
                await client.get("/"),
                await client.get("/api/v1/status"),
            )

    mode, root, status = asyncio.run(exercise())
    assert mode.json() == {"public_graph_only": True}
    assert UI_SESSION_COOKIE not in root.headers.get("set-cookie", "")
    assert status.status_code == 401


def test_ui_mode_requires_authentication_outside_public_graph_mode(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path)

    async def exercise() -> tuple[int, int, int, dict[str, object] | None]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://hlm.local"
        ) as client:
            anonymous = await client.get("/api/v1/ui-mode")
            login = await client.post(
                "/login",
                data={"password": "correct horse"},
                headers={"Origin": "http://hlm.local"},
            )
            authenticated = await client.get("/api/v1/ui-mode")
            return (
                anonymous.status_code,
                login.status_code,
                authenticated.status_code,
                authenticated.json(),
            )

    anonymous_status, login_status, authenticated_status, payload = asyncio.run(
        exercise()
    )
    assert anonymous_status == 401
    assert login_status == 303
    assert authenticated_status == 200
    assert payload == {"public_graph_only": False}


def test_passwordless_lan_graph_view_is_anonymous_but_other_api_is_not(
    tmp_path: Path,
) -> None:
    app = _app(tmp_path, password_verifier=None, cidrs=("10.0.0.0/8",))

    async def exercise() -> tuple[int, int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
        ) as client:
            graph = await client.get("/api/v1/graph/view")
            tokens = await client.get("/api/v1/tokens")
            return graph.status_code, tokens.status_code

    graph_status, token_status = asyncio.run(exercise())
    assert graph_status == 200
    assert token_status == 401


def test_passwordless_lan_blocks_health_and_protected_ui_pages(tmp_path: Path) -> None:
    app = _app(tmp_path, password_verifier=None, cidrs=("10.0.0.0/8",))

    async def exercise() -> tuple[list[int], int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
        ) as client:
            pages = [
                await client.get(path, follow_redirects=False)
                for path in ("/status", "/query", "/settings")
            ]
            health = await client.get("/health")
            return [response.status_code for response in pages], health.status_code

    page_statuses, health_status = asyncio.run(exercise())
    assert page_statuses == [401, 401, 401]
    assert health_status == 401


def test_lan_with_empty_verifier_disables_ui_auth_like_absent(
    tmp_path: Path,
) -> None:
    # An empty-string verifier is treated as absent: the verifier itself can
    # never validate it, so the login gate must not lock the UI out.
    app = _app(tmp_path, password_verifier="", cidrs=("10.0.0.0/8",))

    async def exercise() -> tuple[int, int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
        ) as client:
            root = await client.get("/")
            protected = await client.get("/status")
            return root.status_code, protected.status_code

    assert asyncio.run(exercise()) == (200, 401)


def test_passwordless_api_recovers_from_stale_ui_session_cookie(
    tmp_path: Path,
) -> None:
    app = _app(
        tmp_path,
        password_verifier=None,
        api_enabled=True,
        mcp_enabled=False,
        cidrs=("10.0.0.0/8",),
    )

    async def exercise() -> tuple[int, int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
            cookies={UI_SESSION_COOKIE: "stale-session"},
        ) as client:
            graph = await client.get("/api/v1/graph/view")
            protected = await client.get("/api/v1/status")
            return graph.status_code, protected.status_code

    assert asyncio.run(exercise()) == (200, 401)


def test_passwordless_stale_cookie_recovery_fails_closed_at_session_capacity(
    tmp_path: Path,
) -> None:
    service = UiSessionService(max_sessions=1)
    service.new_session()
    app = _app(
        tmp_path,
        password_verifier=None,
        api_enabled=True,
        mcp_enabled=False,
        ui_session_service=service,
        cidrs=("10.0.0.0/8",),
    )

    async def exercise() -> tuple[int, int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
            cookies={UI_SESSION_COOKIE: "stale-session"},
        ) as client:
            graph = await client.get("/api/v1/graph/view")
            protected = await client.get("/api/v1/status")
            return graph.status_code, protected.status_code

    assert asyncio.run(exercise()) == (200, 401)


def test_passwordless_root_fails_closed_at_session_capacity(tmp_path: Path) -> None:
    service = UiSessionService(max_sessions=1)
    service.new_session()
    app = _app(
        tmp_path,
        password_verifier=None,
        mcp_enabled=False,
        ui_session_service=service,
        cidrs=("10.0.0.0/8",),
    )

    async def exercise() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
        ) as client:
            return await client.get("/")

    response = asyncio.run(exercise())
    assert response.status_code == 200
    assert UI_SESSION_COOKIE not in response.headers.get("set-cookie", "")


def test_lan_login_fails_closed_at_session_capacity(tmp_path: Path) -> None:
    service = UiSessionService(max_sessions=1)
    service.new_session()
    app = _app(tmp_path, mcp_enabled=False, ui_session_service=service)

    with TestClient(app, base_url="http://hlm.local") as client:
        response = client.post(
            "/login",
            data={"password": "correct horse"},
            headers={"Origin": "http://hlm.local"},
            follow_redirects=False,
        )

    assert response.status_code == 503


def test_session_creation_prunes_expired_sessions_before_capacity_check() -> None:
    now = [0.0]
    service = UiSessionService(
        max_sessions=1, idle_seconds=5, absolute_seconds=10, clock=lambda: now[0]
    )
    service.new_session()
    now[0] = 6

    assert service.new_session()


def test_session_creation_fails_closed_at_capacity() -> None:
    service = UiSessionService(max_sessions=1)
    service.new_session()

    try:
        service.new_session()
    except UiSessionCapacityError:
        pass
    else:
        raise AssertionError("session creation must fail at capacity")


def test_lan_ui_does_not_accept_the_legacy_session_cookie(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, base_url="http://hlm.local") as client:
        login = client.post(
            "/login",
            data={"password": "correct horse"},
            headers={"Origin": "http://hlm.local"},
            follow_redirects=False,
        )
        session = login.cookies.get(UI_SESSION_COOKIE)
        assert session is not None

        client.cookies.clear()
        client.cookies.set("legacy_ui_session", session)
        assert client.get("/", follow_redirects=False).status_code == 303


def test_lan_source_allowlist_rejects_replayed_cookie(tmp_path: Path) -> None:
    app = _app(tmp_path, cidrs=("10.0.0.0/8",))

    async def exercise() -> tuple[int, int]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("10.1.2.3", 1)),
            base_url="http://hlm.local",
        ) as allowed:
            login = await allowed.post(
                "/login",
                data={"password": "correct horse"},
                headers={"Origin": "http://hlm.local"},
            )
            session = login.cookies.get(UI_SESSION_COOKIE)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.2", 1)),
            base_url="http://hlm.local",
            cookies={UI_SESSION_COOKIE: session or ""},
        ) as denied:
            response = await denied.get("/")
            return login.status_code, response.status_code

    assert asyncio.run(exercise()) == (303, 403)


def test_lan_source_allowlist_protects_health(tmp_path: Path) -> None:
    app = _app(tmp_path, cidrs=("10.0.0.0/8",))

    async def exercise() -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("192.168.1.2", 1)),
            base_url="http://hlm.local",
        ) as client:
            response = await client.get("/health")
            return response.status_code

    assert asyncio.run(exercise()) == 403


def test_lan_login_throttles_repeated_failures(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, base_url="http://hlm.local") as client:
        headers = {"Origin": "http://hlm.local"}
        for _ in range(5):
            assert (
                client.post(
                    "/login", data={"password": "wrong"}, headers=headers
                ).status_code
                == 401
            )
        assert (
            client.post(
                "/login", data={"password": "wrong"}, headers=headers
            ).status_code
            == 429
        )


def test_session_expiry_and_revocation() -> None:
    now = [0.0]
    service = UiSessionService(
        idle_seconds=5, absolute_seconds=10, clock=lambda: now[0]
    )
    session = service.new_session()
    assert service.authenticate(session)
    now[0] = 6
    assert not service.authenticate(session)
    session = service.new_session()
    service.revoke(session)
    assert not service.authenticate(session)


def test_status_request_renews_idle_session_without_extending_absolute_expiry(
    tmp_path: Path,
) -> None:
    now = [0.0]
    service = UiSessionService(
        idle_seconds=5, absolute_seconds=10, clock=lambda: now[0]
    )
    app = _app(tmp_path, ui_session_service=service)

    with TestClient(app, base_url="http://hlm.local") as client:
        assert (
            client.post(
                "/login",
                data={"password": "correct horse"},
                headers={"Origin": "http://hlm.local"},
            ).status_code
            == 200
        )
        now[0] = 4
        assert client.get("/api/v1/status").status_code == 200
        now[0] = 8
        assert client.get("/api/v1/status").status_code == 200
        now[0] = 11
        assert client.get("/api/v1/status").status_code == 401


def test_https_trusted_host_and_hsts_only_https(tmp_path: Path) -> None:
    https_app = _app(tmp_path, origin="https://hlm.local")
    with TestClient(https_app, base_url="https://hlm.local") as client:
        response = client.get("/login")
        assert response.status_code == 200
        assert response.headers["strict-transport-security"]
        assert (
            "Secure"
            in client.post(
                "/login",
                data={"password": "correct horse"},
                headers={"Origin": "https://hlm.local"},
                follow_redirects=False,
            ).headers["set-cookie"]
        )
        assert client.get("/login", headers={"Host": "evil.local"}).status_code == 400

    http_root = tmp_path / "http"
    http_root.mkdir()
    http_app = _app(http_root, origin="http://hlm.local")
    with TestClient(http_app, base_url="http://hlm.local") as client:
        response = client.get("/login")
        assert "strict-transport-security" not in response.headers
        assert client.get("/login", headers={"Host": "evil.local"}).status_code == 400


def test_frontend_disabled_does_not_mint_session(tmp_path: Path) -> None:
    settings = Settings(
        vault_path=tmp_path, database_url=f"sqlite:///{tmp_path / 'x.db'}"
    )
    app = create_app(settings)
    with TestClient(app) as client:
        response = client.get("/")
        assert "set-cookie" not in response.headers


def test_api_and_mcp_enablement_are_independent(tmp_path: Path) -> None:
    disabled = _app(tmp_path, api_enabled=False, mcp_enabled=False)
    with TestClient(disabled, base_url="http://hlm.local") as client:
        assert (
            client.post(
                "/login",
                data={"password": "correct horse"},
                headers={"Origin": "http://hlm.local"},
            ).status_code
            == 200
        )
        assert client.get("/api/v1/settings").status_code == 200
        assert client.get("/mcp").status_code == 404
        token = disabled.state.token_service.create("integration").plaintext
        response = client.get(
            "/api/v1/status", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 403
        assert response.json() == {
            "detail": "REST API disabled",
            "api_enabled": False,
        }

    enabled = _app(tmp_path / "enabled", api_enabled=True, mcp_enabled=True)
    with TestClient(enabled, base_url="http://hlm.local") as client:
        token = (
            TokenService(f"sqlite:///{tmp_path / 'enabled' / 'lan.db'}")
            .create("integration")
            .plaintext
        )
        assert (
            client.get(
                "/api/v1/status", headers={"Authorization": f"Bearer {token}"}
            ).status_code
            == 200
        )


def test_legacy_query_form_obeys_api_gate_and_lan_session(tmp_path: Path) -> None:
    app = _app(tmp_path, api_enabled=False, mcp_enabled=False)
    token = app.state.token_service.create("form-integration").plaintext
    with TestClient(app, base_url="http://hlm.local") as client:
        assert client.get("/query", follow_redirects=False).status_code == 303
        assert (
            client.post(
                "/query",
                data={"q": "memory", "token": token},
                follow_redirects=False,
            ).status_code
            == 303
        )
        login = client.post(
            "/login",
            data={"password": "correct horse"},
            headers={"Origin": "http://hlm.local"},
        )
        assert login.status_code == 200
        csrf = client.cookies.get(UI_CSRF_COOKIE)
        assert csrf is not None
        disabled = client.post(
            "/query",
            data={"q": "memory", "token": token},
            headers={
                "Origin": "http://hlm.local",
                "X-HLM-CSRF": csrf,
            },
            follow_redirects=False,
        )
        assert disabled.status_code == 403
        assert disabled.json() == {
            "detail": "REST API disabled",
            "api_enabled": False,
        }


def test_lan_activity_stream_stops_after_session_revocation(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, base_url="http://hlm.local") as client:
        assert (
            client.post(
                "/login",
                data={"password": "correct horse"},
                headers={"Origin": "http://hlm.local"},
            ).status_code
            == 200
        )
        session = client.cookies.get(UI_SESSION_COOKIE)
        assert session
        activity = app.state.activity_service
        event = activity.record("query", {"query": "still-private"})

        async def revoked_stream(**_: object) -> AsyncGenerator[str, None]:
            app.state.ui_session_service.revoke(session)
            yield activity.sse_message(event)

        activity.stream = revoked_stream
        with client.stream("GET", "/api/v1/activity/stream") as response:
            assert response.status_code == 200
            response.read()
            assert response.text == ""


def test_valid_lan_activity_session_still_streams(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, base_url="http://hlm.local") as client:
        assert (
            client.post(
                "/login",
                data={"password": "correct horse"},
                headers={"Origin": "http://hlm.local"},
            ).status_code
            == 200
        )
        activity = app.state.activity_service
        event = activity.record("query", {"query": "visible"})

        async def valid_stream(**_: object) -> AsyncGenerator[str, None]:
            yield activity.sse_message(event)

        activity.stream = valid_stream
        with client.stream("GET", "/api/v1/activity/stream") as response:
            assert response.status_code == 200
            response.read()
            assert "visible" in response.text


def test_lan_ui_cookie_cannot_authenticate_mcp(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app, base_url="http://hlm.local") as client:
        response = client.post(
            "/login",
            data={"password": "correct horse"},
            headers={"Origin": "http://hlm.local"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert client.cookies.get(UI_SESSION_COOKIE)
        mcp_response = client.post(
            "/mcp/",
            json=_MCP_INITIALIZE,
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
            },
        )
        assert mcp_response.status_code == 401
