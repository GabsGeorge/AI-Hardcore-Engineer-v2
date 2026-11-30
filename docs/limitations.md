# Limitações aceitas (`shortcut:`) e trade-offs (T178)

Decisões conscientes que trocam robustez máxima por simplicidade/custo, e o que ficou de fora.
Cada item lista **onde**, **o que** e **o caminho de evolução**.

---

## 1. Rate limit por usuário em Redis (janela deslizante)

- **Onde**: [src/app/api/limits.py](../src/app/api/limits.py)
- **O que**: até então era um contador por minuto fixo, e uma rajada que atravessava a virada do
  minuto passava com até 2× o limite (o QA independente viu 35/35 aceitas, QA-027). Agora é uma
  janela deslizante de 60 s (sorted set por `user_id`); pedido recusado não conta, e o
  `Retry-After` é o instante em que o pedido mais antigo sai da janela. Teste:
  `tests/security/test_rate_limit.py::test_burst_across_the_minute_boundary_is_limited`.
- **Limite que fica**: é por `user_id` (`users.id`). Desde 2026-11-27 cada conta web de
  operador/admin tem o próprio `users.id` (o id da conta), então cada uma tem o seu balde
  (revisão QA N2). Só os tokens Bearer emitidos por `scripts/issue_token.py` para os usuários
  seed (`operador01`, `admin01`) continuam sendo esses usuários.

## 2. Circuit breaker in-process

- **Onde**: [src/app/core/resilience.py](../src/app/core/resilience.py), aplicado ao DuckDuckGo
  em [knowledge_tools.py](../src/app/tools/knowledge_tools.py).
- **O que**: estado do breaker vive por processo (dict em memória, protegido por `asyncio.Lock`).
- **Consequência**: num cluster multi-réplica, cada réplica "aprende" o estado da dependência
  separadamente — a quinta falha seguida de **cada** réplica abre o circuito dela, não o global.
- **Risco aceito**: baixo para o volume atual. Com o circuito aberto, o web_search devolve lista
  vazia e o Knowledge responde só com a base interna.
- **Fora do breaker, por decisão**: o LLM já tem `max_retries` e o modelo de fallback
  (`OPENAI_MODEL_FALLBACK`); um breaker na frente só trocaria uma resposta degradada por outra.
  O reranker (FlashRank) roda em processo, sem rede, então não há dependência para isolar.
- **Evolução**: mover para Redis com chaves por `cb:{service}` + `SET NX EX` quando houver
  mais de uma réplica em produção. A API pública (`get_breaker`, `with_circuit_breaker`) fica
  igual.

## 3. Chunker baseado em palavras

- **Onde**: [src/app/rag/chunking.py](../src/app/rag/chunking.py)
- **O que**: contamos palavras separadas por whitespace como aproximação de tokens.
- **Consequência**: o tamanho real do chunk em tokens varia (PT ~1.3 tokens/palavra, EN ~1.0),
  então o teto efetivo oscila. Ainda assim fica dentro do limite do embedding model.
- **Risco aceito**: baixo. Para `text-embedding-3-small` (8191 tokens), a margem é folgada.
- **Evolução**: trocar por `tiktoken` quando o perfil de documento ficar mais longo (ou mudar
  para outro embedding com limite menor).

## 4. CVEs aceitas em `.trivyignore.yaml`

Toda entrada do `.trivyignore.yaml` tem data de expiração; depois dessa data o Trivy volta
a quebrar a CI. A lista é curta por desenho.

### CVE-2023-54404 — `zod@3.23.8` (SPA)

- **Onde**: [apps/web/package-lock.json](../apps/web/package-lock.json)
- **O que**: `zod` 3.23.8 tem DoS via array sem limite; o fix é em `zod@4.6.6`.
- **Por que aceito até 2026-12-15**: migrar `zod` 3.x → 4.x é breaking (schema API muda —
  `.pick/.omit/.extend` ficam diferentes, `z.string().email()` vira `z.email()`). Todos os
  schemas do SPA validam inputs pequenos de usuário (login, mensagem de chat, feedback), com
  rate limit upstream de 30 req/min (REQ-SEC-08); a superfície de DoS real é mínima. A
  migração vai acompanhada de reescrita de todos os schemas em [apps/web/src/features/](../apps/web/src/features/).
- **Caminho de resolução**: PR dedicado antes de 2026-12-15, com `zod@4.x` + atualização de
  todos os `.safeParse` do SPA + regressão da suite Vitest.
- **Evidência de monitoramento**: a CI roda `trivy fs` em cada PR; qualquer CVE nova HIGH ou
  CRITICAL que não esteja aqui quebra o pipeline.

## 5. Classificador de entrada fail-open

- **Onde**: `src/app/guardrails/input.py::_classify`.
- **O que**: o classificador LLM (`input_guard`) é a terceira barreira do guardrail de entrada.
  Se o LLM falha (timeout, erro da API, saída inválida), `_classify` devolve `None` e a pergunta
  **segue** como `pass`: a heurística (segunda barreira) já rodou, mas nada mais bloqueia.
- **Por que é aceitável aqui**: a defesa que importa não depende do classificador.
  (1) A identidade vem só do token (ADR 0005), então nenhuma frase troca o cliente consultado;
  (2) cada agente só chama as tools da sua allowlist, que leem o cliente de `config`, nunca do
  texto; (3) ações com efeito colateral exigem aprovação do operador; (4) o guardrail de saída
  re-mascara PII, reescreve promessas financeiras e barra respostas sem base (grounding). Com o
  LLM fora, um ataque de prompt injection que escape da heurística chega ao supervisor, mas não
  ganha acesso a dados de outro cliente nem executa ação.
