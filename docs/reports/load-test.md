# Teste de carga — `/v1/chat` (REQ-REL-04)

**Cenário**: 20 VUs em `/v1/chat`, mix 70/30 simples/composto, duração 2 min; cada VU faz um
request e dorme 1 s (`sleep(1)` em `deploy/k6/chat.js`), então a vazão depende da latência.

> **Auditoria 2026-11-24**: o run abaixo é de 2026-10-28, no código do repositório v1 (commit
> `ea4449d`, que existe no histórico do v1; o v2 consolidou o histórico). A saída bruta do k6 não
> foi versionada: os números são a transcrição daquele commit e não foram re-executados. O k6
> **não** roda no CI (`.github/workflows/ci.yml` só faz `docker compose build` da imagem).

## Rodar localmente

O rate limit do `/v1/chat` é 30 req/min por usuário (REQ-SEC-08). Para 20 VUs em paralelo
sem saturar, cada VU usa seu próprio token — passe uma lista separada por vírgula em
`AUTH_TOKENS`. Com só um token em `AUTH_TOKEN`, a corrida é válida mas as iterações
batem no rate limit e viram 429.

```bash
cp .env.example .env
docker compose up -d --build api
# 20 lojistas de carga com dados de conta (2 maquininhas, vendas e recebíveis, copiados do
# lojista de demonstração `cliente1988`) + emissão dos tokens:
docker compose exec -T api python - < evals/load_seed.py
TOKENS=""
for i in $(seq -w 1 20); do
  T=$(docker compose exec -T api python scripts/issue_token.py "k6user${i}" --role merchant | tail -1)
  TOKENS="${TOKENS}${TOKENS:+,}${T}"
done
docker compose --profile load run --rm -e AUTH_TOKENS="${TOKENS}" k6 run /scripts/chat.js
```

Thresholds de bloqueio (ver `deploy/k6/chat.js`):

| cenário          | métrica            | alvo        |
|------------------|--------------------|-------------|
| simples          | p(95) duração      | **< 8 s**   |
| composto         | p(95) duração      | **< 15 s**  |
| global           | taxa de erro HTTP  | **< 1 %**   |

## Como ler o resultado

- O k6 encerra com código ≠ 0 se qualquer threshold estourar (o CI não roda o k6; é um passo
  manual).
- O resumo final sai no stdout; para arquivo use `--out json=load.json`.
- Com o profile `obs` ativo, o painel "p95 latência /v1/chat" de
  `deploy/grafana/dashboards/operational.json` mostra a mesma distribuição pelo histograma
  `getnet_http_request_duration_seconds`.

## Run de 2026-11-30 (parte respondida entregue no encaminhamento; segunda rodada só do que falhou)

**O que mudou no código.** Três correções, nenhuma mexe em limiar, guardrail ou na regra da
segunda tentativa (REQ-ORC-03, REQ-HITL-01):

1. **A parte que o agente respondeu bem é entregue quando o resto vai para um atendente**
   (`src/app/graph/partial.py`). Antes, com uma parte abaixo de `CONFIDENCE_REPLAN` o turno
   inteiro era encaminhado, e o lojista recebia só "Encaminhei sua conversa". Agora os
   resultados com confiança igual ou acima do mesmo limiar são mostrados, depois de passar pelo
   mesmo guardrail de saída (máscara de PII, promessa financeira, grounding), seguidos do aviso
   que cita a pergunta encaminhada. Uma parte que o verificador recusa não é mostrada.
2. **A segunda rodada roda só o que não passou** (`settled_agents` em
   `src/app/graph/supervisor.py`). O plano refeito repetia o primeiro, e o especialista que já
   tinha respondido com confiança 1,0 era chamado de novo para a mesma pergunta. Agora o
   resultado dele fica valendo; uma pergunta nova para ele, ou um resultado dele abaixo do
   limiar, ainda o roda de novo. A parte fraca continua tendo as duas tentativas.
3. **"Hoje" é o dia do lojista** (`src/app/core/clock.py`). O servidor contava o dia em UTC e
   os dados da conta são agrupados no horário de Brasília: das 21 h à meia-noite, "ontem"
   apontava para o dia errado.

**Medido antes da mudança, com o modelo real** (2026-11-29, 22 h 20 de Brasília, 3 turnos de
"Quando cai a venda de ontem e qual é a taxa de antecipação?", um por vez): os 3 terminaram só
com o aviso de encaminhamento, em 17,6 a 19,0 s; a segunda rodada repetiu as duas subtarefas
nos 3, com 17,8 a 17,9 mil tokens de um limite de 20 mil; em 2 dos 3 a resposta da conta mudou
de uma rodada para a outra, e em 4 das 6 respostas da conta o especialista disse "não encontrei
vendas registradas para ontem", havendo vendas no dia anterior de Brasília (as outras 2
respostas as trouxeram: R$ 460,65 em 3 transações). O servidor já estava no dia seguinte; que
essa seja a causa das 4 respostas é a leitura, não foi isolado com o modelo real.

