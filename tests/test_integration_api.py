"""Opening with a caller's session, token handling, WebSocket and error pages."""

import asyncio
import json
import logging
import ssl
from collections.abc import AsyncIterator
from collections.abc import Callable
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import patch

import pytest
from aiohttp import ClientSession
from aiohttp import WSMsgType
from aiohttp import WSServerHandshakeError
from aiohttp import web
from aiohttp.test_utils import TestServer

from freebox_api import Freepybox
from freebox_api.access import Access
from freebox_api.exceptions import AppTokenMissingError
from freebox_api.exceptions import AuthorizationError
from freebox_api.exceptions import HttpRequestError
from freebox_api.exceptions import NotOpenError

APP_DESC = {
    "app_id": "test",
    "app_name": "Test",
    "app_version": "1.0",
    "device_name": "host",
}


class FakeBox:
    """A Freebox API answering on plain HTTP, recording what it receives."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.ws_refusals = 0  # handshakes to refuse with 403
        self.ws_headers: list[str | None] = []
        app = web.Application()
        app.router.add_get("/api/v6/login", self._challenge)
        app.router.add_post("/api/v6/login/session/", self._session)
        app.router.add_post("/api/v6/login/logout", self._ok)
        app.router.add_put("/api/v6/downloads/throttling", self._ok)
        app.router.add_get("/api/v6/error_page", self._error_page)
        app.router.add_get("/api/v6/file", self._file)
        app.router.add_get("/api/v6/ws/event", self._ws)
        self.server = TestServer(app)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.port}/api/v6/"

    async def _record(self, request: web.Request) -> None:
        body = await request.text()
        self.requests.append(
            (request.method, request.path, json.loads(body) if body else None)
        )

    async def _challenge(self, request: web.Request) -> web.Response:
        return web.json_response({"success": True, "result": {"challenge": "c"}})

    async def _session(self, request: web.Request) -> web.Response:
        result = {"session_token": "session", "permissions": {"home": True}}
        return web.json_response({"success": True, "result": result})

    async def _ok(self, request: web.Request) -> web.Response:
        await self._record(request)
        return web.json_response({"success": True, "result": {}})

    async def _error_page(self, request: web.Request) -> web.Response:
        return web.Response(status=502, text="<html>Bad Gateway</html>")

    async def _file(self, request: web.Request) -> web.Response:
        return web.Response(text="file content")

    async def _ws(self, request: web.Request) -> web.StreamResponse:
        self.ws_headers.append(request.headers.get("X-Fbx-App-Auth"))
        if self.ws_refusals:
            self.ws_refusals -= 1
            return web.Response(status=403)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"action": "register", "success": True})
        await ws.close()
        return ws


@asynccontextmanager
async def fake_box() -> AsyncIterator[tuple[FakeBox, ClientSession]]:
    box = FakeBox()
    await box.server.start_server()
    try:
        async with ClientSession() as session:
            yield box, session
    finally:
        await box.server.close()


def run(test: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(test())


def write_token(path: Path, **desc: str) -> None:
    path.write_text(
        json.dumps({**APP_DESC, **desc, "app_token": "token", "track_id": 1})
    )


def freebox(token_file: Path) -> Freepybox:
    return Freepybox(app_desc=APP_DESC, token_file=token_file, api_version="v6")


async def open_on(fbx: Freepybox, box: FakeBox, session: ClientSession) -> None:
    """Open on the fake box: plain HTTP instead of HTTPS."""
    with patch.object(fbx, "_get_base_url", return_value=box.base_url):
        await fbx.open("127.0.0.1", "0", session=session, request_token=False)


def test_own_session_kept_open(tmp_path: Path) -> None:
    """A caller's session is used, and left open by close()."""
    write_token(tmp_path / "token")

    async def test() -> None:
        async with fake_box() as (box, session):
            fbx = freebox(tmp_path / "token")
            await open_on(fbx, box, session)
            await fbx.close()
            assert ("POST", "/api/v6/login/logout", None) in box.requests
            assert not session.closed

    run(test)


def test_own_session_created_and_closed(tmp_path: Path) -> None:
    """Without a session, open() creates one, and close() closes it."""
    write_token(tmp_path / "token")

    async def test() -> None:
        fbx = freebox(tmp_path / "token")
        await fbx.open("127.0.0.1", "0", request_token=False)
        session = fbx._session
        with patch.object(fbx._access, "post", AsyncMock()):
            await fbx.close()
        assert session.closed

    run(test)


