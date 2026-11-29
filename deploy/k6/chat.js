// Carga sintética para /v1/chat (REQ-REL-04). 20 VUs, mix simples/composto.
//
// Thresholds que FAZEM o k6 sair com erro:
//   - p(95) < 8000 ms  → SLO respondido
//   - p(95) na pergunta composta < 15000 ms
//   - erros HTTP < 1%
//
// Os usuários de carga precisam ter dados de conta (maquininhas, vendas, recebíveis):
//   docker compose exec -T api python - < evals/load_seed.py
// Sem isso toda pergunta de conta volta "sem registros" e o cenário composto não mede nenhum
// turno que termina em resposta (docs/reports/load-test.md, run de 2026-11-29).
//
// Além dos dois thresholds por cenário, o resumo traz a duração por pergunta (tag `q`), para
// separar as compostas que a base responde da que termina em atendente humano.
//
// Rodar:
//   docker compose --profile load up -d --build k6
//   docker compose run --rm k6 run /scripts/chat.js
import http from "k6/http";
import { check, sleep } from "k6";

const BASE_URL = __ENV.BASE_URL || "http://api:8000";
// AUTH_TOKENS: lista de tokens separados por vírgula, um por usuário. Cada VU usa o seu
// próprio token para que o rate limit por usuário (30/min) não sature a carga.
// Fallback AUTH_TOKEN (singular): compatibilidade com o uso antigo.
const TOKENS = (__ENV.AUTH_TOKENS || __ENV.AUTH_TOKEN || "")
  .split(",")
  .map((t) => t.trim())
  .filter(Boolean);

export const options = {
  vus: Number(__ENV.VUS || 20),
  duration: __ENV.DURATION || "2m",
  thresholds: {
    "http_req_duration{scenario:simple}": ["p(95)<8000"],
    "http_req_duration{scenario:compound}": ["p(95)<15000"],
    http_req_failed: ["rate<0.01"],
  },
};
// Um sub-métrico só entra no resumo se tiver threshold: `max>=0` nunca falha, só o faz aparecer.
for (const q of [
  "s_antecipacao",
  "s_pix",
  "s_get_smart",
  "s_link",
  "c_maquina_antecipacao",
  "c_venda_antecipacao",
  "c_venda_taxa_handoff",
]) {
  options.thresholds[`http_req_duration{q:${q}}`] = ["max>=0"];
}

// `q` é a tag da pergunta no resumo do k6.
const QUESTIONS_SIMPLE = [
  { q: "s_antecipacao", message: "Como funciona a antecipação?" },
  { q: "s_pix", message: "Quais as taxas do Pix?" },
  { q: "s_get_smart", message: "O que é a Get Smart?" },
  { q: "s_link", message: "Como gero um link de pagamento?" },
];
const QUESTIONS_COMPOUND = [
  { q: "c_maquina_antecipacao", message: "Minha máquina não conecta e como funciona a antecipação?" },
  { q: "c_venda_antecipacao", message: "Quando cai a venda de ontem e como funciona a antecipação?" },
  // A base não traz o valor da taxa de antecipação: este turno tenta duas vezes e termina em
  // atendente humano. Fica no cenário porque esse caminho também acontece em produção.
  { q: "c_venda_taxa_handoff", message: "Quando cai a venda de ontem e qual é a taxa de antecipação?" },
];

function pick(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

export default function (/* vuContext */) {
  // Round-robin: cada VU recebe um token distinto (ou todos usam o único disponível).
  const token = TOKENS[(__VU - 1) % TOKENS.length] || "";
  const headers = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
  };
  const scenario = Math.random() < 0.7 ? "simple" : "compound";
  const { q, message } =
    scenario === "simple" ? pick(QUESTIONS_SIMPLE) : pick(QUESTIONS_COMPOUND);
  const res = http.post(
    `${BASE_URL}/v1/chat`,
    JSON.stringify({ message }),
    { headers, tags: { scenario, q } },
  );
  check(res, { "status is 200": (r) => r.status === 200 });
  sleep(1);
}
