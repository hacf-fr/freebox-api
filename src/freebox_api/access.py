import hmac
import json
import logging
from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin

from aiohttp import ClientSession
from aiohttp import ClientWebSocketResponse
from aiohttp import WSServerHandshakeError

from freebox_api.exceptions import AuthorizationError
from freebox_api.exceptions import HttpRequestError
from freebox_api.exceptions import InsufficientPermissionsError

logger = logging.getLogger(__name__)

# First HTTP status of an error answer
HTTP_ERROR_STATUS = 400


class Access:
    def __init__(
        self,
        session: ClientSession,
        base_url: str,
        app_token: str,
        app_id: str,
        http_timeout: int,
    ):
        self.session = session
        self.base_url = base_url
        self.app_token = app_token
        self.app_id = app_id
        self.timeout = http_timeout
        self.session_token: str | None = None
        self.session_permissions: dict[str, bool] | None = None

    async def _get_challenge(self, base_url, timeout=10):
        """
        Return challenge from Freebox API
        """
        url = urljoin(base_url, "login")
        resp = await self.session.get(url, timeout=timeout)
        resp_data = await resp.json()

        # raise exception if resp.success != True
        if not resp_data.get("success"):
            raise AuthorizationError(
                f"Getting challenge failed (APIResponse: {json.dumps(resp_data)})"
            )

        return resp_data["result"]["challenge"]

    async def _get_session_token(self, base_url, app_token, app_id, timeout=10):
        """
        Get session token from Freebox.
        Returns (session_token, session_permissions)
        """
        # Get challenge from API
        challenge = await self._get_challenge(base_url, timeout)

        # Hash app_token with chalenge key to get the password
        h = hmac.new(app_token.encode(), challenge.encode(), "sha1")
        password = h.hexdigest()

        url = urljoin(base_url, "login/session/")
        data = json.dumps({"app_id": app_id, "password": password})
        resp = await self.session.post(url, data=data, timeout=timeout)
        resp_data = await resp.json()

        # raise exception if resp.success != True
        if not resp_data.get("success"):
            raise AuthorizationError(
                f"Starting session failed (APIResponse: {json.dumps(resp_data)})"
            )

        session_token = resp_data["result"].get("session_token")
        session_permissions = resp_data["result"].get("permissions")

        return (session_token, session_permissions)

    async def _refresh_session_token(self):
        # Get token for the current session
        session_token, session_permissions = await self._get_session_token(
            self.base_url, self.app_token, self.app_id, self.timeout
        )

        logger.info("Session opened")
        logger.info("Permissions: " + str(session_permissions))
        self.session_token = session_token
        self.session_permissions = session_permissions

    def _get_headers(self) -> dict[str, str | None]:
        return {"X-Fbx-App-Auth": self.session_token}

    def _ws_headers(self) -> dict[str, str]:
        return {"X-Fbx-App-Auth": self.session_token or ""}

    async def _perform_request(self, verb, end_url, **kwargs):
        """
        Perform the given request, refreshing the session token if needed
        """
        if not self.session_token:
            await self._refresh_session_token()

        url = urljoin(self.base_url, end_url)
        request_params = {
            **kwargs,
            "headers": self._get_headers(),
            "timeout": self.timeout,
        }
        resp = await verb(url, **request_params)

        # Return response if content is not json (a file), unless it is an
        # error page (the box restarting, a proxy...): raise then.
        if resp.content_type != "application/json":
            if resp.status >= HTTP_ERROR_STATUS:
                resp.release()
                raise HttpRequestError(
                    f"Request failed (HTTP {resp.status}, {resp.content_type})"
                )
            return resp

        resp_data = await resp.json()
        if resp_data.get("error_code") in ["auth_required", "invalid_session"]:
            logger.debug("Invalid session")
            await self._refresh_session_token()
            request_params["headers"] = self._get_headers()
            resp = await verb(url, **request_params)
            resp_data = await resp.json()

        if not resp_data["success"]:
            err_msg = f"Request failed (APIResponse: {json.dumps(resp_data)})"
            if resp_data.get("error_code") == "insufficient_rights":
                raise InsufficientPermissionsError(err_msg)
            raise HttpRequestError(err_msg)

        return resp_data.get("result")

    async def ws_connect(self, end_url: str, **kwargs: Any) -> ClientWebSocketResponse:
        """
        Open an authenticated WebSocket, renewing an expired session once.
        kwargs are passed to aiohttp's ws_connect (heartbeat...).
        """
        if not self.session_token:
            await self._refresh_session_token()
        # https -> wss, http -> ws
        url = "ws" + urljoin(self.base_url, end_url).removeprefix("http")
        ws: ClientWebSocketResponse
        try:
            ws = await self.session.ws_connect(
                url, headers=self._ws_headers(), **kwargs
            )
        except WSServerHandshakeError as err:
            if err.status not in (401, 403):
                raise
            logger.debug("Invalid session")
            await self._refresh_session_token()
            ws = await self.session.ws_connect(
                url, headers=self._ws_headers(), **kwargs
            )
        return ws

    async def get(
        self, end_url: str
    ) -> Any:  # Union[Dict[str, Any], List[Dict[str, Any]]]:
        """
        Send get request and return results
        """
        return await self._perform_request(self.session.get, end_url)

    async def post(
        self, end_url: str, payload: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """
        Send post request and return results
        """
        data = json.dumps(payload) if payload else None
        return await self._perform_request(self.session.post, end_url, data=data)  # type: ignore

    async def put(
        self, end_url: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """
        Send post request and return results
        """
        data = json.dumps(payload) if payload else None
        return await self._perform_request(self.session.put, end_url, data=data)  # type: ignore

    async def delete(
        self, end_url: str, payload: dict[str, Any] | None = None
    ) -> dict[str, bool] | None:
        """
        Send delete request and return results
        """
        data = json.dumps(payload) if payload else None
        return await self._perform_request(self.session.delete, end_url, data=data)  # type: ignore

    async def get_permissions(self) -> dict[str, bool] | None:
        """
        Returns the permissions for this session/app.
        """
        if not self.session_permissions:
            await self._refresh_session_token()
        return self.session_permissions
