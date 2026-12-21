# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio. São dois processos Python separados que se falam por HTTP:

- `servidor-mcp/`: o servidor MCP **central-de-salas** (Streamable HTTP, stateless, revisão 2026-07-28) em `http://localhost:7301/mcp`. Tem três tools (`listar_salas`, `consultar_disponibilidade`, `reservar_sala`), o resource `politica://uso` e o ciclo completo de MRTR na reserva.
- `agente/`: o agente **Central de Salas**. Para fora, é um servidor A2A v1.0 (JSON-RPC 2.0) em `http://localhost:7300`, com card em `/.well-known/agent-card.json` e endpoint em `/a2a`. Por dentro, é um host MCP que descobre e chama as tools do servidor acima.

O agente não usa LLM. O pedido chega em formato fixo (`reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>`), a resposta à pausa também (`escolha=<id>` ou `escolha=recusar`), e cada decisão sai de uma regra.

## Como rodar

Pré-requisitos: Python 3.11 ou superior e git. O desafio pede no mínimo 3.10, mas o SDK oficial do MCP na v2 (`mcp==2.4.0`) declara `Requires-Python: >=3.11`. As versões ficam travadas no `pyproject.toml`. Nos comandos abaixo, use `python3` ou `python`, conforme o seu sistema.

### 1. Clonar e instalar (uma vez)

```bash
git clone https://github.com/laisagomes16/desafio-a2a-com-mcp
cd desafio-a2a-com-mcp
python3 -m venv .venv
source .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install .
```

### 2. Gerar o segredo do requestState

O servidor MCP sela o `requestState` com uma chave lida de `REQUEST_STATE_SECRET` e não sobe sem ela. A chave precisa ter pelo menos 32 bytes de aleatoriedade. Gere a sua e exporte no terminal do servidor MCP. Não faça commit do valor.

```bash
# bash / zsh
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

```powershell
# Windows PowerShell
$env:REQUEST_STATE_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
```

Para testar que o `requestState` sobrevive a um restart, reinicie o servidor **no mesmo terminal**, com o mesmo segredo. Com outro segredo, os estados emitidos antes passam a ser recusados com -32602, como deve ser.

### 3. Subir os dois processos (um terminal para cada, com a venv ativa)

```bash
# terminal 1: servidor MCP (porta 7301). O log de cada request sai no stderr.
python3 servidor-mcp/servidor.py

# terminal 2: agente A2A (porta 7300)
python3 agente/agente.py
```

Variáveis opcionais, todas com o padrão que o validador espera: `MCP_PORT=7301` e `MCP_HOST=127.0.0.1` no servidor; `AGENTE_PORT=7300`, `AGENTE_HOST=127.0.0.1`, `MCP_URL=http://127.0.0.1:7301/mcp` e `AGENTE_URL_PUBLICA=http://127.0.0.1:7300` (a URL que vai no card) no agente. Os dois processos escutam em `127.0.0.1` e em `::1`, para que `localhost` responda na hora tanto por IPv4 quanto por IPv6.

### 4. Rodar o validador (com os dois processos recém-iniciados)

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

As reservas ficam em memória. Antes de rodar o validador de novo, reinicie os dois processos.

### Conferências manuais do fluxo do avaliador

```bash
curl http://localhost:7300/.well-known/agent-card.json

# SendMessage do exemplo 08: a Task para em TASK_STATE_INPUT_REQUIRED com "alternativas: sala-fusca, sala-mirante"
python3 -c "import json; print(json.dumps(json.load(open('exemplos/wire/08-a2a-send-message.json'))['request']['body']))" \
  | curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' \
         -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01' -d @-

# continuação (troque <task-id> pelo id devolvido acima)
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":2,"method":"SendMessage","params":{"message":{"messageId":"m2","role":"ROLE_USER","parts":[{"text":"escolha=sala-mirante"}],"taskId":"<task-id>"}}}'
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":3,"method":"GetTask","params":{"id":"<task-id>"}}'
```

## Onde a ponte acontece

