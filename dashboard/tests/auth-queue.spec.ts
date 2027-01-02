import { expect, test, type Page } from "@playwright/test";

const API = "http://localhost:8123";
const decisions = async (page: Page) => (await page.request.get(`${API}/_log`)).json();

test.beforeAll(async ({ request }) => { await request.post("http://localhost:8123/_reset"); });

async function login(page: Page, token: string) {
  await page.goto("/login");
  await page.getByLabel("GitLab access token").fill(token);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.waitForURL((url) => url.pathname !== "/login" || url.search.includes("error"));
}

test("token lives only in an httpOnly SameSite=Strict cookie; invalid token; logout (AC-28)", async ({ page, context }) => {
  await page.goto("/");
  await expect(page).toHaveURL(/\/login/);

  await login(page, "wrong-token");
  await expect(page.locator("p.error")).toHaveText("Invalid token");
  expect(await context.cookies()).toEqual([]);

  await login(page, "maintainer-token");
  await expect(page.getByRole("heading", { name: "Pending approval" })).toBeVisible();
  const [cookie] = await context.cookies();
  expect(cookie).toMatchObject({ name: "token", value: "maintainer-token", httpOnly: true, sameSite: "Strict" });
  expect(await page.evaluate(() => document.cookie)).not.toContain("maintainer-token");
  expect(await page.evaluate(() => [localStorage.length, sessionStorage.length])).toEqual([0, 0]);
  expect(await page.content()).not.toContain("maintainer-token");

  await page.getByRole("button", { name: "Logout" }).click();
  await expect(page).toHaveURL(/\/login/);
  expect(await context.cookies()).toEqual([]);
});

test("queue -> review -> approve 2 of 3 findings (AC-29)", async ({ page }) => {
  await login(page, "maintainer-token");
  await expect(page.getByRole("row", { name: /GitLab 502/ })).toBeVisible();  // publish_failed with its error
  await page.getByRole("link", { name: "#1", exact: true }).click();
  await expect(page.getByText("Rationale 2")).toBeVisible();
  await page.getByLabel("Select finding 3").uncheck();
  await page.getByRole("button", { name: "Approve selected" }).click();
  await expect(page.locator("p.notice")).toHaveText("Review is approved");
  expect((await decisions(page)).at(-1)).toEqual(
    { review: 1, action: "approve", user: "maintainer", body: { finding_ids: [1, 2] } });
});

test("reject needs a reason (AC-29)", async ({ page }) => {
  await login(page, "maintainer-token");
  await page.goto("/reviews/2");
  const rejectButton = page.getByRole("button", { name: "Reject" });
  await expect(rejectButton).toBeDisabled();
  await page.getByLabel("Reject reason").fill("false positives");
  await rejectButton.click();
  await expect(page.locator("p.notice")).toHaveText("Review is rejected");
  expect((await decisions(page)).at(-1)).toMatchObject({ review: 2, action: "reject", body: { reason: "false positives" } });
});

test("close, refresh, retry and publish again (FR-30)", async ({ page }) => {
  await login(page, "maintainer-token");
  await page.goto("/reviews/5");
  await page.getByLabel("Close reason").fill("published by hand");
  await page.getByRole("button", { name: "Close without publishing" }).click();
  await expect(page.locator("p.notice")).toHaveText("Review is closed");
  expect((await decisions(page)).at(-1)).toMatchObject({ review: 5, action: "close", body: { reason: "published by hand" } });

  await page.goto("/reviews/6");
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.locator("p.notice")).toHaveText("Superseded: merge request is merged");
  await expect(page.getByRole("button", { name: "Approve all" })).toHaveCount(0);

  await page.goto("/reviews/7");
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.locator("p.notice")).toHaveText("Review is current (pending_approval)");

  await page.goto("/reviews/4");
  await expect(page.getByRole("button", { name: "Approve all" })).toHaveCount(0);
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.locator("p.notice")).toHaveText("Review is queued");

  await page.goto("/reviews/3");
  await page.getByRole("button", { name: "Publish again" }).click();
  await expect(page.locator("p.notice")).toHaveText("Review is approved");
});

test("a Developer sees the queue but approval shows a 403 (AC-29)", async ({ page }) => {
  await login(page, "developer-token");
  await expect(page.getByRole("link", { name: "#7", exact: true })).toBeVisible();
  await page.goto("/reviews/7");
  await page.getByRole("button", { name: "Approve all" }).click();
  await expect(page.locator("p.error")).toHaveText("403: Maintainer access to the project is required");
});

test("queue rows open the review; filters by project and date; the diff marks finding lines", async ({ page }) => {
  await login(page, "maintainer-token");
  // The row's link covers the whole row; a click on its centre (the State column) opens the review.
  await page.getByRole("row", { name: /#8/ }).click();
  await expect(page).toHaveURL(/\/reviews\/8$/);

  await page.goto("/");
  await page.getByLabel("Project").selectOption("group/web");
  await page.getByRole("button", { name: "Filter" }).click();
  await expect(page.getByRole("link", { name: "#8", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "#7", exact: true })).toHaveCount(0);

  await page.goto("/?date=2027-01-02");
  await expect(page.getByRole("link", { name: "#7", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "#8", exact: true })).toHaveCount(0);

  await page.goto("/reviews/1");  // finding 1 sits on lines 10-12 of app/main.py
  await expect(page.locator("tr.add.hit")).toHaveCount(2);
  await expect(page.locator("tr.hit").first()).toContainText("#1 CRITICAL");
});
