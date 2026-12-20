"""Sobe o uvicorn ouvindo em 127.0.0.1 e ::1 ao mesmo tempo.

`localhost` resolve primeiro para ::1 em varios sistemas (Windows, macOS); sem
o socket IPv6 cada request do cliente espera o fallback para IPv4.
"""

from __future__ import annotations

import socket
from typing import Any

import uvicorn


def _socket(familia: socket.AddressFamily, host: str, porta: int) -> socket.socket:
    s = socket.socket(familia, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if familia == socket.AF_INET6:
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    s.bind((host, porta))
    s.listen(128)
    s.setblocking(False)
    return s


def servir(app: Any, host: str, porta: int) -> None:
    sockets = [_socket(socket.AF_INET, host, porta)]
    if host in ("127.0.0.1", "localhost") and socket.has_ipv6:
        try:
            sockets.append(_socket(socket.AF_INET6, "::1", porta))
        except OSError:
            pass  # sem IPv6 na maquina: fica so o IPv4
    servidor = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    servidor.run(sockets=sockets)