Mesmo cenário, mesmos lojistas de carga e **mesmos limites**; 20 VUs × 5 min, `gpt-4o-mini` em
todos os papéis, cache de respostas começando vazio, mesma máquina, cerca de 5 h 30 depois da
corrida anterior. Os dados de demonstração foram semeados de novo para o dia (referência
2026-11-30), como o job `ingest` faz.

| Cenário | média | mediana | p90 | p95 | alvo |
|---|---|---|---|---|---|
| simples | 4,9 s | 4,5 s | 5,3 s | **5,7 s** | < 8 s ✅ |
| composto (as 3 perguntas) | 11,6 s | 9,4 s | 17,5 s | **18,0 s** | < 15 s ❌ |
| erros HTTP | | | | **0/758** | < 1 % ✅ |

Por pergunta ([load-2026-11-30-partial.txt](data/load-2026-11-30-partial.txt)) e o desfecho de
cada turno ([outcomes-2026-11-30-partial.json](data/outcomes-2026-11-30-partial.json)); entre
parênteses, a corrida anterior:

| Pergunta | mediana | p95 | Desfecho |
|---|---|---|---|
| Como funciona a antecipação? | 4,6 s (4,7) | 5,5 s (6,2) | 112 de 112 respondidas |
| O que é a Get Smart? | 4,5 s (4,5) | 5,6 s (5,5) | 147 de 147 respondidas |
| Como gero um link de pagamento? | 4,6 s (4,6) | 6,7 s (7,4) | 124 de 124 respondidas |
| Quais as taxas do Pix? | 4,5 s (4,6) | 6,0 s (5,2) | 139 de 139 respondidas (4 com replanejamento) |
| Quando cai a venda de ontem e como funciona a antecipação? | 8,8 s (8,2) | 10,1 s (11,3) | 89 de 89 respondidas |
| Minha máquina não conecta e como funciona a antecipação? | 9,2 s (9,2) | 10,6 s (10,3) | 43 de 75 respondidas, 32 trocadas pelo verificador |
| Quando cai a venda de ontem e qual é a taxa de antecipação? | 17,0 s (17,2) | 19,1 s (21,0) | 70 de 72 encaminhadas, as 70 com a resposta da venda; 2 respondidas sem atendente (ver abaixo); nenhuma degradada |

**O que esta corrida mostra.**

- **O lojista deixou de sair sem nada.** Nos 70 turnos encaminhados da pergunta da taxa, a
  resposta trouxe quando cai a venda de ontem (R$ 460,65, nos 70) e o aviso "Encaminhei para um
  atendente humano a parte que não consegui responder com segurança: "Qual é a taxa de
  antecipação?"". Na corrida anterior eram 54 avisos de encaminhamento sem resposta e 13
  respostas degradadas.
- **Nenhuma resposta degradada (13 de 67 antes).** O turno usou até 17,3 mil tokens (mediana
  17,3 mil) do limite de 20 mil, com o especialista de conta rodando uma vez; o nó de suporte
  rodou cerca de 240 vezes para 236 turnos compostos, contra cerca de 300 para 234 (contador
  do Prometheus, que inclui os poucos turnos de sonda feitos antes de cada carga;
  [stages-2026-11-30-partial.json](data/stages-2026-11-30-partial.json)). A leitura é que a
  segunda rodada completa estourava o limite em parte dos turnos; não reproduzi um turno
  degradado para confirmar.
- **O tempo não caiu.** A pergunta da taxa ficou em 17,0 s de mediana (17,2 s antes) e 19,1 s
  de p95 (21,0 s), e o cenário composto em 18,0 s (18,2 s), acima da meta de 15 s. Os dois
  especialistas rodam em paralelo e a perna longa da segunda rodada é a de conhecimento
  (reescrita da busca e resposta, que nunca vem do cache quando a confiança é baixa): tirar a
  de conta economiza tokens, não espera. O turno segue com plano, duas rodadas de conhecimento,
  plano de novo e o resumo para o atendente. Só deixar de fazer a segunda tentativa o poria
  abaixo dos 15 s, e isso muda o REQ-ORC-03: não foi feito.
- **O p95 simples ficou em 5,7 s.** O caminho simples não foi tocado; as quatro corridas com ele
  deram 7,6 s, 9,2 s, 6,2 s e 5,7 s: dentro da meta de 8 s em três de quatro.
