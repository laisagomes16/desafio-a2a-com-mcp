"""Servidor MCP da Central de Salas (Streamable HTTP, stateless, revisao 2026-07-28).

Tres tools (listar_salas, consultar_disponibilidade, reservar_sala), um resource
(politica://uso) e o ciclo de MRTR na reserva: quando a sala pedida esta ocupada,
o resolver `escolha_de_sala` devolve um `Elicit`, e o SDK transforma isso em
`resultType: input_required` com um `requestState` selado (AES-256-GCM, chave em
REQUEST_STATE_SECRET). O servidor nao guarda nada entre a pergunta e o retry.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, create_model

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.server.request_state import RequestStateSecurity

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


def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[BaseModel] | None:
    """Resolver do MRTR: roda antes do corpo da tool, em cada rodada.

    Sala livre: devolve None e o corpo reserva a sala pedida. Sala ocupada:
    devolve um Elicit com as alternativas, e o SDK responde input_required (ou
    -32021, se o cliente nao declarou elicitation em form mode). No retry, o SDK
    reexecuta este resolver e casa a resposta do cliente com a pergunta.
    """
    ini, fi = validar(sala, inicio, fim)
    if not conflitos(sala, ini, fi):
        return None
    opcoes = alternativas(sala, ini, fi)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    Escolha = create_model(
        "Escolha",
        sala=(Literal[tuple(opcoes)], Field(title="Sala", description="Sala alternativa escolhida")),
    )
    return Elicit("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.", Escolha)


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[BaseModel], Resolve(escolha_de_sala)],
) -> ReservaOut:
    if not isinstance(escolha, AcceptedElicitation):
        return ReservaOut(reservado=False, motivo="recusado")
    sala_final = sala if escolha.data is None else escolha.data.sala
    # Defesa em profundidade: o SDK ja reexecuta o resolver no retry e descarta
    # a resposta se as alternativas mudaram, mas a escrita nunca confia nisso.
    ini, fi = validar(sala_final, inicio, fim)
    if conflitos(sala_final, ini, fi):
        raise ToolError(f"Sala ocupada no intervalo: {sala_final}")
    reserva = criar_reserva(sala_final, inicio, fim, responsavel)
    return ReservaOut(
        reserva=reserva["id"],
        reservado=True,
        sala=sala_final,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=POLITICA_VERSAO,
    )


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
