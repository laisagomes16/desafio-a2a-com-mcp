"""Servidor MCP da Central de Salas (Streamable HTTP, stateless, revisao 2026-07-28).

Tres tools (listar_salas, consultar_disponibilidade, reservar_sala), um resource
(politica://uso) e o ciclo de MRTR na reserva: quando a sala pedida esta ocupada,
`reservar_sala` devolve um `InputRequiredResult` cujo requestState carrega o
pedido original e as alternativas oferecidas. O `RequestStateBoundary` do SDK sela
esse estado (AES-256-GCM, chave em REQUEST_STATE_SECRET, validade de 10 minutos) e
verifica a integridade no retry. O servidor nao guarda nada entre a pergunta e o retry.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)
from pydantic import BaseModel

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError

from log_requests import RequestLogMiddleware
from rede import servir

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

PORTA = int(os.environ.get("MCP_PORT", "7301"))
HOST = os.environ.get("MCP_HOST", "127.0.0.1")
TTL_REQUEST_STATE = 10 * 60  # segundos; o enunciado pede entre 5 e 30 minutos

INICIO_JANELA = time(8, 0)  # comparado com segundos e microssegundos
FIM_JANELA = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAX_ALTERNATIVAS = 3
FUSO_POLITICA = timezone(timedelta(hours=-3))  # horario de Sao Paulo, como diz a politica

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


def _segredo() -> str:
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou com menos de 32 bytes. Gere com:\n"
            '  python -c "import secrets; print(secrets.token_hex(32))"'
        )
    return segredo


# --------------------------------------------------------------------------- dominio

SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
RESERVAS: list[dict[str, Any]] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()


def _data(valor: str) -> datetime:
    try:
        data = datetime.fromisoformat(valor)
    except (TypeError, ValueError) as e:
        raise ToolError(f"Data invalida: {valor}") from e
    # Sem offset, vale o fuso da politica; com offset, convertemos para ele.
    return data.replace(tzinfo=FUSO_POLITICA) if data.tzinfo is None else data.astimezone(FUSO_POLITICA)


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Regras de sala e de politica, na ordem em que os erros sao reportados."""
    if sala not in SALAS_POR_ID:
        raise ToolError(f"Sala inexistente: {sala}")
    ini, fi = _data(inicio), _data(fim)
    if fi <= ini:
        raise ToolError(ERRO_INTERVALO)
    if ini.date() != fi.date() or ini.time() < INICIO_JANELA or fi.time() > FIM_JANELA:
        raise ToolError(ERRO_JANELA)
    if fi - ini > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict[str, Any]]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala and _data(r["inicio"]) < fi and ini < _data(r["fim"])
    ]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    capacidade = SALAS_POR_ID[sala]["capacidade"]
    livres = [
        s
        for s in SALAS
        if s["id"] != sala and s["capacidade"] >= capacidade and not conflitos(s["id"], ini, fi)
    ]
    livres.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in livres[:MAX_ALTERNATIVAS]]


def criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> dict[str, Any]:
    reserva = {
        "id": f"res-{len(RESERVAS) + 1:04d}",
        "sala": sala,
        "inicio": inicio,
        "fim": fim,
        "responsavel": responsavel,
    }
    RESERVAS.append(reserva)
    return reserva


# --------------------------------------------------------------------------- schemas de saida


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# --------------------------------------------------------------------------- servidor

mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    log_level="WARNING",
    request_state_security=RequestStateSecurity(keys=[_segredo()], ttl=TTL_REQUEST_STATE),
)


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar(sala, inicio, fim)
    em_conflito = conflitos(sala, ini, fi)
    return Disponibilidade(
        sala=sala,
        livre=not em_conflito,
        conflitos=[ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in em_conflito],
    )


CHAVE_ESCOLHA = "escolha_de_sala"  # chave da elicitation em inputRequests/inputResponses
MENSAGEM_ESCOLHA = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."
VERSAO_ESTADO = 1


def _exigir_elicitation_form(ctx: Context) -> None:
    """-32021 (HTTP 400) se o cliente nao declarou elicitation em form mode neste request.

    Mesma regra do SDK: `elicitation: {}` sem modos vale como form (forma anterior
    aos modos); declarar so `url` nao vale.
    """
    capacidades = ctx.client_capabilities
    elicitation = capacidades.elicitation if capacidades is not None else None
    if elicitation is not None and (elicitation.form is not None or elicitation.url is None):
        return
    raise MCPError(
        code=MISSING_REQUIRED_CLIENT_CAPABILITY,
        message=f"Client did not declare the form elicitation capability required by {CHAVE_ESCOLHA!r}",
        data={"requiredCapabilities": {"elicitation": {"form": {}}}},
    )


