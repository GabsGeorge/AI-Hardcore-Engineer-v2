import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Browser, type Page } from "@playwright/test";

/**
 * Página inicial do portal (`/home`) com a stack real: o menu leva a ela, cada perfil vê os
 * atalhos das suas telas, e um atalho abre a tela. As contas vêm de `tests/e2e_server.py`.
 * O login continua levando cada perfil à sua tela de trabalho (QA-064/066, `05-privacy`).
 */

const PASSWORD = process.env.E2E_PASSWORD ?? "";
if (PASSWORD.length < 12)
  throw new Error("E2E_PASSWORD (>= 12 caracteres) precisa estar no ambiente");
const MERCHANT = "e2e-lojista@getnet.example.com";
const OPERATOR = "e2e-operador@getnet.example.com";

async function signIn(browser: Browser, email: string): Promise<Page> {
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.goto("/login");
  await page.getByLabel(/^e-mail/i).fill(email);
  await page.getByLabel(/^senha/i).fill(PASSWORD);
  await page.getByRole("button", { name: /^entrar$/i }).click();
  await page.waitForURL((url) => !url.pathname.startsWith("/login"));
  return page;
}

async function seriousA11yViolations(page: Page) {
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"])
    .analyze();
  return results.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`);
}

const shortcutHrefs = (page: Page) =>
  page
    .getByRole("region", { name: "Atalhos" })
    .getByRole("link")
    .evaluateAll((links) => links.map((link) => link.getAttribute("href")));

test("lojista abre o Início pelo menu, vê seus atalhos e chega ao histórico por um deles", async ({
  browser,
}) => {
  const page = await signIn(browser, MERCHANT);
  const menu = page.getByRole("navigation", { name: "Principal", exact: true });
  await menu.getByRole("link", { name: "Início" }).click();

  await expect(page).toHaveURL(/\/home$/);
  await expect(page.getByRole("heading", { level: 1, name: /^Olá, / })).toBeVisible();
  await expect(page.getByRole("region", { name: "Conversas recentes" })).toBeVisible();
  expect(await shortcutHrefs(page)).toEqual(["/chat", "/history", "/privacy"]);
  expect(await seriousA11yViolations(page)).toEqual([]);

  await page
    .getByRole("region", { name: "Atalhos" })
    .getByRole("link", { name: /Histórico/ })
    .click();
  await expect(page).toHaveURL(/\/history$/);

  // O logotipo é o outro caminho de volta.
  await page.getByRole("link", { name: "Getnet" }).click();
  await expect(page).toHaveURL(/\/home$/);
});

test("atendente vê no Início a fila e nenhum atalho do lojista", async ({ browser }) => {
  const page = await signIn(browser, OPERATOR);
  await page.goto("/home");

  await expect(page.getByRole("heading", { level: 1, name: /^Olá, / })).toBeVisible();
  const queue = page.getByRole("region", { name: "Fila agora" });
  await expect(queue.getByText(/aguardando atendente\.$/)).toBeVisible();
  expect(await shortcutHrefs(page)).toEqual(["/queue"]);
  await expect(page.getByText("Conversar com o assistente")).toHaveCount(0);
  await expect(page.getByText(/acesso negado/i)).toHaveCount(0);
  expect(await seriousA11yViolations(page)).toEqual([]);

  await queue.getByRole("link", { name: "Abrir a fila" }).click();
  await expect(page).toHaveURL(/\/queue$/);
});

test("sem sessão, /home leva ao login e volta para o Início depois de entrar", async ({
  page,
}) => {
  await page.goto("/home");
  await page.waitForURL(/\/login\?next=%2Fhome/);
  await page.getByLabel(/^e-mail/i).fill(MERCHANT);
  await page.getByLabel(/^senha/i).fill(PASSWORD);
  await page.getByRole("button", { name: /^entrar$/i }).click();
  await expect(page).toHaveURL(/\/home$/);
});