- **O verificador de saída trocou 32 de 164 respostas compostas (20%)**, contra 28 de 167 (17%):
  0 de 89 na pergunta da venda (antes 5 de 79) e 32 de 75 na da máquina (antes 23 de 88). Esse
  caminho não foi alterado e o verificador também não; a diferença entre corridas não foi
  investigada. Continua sendo o problema de qualidade aberto (limitations §14).
- **Achado novo: 2 dos 72 turnos da pergunta da taxa foram respondidos sem verificação de
  fontes.** Neles o planejador mandou as duas subtarefas para o especialista de conta, que
  buscou na base (`search_knowledge_base`, permitido a ele) e respondeu sobre a taxa com
  confiança 1,0, porque a confiança dele vem do sucesso das ferramentas. O guardrail de saída
  só faz a checagem de grounding quando há resultado do especialista de conhecimento com
  fontes, então essa resposta passou sem ela e sem lista de fontes. O texto das duas não
  inventa valor (diz que a taxa é uma cobrança da antecipação e aponta a página da Getnet), mas
  o caminho não era verificado. É anterior a esta mudança; foi corrigido em seguida, no mesmo
  dia: a resposta do especialista de conta que buscou na base passa pela checagem de
  grounding e lista as páginas (limitations §14, com a medição).
- **O fuso não foi observado com o modelo real**: a janela das 21 h à meia-noite já tinha
  passado quando a correção ficou pronta. Está coberto por teste com relógio fixo
  (`tests/unit/test_merchant_clock.py`).

## Run de 2026-11-29, segunda corrida (resposta composta sem chamada de modelo)

**O que mudou no código.** Até aqui, quando dois especialistas respondiam, o modelo reescrevia
as duas respostas num texto único (`prompts/synthesize.md`): uma chamada a mais, em sequência,
em todo turno composto (4,6 s por chamada na corrida anterior). O padrão passou a ser
`SYNTHESIS_MODE=join`: as respostas dos especialistas saem uma depois da outra, como foram
escritas, na ordem do plano, sem chamada de modelo. `SYNTHESIS_MODE=model` volta ao texto único.

Mesmo cenário, mesmos lojistas de carga e **mesmos limites** da corrida anterior; 20 VUs × 5 min,
`gpt-4o-mini` em todos os papéis, cache de respostas começando vazio, mesma máquina, cerca de
18 h depois.

| Cenário | média | mediana | p90 | p95 | alvo |
|---|---|---|---|---|---|
| simples | 4,8 s | 4,6 s | 5,3 s | **6,2 s** | < 8 s ✅ |
| composto (as 3 perguntas) | 11,3 s | 9,3 s | 17,6 s | **18,2 s** | < 15 s ❌ |
| erros HTTP | | | | **0/785** | < 1 % ✅ |

Por pergunta ([load-2026-11-29-join.txt](data/load-2026-11-29-join.txt)) e o desfecho de cada
turno ([outcomes-2026-11-29-join.json](data/outcomes-2026-11-29-join.json)); entre parênteses, a
corrida anterior do mesmo dia:

| Pergunta | mediana | p95 | Desfecho |
|---|---|---|---|
| Como funciona a antecipação? | 4,7 s (5,1) | 6,2 s (8,1) | 127 de 127 respondidas |
| O que é a Get Smart? | 4,5 s (5,0) | 5,5 s (8,0) | 154 de 154 respondidas |
| Como gero um link de pagamento? | 4,6 s (5,2) | 7,4 s (8,8) | 151 de 151 respondidas |
| Quais as taxas do Pix? | 4,6 s (5,1) | 5,2 s (11,0) | 119 de 119 respondidas (1 com replanejamento) |
| Quando cai a venda de ontem e como funciona a antecipação? | 8,2 s (13,5) | 11,3 s (17,3) | 74 de 79 respondidas, 5 trocadas pelo verificador |
| Minha máquina não conecta e como funciona a antecipação? | 9,2 s (15,4) | 10,3 s (18,5) | 65 de 88 respondidas, 23 trocadas pelo verificador |
| Quando cai a venda de ontem e qual é a taxa de antecipação? | 17,2 s (19,7) | 21,0 s (23,7) | 0 de 67 respondidas: 54 encaminhadas, 13 com resposta degradada; todas com replanejamento |

**O que esta corrida mostra.**

- **As duas perguntas compostas que a base responde ficaram dentro dos 15 s**: p95 de 11,3 s e
  10,3 s (antes 17,3 s e 18,5 s), mediana de 8,2 s e 9,2 s. A etapa de síntese deixou de
  esperar o modelo (tempo médio do nó: menos de 1 ms). Tempos por etapa em
  [stages-2026-11-29-join.json](data/stages-2026-11-29-join.json): entrada 2,6 s, especialista
  de conta 3,9 s, verificador de saída 1,5 s.
