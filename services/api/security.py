"""Request guards for the dashboard: optional basic auth and a same-origin check."""
import base64
import secrets
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import PlainTextResponse

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_OPEN_PATHS = {"/health"}


def _basic_auth_ok(request: Request, user: str, password: str) -> bool:
    header = request.headers.get("authorization", "")
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        given_user, _, given_pw = base64.b64decode(encoded).decode().partition(":")
    except Exception:
        return False
    # compare both, always, so timing does not reveal which half was wrong
    user_ok = secrets.compare_digest(given_user.encode(), user.encode())
    pw_ok = secrets.compare_digest(given_pw.encode(), password.encode())
    return user_ok and pw_ok


def _cross_origin(request: Request) -> bool:
    """True if a browser says this request came from another site.

    Browsers attach Origin (or at least Referer) to cross-site form posts, so a
    mismatch with Host means some other page is driving this one. Requests that
    carry neither come from non-browser clients and are left alone.
    """
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return False
    if source == "null":  # sandboxed or opaque origin: never trusted
        return True
    return urlparse(source).netloc != request.headers.get("host", "")


async def guard(request: Request, call_next):
    from shared.config import settings

    if request.url.path not in _OPEN_PATHS:
        password = settings.dashboard_password
        if password is not None and password.get_secret_value():
            if not _basic_auth_ok(request, settings.dashboard_user, password.get_secret_value()):
                return PlainTextResponse(
                    "Authentication required",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="SummerMail"'},
                )

        if request.method in _UNSAFE_METHODS and _cross_origin(request):
            return PlainTextResponse("Cross-origin request refused", status_code=403)

    return await call_next(request)
