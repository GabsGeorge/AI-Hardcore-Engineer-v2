import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import i18n from "i18next";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { AppLayout } from "@/app/layout";
import { NotFound } from "@/app/NotFound";
import type { Role } from "@/app/session";
import { ApiError } from "@/lib/api";
import { HomePage } from "./HomePage";

// Página inicial do portal: cada perfil vê os atalhos das telas que pode abrir e o que está
// esperando por ele agora. Os atalhos não dependem de nenhuma consulta.

const getMock = vi.fn();
vi.mock("@/lib/api", async (importOriginal) => {
  const original = await importOriginal<typeof import("@/lib/api")>();
  return { ...original, api: { ...original.api, get: (...a: unknown[]) => getMock(...a) } };
});

const serverError = () => new ApiError("http_500", "Internal Server Error", 500, null);

const conversation = (id: string, preview: string, status = "none") => ({
  id,
  started_at: "2026-11-27T10:00:00+00:00",
  last_activity_at: "2026-11-27T10:05:00+00:00",
  handoff_status: status,
  last_message_preview: preview,
});

type Replies = { conversations?: unknown; queue?: unknown };

/** Answers each endpoint the page reads; an Error value is thrown instead of returned. */
function serve(role: Role, replies: Replies = {}) {
  getMock.mockImplementation((path: string) => {
    const reply = path.startsWith("/v1/auth/me")
      ? { id: "acc-1", role, display_name: "Loja Exemplo" }
      : path.startsWith("/v1/me/conversations")
        ? (replies.conversations ?? { items: [], next_cursor: null })
        : path.startsWith("/v1/handoffs")
          ? (replies.queue ?? { items: [] })
          : new Error(`unexpected GET ${path}`);
    return reply instanceof Error ? Promise.reject(reply) : Promise.resolve(reply);
  });
}

