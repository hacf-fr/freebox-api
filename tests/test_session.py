"""Test the Freebox client's HTTP session lifecycle."""

import asyncio
from contextlib import AbstractContextManager
from contextlib import nullcontext
from unittest.mock import AsyncMock
from unittest.mock import Mock

import pytest
from aiohttp import ClientConnectionError

from freebox_api import Freepybox
from freebox_api.access import Access
from freebox_api.exceptions import AuthorizationError
from freebox_api.exceptions import NotOpenError


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ClientConnectionError("connection lost"), id="connection-error"),
        pytest.param(AuthorizationError("authorization denied"), id="authorization"),
        pytest.param(asyncio.CancelledError(), id="cancelled"),
    ],
)
def test_open_closes_session_on_failure(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    """Release the session if obtaining Freebox access fails."""

    async def check() -> None:
        client = Freepybox()
        monkeypatch.setattr(client, "_get_freebox_access", AsyncMock(side_effect=error))

        with pytest.raises(type(error)) as failure:
            await client.open("localhost", "443")

        session = client._session
        try:
            assert failure.value is error
            assert session.closed
            with pytest.raises(NotOpenError, match="Freebox is not open"):
                await client.close()
        finally:
            await session.close()

    asyncio.run(check())


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        pytest.param(None, nullcontext(), id="success"),
        pytest.param(
            ClientConnectionError("connection lost"),
            pytest.raises(ClientConnectionError, match="connection lost"),
            id="connection-error",
        ),
        pytest.param(
            asyncio.CancelledError(),
            pytest.raises(asyncio.CancelledError),
            id="cancelled",
        ),
    ],
)
def test_close_releases_session_after_logout(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException | None,
    expected: AbstractContextManager[object],
) -> None:
    """Release the session regardless of the logout result."""

    async def check() -> None:
        client = Freepybox()
        access = Mock(spec=Access)
        logout = AsyncMock(side_effect=error)
        access.post = logout
        monkeypatch.setattr(
            client, "_get_freebox_access", AsyncMock(return_value=access)
        )

        await client.open("localhost", "443")
        session = client._session
        try:
            assert not session.closed
            with expected:
                await client.close()

            logout.assert_awaited_once_with("login/logout")
            assert session.closed
            with pytest.raises(NotOpenError, match="Freebox is not open"):
                await client.close()
        finally:
            await session.close()

    asyncio.run(check())
