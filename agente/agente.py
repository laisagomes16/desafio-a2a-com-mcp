"""Agente Central de Salas: servidor A2A v1.0 (JSON-RPC 2.0 sobre HTTP) por fora,
host MCP por dentro.

    GET  /.well-known/agent-card.json   Agent Card
    POST /a2a                           SendMessage, GetTask

Sem LLM: o pedido chega em formato fixo e a decisao e por regra.
"""

from __future__ import annotations

import os
import sys
import traceback
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_cliente import ClienteMCP, ErroTransporteMCP
from ponte import Ponte, ler_traceparent, texto_da_mensagem
from rede import servir
from tarefas import INPUT_REQUIRED, SUBMITTED, Tarefas

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL_PUBLICA", f"http://127.0.0.1:{PORTA}").rstrip("/")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")

# Codigos JSON-RPC: genericos da spec JSON-RPC e especificos da A2A v1.0 (secao 5.4).
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
UNSUPPORTED_OPERATION = -32004

AGENT_CARD: dict[str, Any] = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [
        {"url": f"{URL_PUBLICA}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    ],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}


class ErroRPC(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem


tarefas = Tarefas()
mcp = ClienteMCP(MCP_URL)
ponte = Ponte(mcp)


async def send_message(params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
    mensagem = params.get("message")
    if not isinstance(mensagem, dict) or not isinstance(mensagem.get("parts"), list):
        raise ErroRPC(INVALID_PARAMS, "params.message com parts e obrigatorio")
    texto = texto_da_mensagem(mensagem)
    if not texto:
        raise ErroRPC(INVALID_PARAMS, "a mensagem precisa de uma part de texto")
    trace = ler_traceparent(traceparent)

    task_id = mensagem.get("taskId")
    if task_id is not None and not isinstance(task_id, str):
        raise ErroRPC(INVALID_PARAMS, "message.taskId precisa ser texto")
    if not task_id:
        context_id = mensagem.get("contextId")
        tarefa = tarefas.criar(context_id if isinstance(context_id, str) else None)
        if trace:
            tarefa.trace_id, tarefa.trace_flags = trace
        tarefa.historico.append(mensagem)
        print(f"agente: task {tarefa.id} {SUBMITTED}", file=sys.stderr, flush=True)
        async with tarefa.trava:
            await ponte.iniciar(tarefa, texto)
        print(f"agente: task {tarefa.id} {tarefa.estado}", file=sys.stderr, flush=True)
        return {"task": tarefa.para_wire()}

    tarefa = tarefas.obter(task_id)
    if tarefa is None:
        raise ErroRPC(TASK_NOT_FOUND, f"Task nao encontrada: {task_id}")
    async with tarefa.trava:
        if tarefa.terminal:
            raise ErroRPC(UNSUPPORTED_OPERATION, f"Task {task_id} esta em estado terminal ({tarefa.estado})")
        if tarefa.estado != INPUT_REQUIRED:
            raise ErroRPC(UNSUPPORTED_OPERATION, f"Task {task_id} nao esta esperando resposta ({tarefa.estado})")
        if trace:
            tarefa.trace_id, tarefa.trace_flags = trace
        tarefa.historico.append(mensagem)
        try:
            await ponte.continuar(tarefa, texto)
        except ErroTransporteMCP as e:
            raise ErroRPC(INTERNAL_ERROR, f"{e}; a Task continua aguardando a escolha") from e
        print(f"agente: task {tarefa.id} {tarefa.estado}", file=sys.stderr, flush=True)
        return {"task": tarefa.para_wire()}


async def get_task(params: dict[str, Any], _traceparent: str | None) -> dict[str, Any]:
    task_id = params.get("id")
    if not isinstance(task_id, str):
        raise ErroRPC(INVALID_PARAMS, "params.id e obrigatorio")
    tarefa = tarefas.obter(task_id)
    if tarefa is None:
        raise ErroRPC(TASK_NOT_FOUND, f"Task nao encontrada: {task_id}")
    limite = params.get("historyLength")
    return {"task": tarefa.para_wire(limite if isinstance(limite, int) else None)}


METODOS = {"SendMessage": send_message, "GetTask": get_task}


def _erro(id_: Any, codigo: int, mensagem: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": codigo, "message": mensagem}})


async def a2a(request: Request) -> JSONResponse:
    try:
        corpo = await request.json()
    except ValueError:
        return _erro(None, PARSE_ERROR, "JSON invalido")
    if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0" or not isinstance(corpo.get("method"), str):
        return _erro(corpo.get("id") if isinstance(corpo, dict) else None, INVALID_REQUEST, "request JSON-RPC invalido")
    id_ = corpo.get("id")
    metodo = METODOS.get(corpo["method"])
    if metodo is None:
        return _erro(id_, METHOD_NOT_FOUND, f"metodo nao suportado: {corpo['method']}")
    params = corpo.get("params")
    if not isinstance(params, dict):
        return _erro(id_, INVALID_PARAMS, "params precisa ser um objeto")
    try:
        resultado = await metodo(params, request.headers.get("traceparent"))
    except ErroRPC as e:
        return _erro(id_, e.codigo, e.mensagem)
    except Exception:
        # Nunca devolver um 500 em texto: o binding JSON-RPC pede um objeto de erro.
        traceback.print_exc(file=sys.stderr)
        return _erro(id_, INTERNAL_ERROR, "erro interno do agente")
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": resultado})


async def agent_card(_request: Request) -> JSONResponse:
    return JSONResponse(AGENT_CARD)


@asynccontextmanager
async def ciclo_de_vida(_app: Starlette):
    yield
    await mcp.fechar()


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
        Route("/a2a", a2a, methods=["POST"]),
    ],
    lifespan=ciclo_de_vida,
)


if __name__ == "__main__":
    print(f"agente A2A em {URL_PUBLICA} (card em /.well-known/agent-card.json), MCP em {MCP_URL}",
          file=sys.stderr, flush=True)
    servir(app, HOST, PORTA)
