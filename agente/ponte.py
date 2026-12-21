"""A ponte: onde o MRTR do MCP encontra a Task do A2A.

- `iniciar()` recebe o pedido em texto, abre a chamada MCP e entrega o resultado
  a `_aplicar_resultado()`.
- `_aplicar_resultado()` e o ponto em que `resultType: input_required` vira
  `TASK_STATE_INPUT_REQUIRED`: a pergunta vai para o cliente A2A como a linha
  `alternativas: ...`, e o requestState fica guardado em `tarefa.pendente`.
- `continuar()` recebe `escolha=<valor>`, monta o `inputResponses` com a mesma
  chave e repete o tools/call original com um id novo, levando o requestState
  ecoado sem modificacao.

O agente nao decide nada de dominio: conflito, politica e alternativas vem do
servidor MCP. Aqui so se traduz protocolo.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import sys
import traceback
from typing import Any

from mcp_cliente import ClienteMCP, ErroTransporteMCP, RespostaMCP
from tarefas import CANCELED, COMPLETED, FAILED, INPUT_REQUIRED, WORKING, Pendente, Tarefa

TOOL_RESERVA = "reservar_sala"
URI_POLITICA = "politica://uso"
CAMPOS_PEDIDO = ("sala", "inicio", "fim", "responsavel")

_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_PEDIDO = re.compile(r"^\s*reservar\s+(?P<resto>.+?)\s*$", re.IGNORECASE)
_PAR = re.compile(r"(\w+)=(.*?)(?=\s+\w+=|\s*$)")
_ESCOLHA = re.compile(r"^\s*escolha=(?P<valor>\S+)\s*$")
INVALID_PARAMS = -32602  # e o que o servidor devolve para requestState expirado ou adulterado


class PedidoInvalido(Exception):
    pass


def ler_traceparent(cabecalho: str | None) -> tuple[str, str] | None:
    """Devolve (trace-id, flags) de um traceparent W3C valido, ou None."""
    if not cabecalho:
        return None
    m = _TRACEPARENT.match(cabecalho.strip().lower())
    if not m or m.group(1) == "0" * 32 or m.group(2) == "0" * 16:
        return None
    return m.group(1), m.group(3)


def interpretar_pedido(texto: str) -> dict[str, str]:
    m = _PEDIDO.match(texto)
    if not m:
        raise PedidoInvalido(
            "Pedido invalido: use reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
        )
    pares = dict(_PAR.findall(m.group("resto")))
    faltando = [c for c in CAMPOS_PEDIDO if not pares.get(c)]
    if faltando:
        raise PedidoInvalido(f"Pedido invalido: faltam {', '.join(faltando)}")
    return {c: pares[c] for c in CAMPOS_PEDIDO}


def texto_da_mensagem(mensagem: dict[str, Any]) -> str:
    partes = mensagem.get("parts") or []
    return " ".join(p["text"] for p in partes if isinstance(p, dict) and isinstance(p.get("text"), str)).strip()


def _objeto(valor: Any) -> dict[str, Any]:
    """O que vem do servidor MCP e entrada externa: so usa o que tem a forma esperada."""
    return valor if isinstance(valor, dict) else {}


class Ponte:
    def __init__(self, mcp: ClienteMCP) -> None:
        self.mcp = mcp
        self._tools: set[str] | None = None
        self._versao_politica: str | None = None
        self._descoberta = asyncio.Lock()

    # ------------------------------------------------------------------ host MCP

    def _traceparent(self, tarefa: Tarefa) -> str | None:
        """Mesmo trace-id da Task, span-id novo a cada request MCP."""
        if not tarefa.trace_id:
            return None
        return f"00-{tarefa.trace_id}-{secrets.token_hex(8)}-{tarefa.trace_flags}"

    async def _descobrir(self, tarefa: Tarefa) -> None:
        """tools/list e leitura da politica antes da primeira chamada de tool.

        Feito uma vez por processo, sob demanda: o agente nao carrega lista de
        tools fixa, ele pergunta ao servidor o que existe.
        """
        async with self._descoberta:
            if self._tools is None:
                tools = await self.mcp.listar_tools(self._traceparent(tarefa))
                self._tools = {t.get("name") for t in tools}
                print(f"agente: tools descobertas {sorted(self._tools)}", file=sys.stderr, flush=True)
            if self._versao_politica is None:
                texto = await self.mcp.ler_resource(URI_POLITICA, self._traceparent(tarefa))
                primeira = texto.splitlines()[0] if texto else ""
                if ":" not in primeira:
                    raise ErroTransporteMCP(f"{URI_POLITICA} nao declara a versao na primeira linha")
                self._versao_politica = primeira.split(":", 1)[1].strip()
                print(f"agente: politica versao {self._versao_politica}", file=sys.stderr, flush=True)
        if TOOL_RESERVA not in self._tools:
            raise ErroTransporteMCP(f"o servidor MCP nao oferece a tool {TOOL_RESERVA}")

    # ------------------------------------------------------------------ A2A -> MCP

    async def iniciar(self, tarefa: Tarefa, texto: str) -> None:
        """Primeiro SendMessage de uma Task: interpreta o pedido e chama o MCP."""
        tarefa.mudar(WORKING)
        try:
            argumentos = interpretar_pedido(texto)
            await self._descobrir(tarefa)
            resposta = await self.mcp.chamar_tool(TOOL_RESERVA, argumentos, self._traceparent(tarefa))
            self._aplicar_resultado(tarefa, argumentos, resposta)
        except (PedidoInvalido, ErroTransporteMCP) as e:
            tarefa.mudar(FAILED, str(e))
        except Exception:
            self._falha_inesperada(tarefa)

    async def continuar(self, tarefa: Tarefa, texto: str) -> None:
        """SendMessage de continuacao de uma Task pausada em INPUT_REQUIRED."""
        pendente = tarefa.pendente
        assert pendente is not None and tarefa.estado == INPUT_REQUIRED

        m = _ESCOLHA.match(texto)
        valor = m.group("valor") if m else None
        if valor == "recusar":
            resposta_elicitation: dict[str, Any] = {"action": "decline"}
        elif valor in pendente.opcoes:
            resposta_elicitation = {"action": "accept", "content": {"sala": valor}}
        else:
            # Escolha fora do enum: a Task continua pausada e a pergunta se repete.
            tarefa.mudar(INPUT_REQUIRED, pendente.pergunta)
            return

        tarefa.mudar(WORKING)
        try:
            resposta = await self.mcp.chamar_tool(
                pendente.tool,
                pendente.argumentos,
                self._traceparent(tarefa),
                input_responses={pendente.chave: resposta_elicitation},
                request_state=pendente.request_state,
            )
        except ErroTransporteMCP:
            # O servidor MCP caiu: o requestState continua valido (o estado viaja
            # nele), entao a Task volta a esperar e o cliente pode tentar de novo.
            tarefa.mudar(INPUT_REQUIRED, pendente.pergunta)
            raise
        tarefa.pendente = None
        try:
            if _objeto(resposta.erro).get("code") == INVALID_PARAMS:
                # O requestState expirou (a pessoa demorou mais que o TTL) ou foi
                # recusado. Ele nao serve mais e o agente nao o reconstroi: faz o
                # pedido original de novo, como request novo, e devolve a pergunta
                # atualizada ao cliente A2A em vez de matar a Task.
                print(f"agente: task {tarefa.id} requestState recusado, refazendo o pedido",
                      file=sys.stderr, flush=True)
                resposta = await self.mcp.chamar_tool(pendente.tool, pendente.argumentos, self._traceparent(tarefa))
            self._aplicar_resultado(tarefa, pendente.argumentos, resposta)
        except ErroTransporteMCP as e:
            tarefa.mudar(FAILED, str(e))
        except Exception:
            self._falha_inesperada(tarefa)

    @staticmethod
    def _falha_inesperada(tarefa: Tarefa) -> None:
        """Qualquer erro nao previsto termina a Task em FAILED, nunca a deixa presa em WORKING."""
        traceback.print_exc(file=sys.stderr)
        tarefa.pendente = None
        if not tarefa.terminal:
            tarefa.mudar(FAILED, "Erro interno do agente ao processar a Task")

    # ------------------------------------------------------------------ MCP -> A2A

    def _aplicar_resultado(self, tarefa: Tarefa, argumentos: dict[str, str], resposta: RespostaMCP) -> None:
        if resposta.erro:
            erro = resposta.erro
            tarefa.mudar(FAILED, f"Erro do servidor MCP ({erro.get('code')}): {erro.get('message')}")
            return

        resultado = _objeto(resposta.resultado)
        if resultado.get("resultType") == "input_required":
            # >>> A PONTE: input_required do MCP vira TASK_STATE_INPUT_REQUIRED do A2A.
            pendente = self._pendente_de(argumentos, resultado)
            if pendente is None:
                tarefa.mudar(FAILED, "O servidor MCP pediu uma informacao que este agente nao sabe perguntar")
                return
            tarefa.pendente = pendente
            tarefa.mudar(INPUT_REQUIRED, pendente.pergunta)
            return

        blocos = resultado.get("content") if isinstance(resultado.get("content"), list) else []
        texto = " ".join(
            b["text"] for b in blocos if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        )
        if resultado.get("isError"):
            # Erro de execucao da tool: a mensagem exata vai para o historico da Task.
            tarefa.mudar(FAILED, texto or "A tool falhou sem mensagem")
            return

        dados = _objeto(resultado.get("structuredContent"))
        if dados.get("reservado") is False:
            tarefa.mudar(CANCELED, f"Nenhuma sala reservada: {dados.get('motivo') or 'recusado'}.")
            return

        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": self._versao_politica,
        }
        tarefa.artifacts.append({
            "artifactId": f"art-{secrets.token_hex(6)}",
            "name": "reserva",
            "parts": [{"text": json.dumps(reserva, ensure_ascii=False)}],
        })
        tarefa.mudar(COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")

    @staticmethod
    def _pendente_de(argumentos: dict[str, str], resultado: dict[str, Any]) -> Pendente | None:
        """Extrai a pergunta do input_required. O requestState nao e aberto: so guardado."""
        pedidos = _objeto(resultado.get("inputRequests"))
        request_state = resultado.get("requestState")
        if len(pedidos) != 1 or not isinstance(request_state, str):
            return None
        chave, pedido = next(iter(pedidos.items()))
        pedido = _objeto(pedido)
        params = _objeto(pedido.get("params"))
        if pedido.get("method") != "elicitation/create" or params.get("mode", "form") != "form":
            return None
        campo = _objeto(_objeto(_objeto(params.get("requestedSchema")).get("properties")).get("sala"))
        opcoes = campo.get("enum") or ([campo["const"]] if "const" in campo else [])
        if not isinstance(opcoes, list) or not opcoes:
            return None
        return Pendente(
            tool=TOOL_RESERVA,
            argumentos=dict(argumentos),
            chave=chave,
            opcoes=[str(o) for o in opcoes],
            request_state=request_state,
        )