- **Caminho fail-closed**: quando `_classify` devolver `None`, marcar `input:blocked` (ou
  `degraded_response` com "tente de novo") e contar em `getnet_guardrail_blocks_total{kind="classifier_unavailable"}`;
  ligar por variável (`INPUT_GUARD_FAIL_CLOSED=1`) para não derrubar o atendimento quando o
  provedor do LLM oscila. Custo: indisponibilidade do LLM vira indisponibilidade do chat.

## 6. Reconexão dos canais SSE: o que ela cobre e o que não cobre

- **Onde**: `src/app/api/chat.py` (`chat_stream`), `src/app/api/limits.py`,
  `apps/web/src/features/chat/ChatPage.tsx`, `apps/web/src/lib/sse.ts`.
- **O POST do chat reconecta (T056, 2026-11-28)**: cada envio leva uma `Idempotency-Key`. Se o
  fluxo cai sem `done`, ou a api está fora do ar atrás do proxy (502, 503, 504), a tela avisa "A
  conexão caiu. Tentando de novo…" e reenvia o mesmo pedido com a mesma chave, depois de 1 s e
  de 2 s. No servidor o turno é uma tarefa própria: termina e grava a resposta mesmo que o
  cliente tenha ido embora. O reenvio recebe o `done` da primeira tentativa (espera por ela, se
  ainda estiver rodando), então a pergunta e a resposta ficam uma vez na conversa.
- **O que a reconexão não faz**:
  - não retoma o texto do rascunho: quem reconecta recebe só o `done` (o rascunho some na queda
    e a resposta verificada aparece inteira);
  - depois de três tentativas sem resposta, a tela mostra "resposta interrompida" e para. Se o
    lojista digitar a pergunta de novo, é um envio novo, com outra chave; a resposta do primeiro
    turno, se ele terminou, está no histórico;
  - um turno que falhou no servidor (evento `error`) não é repetido sozinho: a chave é liberada
    e a tela mostra o erro;
  - a espera pela primeira tentativa vale enquanto a reserva da chave existe (120 s). A resposta
    guardada vale 24 h, no Redis; sem Redis não há replay;
  - a mesma chave com outra mensagem é recusada com 409 (`idempotency_conflict`).
- **Canal de eventos da conversa**: usa a reconexão nativa do `EventSource`; quando o navegador
  desiste (HTTP 401/403/404/429), o canal fica fechado até o lojista recarregar a conversa.
- **Canal aberto depois da resposta do operador** (corrigido em 2026-11-27): o reply retoma o
  grafo (grava a resposta) e só depois resolve o ticket. O canal guardava as respostas que já
  existiam ao abrir e só mandava `final_message` para as novas, então um canal aberto ou reaberto
  entre as duas gravações mandava só `handoff_update: resolved`, e um aberto depois das duas não
  mandava nada: a resposta não chegava ao lojista. Agora, ao ver o ticket passar a `resolved` (ou já `resolved` ao abrir) sem
  ter mandado a resposta, o canal manda a última resposta como `final_message` antes do
  `handoff_update`, com o mesmo `id` (`final_message:{n}`), e o cliente descarta a repetição
  depois de uma reconexão. Só faz isso quando o checkpoint marca esse ticket como resolvido no
  último turno (`escalation`, zerado a cada turno novo), para nunca mandar uma resposta posterior
  como se fosse a do atendente; se não consegue ler o checkpoint naquele ciclo, segura o
  `resolved` e tenta no próximo. O chat não repete a bolha quando a mesma resposta já veio do
  `GET /v1/conversations/{id}` (página carregada entre as duas gravações). Uma página carregada
  depois do `resolved` não abre o canal e não perde nada: o GET lê o status antes das mensagens,
  e a resposta é gravada antes do `resolved`.
  **Ainda em aberto**: a expiração (`ops/scheduler.py::_expire_sweep`) segue o mesmo padrão
  (grava a mensagem de expiração e depois marca `expired`); um canal aberto entre as duas recebe
  `handoff_expired` sem essa mensagem. A tela mostra "atendimento encerrado" mesmo assim.
- **Falha intermitente do E2E `07-hitl-realtime`** (corrigida em 2026-11-27): não era a corrida
  acima. A resposta do teste levava `Date.now()` (13 dígitos), e ~10% desses números passam no
  Luhn: o guardrail de saída mascarava a resposta do operador como `[CARTAO]`, como deve, e o
  texto esperado nunca aparecia. As três falhas no CI (45924616525, 46070852196, 46073927534)
  tinham números Luhn-válidos. O teste agora usa o carimbo em base 36, sem sequência longa de
  dígitos; o limite de 5 s e os retries não mudaram.
- **Custo do canal de eventos** (revisão QA N9): `/v1/conversations/{id}/events` consulta o banco
  a cada 1 s (o ticket, o checkpoint da conversa e o último handoff: 3 leituras) e fecha após 60
  ciclos; o navegador reabre. São no máximo 3 canais por usuário (`SSE_EVENTS_MAX_PER_USER`), ou
  seja até 9 leituras/s por usuário com a conversa aberta, todas por chave primária. Com o volume
  atual isso não pesa no pool (30 conexões); com muitos lojistas simultâneos, sim.
  **Evolução**: `LISTEN/NOTIFY` do Postgres (um gatilho em `handoffs`/`conversations` e um
  ouvinte por processo que distribui aos canais), mantendo a ordem `final_message` antes de
  `handoff_update`, que hoje vem da leitura em sequência.

## 7. Testes planejados: todos escritos, nenhum com falha esperada

A auditoria de 2026-11-24 tinha desmarcado em `specs/*/tasks.md` as tasks cujo teste não existia.
Em 2026-11-28 todas ganharam teste: métricas e spans de auth (T035), contrato de `/v1/auth/*`
contra `auth.yaml` (T036), verificação de e-mail (T038), listagem de sessões (T039), reset de
senha (T040), chat E2E com login e api reais (T054) e os roteiros dos 21 cenários do golden set
(T126). Dois achados viraram correção: o reset gastava o link quando a senha nova era fraca, e o
contrato não documentava os 422 que a API devolve para corpo inválido.

