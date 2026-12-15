"""Access and Freepybox against a fake box: login, errors, token request."""

import asyncio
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
from aiohttp import web
from aiohttp.test_utils import TestServer

from freebox_api import Freepybox
from freebox_api.access import Access
from freebox_api.exceptions import AuthorizationError
from freebox_api.exceptions import HttpRequestError
from freebox_api.exceptions import InsufficientPermissionsError
from freebox_api.exceptions import InvalidTokenError
from freebox_api.exceptions import NotOpenError

OK: dict[str, Any] = {"success": True, "result": {"done": True}}


class Box:
    """Answers each path with its queued JSON answers (the last one repeats)."""

    def __init__(self) -> None:
        self.answers: dict[str, list[dict[str, Any]]] = {
            "login": [{"success": True, "result": {"challenge": "c"}}],
            "login/session/": [
                {
                    "success": True,
                    "result": {"session_token": "s", "permissions": {"home": True}},
                }
            ],
        }
        self.received: list[tuple[str, str, str]] = []
        app = web.Application()
        app.router.add_route("*", "/api/v6/{path:.*}", self._answer)
        self.server = TestServer(app)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.port}/api/v6/"

    async def _answer(self, request: web.Request) -> web.Response:
        path = request.match_info["path"]
        self.received.append((request.method, path, await request.text()))
        queue = self.answers.get(path, [OK])
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        return web.json_response(answer)


@asynccontextmanager
async def box_and_access() -> AsyncIterator[tuple[Box, Access]]:
    box = Box()
    await box.server.start_server()
    try:
        async with ClientSession() as session:
            yield box, Access(session, box.base_url, "token", "test", 10)
    finally:
        await box.server.close()


def run(test: Callable[[], Coroutine[Any, Any, None]]) -> None:
    asyncio.run(test())


def failure(error_code: str) -> dict[str, Any]:
    return {"success": False, "error_code": error_code, "msg": error_code}


@pytest.mark.parametrize("failing", ["login", "login/session/"])
def test_login_refused(failing: str) -> None:
    """A refused challenge or session raises AuthorizationError."""

    async def test() -> None:
        async with box_and_access() as (box, access):
            box.answers[failing] = [failure("denied_from_external_ip")]
            with pytest.raises(AuthorizationError):
                await access.get("system/")

    run(test)


def test_expired_session_renewed() -> None:
    """auth_required: the session is opened again and the request retried."""

    async def test() -> None:
        async with box_and_access() as (box, access):
            box.answers["system/"] = [failure("auth_required"), OK]
            assert await access.get("system/") == {"done": True}
            logins = [p for _, p, _ in box.received if p == "login/session/"]
            assert logins == ["login/session/", "login/session/"]

    run(test)


@pytest.mark.parametrize(
    ("error_code", "error"),
    [
        ("insufficient_rights", InsufficientPermissionsError),
        ("internal_error", HttpRequestError),
    ],
)
def test_request_refused(error_code: str, error: type[Exception]) -> None:
    async def test() -> None:
        async with box_and_access() as (box, access):
            box.answers["system/"] = [failure(error_code)]
            with pytest.raises(error, match=error_code):
                await access.get("system/")

    run(test)


def test_verbs_send_payloads() -> None:
    """post, put and delete send their payload as JSON."""

    async def test() -> None:
        async with box_and_access() as (box, access):
            await access.post("a", {"x": 1})
            await access.put("b", {"y": 2})
            await access.delete("c", {"z": 3})
            await access.delete("d")
            assert box.received[-4:] == [
                ("POST", "a", '{"x": 1}'),
                ("PUT", "b", '{"y": 2}'),
                ("DELETE", "c", '{"z": 3}'),
                ("DELETE", "d", ""),
            ]

    run(test)


def test_permissions() -> None:
    """Permissions open the session when needed, then come from it."""

    async def test() -> None:
        async with box_and_access() as (box, access):
            assert await access.get_permissions() == {"home": True}
            assert await access.get_permissions() == {"home": True}
            assert [p for _, p, _ in box.received].count("login/session/") == 1

    run(test)


def test_not_open(tmp_path: Path) -> None:
    """Before open(): close() raises NotOpenError, no permissions."""

    async def test() -> None:
        fbx = Freepybox(token_file=tmp_path / "token")
        with pytest.raises(NotOpenError):
            await fbx.close()
        assert await fbx.get_permissions() is None

    run(test)


def test_permissions_once_open(tmp_path: Path) -> None:
    async def test() -> None:
        fbx = Freepybox(token_file=tmp_path / "token")
        fbx._access = AsyncMock(spec=Access)
        fbx._access.get_permissions.return_value = {"home": False}
        assert await fbx.get_permissions() == {"home": False}

    run(test)


def test_invalid_app_desc(tmp_path: Path) -> None:
    async def test() -> None:
        fbx = Freepybox(app_desc={"app_id": "x"}, token_file=tmp_path / "token")
        with pytest.raises(InvalidTokenError):
            await fbx.open("box", "443")

    run(test)


async def token_request(box: Box, access: Access, tmp_path: Path) -> Access:
    """Ask the fake box for a token (no saved one)."""
    fbx = Freepybox(token_file=tmp_path / "token")
    fbx._session = access.session
    with patch.object(fbx, "_get_base_url", return_value=box.base_url):
        return await fbx._get_freebox_access(
            "box", "0", "v6", tmp_path / "token", fbx.app_desc
        )


def grant(box: Box, *statuses: str) -> None:
    box.answers["login/authorize/"] = [
        {"success": True, "result": {"app_token": "new", "track_id": 4}}
    ]
    box.answers["login/authorize/4"] = [
        {"success": True, "result": {"status": status}} for status in statuses
    ]


@pytest.mark.parametrize(
    ("statuses", "error"),
    [(["timeout"], "timed out"), (["unknown", "denied"], "revoked")],
)
def test_token_request_fails(tmp_path: Path, statuses: list[str], error: str) -> None:
    """A token request that times out or is denied raises AuthorizationError."""

    async def test() -> None:
        async with box_and_access() as (box, access):
            grant(box, *statuses)
            with pytest.raises(AuthorizationError, match=error):
                await token_request(box, access, tmp_path)

    run(test)


def test_token_request(tmp_path: Path) -> None:
    """A token is requested from the box, then its status checked."""

    async def test() -> None:
        async with box_and_access() as (box, access):
            grant(box, "granted")
            result = await token_request(box, access, tmp_path)
            assert result.app_token == "new"
            assert box.received[0][:2] == ("POST", "login/authorize/")

    run(test)


def test_token_request_refused(tmp_path: Path) -> None:
    async def test() -> None:
        async with box_and_access() as (box, access):
            box.answers["login/authorize/"] = [failure("new_apps_denied")]
            with pytest.raises(AuthorizationError, match="new_apps_denied"):
                await token_request(box, access, tmp_path)

    run(test)
