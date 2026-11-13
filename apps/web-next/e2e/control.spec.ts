import { expect, test } from "@playwright/test";

test("control login lands on projects page", async ({ page }) => {
  await page.goto("/control/login");
  await expect(page.getByRole("heading", { name: "控制台登录" })).toBeVisible();

  await page.getByLabel("密码").fill("Passw0rd!demo");
  await page.getByRole("button", { name: "登录" }).click();

  await expect(page).toHaveURL(/\/control\/projects$/);
  await expect(page.getByRole("heading", { name: "项目与工单" })).toBeVisible();
  await expect(page.getByText("当前团队：")).toBeVisible();
});

test("control pages require a session", async ({ page }) => {
  await page.goto("/control/projects");
  await expect(page.getByText(/请求失败（401）/)).toBeVisible();
});
