import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import i18n from "i18next";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatPage } from "./ChatPage";

// FR-013 / T056: quando o fluxo do chat cai, a tela reenvia o MESMO pedido com a MESMA chave de
// idempotência. O servidor roda o turno uma vez e devolve o resultado da primeira tentativa,
// então a pergunta e a resposta aparecem uma vez só.

type Handlers = { onEvent?: (name: string, data: unknown) => void };
type Call = [string, { message: string }, Handlers, AbortSignal, { idempotencyKey?: string }];

const streamPostMock = vi.fn();
vi.mock("@/lib/sse", () => ({
  streamPost: (...args: unknown[]) => streamPostMock(...args),
}));

const FINAL = {
  response: "A taxa do débito acima de R$ 80 mil é 0,85%.",
  conversation_id: "c1",
  route: ["supervisor", "knowledge"],
  sources: [],
  tools_used: [],
  confidence: 0.9,
  handoff: { status: "none", ticket_id: null },
  guardrails: { input: "pass", output: "pass" },
  trace_id: "t1",
};

function renderPage(delays: number[] = [0, 0]) {
  return render(
    <MemoryRouter initialEntries={["/chat"]}>
      <Routes>
        <Route path="/chat" element={<ChatPage reconnectDelaysMs={delays} />} />
        <Route path="/chat/:id" element={<ChatPage reconnectDelaysMs={delays} />} />
      </Routes>
    </MemoryRouter>,
  );
}

async function ask(text: string, delays?: number[]) {
  const user = userEvent.setup();
  renderPage(delays);
  await user.type(screen.getByLabelText(/mensagem|message/i), text);
  await user.click(screen.getByRole("button", { name: /enviar|send/i }));
  return user;
}

function calls(): Call[] {
  return streamPostMock.mock.calls as Call[];
}

function keys(): (string | undefined)[] {
  return calls().map((call) => call[4]?.idempotencyKey);
}

/** Cada chamada usa o próximo comportamento da lista; a última vale para as seguintes. */
function attempts(...behaviours: ((h: Handlers) => void | Promise<void>)[]) {
  let index = 0;
  streamPostMock.mockImplementation(async (_path: string, _body: unknown, h: Handlers) => {
    const behaviour = behaviours[Math.min(index, behaviours.length - 1)]!;
    index += 1;
    await behaviour(h);
  });
}

const dropsAfterDraft = (h: Handlers) => {
  h.onEvent?.("agent_step", { node: "knowledge" });
  h.onEvent?.("token", { text: "Texto parcial ainda não verificado " });
};
const answers = (h: Handlers) => h.onEvent?.("done", FINAL);
const networkDown = () => {
  throw new TypeError("Failed to fetch");
};
const httpError = (status: number) => () => {
  throw new Error(`sse_http_${status}`);
};

describe("ChatPage: reconexão do fluxo sem duplicar a mensagem (T056)", () => {
  beforeAll(async () => {
    await i18n.changeLanguage("pt");
  });
  beforeEach(() => {
    streamPostMock.mockReset();
  });

  it("fluxo cai no meio: reenvia com a mesma chave e mostra a resposta uma vez", async () => {
    attempts(dropsAfterDraft, answers);
    await ask("qual a taxa do débito?");

    expect(await screen.findByText(/0,85%/)).toBeInTheDocument();
    expect(streamPostMock).toHaveBeenCalledTimes(2);
    const [first, second] = calls();
    expect(first![4].idempotencyKey).toBeTruthy();
    expect(second![4].idempotencyKey).toBe(first![4].idempotencyKey);
    expect(second![1]).toEqual(first![1]);
    // Uma pergunta, uma resposta, nenhum aviso de erro, nenhum resto do rascunho.
    const log = screen.getByRole("log");
    expect(within(log).getAllByText("qual a taxa do débito?")).toHaveLength(1);
    expect(within(log).getAllByText(/0,85%/)).toHaveLength(1);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText(/texto parcial/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/a conexão caiu/i)).not.toBeInTheDocument();
  });

  it("enquanto espera para tentar de novo, avisa que a conexão caiu e mantém o envio travado", async () => {
    attempts(dropsAfterDraft, answers);
    await ask("qual a taxa do débito?", [400]);

    expect(await screen.findByText("A conexão caiu. Tentando de novo…")).toBeInTheDocument();
    expect(screen.getByLabelText(/mensagem/i)).toBeDisabled();
    expect(screen.queryByTestId("draft")).not.toBeInTheDocument();
    expect(streamPostMock).toHaveBeenCalledTimes(1);

    expect(await screen.findByText(/0,85%/)).toBeInTheDocument();
    expect(screen.queryByText(/a conexão caiu/i)).not.toBeInTheDocument();
    expect(screen.getByLabelText(/mensagem/i)).toBeEnabled();
  });

  it("sem rede: tenta três vezes com a mesma chave e só então avisa", async () => {
    attempts(networkDown);
    await ask("qual a taxa do débito?");

    expect(await screen.findByRole("alert")).toHaveTextContent(/não consegui responder agora/i);
    expect(streamPostMock).toHaveBeenCalledTimes(3);
    expect(new Set(keys()).size).toBe(1);
    expect(screen.getByLabelText(/mensagem/i)).toBeEnabled();
  });

  it.each([502, 503, 504])("api fora do ar atrás do proxy (%i): tenta de novo", async (status) => {
    attempts(httpError(status), answers);
    await ask("qual a taxa do débito?");

    expect(await screen.findByText(/0,85%/)).toBeInTheDocument();
    expect(streamPostMock).toHaveBeenCalledTimes(2);
    expect(new Set(keys()).size).toBe(1);
  });

  it("erro que é resposta do servidor (500) não é repetido", async () => {
    attempts(httpError(500));
    await ask("qual a taxa do débito?");

    expect(await screen.findByRole("alert")).toHaveTextContent(/não consegui responder agora/i);
    expect(streamPostMock).toHaveBeenCalledTimes(1);
  });

  it("evento error: o turno falhou no servidor, avisa e não repete", async () => {
    attempts((h) => {
      h.onEvent?.("agent_step", { node: "knowledge" });
      h.onEvent?.("error", { error: { code: "internal_error" }, trace_id: "t9" });
    });
    await ask("qual a taxa do débito?");

    expect(await screen.findByRole("alert")).toHaveTextContent(/não consegui responder agora/i);
    expect(streamPostMock).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText(/mensagem/i)).toBeEnabled();
  });

  it("cada envio tem a sua chave", async () => {
    attempts(answers);
    const user = await ask("primeira pergunta");
    expect(await screen.findByText(/0,85%/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText(/mensagem/i)).toBeEnabled());

    await user.type(screen.getByLabelText(/mensagem/i), "segunda pergunta");
    await user.click(screen.getByRole("button", { name: /enviar/i }));
    await waitFor(() => expect(streamPostMock).toHaveBeenCalledTimes(2));

    const [first, second] = keys();
    expect(first).toBeTruthy();
    expect(second).toBeTruthy();
    expect(second).not.toBe(first);
  });
});
