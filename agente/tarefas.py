"""Tasks A2A em memoria: identidade, estado, historico e artifacts.

O `Pendente` e o lado privado da Task pausada: guarda o requestState e a chave
da elicitation que vieram do servidor MCP. Ele vive ao lado da Task, nunca
dentro dela, e por isso nao tem como vazar em `para_wire()`.
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from typing import Any

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
CANCELED = "TASK_STATE_CANCELED"
REJECTED = "TASK_STATE_REJECTED"
TERMINAIS = {COMPLETED, FAILED, CANCELED, REJECTED}


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{secrets.token_hex(6)}"


@dataclass
class Pendente:
    """O que o agente precisa para repetir o tools/call depois da resposta do cliente A2A."""

    tool: str
    argumentos: dict[str, Any]
    chave: str  # a chave que o servidor atribuiu em inputRequests
    opcoes: list[str]  # o enum da elicitation, na ordem em que veio
    request_state: str  # opaco: guardado e ecoado, nunca aberto

    @property
    def pergunta(self) -> str:
        return "alternativas: " + ", ".join(self.opcoes)


@dataclass
class Tarefa:
    id: str
    context_id: str
    estado: str = SUBMITTED
    mensagem_status: dict[str, Any] | None = None
    historico: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    trace_id: str | None = None
    trace_flags: str = "01"
    pendente: Pendente | None = None
    trava: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def terminal(self) -> bool:
        return self.estado in TERMINAIS

    def mudar(self, estado: str, texto: str | None = None) -> None:
        if self.terminal:
            raise RuntimeError(f"Task {self.id} ja esta em {self.estado} e nao muda mais")
        self.estado = estado
        if texto is not None:
            mensagem = {
                "messageId": novo_id("msg"),
                "role": "ROLE_AGENT",
                "parts": [{"text": texto}],
                "taskId": self.id,
                "contextId": self.context_id,
            }
            self.mensagem_status = mensagem
            self.historico.append(mensagem)
        else:
            self.mensagem_status = None

    def para_wire(self, limite_historico: int | None = None) -> dict[str, Any]:
        status: dict[str, Any] = {"state": self.estado}
        if self.mensagem_status:
            status["message"] = self.mensagem_status
        historico = self.historico
        if limite_historico is not None:
            historico = historico[-limite_historico:] if limite_historico > 0 else []
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": historico,
            "artifacts": self.artifacts,
        }


class Tarefas:
    def __init__(self) -> None:
        self._por_id: dict[str, Tarefa] = {}

    def criar(self, context_id: str | None) -> Tarefa:
        tarefa = Tarefa(id=novo_id("task"), context_id=context_id or novo_id("ctx"))
        self._por_id[tarefa.id] = tarefa
        return tarefa

    def obter(self, task_id: str) -> Tarefa | None:
        return self._por_id.get(task_id)