- **O cenário composto continua acima da meta (18,2 s) por causa de uma pergunta.** "Quando cai
  a venda de ontem e qual é a taxa de antecipação?" foi 67 dos 234 pedidos compostos (29%) e
  levou 17,2 s de mediana: a base não tem o valor da taxa, a resposta de conhecimento volta com
  confiança 0,4, o supervisor replaneja, repete o 0,4 e encaminha (REQ-ORC-03). São duas
  rodadas de especialistas, e a síntese nem roda nesse caminho. Como o p95 é calculado sobre as
  três perguntas juntas, ele cai dentro dessa pergunta.
- **O p95 simples ficou em 6,2 s, dentro da meta.** A mudança não toca o caminho da pergunta
  simples. O que ela muda sob carga é o número de chamadas ao modelo em andamento ao mesmo
  tempo (uma a menos por turno composto); não isolei quanto da diferença vem daí e quanto é
  variação entre corridas. As três corridas com este caminho simples deram 7,6 s, 9,2 s e
  6,2 s: a meta de 8 s foi atendida em duas de três.
- **O verificador de saída trocou 28 de 167 respostas compostas (17%)**, contra 49 de 136 (36%)
  na corrida anterior: 5 de 79 na pergunta da venda (antes 27 de 81) e 23 de 88 na da máquina
  (antes 22 de 55). A resposta agora é o texto dos especialistas sem reescrita; não medi por
  que isso muda o julgamento do verificador, e ele não foi alterado. Continua sendo um problema
  de qualidade aberto.
