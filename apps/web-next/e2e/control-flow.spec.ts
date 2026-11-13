import { execFileSync } from "node:child_process";
import { expect, test } from "@playwright/test";

const RUN_ID = `uie2e-${Date.now()}`;
const PROJECT_SLUG = `${RUN_ID}-proj`;
const PROJECT_NAME = `UI E2E ${RUN_ID}`;
const PROMPT = `UI 全链路验证 ${RUN_ID}：修复空指针并补充测试`;

async function psql(sql: string): Promise<string> {
  return execFileSync(
    "docker",
    [
      "exec",
      "embedded-ai-coding-postgres-1",
      "psql",
      "-U",
      "rag",
      "-d",
      "control",
      "-tAc",
      sql,
    ],
    { encoding: "utf8" },
  );
}

test.afterAll(async () => {
  // 只清理本次 run 的数据；失败不影响测试结论。
  try {
    await psql(
      `delete from control.audit_events where team_id in
         (select id from control.teams where slug like 'uie2e-%');
       delete from control.ticket_events where ticket_id in
         (select t.id from control.tickets t
          join control.projects p on p.id = t.project_id
          where p.slug like 'uie2e-%');
       delete from control.artifacts where ticket_id in
         (select t.id from control.tickets t
          join control.projects p on p.id = t.project_id
          where p.slug like 'uie2e-%');
       delete from control.dispatch_commands where assignment_id in
         (select a.id from control.assignments a
          join control.tickets t on t.id = a.ticket_id
          join control.projects p on p.id = t.project_id
          where p.slug like 'uie2e-%');
       delete from control.assignments where ticket_id in
         (select t.id from control.tickets t
          join control.projects p on p.id = t.project_id
          where p.slug like 'uie2e-%');
       delete from control.tickets where project_id in
         (select id from control.projects where slug like 'uie2e-%');
       delete from control.conversations where project_id in
         (select id from control.projects where slug like 'uie2e-%');
       delete from control.projects where slug like 'uie2e-%';`,
    );
  } catch (error) {
    console.warn("cleanup skipped:", error);
  }
});

test("login -> project -> ticket -> timeline -> cancel", async ({ page }) => {
  await page.goto("/control/login");
  await page.getByLabel("密码").fill("Passw0rd!demo");
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/control\/projects$/);
  await expect(page.getByText("当前团队：")).toBeVisible();

  // 新建项目
  await page.getByPlaceholder("slug（小写字母/数字/-）").fill(PROJECT_SLUG);
  await page.getByPlaceholder("项目名称").fill(PROJECT_NAME);
  await page.getByRole("button", { name: "新建项目" }).click();
  await expect(page.getByText(PROJECT_NAME)).toBeVisible();
  await page.getByText(PROJECT_NAME).click();

  // 新建工单（会自动建 conversation + 生成幂等键）
  await page.getByPlaceholder("工单 Prompt").fill(PROMPT);
  await page.getByRole("button", { name: "新建工单" }).click();

  // 进入工单详情：SSE 时间线回放 ticket.created
  await expect(page).toHaveURL(/\/control\/tickets\//);
  await expect(page.getByRole("heading", { name: "工单详情" })).toBeVisible();
  await expect(page.getByText("ticket.created")).toBeVisible();
  await expect(page.getByText("SSE：已连接")).toBeVisible();

  // 没有派工/执行时，Diff 面板必须显示明确空态，不能伪造内容
  await expect(page.getByText("该工单还没有 Diff 工件")).toBeVisible();

  // 取消：QUEUED 工单直接收口，状态与时间线都要更新
  page.on("dialog", (dialog) => void dialog.accept());
  await page.getByRole("button", { name: "取消工单" }).click();
  await expect(page.locator("header .status")).toHaveText("CANCELLED");
  await expect(page.getByText("ticket.cancelled")).toBeVisible();
});