A costura fica toda em [`agente/ponte.py`](agente/ponte.py). O agente chama `reservar_sala` pelo cliente MCP cru de [`agente/mcp_cliente.py`](agente/mcp_cliente.py). Esse cliente não tem callback de elicitation de propósito, para que o `input_required` chegue intacto. A resposta passa por `Ponte._aplicar_resultado` ([`ponte.py:184`](agente/ponte.py#L184)). É nesse ponto, marcado com `>>> A PONTE`, que `resultType: "input_required"` vira `TASK_STATE_INPUT_REQUIRED`: `_pendente_de` lê a chave de `inputRequests` e o enum do `requestedSchema`, a Task recebe como mensagem de status exatamente `alternativas: <ids na ordem do enum>`, e o `requestState` é guardado sem ser aberto em `tarefa.pendente` (um `Pendente`, em [`agente/tarefas.py`](agente/tarefas.py), que vive ao lado da Task e nunca entra no que `para_wire()` serializa). O caminho de volta é `Ponte.continuar` ([`ponte.py:128`](agente/ponte.py#L128)). Ele recebe o `SendMessage` com `taskId` e `escolha=<valor>`. Uma escolha dentro do enum vira `{"action": "accept", "content": {"sala": ...}}`, `recusar` vira `{"action": "decline"}`, e qualquer outra coisa mantém a Task pausada e repete a pergunta. Em seguida, o agente repete o `tools/call` original com os mesmos argumentos, `inputResponses` na mesma chave e o `requestState` ecoado byte a byte ([`ponte.py:151`](agente/ponte.py#L151)). O id de JSON-RPC é sempre novo, porque `ClienteMCP` tira cada id de um contador. No servidor, a pergunta nasce em `_pedir_escolha` ([`servidor-mcp/servidor.py:216`](servidor-mcp/servidor.py#L216)). Quando a sala pedida está ocupada, `reservar_sala` devolve um `InputRequiredResult` com a elicitation em form mode, sob a chave `escolha_de_sala`, e um `requestState` com o pedido original e as alternativas oferecidas. Se o cliente não declarou elicitation em form mode, a resposta é -32021. No retry ([`servidor-mcp/servidor.py:274`](servidor-mcp/servidor.py#L274)), o SDK já verificou o `requestState`, e a tool reconstrói o pedido a partir dele, valida a resposta contra as alternativas seladas e conclui.

## Decisões técnicas

**Proteção do requestState.** Usei o utilitário do próprio SDK, `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=600)`, instalado pelo `MCPServer` como middleware `RequestStateBoundary`. O token é AES-256-GCM, com chave derivada do segredo por HKDF-SHA256. Isso dá integridade e também confidencialidade: o cliente não lê nem altera o estado. O token tem prefixo de versão (`v1.`), e o envelope selado carrega `iat`, `exp`, o método, o nome da tool, um digest dos argumentos e a audiência (o nome do servidor). Qualquer caractere trocado quebra a tag do GCM e é recusado com -32602 (`Invalid or expired requestState`). O motivo real vai só para o stderr. A chave vem exclusivamente da variável de ambiente, e o servidor se recusa a subir se ela faltar ou tiver menos de 32 bytes. Não há segredo no código.

**Validade.** São 10 minutos (`TTL_REQUEST_STATE = 600` em `servidor-mcp/servidor.py`), dentro da faixa de 5 a 30 que o enunciado pede. Depois disso, o retry recebe -32602. Se a pessoa responder à pausa depois de o estado expirar, o agente não mata a Task: ele descarta o `requestState` vencido, sem abrir nem reconstruir, e refaz o pedido original como um request novo. A Task então volta a pausar com as alternativas atuais ou conclui, se a sala pedida tiver ficado livre.

**Janela de uso.** O início e o fim são convertidos para o fuso da política (-03:00) e comparados com segundos, então `20:00:59` fica fora da janela. No retry, a sala escolhida é validada de novo e checada contra conflitos antes de gravar. Se outra Task ocupou essa alternativa depois da pergunta, a tool pergunta de novo com as alternativas atuais em vez de reservar duas vezes.

**Argumentos adulterados no retry.** O envelope sela um digest dos argumentos originais. Se o retry chega com argumentos diferentes, a verificação falha (`request binding`) e o servidor rejeita o estado com -32602, um dos dois caminhos que o enunciado aceita. Nada é reservado com os valores adulterados.

**Sem estado no servidor entre as rodadas.** O servidor MCP roda com `stateless_http=True` e não guarda nada entre o `input_required` e o retry. O `requestState` carrega tudo o que o retry precisa: o pedido original e as alternativas oferecidas. A tool reconstrói o pedido a partir dele e aceita a resposta se ela estiver entre as alternativas seladas, sem recalcular a pergunta. Por isso o retry funciona depois de um restart, desde que o segredo seja o mesmo, mesmo que as reservas em memória tenham mudado no meio. Uma versão anterior recalculava a pergunta no retry e, depois de um restart, perguntava de novo em vez de concluir. Peguei isso rodando o passo 12 do fluxo do avaliador. Todo request precisa trazer `io.modelcontextprotocol/protocolVersion` e `io.modelcontextprotocol/clientCapabilities` no `_meta`. Sem eles, o SDK responde -32602 com HTTP 400. Ele também confere os headers `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name` contra o corpo, e responde -32020 se não baterem. As reservas ficam em memória, carregadas de `dados/reservas.json` na subida.

**Log no stderr.** O middleware ASGI de `servidor-mcp/log_requests.py` fica antes do SDK e registra cada request JSON-RPC com `method`, `id`, `traceparent` (do `_meta`), `name`/`uri` e `retry=sim` quando há `requestState`. Por ficar antes do SDK, até os requests recusados aparecem.

**Estado das Tasks.** As Tasks ficam em memória no processo do agente (`Tarefas` em `agente/tarefas.py`), cada uma com id, contextId, estado, histórico, artifacts, o trace-id do cliente e uma trava `asyncio.Lock` própria. O estado pausado é por Task: cada `Tarefa` tem o seu `Pendente`, com a sua chave, o seu enum e o seu `requestState`, então duas Tasks pausadas ao mesmo tempo não se misturam. Estado terminal (`COMPLETED`, `FAILED`, `CANCELED`) é definitivo: `Tarefa.mudar` não sai dele, e um `SendMessage` para uma Task terminal recebe o erro A2A `UnsupportedOperationError` (-32004). Uma Task inexistente recebe `TaskNotFoundError` (-32001).

**Host MCP.** Na primeira Task, o agente faz `tools/list` (sem lista fixa no código) e `resources/read politica://uso`, extrai a versão da primeira linha da política e guarda as duas coisas para o resto do processo. Todo request MCP leva `protocolVersion`, `clientInfo` e `clientCapabilities: {"elicitation": {"form": {}}}` no `_meta`, além dos headers espelhados. Quando o `SendMessage` traz o header `traceparent`, o agente reaproveita o trace-id dele, com um span-id novo, no `_meta.traceparent` de todos os requests MCP daquela Task. Um `isError: true` da tool termina a Task em `TASK_STATE_FAILED`, com a mensagem exata da tool no status e no histórico. Se o servidor MCP estiver fora do ar durante uma continuação, a Task continua em `INPUT_REQUIRED` com o `requestState` intacto, o cliente recebe um erro JSON-RPC e pode tentar de novo. Qualquer erro inesperado vira um erro JSON-RPC -32603, nunca um HTTP 500 em texto, e a Task vai para `TASK_STATE_FAILED` em vez de ficar presa em `WORKING`.

**Por que Python.** Os exemplos de `exemplos/wire/` foram capturados com o SDK Python, e o formato bate: o token `v1.` do requestState, a forma do `input_required` e a do -32021. A chave da elicitation é `escolha_de_sala` (o enunciado deixa a chave a cargo do servidor), e o `requestedSchema` usa sempre `enum`, mesmo com uma única alternativa.

## Saída do validador

Última execução, com os dois processos recém-iniciados a partir de um clone limpo:

```
trace-id desta execucao: 2edf98ad26ce11f8007f9ee407272de5
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