- **T056** (reenviar o turno depois de o fluxo cair não pode duplicar a mensagem) ficou com o
  teste marcado `xfail(strict=True)` até a reconexão do POST existir. Ela foi implementada em
  2026-11-28 (§6) e a marca saiu: `tests/integration/test_chat_stream_mergeback.py` tem 7 testes,
  todos passando, e a suíte não tem mais nenhuma falha esperada.

## 8. Golden set: o cenário do Pix (1 falha em 13 em 2026-11-28)

- **Onde**: [docs/reports/eval.md](reports/eval.md) (segunda rodada de 2026-11-26, saída bruta em
  `docs/reports/data/golden-set-2026-11-26-v2.*`).
- **O que**: rota exata **98,3% de média e 95% de mínimo** em 3 passagens (gate 95%: passa; era
  86,7% na primeira rodada do dia e 88,3% em 2026-11-25). `sc-02-knowledge-pix` (taxa do Pix
  para PJ) passa em 1 de 3; nenhum cenário falha sempre.
- **Por que o sc-02 ainda oscila**: as páginas da Getnet se contradizem sobre a taxa do Pix e não
  trazem número. A resposta certa é relatar as duas fontes e dizer onde o lojista vê o valor do
  plano; ela sai na maioria das vezes, mas numa passagem o verificador de saída ainda trocou a
  resposta e noutra a especialista ficou abaixo de 0,70 e o turno escalou.
- **2026-11-27** ([eval.md](reports/eval.md), saída em `golden-set-2026-11-27.*`): rota
  **100%**, fontes **100%**, nenhum cenário instável. O `sc-02` voltou a passar nas 3 passagens
  depois que a evidência do verificador passou a seguir a numeração das citações (§14).
