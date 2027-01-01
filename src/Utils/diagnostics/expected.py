"""Problems outside Amethyst's control, which are shown but never reported."""

from __future__ import annotations

import errno
import os
import socket
from traceback import walk_tb

_STORAGE_ERRORS = {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.ESTALE}
_NETWORK_ERRORS = {errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH, errno.EHOSTDOWN}
_NETWORK_MODULES = {"http", "requests", "socket", "ssl", "urllib", "urllib3"}


class ExpectedProblem:
    """Mixin for errors whose message already tells the user what to do."""


def _inside_app(path) -> bool:
    if not isinstance(path, (str, bytes)):
        return False
    path = os.fsdecode(path)
    roots = [root for root in (os.environ.get("APPDIR"), "/app") if root]
    return path.startswith("/tmp/.mount_") or any(
        path == root or path.startswith(root + "/") for root in roots)


def _raised_by_network_code(error: BaseException) -> bool:
    return any(frame.f_globals.get("__name__", "").partition(".")[0] in _NETWORK_MODULES
               for frame, _line in walk_tb(error.__traceback__))


def _is_network_problem(error: BaseException) -> bool:
    import http.client
    import ssl
    import urllib.error

    # A certificate failure may be Amethyst's own CA bundle.
    reason = getattr(error, "reason", None)
    if isinstance(error, ssl.SSLCertVerificationError) or isinstance(reason, ssl.SSLError):
        return False
    status = (getattr(error, "status_code", None) or getattr(error, "code", None)
              or getattr(getattr(error, "response", None), "status_code", None))
    if type(status) is int and status:
        return status == 429 or 500 <= status < 600
    if type(error).__module__.startswith("requests"):
        import requests
        return (isinstance(error, (requests.ConnectionError, requests.Timeout,
                                   requests.exceptions.ChunkedEncodingError))
                and not isinstance(error, requests.exceptions.SSLError))
    if isinstance(error, urllib.error.URLError):
        return isinstance(reason, OSError)
    if isinstance(error, (socket.gaierror, http.client.IncompleteRead)):
        return True
    if isinstance(error, OSError) and error.errno in _NETWORK_ERRORS:
        return True
    # Pipes and locks raise these too, so check where they came from.
    return (isinstance(error, (TimeoutError, ConnectionError))
            and _raised_by_network_code(error))


def is_expected_problem(error: BaseException | None) -> bool:
    """True if *error*, or what caused it, isn't something Amethyst can fix."""
    for _ in range(8):
        if error is None:
            return False
        if isinstance(error, ExpectedProblem):
            return True
        if (isinstance(error, OSError) and error.errno in _STORAGE_ERRORS
                and not (error.errno == errno.EROFS
                         and (_inside_app(error.filename) or _inside_app(error.filename2)))):
            return True
        if _is_network_problem(error):
            return True
        error = error.__cause__
    return False
