import asyncio
import json
import logging
import socket
import ssl
from os import PathLike
from os import path
from typing import Any
from typing import Union
from urllib.parse import urljoin

from aiohttp import ClientSession
from aiohttp import ClientTimeout
from aiohttp import ClientWebSocketResponse
from aiohttp import TCPConnector

import freebox_api
from freebox_api.access import Access
from freebox_api.api.airmedia import Airmedia
from freebox_api.api.call import Call
from freebox_api.api.connection import Connection
from freebox_api.api.dhcp import Dhcp
from freebox_api.api.download import Download
from freebox_api.api.freeplug import Freeplug
from freebox_api.api.fs import Fs
from freebox_api.api.ftp import Ftp
from freebox_api.api.fw import Fw
from freebox_api.api.home import Home
from freebox_api.api.lan import Lan
from freebox_api.api.lcd import Lcd
from freebox_api.api.netshare import Netshare
from freebox_api.api.notifications import Notifications
from freebox_api.api.parental import Parental
from freebox_api.api.phone import Phone
from freebox_api.api.player import Player
from freebox_api.api.remote import Remote
from freebox_api.api.rrd import Rrd
from freebox_api.api.storage import Storage
from freebox_api.api.switch import Switch
from freebox_api.api.system import System
from freebox_api.api.tv import Tv
from freebox_api.api.upnpav import Upnpav
from freebox_api.api.upnpigd import Upnpigd
from freebox_api.api.wifi import Wifi
from freebox_api.exceptions import AppTokenMissingError
from freebox_api.exceptions import AuthorizationError
from freebox_api.exceptions import InvalidTokenError
from freebox_api.exceptions import NotOpenError

# Token file default location
DEFAULT_TOKEN_FILENAME: str = "app_auth"  # noqa S105
DEFAULT_TOKEN_DIRECTORY = path.dirname(path.abspath(__file__))
DEFAULT_TOKEN_FILE: str = path.join(DEFAULT_TOKEN_DIRECTORY, DEFAULT_TOKEN_FILENAME)

# Default application descriptor
DEFAULT_APP_DESC: dict[str, str] = {
    "app_id": "aiofpbx",
    "app_name": "freebox-api",
    "app_version": freebox_api.__version__,
    "device_name": socket.gethostname(),
}

DEFAULT_TIMEOUT = 10

# Freebox CA bundle, trusted with the system certificates
CERTIFICATES_FILE: str = path.join(path.dirname(__file__), "freebox_certificates.pem")

StrOrPath = Union[str, "PathLike[str]"]  # type TypeAlias but issues with <= py3.9

logger = logging.getLogger(__name__)


