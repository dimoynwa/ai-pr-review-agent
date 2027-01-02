import { expect, test, type Page } from "@playwright/test";

// History, trace and costs pages against tests/fake-api.mjs (FR-30, AC-30). Read-only.
test.beforeAll(async ({ request }) => { await request.post("http://localhost:8123/_reset"); });

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("GitLab access token").fill("maintainer-token");
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname !== "/login");
}

test("history lists every review and filters by project and state", async ({ page }) => {
  await login(page);
  await page.getByRole("link", { name: "History" }).click();
  await expect(page.getByRole("link", { name: "#3", exact: true })).toBeVisible();  // publish_failed
  await page.getByLabel("Project").selectOption("group/web");
  await page.getByRole("button", { name: "Filter" }).click();
  await expect(page.locator("a.row-link")).toHaveText(["#8"]);

  await page.goto("/history?state=failed");
  await expect(page.getByLabel("State")).toHaveValue("failed");
  await expect(page.locator("a.row-link")).toHaveText(["#4"]);
});

test("the trace shows the events in the API's order with their cost", async ({ page }) => {
  await login(page);
  await page.goto("/reviews/1");
  await page.getByRole("link", { name: "Trace" }).click();
  await expect(page).toHaveURL(/\/reviews\/1\/trace$/);
  const rows = page.locator("table.trace tbody tr");
  await expect(rows).toHaveCount(3);
  await expect(rows.nth(0)).toContainText("span.start");
  await expect(rows.nth(1)).toContainText(/security.*llm\.call.*gpt-5-mini.*4250 ms.*1200 \/ 300.*\$0\.012500.*ok/);
  await expect(rows.nth(2)).toContainText("error: cancelled");
  await expect(page.getByText("3 events · total cost $0.0200")).toBeVisible();
});

test("costs show today against the budget and the per-agent and per-day totals of GET /costs", async ({ page }) => {
  await login(page);
  await page.getByRole("link", { name: "Costs" }).click();
  await expect(page.getByText("$1.2500 of $5.0000 daily budget (25.0%)")).toBeVisible();
  const bars = page.locator("table.bars");
  await expect(bars.nth(0).locator("tr")).toHaveText([/security\s*\$1\.0000/, /quality\s*\$0\.7500/]);
  await expect(bars.nth(1).locator("tr")).toHaveText([/2027-01-01\s*\$0\.5000/, /2027-01-02\s*\$1\.2500/]);
});
