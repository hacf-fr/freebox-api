"""API methods with logic: defaults, derived paths, several requests."""

import asyncio
import base64
from collections.abc import Coroutine
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from aiohttp import ServerDisconnectedError

from freebox_api import constants
from freebox_api.access import Access
from freebox_api.api.airmedia import Airmedia
from freebox_api.api.download import Download
from freebox_api.api.fs import Fs
from freebox_api.api.fw import Fw
from freebox_api.api.home import Home
from freebox_api.api.lcd import Lcd
from freebox_api.api.player import Player
from freebox_api.api.remote import Remote
from freebox_api.api.storage import Storage
from freebox_api.api.tv import Tv
from freebox_api.exceptions import HttpRequestError

CAMERAS = [{"stream_url": "/api/v8/camera/1/stream.m3u8"}]
PLAYERS = [{"id": 2}]


def fake_access(get: Any = None) -> MagicMock:
    """Access answering ``get`` (default {}), and the player list on "player"."""
    access = MagicMock(spec=Access)

    async def _get(path: str) -> Any:
        if path == "player":
            return PLAYERS
        return {} if get is None else get

    access.get = AsyncMock(side_effect=_get)
    access.post = AsyncMock(return_value={"posted": True})
    access.put = AsyncMock(return_value={"put": True})
    access.delete = AsyncMock(return_value=None)
    return access


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def test_constants() -> None:
    assert constants.PERMISSION_HOME == "home"


@pytest.mark.parametrize(
    ("enabled", "password", "sent"),
    [
        (None, None, None),
        (True, None, {"enabled": True}),
        (None, "secret", {"password": "secret"}),
        (False, "secret", {"enabled": False, "password": "secret"}),
    ],
)
def test_airmedia_update(
    enabled: bool | None, password: str | None, sent: dict[str, Any] | None
) -> None:
    access = fake_access()
    result = run(Airmedia(access).update_airmedia_configuration(enabled, password))
    if sent is None:
        assert result is None
        access.put.assert_not_awaited()
    else:
        access.put.assert_awaited_once_with("airmedia/config/", sent)


@pytest.mark.parametrize(
    ("api", "method", "args", "path", "schema"),
    [
        (Fw, "set_dmz_configuration", (), "fw/dmz/", "dmz_configuration_schema"),
        (Lcd, "set_configuration", (), "lcd/config", "lcd_config_schema"),
        (Storage, "eject_disk", (3,), "storage/disk/3", "eject_schema"),
    ],
)
def test_default_payloads(
    api: type, method: str, args: tuple[Any, ...], path: str, schema: str
) -> None:
    """Without a payload, the module's schema is sent."""
    access = fake_access()
    instance = api(access)
    run(getattr(instance, method)(*args))
    access.put.assert_awaited_once_with(path, getattr(instance, schema))
    run(getattr(instance, method)(*args, {"given": True}))
    access.put.assert_awaited_with(path, {"given": True})


@pytest.mark.parametrize(
    ("method", "args", "path"),
    [
        (
            "get_camera_snapshot",
            (),
            "api/v8/camera/1/snapshot.cgi?size=4&quality=5",
        ),
        ("get_camera_stream_m3u8", (), "api/v8/camera/1/stream.m3u8?channel=2"),
        ("get_camera_ts", ("segment1.ts",), "api/v8/camera/1/segment1.ts"),
    ],
)
def test_camera_paths(method: str, args: tuple[Any, ...], path: str) -> None:
    """Camera paths are derived from the stream URL of the camera."""
    access = fake_access(get=CAMERAS)
    run(getattr(Home(access), method)(*args))
    assert access.get.await_args_list[-1].args == (path,)


def test_tv_default_bouquet() -> None:
    access = fake_access()
    run(Tv(access).get_tv_default_bouquet_channels())
    access.get.assert_awaited_once()


@pytest.mark.parametrize(
    ("method", "args", "path"),
    [
        ("get_tv_program_highlights", (7,), "tv/epg/highlights/7/1000"),
        ("get_tv_programs_by_channel", (7,), "tv/epg/by_channel/7/1000"),
        ("get_tv_programs_by_date", (), "tv/epg/by_time/1000"),
    ],
)
def test_tv_programs_now(method: str, args: tuple[Any, ...], path: str) -> None:
    """Without a date, the programs of now are asked."""
    access = fake_access()
    with patch("freebox_api.api.tv.time.time", return_value=1000.5):
        run(getattr(Tv(access), method)(*args))
    access.get.assert_awaited_once_with(path)
    run(getattr(Tv(access), method)(*args, 2000))
    access.get.assert_awaited_with(path.replace("1000", "2000"))


def test_fs_navigation(caplog: pytest.LogCaptureFixture) -> None:
    """cd follows existing paths only; ls lists the current directory."""
    access = fake_access(get=[{"name": "a"}, {"name": "b"}])
    fs = Fs(access)
    run(fs.cd("Disque dur"))
    assert fs.pwd() == "/Disque dur"
    assert run(fs.ls()) == ["a", "b"]

    access.get.side_effect = HttpRequestError("missing")
    run(fs.cd("missing"))
    assert fs.pwd() == "/Disque dur"
    assert "path does not exist" in caplog.text