def _pedir_escolha(ctx: Context, pedido: dict[str, str]) -> InputRequiredResult:
    """Sala pedida ocupada: termina a resposta pedindo a escolha (MRTR).

    O servidor nao chama o cliente; ele devolve input_required com a pergunta e
    um requestState que carrega o pedido e as alternativas oferecidas. O SDK sela
    esse estado na saida, entao o que vai ao cliente e opaco e inadulteravel.
    """
    ini, fi = validar(pedido["sala"], pedido["inicio"], pedido["fim"])
    opcoes = alternativas(pedido["sala"], ini, fi)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    _exigir_elicitation_form(ctx)
    esquema = {
        "type": "object",
        "properties": {
            "sala": {"type": "string", "title": "Sala", "description": "Sala alternativa escolhida", "enum": opcoes}
        },
        "required": ["sala"],
    }
    estado = {"v": VERSAO_ESTADO, "pedido": pedido, "opcoes": opcoes}
    return InputRequiredResult(
        input_requests={
            CHAVE_ESCOLHA: ElicitRequest(
                params=ElicitRequestFormParams(message=MENSAGEM_ESCOLHA, requested_schema=esquema)
            )
        },
        request_state=json.dumps(estado, separators=(",", ":")),
    )


def _ler_estado(bruto: str) -> tuple[dict[str, str], list[str]]:
    """Le o requestState do retry. Quando chega aqui, o boundary do SDK ja decifrou,
    verificou a integridade e a validade, e conferiu que o retry e da mesma tool com
    os mesmos argumentos; adulterado ou vencido nem chega ao handler (-32602)."""
    try:
        estado = json.loads(bruto)
        pedido, opcoes = estado["pedido"], estado["opcoes"]
        if estado["v"] != VERSAO_ESTADO or not isinstance(pedido, dict) or not isinstance(opcoes, list):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise MCPError(code=INVALID_PARAMS, message="Invalid or expired requestState") from None
    return pedido, opcoes


def _reservar(pedido: dict[str, str], sala: str) -> ReservaOut:
    reserva = criar_reserva(sala, pedido["inicio"], pedido["fim"], pedido["responsavel"])
    return ReservaOut(
        reserva=reserva["id"],
        reservado=True,
        sala=sala,
        inicio=pedido["inicio"],
        fim=pedido["fim"],
        responsavel=pedido["responsavel"],
        politica=POLITICA_VERSAO,
    )


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
) -> ReservaOut | InputRequiredResult:
    if ctx.request_state is None:
        # Primeira rodada.
        pedido = {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
        ini, fi = validar(sala, inicio, fim)
        if conflitos(sala, ini, fi):
            return _pedir_escolha(ctx, pedido)
        return _reservar(pedido, sala)

    # Retry: o pedido sai do requestState selado, nunca dos argumentos reenviados.
    pedido, opcoes = _ler_estado(ctx.request_state)
    resposta = (ctx.input_responses or {}).get(CHAVE_ESCOLHA)
    if not isinstance(resposta, ElicitResult):
        raise MCPError(code=INVALID_PARAMS, message=f"inputResponses precisa trazer a resposta de {CHAVE_ESCOLHA!r}")
    if resposta.action != "accept":
        # decline ou cancel: conclui sem reservar, sem isError.
        return ReservaOut(reservado=False, motivo="recusado")
    escolhida = (resposta.content or {}).get("sala")
    if escolhida not in opcoes:
        raise MCPError(code=INVALID_PARAMS, message="A sala escolhida nao esta entre as alternativas oferecidas")
    ini, fi = validar(escolhida, pedido["inicio"], pedido["fim"])
    if conflitos(escolhida, ini, fi):
        # A alternativa foi ocupada depois da pergunta: pergunta de novo com as atuais.
        return _pedir_escolha(ctx, pedido)
    return _reservar(pedido, escolhida)


@mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown",
              description="Politica de uso das salas. A primeira linha declara a versao.")
def politica_de_uso() -> str:
    return POLITICA_TEXTO


def main() -> None:
    app = mcp.streamable_http_app(json_response=True, stateless_http=True, host=HOST)
    print(f"servidor MCP em http://{HOST}:{PORTA}/mcp", file=sys.stderr, flush=True)
    servir(RequestLogMiddleware(app), HOST, PORTA)


if __name__ == "__main__":
    main()