class Freepybox:
    def __init__(
        self,
        app_desc: dict[str, str] = DEFAULT_APP_DESC,
        token_file: StrOrPath = DEFAULT_TOKEN_FILE,
        api_version: str = "v3",
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self.app_desc: dict[str, str] = app_desc
        self.token_file: StrOrPath = token_file
        self.api_version: str = api_version
        self.timeout: int = timeout
        self._session: ClientSession
        # False when open() got the caller's session: the caller closes it.
        self._owns_session = True
        self._access: Access

        # Define modules
        self.tv: Tv
        self.system: System
        self.dhcp: Dhcp
        self.airmedia: Airmedia
        self.player: Player
        self.switch: Switch
        self.lan: Lan
        self.storage: Storage
        self.lcd: Lcd
        self.wifi: Wifi
        self.phone: Phone
        self.ftp: Ftp
        self.fs: Fs
        self.fw: Fw
        self.freeplug: Freeplug
        self.call: Call
        self.connection: Connection
        self.download: Download
        self.home: Home
        self.parental: Parental
        self.netshare: Netshare
        self.notifications: Notifications
        self.remote: Remote
        self.rrd: Rrd
        self.upnpav: Upnpav
        self.upnpigd: Upnpigd

    async def open(
        self,
        host: str,
        port: str,
        *,
        session: ClientSession | None = None,
        request_token: bool = True,
    ) -> None:
        """
        Open a session to the freebox, get a valid access module
        and instantiate freebox modules

        session: an aiohttp session to use instead of a new one, for example
        to set its connector (keep-alive) or trace hooks. It must trust the
        Freebox certificates (see create_ssl_context()). The caller keeps
        ownership: close() does not close it.

        request_token: when False and no saved application token can be
        used, raise AppTokenMissingError instead of asking for a new one
        (which needs someone to accept it on the box).
        """
        if not self._is_app_desc_valid(self.app_desc):
            raise InvalidTokenError("Invalid application descriptor")

        if session is None:
            # Create SSL context in executor thread to avoid blocking I/O of
            # load_default_certs() and load_verify_locations().
            ssl_ctx = await asyncio.to_thread(self.create_ssl_context)
            conn = TCPConnector(ssl=ssl_ctx)
            self._session = ClientSession(connector=conn)
            self._owns_session = True
        else:
            self._session = session
            self._owns_session = False

        self._access = await self._get_freebox_access(
            host,
            port,
            self.api_version,
            self.token_file,
            self.app_desc,
            self.timeout,
            request_token=request_token,
        )

        # Instantiate freebox modules
        self.tv = Tv(self._access)
        self.system = System(self._access)
        self.dhcp = Dhcp(self._access)
        self.airmedia = Airmedia(self._access)
        self.player = Player(self._access)
        self.switch = Switch(self._access)
        self.lan = Lan(self._access)
        self.storage = Storage(self._access)
        self.lcd = Lcd(self._access)
        self.wifi = Wifi(self._access)
        self.phone = Phone(self._access)
        self.ftp = Ftp(self._access)
        self.fs = Fs(self._access)
        self.fw = Fw(self._access)
        self.freeplug = Freeplug(self._access)
        self.call = Call(self._access)
        self.connection = Connection(self._access)
        self.download = Download(self._access)
        self.home = Home(self._access)
        self.parental = Parental(self._access)
        self.netshare = Netshare(self._access)
        self.notifications = Notifications(self._access)
        self.remote = Remote(self._access)
        self.rrd = Rrd(self._access)
        self.upnpav = Upnpav(self._access)
        self.upnpigd = Upnpigd(self._access)

    async def close(self) -> None:
        """
        Close the freebox session
        """
        if not self._is_open():
            raise NotOpenError("Freebox is not open")

        await self._access.post("login/logout")
        if self._owns_session:
            await self._session.close()

    async def get_permissions(self) -> dict[str, bool] | None:
        """
        Returns the permissions for this app.

        The permissions are returned as a dictionary key->boolean where the
        keys are the permission identifier (cf. the constants PERMISSION_*).
        A permission not listed in the returned permissions is equivalent to
        having this permission set to false.

        Note that the permissions are the one the app had when the session was
        opened. If they have been changed in the meantime, they may be outdated
        until the session token is refreshed.
        If the session has not been opened yet, returns None.
        """
        if self._is_open():
            return await self._access.get_permissions()
        return None

    async def ws_connect(
        self, end_url: str = "ws/event", **kwargs: Any
    ) -> ClientWebSocketResponse:
        """
        Open an authenticated WebSocket to the freebox (default: the event
        notifications, https://dev.freebox.fr/sdk/os/#websocket-notifications).
        kwargs are passed to aiohttp's ws_connect (heartbeat...).
        """
        if not self._is_open():
            raise NotOpenError("Freebox is not open")
        return await self._access.ws_connect(end_url, **kwargs)

    def _is_open(self) -> bool:
        """True once open() succeeded (_access is only declared before)."""
        return getattr(self, "_access", None) is not None

    @staticmethod
    def create_ssl_context(cafile: str = CERTIFICATES_FILE) -> ssl.SSLContext:
        """
        Create an SSL context with system default certificates and the provided freebox CA file.

        Blocking (it reads certificate files): call it in an executor thread
        from asyncio code.
        """

        ssl_ctx = ssl.create_default_context()
        ssl_ctx.load_verify_locations(cafile=cafile)

        # Disable strict validation introduced in Python 3.13, which doesn't
        # work with Freebox/iliadbox self-signed gateway certificates
        ssl_ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT

        return ssl_ctx

    # Kept for backward compatibility
    _create_ssl_context = create_ssl_context

    async def _get_freebox_access(
        self,
        host: str,
        port: str,
        api_version: str,
        token_file: StrOrPath,
        app_desc: dict[str, str],
        timeout: int = DEFAULT_TIMEOUT,
        request_token: bool = True,
    ) -> Access:
        """
        Returns an access object used for HTTP requests.
        """

        base_url: str = self._get_base_url(host, port, api_version)

        # Read stored application token, in an executor thread to avoid blocking I/O.
        logger.info("Read application authorization file")
        app_token, track_id, file_app_desc = await asyncio.to_thread(
            self._readfile_app_token, token_file
        )

        # The box binds a token to its app_id only: a new app_version or
        # device_name keeps it valid. Otherwise request a token to freebox
        # api - only for LAN connection.
        if (
            app_token is None
            or (file_app_desc or {}).get("app_id") != app_desc["app_id"]
        ):
            logger.info("No valid authorization file found")
            if not request_token:
                raise AppTokenMissingError("No valid application token")

            # Get application token from the freebox
            app_token, track_id = await self._get_app_token(base_url, app_desc, timeout)

            # Check the authorization status
            out_msg_flag = False
            status: str | None = None
            while status != "granted":
                status = await self._get_authorization_status(
                    base_url, track_id, timeout
                )

                # denied status = authorization failed
                if status == "denied":
                    raise AuthorizationError(
                        "The app token is invalid or has been revoked"
                    )

                # Pending status : user must accept the app request on the freebox
                elif status == "pending":
                    if not out_msg_flag:
                        out_msg_flag = True
                        logger.warning(
                            "Please confirm the authentication on the freebox"
                        )
                    await asyncio.sleep(1)

                # timeout = authorization failed
                elif status == "timeout":
                    raise AuthorizationError("Authorization timed out")

            logger.info("Application authorization granted")

            # Store application token in file, in an executor thread to avoid blocking I/O.
            await asyncio.to_thread(
                self._writefile_app_token, app_token, track_id, app_desc, token_file
            )
            logger.info("Application token file was generated: %s", token_file)

        # Create freebox http access module
        fbx_access = Access(
            self._session, base_url, app_token, app_desc["app_id"], timeout
        )

        return fbx_access

    async def _get_authorization_status(
        self, base_url: str, track_id: int, timeout: int
    ) -> str:
        """
        Get authorization status of the application token

        Returns:
            unknown: the app_token is invalid or has been revoked
            pending: the user has not confirmed the authorization request yet
            timeout: the user did not confirmed the authorization within the given time
            granted: the app_token is valid and can be used to open a session
            denied: the user denied the authorization request
        """
        url = urljoin(base_url, f"login/authorize/{track_id}")
        resp = await self._session.get(url, timeout=ClientTimeout(total=timeout))
        resp_data = await resp.json()
        return str(resp_data["result"]["status"])

    async def _get_app_token(
        self, base_url: str, app_desc: dict[str, str], timeout: int = DEFAULT_TIMEOUT
    ) -> tuple[str, int]:
        """
        Get the application token from the freebox
        Returns (app_token, track_id)
        """
        # Get authentification token
        url = urljoin(base_url, "login/authorize/")
        data = json.dumps(app_desc)
        resp = await self._session.post(
            url, data=data, timeout=ClientTimeout(total=timeout)
        )
        resp_data = await resp.json()

        # raise exception if resp.success != True
        if not resp_data.get("success"):
            raise AuthorizationError(
                f"Authorization failed (APIResponse: {json.dumps(resp_data)})"
            )

        app_token: str = resp_data["result"]["app_token"]
        track_id: int = resp_data["result"]["track_id"]

        return (app_token, track_id)

    def _writefile_app_token(
        self,
        app_token: str,
        track_id: int,
        app_desc: dict[str, str],
        token_file: StrOrPath,
    ) -> None:
        """
        Store the application token in g_app_auth_file file
        """
        file_content: dict[str, str | int] = {
            **app_desc,
            "app_token": app_token,
            "track_id": track_id,
        }

        with open(token_file, "w") as f:
            json.dump(file_content, f)

    def _readfile_app_token(
        self, token_file: StrOrPath
    ) -> tuple[str, int, dict[str, Any]] | tuple[None, None, None]:
        """
        Read the application token in the authentication file.
        Returns (app_token, track_id, app_desc)
        """
        try:
            with open(token_file) as f:
                d = json.load(f)
                app_token: str = d["app_token"]
                track_id: int = d["track_id"]
                app_desc: dict[str, str] = {
                    k: d[k]
                    for k in ("app_id", "app_name", "app_version", "device_name")
                    if k in d
                }
                return (app_token, track_id, app_desc)

        except FileNotFoundError:
            return (None, None, None)
        except (ValueError, KeyError, TypeError) as err:
            # Truncated or corrupt file: handled like a missing one
            logger.warning("Unreadable application token file ignored: %s", err)
            return (None, None, None)

    def _get_base_url(self, host: str, port: str, api_version: str) -> str:
        """
        Returns base url for HTTPS requests
        """
        return f"https://{host}:{port}/api/{api_version}/"

    def _is_app_desc_valid(self, app_desc: dict[str, str]) -> bool:
        """
        Check validity of the application descriptor
        """
        return all(
            k in app_desc for k in ("app_id", "app_name", "app_version", "device_name")
        )
