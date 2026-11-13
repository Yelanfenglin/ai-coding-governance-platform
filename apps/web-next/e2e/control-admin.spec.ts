import { expect, test } from "@playwright/test";

test("admin page renders device, approval and audit sections", async ({ page }) => {
  await page.goto("/control/login");
  await page.getByLabel("密码").fill("Passw0rd!demo");
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/control\/projects$/);

  await page.goto("/control/admin");
  await expect(page.getByRole("heading", { name: "管理台" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "设备" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "审批" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "审计" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "用量" })).toBeVisible();
});