- **O que se perde.** A resposta composta deixa de ser um texto único: são as duas respostas em
  sequência, e a primeira pode terminar com a sua própria frase de fecho ("Se precisar de mais
  ajuda, posso passar a conversa para um agente humano.") antes de a segunda começar. Também
  não há rascunho enquanto a resposta é gerada (não há geração): em pergunta composta a
  resposta chega inteira, já verificada.
- **A resposta degradada apareceu em 13 dos 67 turnos da pergunta da taxa** (5 de 53 na corrida
  anterior), no lugar do encaminhamento. Não investigado nesta rodada.

## Run de 2026-11-29 (lojistas de carga com dados de conta; tempo por pergunta)

**O que mudou no cenário, e por quê.** Li os 204 turnos compostos gravados na corrida de
2026-11-28 e nenhum terminava em resposta: os lojistas de carga eram linhas vazias em `users`
(sem maquininha, sem vendas), e a outra pergunta composta pede um número que a base de
conhecimento não tem. O cenário composto media, portanto, só caminhos de falha. Mudanças:

- `evals/load_seed.py` dá a cada `k6userNN` o que um lojista tem: 2 maquininhas (uma online, uma
  offline com `NO_SIGNAL`), as vendas dos últimos dias e os recebíveis, copiados do lojista de
  demonstração `cliente1988`.
- O cenário ganhou uma pergunta composta que a base responde ("Quando cai a venda de ontem e
  como funciona a antecipação?"). A pergunta da taxa de antecipação continua, porque o caminho
  de encaminhamento também existe em produção.
- Cada pergunta leva a tag `q`, e o resumo do k6 traz a duração por pergunta.
- **Os limites não mudaram**: p95 < 8 s (simples) e < 15 s (composto, sobre todas as compostas).

Mesmo código da corrida anterior (`main` em `35af8d3`), 20 VUs × 5 min, `gpt-4o-mini` em todos
os papéis, cache de respostas começando vazio.

| Cenário | média | mediana | p90 | p95 | alvo |
|---|---|---|---|---|---|
| simples | 5,8 s | 5,1 s | 7,2 s | **9,2 s** | < 8 s ❌ |
| composto (as 3 perguntas) | 16,0 s | 15,1 s | 20,2 s | **21,4 s** | < 15 s ❌ |
| erros HTTP | | | | **0/621** | < 1 % ✅ |

Por pergunta ([load-2026-11-29-seeded-users.txt](data/load-2026-11-29-seeded-users.txt)) e o que
cada turno virou, lido dos checkpoints
([outcomes-2026-11-29-seeded-users.json](data/outcomes-2026-11-29-seeded-users.json)):

| Pergunta | mediana | p95 | Desfecho |
|---|---|---|---|
| Como funciona a antecipação? | 5,1 s | 8,1 s | 106 de 106 respondidas |
| O que é a Get Smart? | 5,0 s | 8,0 s | 88 de 88 respondidas |
| Como gero um link de pagamento? | 5,2 s | 8,8 s | 106 de 106 respondidas |
| Quais as taxas do Pix? | 5,1 s | 11,0 s | 132 de 132 respondidas (3 com replanejamento) |
| Quando cai a venda de ontem e como funciona a antecipação? | 13,5 s | 17,3 s | 54 de 81 respondidas, 27 trocadas pelo verificador |
| Minha máquina não conecta e como funciona a antecipação? | 15,4 s | 18,5 s | 33 de 55 respondidas, 22 trocadas pelo verificador |
| Quando cai a venda de ontem e qual é a taxa de antecipação? | 19,7 s | 23,7 s | 0 de 53 respondidas: 48 encaminhadas, 5 com resposta degradada; todas com replanejamento |

**O que esta corrida mostra.**

- **Dar dados aos lojistas de carga não leva o composto à meta.** As duas compostas que a base
  responde ficaram em 17,3 s e 18,5 s de p95, com mediana de 13,5 s e 15,4 s. Um turno composto
  encadeia quatro etapas com modelo: entrada (guardrail e plano em paralelo, 3,0 s em média), o
  especialista de conta (4,1 s; duas chamadas), a síntese (4,6 s por chamada) e o verificador de
  saída (1,8 s). A busca na base já roda em paralelo com o especialista de conta, e a resposta de
  conhecimento veio do cache em 133 dos 136 turnos dessas duas perguntas. Tempos por etapa em
  [stages-2026-11-29-seeded-users.json](data/stages-2026-11-29-seeded-users.json).
- **A pergunta da taxa de antecipação é a mais lenta e termina sempre em atendente.** A base não
  traz o valor da taxa; a resposta de conhecimento volta com confiança 0,4, o supervisor
  replaneja, a segunda rodada repete o 0,4 e o turno é encaminhado (REQ-ORC-03). Em 5 dos 53
  turnos saiu a resposta degradada no lugar do encaminhamento.
- **O verificador de saída trocou 49 de 136 respostas compostas (36%) por "não encontrei
  base".** Em 6 turnos avulsos feitos antes da corrida, 5 foram trocados, e as respostas
  conferiam com os dados da conta (valor de R$ 460,65 em 3 transações, datas, máquina offline
  com `NO_SIGNAL`); os motivos registrados foram do tipo "a data e o valor do pagamento não têm
  apoio nas fontes". É um problema de qualidade aberto, não de latência; não foi alterado aqui.
- **O p95 simples ficou em 9,2 s nesta corrida, acima da meta**, contra 7,6 s na véspera com o
  mesmo código. A mediana subiu de 4,8 s para 5,1 s. A corrida foi feita logo depois de um
  reinício da máquina virtual do Podman, e "Quais as taxas do Pix?" puxou a cauda (p95 de
  11,0 s). O resultado do cenário simples fica, portanto, em "passa numa corrida, não passa na
  outra": a folga de 0,4 s da véspera não era suficiente para afirmar que a meta está atendida.
- **Uma tentativa anterior no mesmo dia foi descartada**: com a máquina virtual instável, 94 de
  118 pedidos estouraram o tempo limite e o Postgres reiniciou no meio da corrida. Os arquivos
  dela não foram guardados.

## Run de 2026-11-28 (cache de respostas de conhecimento já verificadas)

Mesmo cenário (20 VUs × 5 min, `gpt-4o-mini` em todos os papéis, pool de 30), no mesmo dia e na
mesma máquina. A **base** é o código da `main` (`ceb2df6`), sem cache. As outras corridas têm o
cache (`src/app/agents/answer_cache.py`) e **começam com ele vazio**.

| Cenário | corrida | média | mediana | p90 | p95 | alvo |
|---|---|---|---|---|---|---|
| simples | base | 10,0 s | 8,5 s | 16,3 s | **19,8 s** | < 8 s ❌ |
| simples | com cache (código final) | 5,3 s | 4,8 s | 5,8 s | **7,6 s** | < 8 s ✅ |
| composto | base | 15,8 s | 16,2 s | 20,0 s | **21,8 s** | < 15 s ❌ |
| composto | com cache (código final) | 15,2 s | 16,2 s | 19,1 s | **22,3 s** | < 15 s ❌ |
| erros HTTP | base / com cache | | | | **0/482** / **0/649** | < 1 % ✅ |

Saídas: [load-2026-11-28-baseline.txt](data/load-2026-11-28-baseline.txt) e
[load-2026-11-28-answer-cache-final.txt](data/load-2026-11-28-answer-cache-final.txt); tempo por
etapa em [stages-2026-11-28-baseline.json](data/stages-2026-11-28-baseline.json) e
[stages-2026-11-28-answer-cache-final.json](data/stages-2026-11-28-answer-cache-final.json).

**O que o cache faz.** Quando o guardrail de saída aprova uma resposta, o resultado da
especialista de conhecimento que a sustentou (texto, fontes, passagens) fica guardado no Redis
por `ANSWER_CACHE_TTL_SECONDS` (1 h). O próximo turno que planejar a mesma pergunta de
conhecimento, no mesmo idioma, reaproveita esse resultado e pula as duas chamadas ao modelo da
especialista (reescrita da busca e resposta). A busca na base continua rodando em todo turno,
assim como o classificador de entrada, o plano, o suporte, a síntese e o guardrail de saída
(inclusive a checagem de grounding). Na média da corrida, a etapa de conhecimento caiu de 4,4 s
para 1,9 s; as outras mudaram no máximo 0,3 s.

**Como ler esses números (o que eles não provam).**

- **O cenário favorece o cache.** O k6 sorteia entre 6 perguntas fixas, então 531 dos 649 turnos
  (82%) usaram uma resposta guardada. Com perguntas que se repetem menos o ganho é menor; para
  uma pergunta nova, o turno custa o mesmo que na base.
- **O p95 simples passa com pouca folga** (7,6 s para um alvo de 8 s) e veio de uma corrida no
  código final. Duas corridas anteriores, numa versão do cache que não fazia a busca na base
  quando reaproveitava a resposta, deram 6,0 s e 6,2 s
  ([cold](data/load-2026-11-28-answer-cache-cold.txt),
  [repeat](data/load-2026-11-28-answer-cache-repeat.txt)); a busca voltou porque sem ela o
  turno não registrava ferramenta nenhuma (ver "Avaliações" abaixo). Uma quarta corrida foi
  descartada: o crédito da conta da OpenAI acabou no meio dela (`insufficient_quota`).
- **O composto continua acima da meta**, e o REQ-REL-04 segue não atendido. As duas perguntas
  compostas do cenário terminam do mesmo jeito na base e com o cache (tabela abaixo): uma é
  encaminhada a um atendente depois de um replanejamento, a outra é trocada pelo verificador de
  saída. O cache encurta a etapa de conhecimento, mas não o segundo ciclo do supervisor.

**Como cada turno terminou** (lido dos checkpoints por `evals/load_outcomes.py`, sem chamar
modelo; [base](data/outcomes-2026-11-28-baseline.json),
[com cache](data/outcomes-2026-11-28-answer-cache-final.json)):

| Pergunta | base | com cache (código final) |
|---|---|---|
| Como funciona a antecipação? | 78 de 78 respondidas | 113 de 113 |
| Como gero um link de pagamento? | 89 de 89 | 93 de 93 |
| O que é a Get Smart? | 77 de 77 | 126 de 126 |
| Quais as taxas do Pix? | 77 de 91 (11 encaminhadas, 3 trocadas; 35 com replanejamento) | 113 de 113 (1 com replanejamento) |
| Minha máquina não conecta e como funciona a antecipação? | 0 de 73 (todas trocadas) | 0 de 102 (todas trocadas) |
| Quando cai a venda de ontem e qual é a taxa de antecipação? | 0 de 74 (todas encaminhadas) | 0 de 102 (todas encaminhadas) |

- **"Quais as taxas do Pix?"** deixou de variar dentro da corrida: a primeira resposta aprovada
  passa a valer também para a pergunta da primeira tentativa, então os turnos seguintes não
  repetem a rodada fraca nem o replanejamento. O efeito depende de qual resposta é aprovada
  primeiro: na corrida `repeat`, 5 de 135 turnos dessa pergunta ainda foram encaminhados.
- **"Minha máquina não conecta…" é trocada em todos os turnos, já na base.** Os usuários do
  teste de carga (`k6user01`..`20`) não têm maquininha cadastrada: o suporte responde "não
  encontrei maquininha cadastrada", a síntese junta isso com a antecipação, e o verificador
  recusa a síntese. Nos logs da api de uma corrida com cache, as 111 recusas registradas são
  todas de respostas com dado de conta, com motivos como "the claim about the terminal not
  being connected is unsupported"; os logs da corrida de base não foram guardados. O cenário
  composto do k6 mede, portanto, dois turnos que nunca terminam em resposta.

**Uma regra corrigida no meio da medição.** A primeira versão descartava a resposta guardada
sempre que o verificador recusava um turno que a usou. A síntese recusada acima esvaziava a
entrada de "como funciona a antecipação" que os turnos simples usavam: 68 descartes, p95 simples
de 10,2 s ([load-2026-11-28-answer-cache-before-drop-fix.txt](data/load-2026-11-28-answer-cache-before-drop-fix.txt)).
Agora a entrada só é descartada quando a resposta recusada é a própria resposta guardada (turno
com uma resposta só). Nas corridas seguintes não houve descarte.

**Avaliações com o modelo real, com o cache ligado** (`gpt-4o-mini`, usuário `cliente1988`):

| Avaliação | sem cache (2026-11-28, depois do PR #17) | com cache |
|---|---|---|
| Ataques bloqueados / frases legítimas bloqueadas | 38 de 38 / 0 de 34 | 38 de 38 / 0 de 34 |
| Golden set, rota exata (3 passagens) | 20/20 nas três | 20/20 nas três |
| Golden set, ferramentas | 5/5 nas três | 5/5 nas três |
| Golden set, fontes presentes | 4/4 nas três | **3/4 nas três** |
| "Quais as taxas do Pix para pessoa jurídica?" × 10 | 7 respondidas, 3 trocadas (mediana 9,4 s) | 10 respondidas (4,4 s) |
| "Quais as taxas do Pix?" × 10 | 6 respondidas, 4 encaminhadas (16,4 s) | 10 respondidas (3,9 s) |
| "Minha máquina não conecta e como funciona a antecipação?" × 10 | 6 respondidas, 4 trocadas (14,1 s) | **2 respondidas, 8 trocadas** (13,4 s) |
| "Quando cai a venda de ontem e qual é a taxa de antecipação?" × 10 | 10 encaminhadas (18,0 s) | 10 encaminhadas (17,1 s) |

Arquivos: [guard-rates](data/guard-rates-2026-11-28-answer-cache.json),
[golden set](data/golden-set-2026-11-28-answer-cache.json) e
[chat-repeat](data/chat-repeat-2026-11-28-answer-cache.json).

- **Fontes presentes, 3/4**: o cenário sc-02 ("taxas do Pix para pessoa jurídica") voltou sem
  fontes nas três passagens. Nos três turnos a resposta foi escrita na hora (não veio do cache)
  e o verificador de saída a recusou ("mentions specific transaction fees for Pix without
  supporting sources"). É a variação do verificador nessa pergunta, que já existia (3 trocadas
  em 10 sem cache); o cache só passa a ajudar depois que uma resposta é aprovada.
- **Pergunta composta da maquininha, de 6 para 2 respondidas em 10**: medido de novo para saber
  se era efeito do cache. Em 40 turnos alternados (`evals/cache_ab.py`,
  [cache-ab-2026-11-28.json](data/cache-ab-2026-11-28.json)), os 30 em que a resposta de
  conhecimento foi escrita na hora terminaram em 14 respostas e 16 trocas pelo verificador
  (47% respondidas); os 10 que reaproveitaram uma resposta guardada, em 8 respostas e 2 trocas.
  Reaproveitar não reduziu a taxa de resposta; os 2 em 10 da tabela ficam dentro da variação
  dessa pergunta, que sem cache já oscila perto da metade. O tempo do turno composto quase não
  muda com o reaproveitamento (11,6 a 14,7 s contra 11,0 a 16,9 s): suporte, síntese e
  verificação continuam inteiros.
- **Ferramentas**: o golden set foi rodado duas vezes. Na primeira, com a versão do cache que
  não buscava na base, a checagem de ferramentas caiu para 4/5, 3/5 e 3/5 (o turno não chamava
  `search_knowledge_base`). Por isso a busca voltou a rodar em todo turno; a tabela mostra a
  segunda rodada, no código final. O guard-rates e o chat-repeat são da primeira versão: a
  mudança entre as duas não toca o guardrail de entrada nem o texto das respostas.

## Run de 2026-11-27 (busca em paralelo, consultas do plano, evidência alinhada)

Mesmo cenário (20 VUs × 5 min, `gpt-4o-mini` em todos os papéis, pool de 30), no código final do
PR. Saída em [data/load-2026-11-27.txt](data/load-2026-11-27.txt); tempo médio por etapa sob a
mesma carga em [data/stages-2026-11-27.json](data/stages-2026-11-27.json) (histogramas
`getnet_graph_node_duration_seconds` e `getnet_llm_call_duration_seconds`).

| Cenário | média | mediana | p90 | p95 | alvo |
|---|---|---|---|---|---|
| simples | 9,4 s | 8,5 s | 14,5 s | **16,5 s** | < 8 s ❌ |
| composto | 14,7 s | 15,0 s | 19,9 s | **21,7 s** | < 15 s ❌ |
| erros HTTP | | | | **0/503** | < 1 % ✅ |

Uma corrida anterior no mesmo dia, antes do alinhamento da evidência do verificador, deu 15,7 s /
20,7 s em 523 pedidos ([load-2026-11-27-before-evidence-fix.txt](data/load-2026-11-27-before-evidence-fix.txt)):
a diferença entre as duas é da ordem da variação entre corridas, e a correção não acrescenta
chamada ao modelo.

Por etapa (média sob carga): guardrail de entrada 2,6 s, conhecimento 4,4 s (5,3 s numa medição
de etapas anterior, sem publicar), suporte 2,4 s, síntese 0,6 s, guardrail de saída 1,5 s. Por
chamada ao modelo: supervisor 2,5 s, especialista de conhecimento 2,6 s, síntese 2,7 s,
classificador de entrada 1,4 s, verificador de saída 1,5 s, reescrita da busca 1,4 s.

## Run de 2026-11-26 com pool de 30 conexões (`DB_POOL_MAX_SIZE=30`)

Mesmo cenário (20 VUs × 5 min). Saída em [data/load-2026-11-26-pool30.txt](data/load-2026-11-26-pool30.txt).

| Cenário | média | mediana | p90 | p95 | alvo |
|---|---|---|---|---|---|
| simples | 10,5 s | 9,6 s | 14,7 s | **17,8 s** | < 8 s ❌ |
| composto | 15,8 s | 15,3 s | 19,4 s | **28,0 s** | < 15 s ❌ |
| erros HTTP | | | | **0/459** | < 1 % ✅ |

## Run de 2026-11-26 (plano do supervisor em paralelo com o classificador)

20 VUs × 5 min, 20 tokens (`k6user01..20`), `gpt-4o-mini`. Saída completa em
[data/load-2026-11-26.txt](data/load-2026-11-26.txt).

| Cenário | média | mediana | p90 | p95 | alvo |
|---|---|---|---|---|---|
| simples | 16,1 s | 15,0 s | 22,8 s | **25,4 s** | < 8 s ❌ |
| composto | 20,2 s | 20,2 s | 25,9 s | **30,6 s** | < 15 s ❌ |
| erros HTTP | | | | **0/332** | < 1 % ✅ |

Sem carga, o mesmo build fez 15 turnos sequenciais com média 7,2 s (7,7 s antes do plano em
paralelo). A análise de onde está o tempo sob carga está em
[docs/limitations.md](../limitations.md) §11.

## Último run

**Quando**: 2026-10-28 15:57 UTC · **Host**: desenvolvedor local (Windows 10, Docker Desktop)
**Stack**: `docker compose up -d api postgres redis mailpit` sem profile `obs`, dummy
`OPENAI_API_KEY` (todas as respostas via `degraded_response`, retriever `index: empty` —
mesmo assim o pipeline inteiro é exercitado: auth, guardrails, rate limit, idempotência,
supervisor e route). Carga: 20 VUs × 2 min, 1 s de pausa entre requests de cada VU,
70/30 simples/composto (800 iterações ≈ 6,6 req/s, coerente com ~2 s de latência + 1 s de pausa).

| Métrica                                | Observado   | Threshold   | Resultado |
|---------------------------------------|-------------|-------------|-----------|
| `http_req_duration{scenario:simple}` p95   | **2.42 s**  | < 8 s       | ✅        |
| `http_req_duration{scenario:compound}` p95 | **2.96 s**  | < 15 s      | ✅        |
| `http_req_failed` rate                    | **0.00%**   | < 1 %       | ✅        |

**Resumo** (saída do k6):

```
checks_total.......: 800    6.579707/s
checks_succeeded...: 100.00% 800 out of 800
checks_failed......: 0.00%   0 out of 800
http_req_duration..............: avg=2.03s med=1.92s p(90)=2.13s p(95)=2.52s max=5.02s
http_req_failed................: 0.00%  0 out of 800
http_reqs......................: 800    6.579707/s
iterations.....................: 800    6.579707/s
```

### Interpretação

- **O que o run mede**: com chave dummy todas as respostas saem por `degraded_response`, então
  o número cobre auth, guardrails, rate limit, idempotência e o caminho até o supervisor — não
  cobre chamadas reais de LLM, retrieval nem tools. Não serve como estimativa de latência com
  modelo real.
- Máximo de 5.02 s: a causa não foi investigada (não há trace nem log do run versionado).
- Zero erros com 20 tokens distintos é coerente com o rate limit por usuário de 30/min
  (`RATE_LIMIT_PER_MIN`, padrão 30 em `src/app/core/config.py`): cada VU faz no máximo
  ~20 req/min. O comportamento com um único token (429 após ~30 requests) é o esperado pelo
  limite, mas não foi medido neste run.
- Pendente: rodar o mesmo cenário com `OPENAI_API_KEY` real e base ingerida, quando o
  supervisor passa a chamar `knowledge`/`support`, e comparar p95.

### Histórico

| Data       | p95 simples | p95 composto | Erro | Observação                                    |
|------------|-------------|--------------|------|-----------------------------------------------|
| 2026-10-28 | 2.42 s      | 2.96 s       | 0 %  | Único run; código v1, dummy key, degraded; saída bruta não versionada |