def test_token_kept_across_app_versions(tmp_path: Path) -> None:
    """The box binds a token to app_id: a new version or device keeps it."""
    write_token(tmp_path / "token", app_version="0.9", device_name="old")

    async def test() -> None:
        async with fake_box() as (box, session):
            fbx = freebox(tmp_path / "token")
            await open_on(fbx, box, session)
            assert fbx._access.app_token == "token"

    run(test)


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{truncated",
        '{"app_id": "test"}',
        json.dumps({**APP_DESC, "app_id": "other", "app_token": "t", "track_id": 1}),
    ],
    ids=["missing", "corrupt", "incomplete", "other_app"],
)
def test_no_usable_token(tmp_path: Path, content: str | None) -> None:
    """No usable token and requesting one not allowed: AppTokenMissingError."""
    token_file = tmp_path / "token"
    if content is not None:
        token_file.write_text(content)

    async def test() -> None:
        async with fake_box() as (box, session):
            with pytest.raises(AppTokenMissingError):
                await open_on(freebox(token_file), box, session)
            assert not box.requests  # nothing asked to the box

    run(test)


def test_token_request_waits_for_the_user(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A requested token is logged (not printed) while pending, then saved."""
    token_file = tmp_path / "token"

    async def test() -> None:
        fbx = freebox(token_file)
        fbx._session = AsyncMock()
        with (
            patch.object(fbx, "_get_app_token", AsyncMock(return_value=("new", 7))),
            patch.object(
                fbx,
                "_get_authorization_status",
                AsyncMock(side_effect=["pending", "pending", "granted"]),
            ),
            patch("freebox_api.aiofreepybox.asyncio.sleep", AsyncMock()),
        ):
            access = await fbx._get_freebox_access(
                "box", "443", "v6", token_file, APP_DESC
            )
        assert access.app_token == "new"

    with caplog.at_level(logging.WARNING):
        run(test)
    assert (
        caplog.messages.count("Please confirm the authentication on the freebox") == 1
    )
    assert json.loads(token_file.read_text())["app_token"] == "new"


def test_token_request_denied(tmp_path: Path) -> None:
    """A denied request raises AuthorizationError."""

    async def test() -> None:
        fbx = freebox(tmp_path / "token")
        with (
            patch.object(fbx, "_get_app_token", AsyncMock(return_value=("new", 7))),
            patch.object(
                fbx, "_get_authorization_status", AsyncMock(return_value="denied")
            ),
            pytest.raises(AuthorizationError),
        ):
            await fbx._get_freebox_access("box", "443", "v6", tmp_path / "t", APP_DESC)

    run(test)


def test_ws_connect(tmp_path: Path) -> None:
    """An authenticated WebSocket, the session token renewed after a 403."""
    write_token(tmp_path / "token")

    async def test() -> None:
        async with fake_box() as (box, session):
            fbx = freebox(tmp_path / "token")
            with pytest.raises(NotOpenError):
                await fbx.ws_connect()
            await open_on(fbx, box, session)
            fbx._access.session_token = "expired"
            box.ws_refusals = 1
            async with await fbx.ws_connect(heartbeat=30) as ws:
                msg = await ws.receive()
                assert msg.type is WSMsgType.TEXT
                assert json.loads(msg.data)["success"] is True
            assert box.ws_headers == ["expired", "session"]

    run(test)


def test_ws_connect_other_errors(tmp_path: Path) -> None:
    """A handshake refused for another reason is raised at once."""

    async def test() -> None:
        async with fake_box() as (box, session):
            access = Access(session, box.base_url, "token", "test", 10)
            with pytest.raises(WSServerHandshakeError) as err:
                await access.ws_connect("missing")
            assert err.value.status == web.HTTPNotFound.status_code
            assert access.session_token == "session"  # opened first

    run(test)


def test_error_page_raises(tmp_path: Path) -> None:
    """A non-JSON error answer raises; a non-JSON file is still returned."""

    async def test() -> None:
        async with fake_box() as (box, session):
            access = Access(session, box.base_url, "token", "test", 10)
            with pytest.raises(HttpRequestError, match="HTTP 502"):
                await access.get("error_page")
            response = await access.get("file")
            assert await response.text() == "file content"

    run(test)


def test_download_throttling(tmp_path: Path) -> None:
    """The download speed mode is sent to downloads/throttling."""
    write_token(tmp_path / "token")

    async def test() -> None:
        async with fake_box() as (box, session):
            fbx = freebox(tmp_path / "token")
            await open_on(fbx, box, session)
            await fbx.download.set_download_throttling("slow")
            assert (
                "PUT",
                "/api/v6/downloads/throttling",
                {"throttling": "slow"},
            ) in box.requests

    run(test)


def test_create_ssl_context() -> None:
    """Public SSL context, private name kept for compatibility."""
    ctx = Freepybox.create_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert not ctx.verify_flags & ssl.VERIFY_X509_STRICT
    assert Freepybox._create_ssl_context is Freepybox.create_ssl_context
