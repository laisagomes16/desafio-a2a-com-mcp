"""Cliente MCP do agente: JSON-RPC cru sobre Streamable HTTP.

Nao usa o ClientSession do SDK de proposito: com um callback de elicitation o
cliente responderia a pergunta sozinho e o `input_required` nunca chegaria ao
agente. Aqui o resultado volta exatamente como o servidor mandou, e quem decide
o que fazer com ele e a camada A2A (ver `ponte.py`).

Cada request leva tudo que o servidor precisa saber sobre o cliente: os campos
obrigatorios de `_meta`, a capability de elicitation em form mode e os headers
que o transporte espelha do corpo. Nada e inferido de request anterior.
"""

from __future__ import annotations

import itertools
import json
import sys
from dataclasses import dataclass
from typing import Any

import httpx

PROTOCOLO = "2026-07-28"
CLIENT_INFO = {"name": "agente-central-de-salas", "version": "1.0.0"}
CAPABILITIES = {"elicitation": {"form": {}}}


class ErroTransporteMCP(Exception):
    """O servidor MCP nao respondeu, ou respondeu algo que nao e JSON-RPC."""


@dataclass
class RespostaMCP:
    id: int
    status_http: int
    corpo: dict[str, Any]

    @property
    def erro(self) -> dict[str, Any] | None:
        erro = self.corpo.get("error")
        return erro if isinstance(erro, dict) else None

    @property
    def resultado(self) -> dict[str, Any]:
        resultado = self.corpo.get("result")
        return resultado if isinstance(resultado, dict) else {}


class ClienteMCP:
    def __init__(self, url: str) -> None:
        self.url = url
        self._http = httpx.AsyncClient(timeout=30)
        # Um id novo por request, sempre: o retry do MRTR e um request
        # independente e nao pode reaproveitar o id do request original.
        self._ids = itertools.count(1)

    async def fechar(self) -> None:
        await self._http.aclose()

    async def request(self, metodo: str, params: dict[str, Any], traceparent: str | None) -> RespostaMCP:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
            "io.modelcontextprotocol/clientInfo": CLIENT_INFO,
            "io.modelcontextprotocol/clientCapabilities": CAPABILITIES,
        }
        if traceparent:
            meta["traceparent"] = traceparent
        id_ = next(self._ids)
        corpo = {"jsonrpc": "2.0", "id": id_, "method": metodo, "params": {**params, "_meta": meta}}

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO,
            "Mcp-Method": metodo,
        }
        nome = params.get("name") if metodo == "tools/call" else params.get("uri") if metodo == "resources/read" else None
        if nome:
            headers["Mcp-Name"] = nome

        print(f"agente -> mcp {metodo} id={id_} name={nome or '-'} traceparent={traceparent or '-'}",
              file=sys.stderr, flush=True)
        try:
            r = await self._http.post(self.url, json=corpo, headers=headers)
        except httpx.HTTPError as e:
            raise ErroTransporteMCP(f"servidor MCP indisponivel em {self.url}: {e}") from e
        return RespostaMCP(id=id_, status_http=r.status_code, corpo=_ler_corpo(r))

    async def listar_tools(self, traceparent: str | None) -> list[dict[str, Any]]:
        resposta = await self.request("tools/list", {}, traceparent)
        if resposta.erro:
            raise ErroTransporteMCP(f"tools/list falhou: {resposta.erro.get('message')}")
        return resposta.resultado.get("tools") or []

    async def ler_resource(self, uri: str, traceparent: str | None) -> str:
        resposta = await self.request("resources/read", {"uri": uri}, traceparent)
        if resposta.erro:
            raise ErroTransporteMCP(f"resources/read {uri} falhou: {resposta.erro.get('message')}")
        conteudos = resposta.resultado.get("contents") or []
        return "".join(c.get("text", "") for c in conteudos)

    async def chamar_tool(
        self,
        nome: str,
        argumentos: dict[str, Any],
        traceparent: str | None,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> RespostaMCP:
        params: dict[str, Any] = {"name": nome, "arguments": argumentos}
        if input_responses is not None:
            params["inputResponses"] = input_responses
        if request_state is not None:
            params["requestState"] = request_state  # ecoado sem modificacao
        return await self.request("tools/call", params, traceparent)


def _ler_corpo(r: httpx.Response) -> dict[str, Any]:
    """Aceita application/json ou um stream SSE com a resposta no ultimo evento."""
    texto = r.text
    if r.headers.get("content-type", "").startswith("text/event-stream"):
        dados = [linha[5:].strip() for linha in texto.splitlines() if linha.startswith("data:")]
        texto = dados[-1] if dados else ""
    try:
        corpo = json.loads(texto)
    except ValueError as e:
        raise ErroTransporteMCP(f"resposta do servidor MCP nao e JSON (HTTP {r.status_code})") from e
    if not isinstance(corpo, dict):
        raise ErroTransporteMCP("resposta do servidor MCP nao e um objeto JSON-RPC")
    return corpo
