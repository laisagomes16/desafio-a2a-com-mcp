"""Middleware ASGI que registra no stderr cada request JSON-RPC recebido.

Fica na borda HTTP, antes do SDK, para que ate os requests recusados (sem _meta,
headers divergentes) aparecam no log com metodo, id e traceparent.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Any


def _linha(corpo: Any) -> str:
    agora = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    if not isinstance(corpo, dict):
        return f"{agora} mcp request invalido (corpo nao e objeto JSON)"
    params = corpo.get("params") if isinstance(corpo.get("params"), dict) else {}
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    partes = [
        agora,
        f"method={corpo.get('method')}",
        f"id={json.dumps(corpo.get('id'))}",
        f"traceparent={meta.get('traceparent', '-')}",
    ]
    if params.get("name"):
        partes.append(f"name={params['name']}")
    if params.get("uri"):
        partes.append(f"uri={params['uri']}")
    if "requestState" in params:
        partes.append("retry=sim")
    return " ".join(partes)


class RequestLogMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        pedacos: list[bytes] = []
        mais = True
        while mais:
            mensagem = await receive()
            pedacos.append(mensagem.get("body", b""))
            mais = mensagem.get("more_body", False)
        bruto = b"".join(pedacos)

        try:
            corpo = json.loads(bruto)
        except ValueError:
            corpo = None
        for item in corpo if isinstance(corpo, list) else [corpo]:
            print(_linha(item), file=sys.stderr, flush=True)

        entregue = False

        async def receive_replay() -> dict:
            nonlocal entregue
            if not entregue:
                entregue = True
                return {"type": "http.request", "body": bruto, "more_body": False}
            return await receive()

        await self.app(scope, receive_replay, send)