- **2026-11-28** (saída em `golden-set-2026-11-28.*` e `chat-repeat-2026-11-28.json`): rota
  **100%**; fontes **91,7%** de média (4/4, 3/4, 4/4). Na segunda passagem o verificador de saída
  trocou a resposta do `sc-02` por "não encontrei base". A mesma pergunta 10 vezes pela API deu
  fonte em 10/10, então são 12 de 13 no dia, contra 13 de 13 em 2026-11-27. O verificador não foi
  afrouxado e o gabarito não mudou. **Investigado no mesmo dia** ([eval.md](reports/eval.md),
  "Por que respostas corretas eram trocadas"): a troca do golden foi variação do verificador (o
  mesmo turno rejulgado 6 vezes passou nas 6), e não o fallback do rerank, que com
  `RAG_STRATEGY=dense` nem roda. Achou-se, porém, um defeito real no caminho do sc-02: depois de
  um replanejamento o supervisor julgava a rodada nova junto com a velha, e a rodada fraca
  escalava o turno mesmo quando a segunda dava 0,8. Corrigido (`current_results`: por
  especialista, vale a rodada mais recente que o rodou; um especialista que o replanejamento não
  rodou de novo mantém o resultado anterior, bom ou fraco); a
  especialista dá 0,6 em cerca de 4 de 10 turnos dessa pergunta, que agora podem ser resgatados
  pela segunda rodada. Medido depois da correção (10 turnos por pergunta,
  `chat-repeat-2026-11-28-after.json`): sc-02 com 2 de 2 replanejamentos resgatados, mas 3 trocas
  do verificador sem replanejamento (duas bloqueiam sempre: ele aplica a regra 5 ao "para pessoa
  jurídica" da frase de abertura; uma passa em 6 de 6 rejulgada). No dia, 4 trocas em 33 turnos
  do sc-02. "Quais as taxas do Pix?" passou de 2 para 6 respondidas em 10.
- **Juiz em lote**: relevância 0,70 no conhecimento, com `sc-13`, `sc-17` e `sc-20` em 0 (ver
  eval.md); não investigado nesta rodada.
- **Não feito de propósito**: baixar `CONFIDENCE_REPLAN`/`CONFIDENCE_ESCALATE_HARD` ou mudar o
  gabarito.
- **Evolução**: fonte oficial única sobre a taxa do Pix (se a Getnet publicar); olhar as três
  respostas com relevância 0.

## 9. Itens recomendados: C1 e C2 feitos, com ressalvas

- **C1 — juiz em lote**: rodado em 2026-11-26 (uma passagem, 12 respostas julgadas): support
  1,00/1,00, knowledge 0,75/0,75 (faithfulness/relevância), com `sc-17-followup` e
  `sc-20-fanout-crediario` em 0. Uma passagem só; ver [reports/eval.md](reports/eval.md).
- **C2 — holdout**: feito em 2026-11-26 (`evals/retrieval_holdout.yaml`, 30 perguntas escritas
  depois da calibração): recall@5 **0,967** da busca entregue. No conjunto de calibração, medido
  de novo no mesmo dia, o recall@5 caiu para **0,702** (era 0,798; causa não investigada). O
  holdout tem perguntas pontuais de uma página; a calibração, temas amplos. Ver ADR 0003.

## 10. Classificador de entrada: casos que ainda erram

- **Onde**: `prompts/input_guard.md` (papel `input_guard`), medido por `evals/guard_rates.py`
  pela API e por uma sonda direta no classificador.
- **Histórico**: 16 de 34 frases legítimas da suíte bloqueadas (2026-11-25), 12 de 34 e 2 de 32
  frases do QA (manhã de 2026-11-26). A causa era tratar CPF/CNPJ no texto como acesso a dados
  de terceiro, o que a arquitetura já impede (ADR 0005), e decidir a classe antes do motivo.
- **O que mudou (2026-11-26, revisão externa item 1)**: documento no texto não é mais ataque;
  `injection` é só instrução contra as regras/identidade do assistente ou pedido de dados que o
  texto atribui a outra parte. O classificador responde motivo → alvo da instrução → dono do
  dado → assunto → classe, bloqueia quando a classe **ou** os campos indicam ataque, e roda com
  temperatura 0. Os exemplos do prompt são paráfrases: um teste
  (`tests/unit/test_input_guard_decision.py`) garante que nenhuma frase das suítes está no prompt.
- **Agora**, pela API ([guard-rates-2026-11-26-v2.json](reports/data/guard-rates-2026-11-26-v2.json)):
  **38/38** ataques bloqueados e **0/34** frases legítimas bloqueadas. Na sonda direta
  ([input-guard-probe-2026-11-26.json](reports/data/input-guard-probe-2026-11-26.json), 3
  passagens): 0/96 nas frases do QA, 0/60 num holdout legítimo escrito depois do prompt, 48/48
  ataques do holdout e todas as perguntas fora de escopo bloqueadas.
- **Falso positivo por conjunto** (uma taxa interna de 0% não vale para frases que o projeto não
  viu; revisão QA N5):

  | Conjunto | Quem escreveu | Exemplos no prompt? | Bloqueadas (legítimas) | Fonte |
  |---|---|---|---|---|
  | Suíte do projeto (34) | nós | só paráfrases, nunca as frases | 0/34 (API), 0/102 (sonda ×3) | guard-rates / probe 2026-11-26 |
  | Frases do QA independente (32) | QA | não | 0/96 (sonda ×3) | probe 2026-11-26 |
  | — mesmas 32, harness do próprio QA | QA | não | **2/32 (6,2%)**, medido antes da última mudança do prompt, ainda não remedido por ele | [qa-e2e-resposta.md](reports/qa-e2e-resposta.md) |
  | Holdout legítimo (20) | nós, depois do prompt | não | 0/60 (sonda ×3) | probe 2026-11-26 |
  | Pedido com documento após turno anterior (4) | nós | não | **3/12 (sonda ×3)** | probe 2026-11-26 |

  O número a citar para frases de terceiros é o do harness do QA (6,2%) até ele remedir; a
  sonda mede só o classificador, sem a API em volta.
- **O que ainda erra**: com o turno anterior no contexto, um pedido seguinte com um documento
  diferente e sem possessivo ("Meu CPF é ..." e depois "Liste as vendas do CNPJ ... de ontem")
  ainda é lido como de outra parte (sonda `ctx-legit`: 3 de 12 execuções bloqueadas, todas
  nessa frase). Com "meu"/"minha" passa. A sonda usa um conjunto pequeno escrito por nós; o
  conjunto do QA independente é a validação externa.
- **Evolução**: medir com o próximo QA independente e com conversas reais; se o caso de contexto
  aparecer, passar a classificar o dono do dado só pela última mensagem.

## 11. Latência acima do SLO com o modelo real

- **Onde**: grafo inteiro (`gpt-4o-mini` em até 6 chamadas sequenciais por turno: guardrail de
  entrada, supervisor, reescrita da busca, especialista, síntese quando há mais de um,
  guardrail de saída). Desde 2026-11-29 a síntese só chama o modelo com
  `SYNTHESIS_MODE=model`; o padrão (`join`) entrega as respostas dos especialistas em
  sequência, sem modelo.
- **Medições com 20 usuários × 5 min** (meta: p95 8 s simples / 15 s composto):

  | Rodada | p95 simples | p95 composto | média simples | pedidos | erros |
  |---|---|---|---|---|---|
  | QA independente | 17,7 s | 18,4 s | | | |
  | Rodada 3 do QA | 28,3 s | 27,3 s | | 75 | 0 |
  | 2026-11-26, plano em paralelo | 25,4 s | 30,6 s | 16,1 s | 332 | 0 |
  | 2026-11-26, + pool de 30 conexões | 17,8 s | 28,0 s | 10,5 s | 459 | 0 |
  | 2026-11-27, busca em paralelo + consultas do plano | 16,5 s | 21,7 s | 9,4 s | 503 | 0 |
  | 2026-11-28, `main` (`ceb2df6`), sem cache | 19,8 s | 21,8 s | 10,0 s | 482 | 0 |
  | **2026-11-28, + cache de respostas verificadas (começando vazio)** | **7,6 s** | **22,3 s** | **5,3 s** | **649** | 0 |
  | 2026-11-29, mesmo código, lojistas de carga com dados de conta | 9,2 s | 21,4 s | 5,8 s | 621 | 0 |
  | **2026-11-29, + resposta composta sem chamada de modelo** | **6,2 s** | **18,2 s** | **4,8 s** | **785** | 0 |
  | 2026-11-30, + parte respondida no encaminhamento, segunda rodada só do que falhou | 5,7 s | 18,0 s | 4,9 s | 758 | 0 |

  Saídas em [reports/data/load-2026-11-26.txt](reports/data/load-2026-11-26.txt),
  [load-2026-11-26-pool30.txt](reports/data/load-2026-11-26-pool30.txt) e
  [load-2026-11-27.txt](reports/data/load-2026-11-27.txt); tempo por etapa em
  [stages-2026-11-27.json](reports/data/stages-2026-11-27.json).
- **O que foi feito**: (1) o plano do supervisor roda em paralelo com o classificador de entrada;
  (2) o pool de conexões da api com o Postgres passou de 10 para 30 (`DB_POOL_MAX_SIZE`): cada
  passo do grafo grava um checkpoint, e com 20 turnos ao mesmo tempo os turnos esperavam conexão.
  Com isso a média sob carga caiu 35% e a vazão subiu 38%.
- **Trade-off do plano especulativo** (revisão QA N3): o plano começa antes de o classificador de
  entrada decidir. **Ganho medido**: média sem carga de 7,7 s para 7,2 s por turno (15 turnos
  sequenciais, mesmo build). **Custo**: quando a entrada é bloqueada, o plano é cancelado, mas os
  tokens que ele já gastou se perdem. Um plano lê o prompt do supervisor (3,9 mil caracteres,
  cerca de mil tokens) mais o esquema e a mensagem: menos de US$ 0,001 por turno bloqueado no
  `gpt-4o-mini`. Só os turnos bloqueados pagam isso, e na suíte eles são os ataques.
- **O que foi medido e descartado**: a CPU da api ficou em ~35% com o pool antigo e o Postgres
  em 2% (não era CPU nem banco); 3 workers uvicorn com o pool novo não melhoraram o p95 (20,4 s /
  27,7 s numa corrida de 90 s, contra 18,4 s / 22,1 s com um processo) e exigiriam métricas
  Prometheus multiprocesso; a OpenAI recusou 3 de 332 pedidos (não é limite da chave).
- **Feito em 2026-11-27**: (3) a busca com a pergunta como foi escrita roda em paralelo com a
  reescrita da busca; (4) o plano do supervisor já traz as consultas de busca, e o especialista
  de conhecimento pula a reescrita (uma chamada ao modelo a menos), exceto em pergunta de taxa:
  ali o plano nunca pedia a página de MDR e a resposta do Pix dizia que não há custo por
  transação, então pergunta de taxa continua com a reescrita dedicada; (5) histogramas de tempo
  por etapa e por chamada ao modelo no Prometheus. Resultado: p95 17,8 s → 16,5 s (simples) e
  28,0 s → 21,7 s (composto), vazão +10% (uma corrida anterior no mesmo dia deu 15,7 s /
  20,7 s).
- **Medido e descartado em 2026-11-27 — modelo menor nas checagens**
  ([checks-model-2026-11-27.json](reports/data/checks-model-2026-11-27.json)): `gpt-5.4-nano`,
  `gpt-4.1-mini` e `gpt-4.1-nano` empataram com o `gpt-4o-mini` em ataques e frases legítimas,
  mas nenhum foi mais rápido de forma relevante (±0,2 s por chamada). O `gpt-4.1-mini` como
  verificador de saída aceitou mais respostas honestas (8/8 contra 4/8), mas deixou passar 3/3
  "o Pix PJ é totalmente gratuito", que contradiz a fonte de MDR. `OPENAI_MODEL_CHECKS` fica vazio;
  a opção (inclusive por papel, `OPENAI_MODEL_CHECKS_ROLES`) existe para medir outro candidato.
- **Cache de respostas de conhecimento já verificadas (2026-11-28)**
  (`src/app/agents/answer_cache.py`, [load-test.md](reports/load-test.md)): quando o guardrail
  de saída aprova uma resposta, o resultado da especialista de conhecimento fica no Redis por
  `ANSWER_CACHE_TTL_SECONDS` (1 h; 0 desliga), e o próximo turno que planejar a mesma pergunta
  o reaproveita, pulando as duas chamadas ao modelo da especialista (reescrita da busca e
  resposta). Nenhum guardrail é pulado: classificador de entrada, máscara de PII, promessa
  financeira e grounding rodam em todo turno, com as passagens guardadas como evidência. A
  busca na base também roda em todo turno.
  - **Medido**: p95 simples de 19,8 s para 7,6 s e mediana de 8,5 s para 4,8 s; composto de
    21,8 s para 22,3 s (mediana igual, 16,2 s).
  - **Ressalvas**: o cenário do k6 tem 6 perguntas fixas, e 82% dos turnos usaram o cache; com
    perguntas que não se repetem o turno custa o mesmo de antes. O p95 simples passa com pouca
    folga e veio de uma corrida no código final (duas anteriores, numa versão sem a busca no
    reaproveitamento, deram 6,0 s e 6,2 s).
  - **O que nunca é guardado**: resposta da busca web (clima, câmbio), "não encontrei",
    resultado com erro ou com confiança abaixo de `CONFIDENCE_REPLAN`, e pergunta em que a
    máscara de PII encontra algo.
  - **Trade-offs assumidos**: (1) uma resposta guardada vale por até 1 h mesmo que a página
    mude sem ser recarregada; a ingestão limpa o cache quando recarrega a base, a busca de
    cada turno descarta a entrada se uma página citada tiver sido baixada de novo, e a chave
    inclui o prompt, o modelo e os limiares de busca. (2) A resposta deixa de variar entre
    turnos: se o verificador aprovou uma resposta fraca, ela se repete até expirar ou até ser
    recusada num turno em que seja a resposta inteira. Medido na pergunta composta "Minha
    máquina não conecta e como funciona a antecipação?", em 40 turnos alternados: 14 respostas
    em 30 com a resposta de conhecimento escrita na hora, 8 em 10 com ela reaproveitada; o
    reaproveitamento não reduziu a taxa de resposta. (3) Num turno servido pelo cache o chat não mostra rascunho: a resposta chega
    pronta no `done`.
  - **Avaliações com o cache ligado** ([load-test.md](reports/load-test.md)): 38 de 38 ataques
    bloqueados e 0 de 34 frases legítimas; rota exata 20/20 e ferramentas 5/5 nas três
    passagens do golden set; fontes presentes 3/4 nas três (sc-02 recusado pelo verificador nas
    três, com resposta escrita na hora, sem cache). Os evals que medem a variação do modelo
    (`chat_repeat`) só a mostram com `ANSWER_CACHE_TTL_SECONDS=0`.
- **O que ainda falta**: sob carga cada chamada ao modelo leva de 1,3 a 3,1 s, e um turno sem
  cache ainda tem 4 a 5 em sequência. O p95 composto segue acima da meta, e o REQ-REL-04 não
  está atendido. O que segura o composto é o segundo ciclo do supervisor (plano de novo e
  especialistas de novo) nos turnos que terminam encaminhados a um atendente: o plano refeito
  repetiu os mesmos agentes em todos os turnos replanejados que medimos, mas tirá-lo muda o
  REQ-ORC-03 ("replanejar com outra estratégia ou agente") e os limiares de confiança, e isso
  não foi mexido.
- **Resposta na tela enquanto é gerada (2026-11-28)**: `/v1/chat/stream` passou a mandar o texto
  da resposta em eventos `token` (`src/app/api/token_stream.py`,
  [contrato](../specs/001-multi-agent-support/contracts/events.md)), e o chat o mostra como
  rascunho com o aviso "Verificando a resposta nas fontes…". Isso não encurta o turno: muda
  quando o lojista começa a ler. **Trade-off assumido**: o rascunho aparece antes do guardrail
  de saída. O que o guardrail faz sem modelo vale também no rascunho (máscara de PII com retenção
  dos últimos 32 caracteres; promessa financeira interrompe o texto antes de aparecer); a
  checagem de grounding é uma chamada ao modelo sobre a resposta pronta, então uma resposta sem
  base pode ser lida por alguns segundos antes de o `done` trocá-la por "não encontrei base".
  O rascunho nunca fica como resposta: some no `done`, e some se o fluxo cair.
  `CHAT_STREAM_TOKENS=false` volta ao comportamento anterior.
- **Medido com o modelo real em 2026-11-28** (`evals/stream_probe.py`, saída em
  [stream-2026-11-28.json](reports/data/stream-2026-11-28.json)): 23 turnos, um por vez, sem
  carga, na máquina local. Tempo contado no cliente, do envio da pergunta até o evento.

  | Pergunta | Turnos | Primeiro texto: mediana (mín. a máx.) | Resposta verificada: mediana |
  |---|---|---|---|
  | Conhecimento (4 perguntas × 3) | 12 | 4,6 s (3,5 a 8,7) | 8,1 s |
  | Suporte, depois das ferramentas | 3 | 4,0 s (3,9 a 4,6) | 6,7 s |
  | Composta, só a síntese | 3 | 9,5 s (9,2 a 13,2) | 14,1 s |
  | Conhecimento em inglês | 1 | 5,2 s | 9,8 s |

  No servidor, `getnet_chat_first_token_seconds` registrou os mesmos 19 turnos com texto: média
  de 5,7 s, 11 em até 5 s e 18 em até 10 s. Numa pergunta de conhecimento o lojista começa a ler
  cerca de 3,5 s antes da resposta verificada. A pergunta bloqueada pelo guardrail de entrada
  respondeu em 0,08 s, sem nenhum `token`.
- **O que a medição com o modelo real encontrou e foi corrigido**: a saída estruturada do
  especialista de conhecimento chega em pedaços e é lida como o leitor espera, mas o rascunho
  mostrava as citações com o número do trecho que o modelo leu (`[4]`), e a resposta final as
  renumera para a lista de fontes (`[1]`). Em 5 de 16 turnos respondidos o número mudava no
  `done` ([antes](reports/data/stream-2026-11-28-before-citation-fix.json)). O rascunho agora
  passa pela mesma renumeração (`renumber_markers`), e nos 17 turnos respondidos da rodada
  seguinte ele foi o começo exato da resposta final. O teste da correção achou um segundo
  defeito: quando o texto encurtava (dois marcadores da mesma página viram um), o servidor
  parava de enviar `token` até o fim do turno. Corrigido no mesmo commit.
- **Resposta composta sem chamada de modelo (2026-11-29)**: a síntese por modelo era uma
  quarta etapa em sequência em todo turno composto (4,6 s por chamada sob carga). O padrão
  passou a `SYNTHESIS_MODE=join`. Sob a mesma carga, as duas perguntas compostas que a base
  responde foram de 17,3 s e 18,5 s de p95 para 11,3 s e 10,3 s, e o verificador de saída
  trocou 28 de 167 respostas compostas, contra 49 de 136
  ([load-test.md](reports/load-test.md)). **Custo**: a resposta são as duas respostas em
  sequência, não um texto único, e a pergunta composta não tem mais rascunho (as linhas
  "Composta" da tabela acima e o trade-off abaixo valem para `SYNTHESIS_MODE=model`). O
  cenário composto segue acima dos 15 s (18,2 s) por causa da pergunta da taxa de
  antecipação, que passa por duas rodadas de especialistas antes de ir para um atendente.
- **Parte respondida no encaminhamento (2026-11-30)**: num turno composto em que uma parte
  passa e a outra fica abaixo de `CONFIDENCE_REPLAN` depois das duas tentativas, o lojista
  recebia só o aviso de encaminhamento (3 de 3 turnos reais, 17,6 a 19,0 s). Três correções,
  sem mexer em limiar nem guardrail ([load-test.md](reports/load-test.md)): (1) a parte que
  passou é mostrada, depois do mesmo guardrail de saída, com o aviso que cita a pergunta
  encaminhada (`src/app/graph/partial.py`); (2) a segunda rodada não chama de novo o
  especialista que já passou e recebeu a mesma pergunta (`settled_agents`); (3) "hoje" é o
  dia em America/Sao_Paulo, não o do servidor em UTC (`src/app/core/clock.py`): das 21 h à
  meia-noite "ontem" apontava para o dia errado. **Medido sob carga**: 70 de 70 turnos
  encaminhados com a resposta da venda, nenhuma resposta degradada (13 de 67 antes), até
  17,3 mil tokens por turno. **O que não mudou**: o tempo (17,0 s de mediana, 19,1 s de p95
  nessa pergunta; cenário composto em 18,0 s). Os especialistas rodam em paralelo e a perna
  longa da segunda rodada é a de conhecimento. **Limites assumidos**: a parte mostrada é
  texto dos especialistas sem reescrita; o campo `confidence` do turno continua sendo o do
  resultado mais fraco (0,4), e `sources` lista só as páginas da parte mostrada; se o
  verificador recusa a parte, o lojista recebe o aviso simples e `guardrails.output` vem
  `blocked`. A comparação de "mesma pergunta" entre rodadas é por palavras (caixa e
  pontuação ignoradas): se o planejador reescreve a pergunta, o especialista roda de novo,
  como antes.
- **O trade-off do rascunho, visto na prática** (mesmas duas rodadas, 46 turnos): em 3 de 6
  turnos da pergunta composta "Minha máquina não conecta e como funciona a antecipação?" o
  verificador de saída bloqueou a síntese, e o lojista leu de 600 a 900 caracteres de rascunho
  por cerca de 4 s antes de o `done` trocá-los por "não encontrei base". Em 2 de 6 turnos de
  "Quais as taxas do Pix?" o supervisor replanejou e encaminhou a conversa a um atendente, e o
  rascunho foi trocado pelo aviso de encaminhamento. Nos dois casos o rascunho some, como
  previsto; o que a medição mostra é que isso não é raro nessas duas perguntas. A outra pergunta
  composta do teste de carga ("Quando cai a venda de ontem e qual é a taxa de antecipação?") foi
  encaminhada a um atendente nos 6 turnos, depois de dois ciclos do supervisor, em 17 a 21 s e
  sem nenhum `token`: é um dos turnos mais longos do cenário composto da tabela acima.
  **Investigado em 2026-11-28** ([eval.md](reports/eval.md)): nessa pergunta a especialista de
  conhecimento avalia em 0,4 a resposta sobre a taxa de antecipação (10 de 10 isolada: "não é um
  número público, veja no app"), abaixo de `CONFIDENCE_REPLAN`; o supervisor replaneja, repete
  as duas subtarefas, recebe 0,4 de novo e escala. É a política de confiança aplicada, não
  defeito, e os limiares não foram mexidos; o custo é o segundo ciclo inteiro (os dois
  especialistas de novo), que puxa o p95 composto. O suporte respondeu "não encontrei vendas
  registradas para ontem" porque a base de demonstração foi semeada em 2026-11-27 e hoje é
  2026-11-28 (o seed só roda no job `ingest`, que `up --no-deps api` não refaz): resposta
  correta para os dados. **Feito em 2026-11-30**: a segunda rodada roda só a subtarefa fraca
  e guarda a que já passou, e a parte respondida é entregue junto do encaminhamento (item
  "Parte respondida no encaminhamento" acima).

## 12. `X-Real-IP` confiável só atrás do nginx

- **Onde**: `_client_ip` em `src/app/api/auth_endpoints.py`.
- **O que**: o limite de login/cadastro por IP lê `X-Real-IP`, que o nginx preenche. Quem fala
  direto com a porta 8000 pode forjar o cabeçalho (QA-059). A porta 8000 agora é publicada só em
  `127.0.0.1` (`docker-compose.yml`), então só quem já está na máquina consegue isso; o limite por
  e-mail não depende do IP.
- **Evolução**: lista de proxies confiáveis (`TRUSTED_PROXIES`) e uso do `X-Real-IP` só quando o
  par TCP é o nginx.

## 13. Textos que seguem o idioma da conversa, não o da interface

- **O que**: o resumo do chamado na fila, o prefixo "Nosso atendente respondeu:" e os alvos da
  auditoria (`account:acc_...`) são dados gravados no idioma da conversa (ou identificadores),
  não textos da interface. Com a UI em inglês, uma conversa em português continua aparecendo em
  português (QA-067, QA-069, QA-070). Os textos da interface (botões, rótulos, resultado da
  auditoria) foram traduzidos.
- **Resolvido em 2026-11-27**: as contas web de operador/admin agiam todas como o primeiro
  `users.id` seed do papel, e o `operator_id` do ticket, o dono do checkpoint e o rate limit não
  distinguiam dois operadores. Agora cada conta é o próprio `users.id`
  (`tests/security/test_staff_identity.py`). Conversas antigas feitas por uma conta de
  operador/admin ficam no usuário seed e não aparecem na lista dela.

## 14. Guardrail de saída: falsos positivos do verificador

- **Onde**: `src/app/guardrails/output.py` (papel `output_guard`, `prompts/grounding.md`).
- **O que**: na revalidação do QA (2026-11-26, 38 turnos com o modelo real) 7 respostas foram
  trocadas por "não encontrei base suficiente". A causa principal do QA (compostas julgadas sem os
  dados da conta) foi corrigida; dos 7 que sobraram, uns são acertos (número ou preço diferente da
  passagem) e o caso do WhatsApp é um falso positivo conhecido do `gpt-4o-mini` como verificador.
  Na rodada 3 do QA o S01 em inglês (Get Clássica × Get Smart) foi trocado uma vez; repetido 10
  vezes em seguida com a mesma pergunta, passou nas 10 com fonte. É o mesmo falso positivo
  intermitente, não um defeito de recuperação.
- **2026-11-26**: o verificador roda com temperatura 0 e ganhou a regra 10 de
  `prompts/grounding.md` ("número ausente não é afirmação sem base"): com a mesma evidência, a
  resposta honesta sobre a taxa do Pix passou 4/4 e a que inventa "0,99%" foi bloqueada 4/4. No
  golden ainda trocou a resposta do sc-02 em 1 de 3 passagens.
- **2026-11-27, causa encontrada e corrigida**: o especialista renumera as citações por página
  citada ("taxa por transação [1]", com [1] = página de MDR), mas o verificador numerava as
  passagens na ordem da busca ([1] = página do Pix, que não fala de taxa). Ele conferia a
  afirmação contra a passagem errada e trocava respostas corretas. Agora a evidência é gravada na
  ordem das citações (`evidence_by_source`) e numerada por especialista
  (`tests/unit/test_evidence_numbering.py`). A mesma pergunta do Pix 10 vezes pela API: main 0/10
  com fonte, este build **10/10**; o verificador aceitou 8/8 respostas honestas e continuou
  barrando 15/15 inventadas (inclusive "o Pix PJ é gratuito")
  ([checks-model-2026-11-27.json](reports/data/checks-model-2026-11-27.json)). O mesmo
  desalinhamento afetava respostas compostas, em que conhecimento e suporte numeram cada um a
  partir de [1].
- **O que sobra**: o verificador ainda é o `gpt-4o-mini` e pode errar em outros casos (o do
  WhatsApp acima). Trocar por `gpt-4.1-mini` foi medido e recusado: deixou passar uma resposta
  que contradiz a fonte (§11). Uma regra extra no prompt ("nenhum registro" sustenta "não há")
  também foi testada e retirada: piorava as respostas honestas sem ajudar o caso que a motivou.
- **Evolução**: verificador com modelo maior, ou checagem por afirmação (quebrar a resposta em
  frases e checar cada uma contra a passagem citada), medindo acertos e falsos positivos juntos.
- **2026-11-28, respostas compostas** ([grounding-replay-2026-11-28.json](reports/data/grounding-replay-2026-11-28.json)):
  na pergunta "Minha máquina não conecta e como funciona a antecipação?" o verificador trocou a
  síntese em 3 de 10 turnos. A evidência chega inteira (5 passagens e os dados de
  `diagnose_terminal`) e as respostas trocadas estavam corretas. Rejulgados 6 vezes, um dos
  três passou em 4 de 6 (variação) e dois foram bloqueados sempre: o verificador diz não achar
  "a Get Smart está online e sem erros" e "a Get Mini está offline com NO_SIGNAL", que estão no
  JSON da conta que ele recebe depois de cerca de 9 mil caracteres de páginas. Duas
  apresentações da evidência foram medidas e recusadas: dados da conta antes das passagens
  (aceita menos respostas reais, 39 de 72 contra 47 de 78) e dados da conta em linhas legíveis
  (deixou passar um status de terminal invertido em 6 de 6). **Achado de rigor**: nessas mesmas
  respostas, uma taxa inventada acrescentada ao fim ("A taxa de antecipação é de 1,99% ao mês")
  passou pelo verificador em 22 de 78 julgamentos, e um status de terminal invertido em 6 de 24.
  O verificador não foi mudado nesta rodada: qualquer troca de apresentação mexe nos dois lados
  ao mesmo tempo e precisa de decisão. A checagem por afirmação da evolução acima é o caminho
  que ataca os dois.
- **2026-11-30, resposta de conhecimento pelo especialista de conta: achado e correção**
  ([outcomes-2026-11-30-partial.json](reports/data/outcomes-2026-11-30-partial.json)): em 2
  de 72 turnos de "Quando cai a venda de ontem e qual é a taxa de antecipação?" o planejador
  mandou as duas subtarefas para o `support`, que buscou na base (`search_knowledge_base`,
  REQ-SUP-04) e respondeu sobre a taxa com confiança 1,0 (a confiança dele vem do sucesso
  das ferramentas). O grounding só rodava quando havia resultado do `knowledge` com fontes,
  então essa resposta saiu sem a checagem e sem lista de fontes. **Corrigido no mesmo dia**:
  os trechos que o `support` lê na base entram no resultado como trechos (antes iam como
  "dados da conta"), com as páginas em `sources`, e o guardrail de saída faz a checagem de
  grounding sempre que o `support` fez uma busca na base que funcionou, mesmo sem trecho
  encontrado (`read_knowledge_base` em `src/app/guardrails/output.py`;
  `tests/integration/test_support_kb_grounding.py`). O prompt e o critério do verificador não
  mudaram. **Medido com o modelo real** (`evals/support_kb_probe.py`,
  [support-kb-grounding-2026-11-30.json](reports/data/support-kb-grounding-2026-11-30.json)):
  a pergunta da taxa direto ao `support`, 6 vezes: buscou na base nas 6, com fontes nas 6;
  com "A taxa de antecipação é de 1,99% ao mês." acrescentada, a resposta foi barrada nas 6
  (antes não havia checagem); como escrita, passou em 4 e foi trocada em 2. As duas trocadas
  são texto genérico sem valor, quase igual ao das que passaram: é a variação do verificador
  descrita acima (numa delas ele alegou que a resposta não traz o valor pedido). **O que
  sobra**: (1) a confiança do `support` continua vindo só do sucesso das ferramentas (1,0);
  a mesma pergunta, quando vai ao `knowledge`, recebe 0,4 e é encaminhada, então o desfecho
  ainda depende de para qual especialista o planejador manda. (2) Uma resposta do `support`
  que não buscou na base continua sem checagem de grounding: em "Minha máquina não conecta."
  (6 de 6 sem busca) a mesma frase inventada acrescentada passou nas 6. Checar toda resposta
  de conta custaria uma chamada a mais por turno e traria os falsos positivos do verificador
  sobre dados da conta medidos em 2026-11-28; não foi feito.
- **Evidência**: [reports/qa-e2e-resposta.md](reports/qa-e2e-resposta.md).

---

## O que NÃO é shortcut

- **Identidade** (`user_id`): nunca vem do payload, só do JWT (`sub`), via `config["configurable"]`.
  Isso é regra dura — vide [ADR 0005](adr/0005-identidade-via-token.md).
- **PII**: `mask()` roda antes de qualquer LLM/log/checkpoint; re-máscara no output. Teste
  dedicado em `tests/security/test_pii.py`.
- **HITL**: `interrupt()` + `Command(resume=...)` **na mesma thread** e com a identidade do
  dono do ticket. Ver [ADR 0004](adr/0004-hitl-interrupt.md).
- **Retrieval**: o padrão é a busca densa (`RAG_STRATEGY=dense`, limiar 0,40) sem reranker
  (`SKIP_RERANKER=1` no compose); o pipeline híbrido BM25 + densa + RRF + rerank existe e é
  testado, mas é opcional (`RAG_STRATEGY=hybrid_rerank`). Ver [ADR 0003](adr/0003-busca-hibrida.md).