function renderAt(path = "/home") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route element={<AppLayout />}>
            <Route path="/home" element={<HomePage />} />
            <Route path="/history" element={<div>tela-historico</div>} />
          </Route>
          <Route path="*" element={<NotFound />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const shortcuts = async () =>
  within(await screen.findByRole("region", { name: "Atalhos" }))
    .getAllByRole("link")
    .map((link) => link.getAttribute("href"));

const requested = (prefix: string) =>
  getMock.mock.calls.some(([path]) => String(path).startsWith(prefix));

describe("HomePage: página inicial por perfil", () => {
  beforeAll(async () => {
    await i18n.changeLanguage("pt");
  });
  beforeEach(() => {
    getMock.mockReset();
  });

  it("cumprimenta pelo nome e mostra ao lojista os atalhos do lojista", async () => {
    serve("merchant");
    renderAt();

    expect(
      await screen.findByRole("heading", { level: 1, name: "Olá, Loja Exemplo" }),
    ).toBeVisible();
    expect(await shortcuts()).toEqual(["/chat", "/history", "/privacy"]);
    expect(screen.getByRole("heading", { name: "Conversar com o assistente" })).toBeVisible();
    // O lojista não consulta a fila de atendimento.
    expect(requested("/v1/handoffs")).toBe(false);
  });

  it("mostra ao operador só a fila, e nunca os atalhos do lojista", async () => {
    serve("operator");
    renderAt();

    expect(await shortcuts()).toEqual(["/queue"]);
    expect(screen.queryByText("Conversar com o assistente")).not.toBeInTheDocument();
    expect(requested("/v1/me/conversations")).toBe(false);
  });

  it("mostra ao administrador a fila e as quatro telas de administração", async () => {
    serve("admin");
    renderAt();

    expect(await shortcuts()).toEqual([
      "/queue",
      "/admin/accounts",
      "/admin/merchants",
      "/admin/queue",
      "/admin/audit",
    ]);
  });

  it("lista as conversas recentes do lojista, cada uma com o link para reabrir", async () => {
    serve("merchant", {
      conversations: {
        items: [
          conversation("c1", "Qual a taxa do débito?"),
          conversation("c2", "Minha máquina não liga", "awaiting_human"),
        ],
        next_cursor: "x",
      },
    });
    renderAt();

    const recent = within(await screen.findByRole("region", { name: "Conversas recentes" }));
    expect(await recent.findByText("Qual a taxa do débito?")).toBeVisible();
    expect(recent.getByText("Qual a taxa do débito?").closest("a")).toHaveAttribute(
      "href",
      "/chat/c1",
    );
    expect(recent.getByText("Aguardando atendente")).toBeVisible();
    expect(recent.getByRole("link", { name: "Ver todas" })).toHaveAttribute("href", "/history");
    expect(getMock).toHaveBeenCalledWith("/v1/me/conversations?limit=3");
  });

  it("sem conversas, convida a começar e não oferece 'ver todas'", async () => {
    serve("merchant");
    renderAt();

    const recent = within(await screen.findByRole("region", { name: "Conversas recentes" }));
    expect(await recent.findByText(/Você ainda não tem conversas/)).toBeVisible();
    expect(recent.queryByRole("link", { name: "Ver todas" })).not.toBeInTheDocument();
  });

  it("se as conversas recentes falham, avisa e mantém os atalhos (falha não é lista vazia)", async () => {
    serve("merchant", { conversations: serverError() });
    renderAt();

    const recent = within(await screen.findByRole("region", { name: "Conversas recentes" }));
    expect(
      await recent.findByText("Não foi possível carregar as conversas recentes agora."),
    ).toBeVisible();
    expect(recent.queryByText(/Você ainda não tem conversas/)).not.toBeInTheDocument();
    expect(await shortcuts()).toEqual(["/chat", "/history", "/privacy"]);
  });

  it.each([
    [0, "Nenhuma conversa aguardando atendente."],
    [1, "1 conversa aguardando atendente."],
    [7, "7 conversas aguardando atendente."],
    [100, "100 ou mais conversas aguardando atendente."],
  ])("diz ao operador quantas conversas esperam na fila (%i)", async (count, text) => {
    serve("operator", { queue: { items: Array.from({ length: count }, (_, i) => ({ id: i })) } });
    renderAt();

    const queue = within(await screen.findByRole("region", { name: "Fila agora" }));
    expect(await queue.findByText(text)).toBeVisible();
    expect(queue.getByRole("link", { name: "Abrir a fila" })).toHaveAttribute("href", "/queue");
  });

  it("se a fila falha, avisa e não afirma que a fila está vazia", async () => {
    serve("admin", { queue: serverError() });
    renderAt();

    const queue = within(await screen.findByRole("region", { name: "Fila agora" }));
    expect(await queue.findByText("Não foi possível carregar a fila agora.")).toBeVisible();
    expect(queue.queryByText(/Nenhuma conversa aguardando/)).not.toBeInTheDocument();
    expect((await shortcuts()).length).toBe(5);
  });
});

describe("menu do portal", () => {
  beforeAll(async () => {
    await i18n.changeLanguage("pt");
  });
  beforeEach(() => {
    getMock.mockReset();
  });

  it.each<[Role, string[]]>([
    ["merchant", ["/home", "/chat", "/history", "/privacy"]],
    ["operator", ["/home", "/queue"]],
    ["admin", ["/home", "/queue", "/admin"]],
  ])("%s: o menu começa pelo Início e segue com as telas do perfil", async (role, hrefs) => {
    serve(role);
    renderAt();

    const nav = within(await screen.findByRole("navigation", { name: "Principal" }));
    const links = await nav.findAllByRole("link");
    expect(links.map((link) => link.getAttribute("href"))).toEqual(hrefs);
    expect(links[0]).toHaveTextContent("Início");
    expect(links[0]).toHaveAttribute("aria-current", "page"); // estamos em /home
  });

  it("o logotipo leva ao início", async () => {
    serve("merchant");
    renderAt();

    // Sem sessão o logotipo é só a imagem; com ela, vira o link para o início.
    const logo = await screen.findByRole("link", { name: "Getnet" });
    expect(logo).toHaveAttribute("href", "/home");
  });

  it("a página 'não encontrada' oferece o caminho de volta", async () => {
    serve("merchant");
    renderAt("/nao-existe");

    expect(await screen.findByRole("heading", { name: "Página não encontrada" })).toBeVisible();
    expect(screen.getByRole("link", { name: "Voltar ao início" })).toHaveAttribute("href", "/");
  });
});