def test_fs_encoded_paths() -> None:
    """Paths are sent base64 encoded."""
    access = fake_access()
    fs = Fs(access)
    run(fs.hash_file("/a.txt", "md5"))
    access.post.assert_awaited_with(
        "fs/hash/", {"src": b64("/a.txt"), "hash_type": "md5"}
    )
    run(fs.mkpath("/new"))
    assert access.post.await_args.args[1]["path"] == b64("/new")
    run(fs.rename_file("/a.txt", "b.txt"))
    access.post.assert_awaited_with(
        "fs/rename/", {"src": b64("/a.txt"), "dst": "b.txt"}
    )
    run(fs.list_files("/", remove_hidden=1, count_sub_folder=1))
    access.get.assert_awaited_with(f"fs/ls/{b64('/')}?removeHidden=1&countSubFolder=1")


@pytest.mark.parametrize("player_id", [None, 5])
def test_player_requests(player_id: int | None) -> None:
    """Without a player id, the first player is used."""
    access = fake_access()
    player = Player(access)
    used = 2 if player_id is None else player_id
    prefix = f"player/{used}/api/v6"

    run(player.get_player_status(player_id))
    access.get.assert_awaited_with(f"{prefix}/status/")
    run(player.get_player_volume(player_id))
    access.get.assert_awaited_with(f"{prefix}/control/volume")
    run(player.update_player_volume(volume=10, mute=True, player_id=player_id))
    access.put.assert_awaited_with(
        f"{prefix}/control/volume", {"volume": 10, "mute": True}
    )
    run(player.execute_media_control_command("pause", player_id))
    access.post.assert_awaited_with(f"{prefix}/control/mediactrl", {"name": "pause"})
    run(player.open_media_url("http://media", player_id))
    access.post.assert_awaited_with(f"{prefix}/control/open", {"url": "http://media"})


def test_player_volume_unchanged() -> None:
    access = fake_access()
    run(Player(access).update_player_volume())
    access.put.assert_awaited_once_with("player/2/api/v6/control/volume", {})


@pytest.mark.parametrize(
    ("dir_", "password", "extra"),
    [
        (None, None, {}),
        ("/dl", "pw", {"download_dir": "/dl", "archive_password": "pw"}),
    ],
)
def test_download_add(
    dir_: str | None, password: str | None, extra: dict[str, str]
) -> None:
    """Optional download fields are sent only when given."""
    access = fake_access()
    download = Download(access)
    with patch.object(download, "add_download_task", AsyncMock()) as add:
        run(download.add_download_task_from_url("u1", dir_, password))
        add.assert_awaited_with({"download_url": "u1", **extra})
        run(download.add_download_task_from_urls(["u1", "u2"], dir_, password))
        add.assert_awaited_with({"download_url_list": "u1/nu2", **extra})
        run(download.add_download_task_from_file("f", dir_, password))
        add.assert_awaited_with({"download_file": "f", **extra})


def test_download_file_and_feed_item() -> None:
    access = fake_access()
    download = Download(access)
    run(download.download_file("/a.mkv"))
    access.get.assert_awaited_once_with(f"dl/{b64('/a.mkv')}")
    run(download.mark_download_item_as_read(1, 2))
    access.post.assert_awaited_once_with(
        "downloads/feeds/1/items/2", download.mark_item_as_read_schema
    )
    run(download.mark_download_item_as_read(1, 2, {"is_read": False}))
    access.post.assert_awaited_with("downloads/feeds/1/items/2", {"is_read": False})


def player_response(status: int = 200, length: int = 0) -> MagicMock:
    response = MagicMock(status=status, content_length=length)
    response.read = AsyncMock()
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=None)
    return response


@pytest.mark.parametrize(
    ("mode", "host", "player_id", "expected"),
    [
        (None, None, None, "Freebox-Player.local"),
        ("fbxhd", None, None, "freeboxhd1.freebox.fr"),
        ("fbxhd", None, 2, "freeboxhd2.freebox.fr"),
        ("host", "player.lan", None, "player.lan"),
        ("host", None, None, "Freebox-Player.local"),
    ],
)
def test_remote_player_host(
    mode: str | None, host: str | None, player_id: int | None, expected: str
) -> None:
    remote = Remote(fake_access())
    remote.set_player_host(mode, host, player_id)
    assert remote.player_host == expected


def test_remote_keys() -> None:
    """Keys are sent to the player; refused or failed keys return False."""
    access = fake_access()
    access.session = MagicMock()
    access.session.get = AsyncMock(return_value=player_response())
    remote = Remote(access)

    assert remote.build_key("c", "ok", long_press=True, repeat=2) == {
        "code": "c",
        "key": "ok",
        "long": "True",
        "repeat": 2,
    }
    assert run(remote.send_key("c", "ok"))
    assert access.session.get.await_args.kwargs["params"] == {"code": "c", "key": "ok"}
    assert run(remote.set_key({"key": "ok"}, code="other"))
    assert not run(remote.set_key({"key": "ok"}))  # no code

    access.session.get.return_value = player_response(status=403)
    assert not run(remote.send_key("c", "ok"))
    access.session.get.side_effect = ServerDisconnectedError()
    assert not run(remote.send_key("c", "ok"))


def test_remote_macro() -> None:
    """A macro stops at the first refused key."""
    remote = Remote(fake_access())
    with (
        patch.object(remote, "set_key", AsyncMock(side_effect=[True, True])),
        patch("freebox_api.api.remote.asyncio.sleep", AsyncMock()),
    ):
        assert run(remote.send_macro(remote.key_macro_test, code="c"))
    with patch.object(remote, "set_key", AsyncMock(return_value=False)) as set_key:
        assert not run(remote.send_macro(remote.key_macro_test))
    set_key.assert_awaited_once()
