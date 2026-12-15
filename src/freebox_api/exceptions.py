class InvalidTokenError(Exception):
    pass


class NotOpenError(Exception):
    pass


class AuthorizationError(Exception):
    pass


class AppTokenMissingError(AuthorizationError):
    """No usable application token, and requesting one was not allowed."""


class HttpRequestError(Exception):
    pass


class InsufficientPermissionsError(HttpRequestError):
    pass
