"""Work around Ubuntu kernels on which sandboxed name lookups abort the app (LP #2193729)."""

from __future__ import annotations

import ctypes
import os
import socket


def _socket_reset_denied() -> bool:
    """Return True if AppArmor blocks the UDP socket reset glibc's getaddrinfo relies on."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
            probe.connect(("::1", 53))  # UDP: sends nothing
            # Python can't pass AF_UNSPEC to connect(); an all-zero sockaddr is one.
            return ctypes.CDLL(None).connect(probe.fileno(), bytes(16), 16) != 0
    except (OSError, AttributeError):
        return False


def _separate_families(lookup):
    """Wrap getaddrinfo so no single glibc call returns both IPv4 and IPv6 addresses."""
    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if family != socket.AF_UNSPEC:
            return lookup(host, port, family, type, proto, flags)
        found, error = [], None
        for single in (socket.AF_INET, socket.AF_INET6):
            try:
                found += lookup(host, port, single, type, proto, flags)
            except socket.gaierror as exc:
                error = error or exc
        if not found:
            raise error
        return found
    return getaddrinfo


def protect_name_lookups() -> str | None:
    """Look up IPv4 and IPv6 separately on affected kernels; returns a log message if so."""
    if not _socket_reset_denied():
        return None
    socket.getaddrinfo = _separate_families(socket.getaddrinfo)
    return (f"Name lookups: working around a kernel bug in {os.uname().release} "
            "(update the kernel to fix other sandboxed apps).")
