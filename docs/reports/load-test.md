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
# Seed 20 usuarios de carga + emissao dos tokens:
docker compose exec api python -c "
import asyncio
from app.db.pool import get_pool, open_pool
from app.core.config import get_settings
async def main():
    await open_pool(get_settings().database_url)
    async with get_pool().connection() as c:
        for i in range(1, 21):
            uid = f'k6user{i:02d}'
            await c.execute(\"INSERT INTO users (id, role, display_name) VALUES (%s, 'merchant', %s) ON CONFLICT (id) DO NOTHING\", (uid, f'K6 User {i:02d}'))
asyncio.run(main())
"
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
