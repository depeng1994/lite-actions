import { expect, test } from "@playwright/test";

async function loginAsSuper(page) {
  await page.clock.setFixedTime(new Date("2026-11-24T08:00:00Z"));
  const login = await page.request.post("/api/v1/auth/login", {
    data: { username: "super", secret: "browser-fixture-super-secret" },
  });
  expect(login.ok()).toBe(true);
}

test("unauthenticated visitors cannot see authenticated observe-only pools on #/cluster or #/pools", async ({ page }) => {
  await page.clock.setFixedTime(new Date("2026-11-24T08:00:00Z"));
  await page.goto("/#/cluster");
  await expect(page.getByRole("button", { name: /Pool blue_pool/ })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private_observe_blue");
  await expect(page.locator("body")).not.toContainText("192.0.2.10:10290");
  await expect(page.locator("body")).not.toContainText("192.0.2.11:10291");

  await page.goto("/#/pools");
  await expect(page.getByRole("button", { name: /blue_pool/ })).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private_observe_blue");
  await expect(page.locator("body")).not.toContainText("192.0.2.10:10290");
  await expect(page.locator("body")).not.toContainText("192.0.2.11:10291");
});

test("newly added observe-only pool renders consistent row hierarchy, styling, and controls on #/cluster", async ({ page }) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await loginAsSuper(page);
  await page.goto("/#/cluster");

  expect(await page.locator("main.standard-view").evaluate((el) => el.clientWidth)).toBeGreaterThan(1720);

  const rows = page.locator(".cluster-table tbody tr");
  const standardGroupLink = rows
    .filter({ hasText: "192.0.2.1:22 设备组 0–1" })
    .locator(".resource-link");
  const observePoolRow = rows.filter({ has: page.getByRole("button", { name: "Pool private_observe_blue", exact: true }) });
  const observeIdleGroupRow = rows.filter({ has: page.getByRole("button", { name: /192\.0\.2\.10:10290 设备组 0–7/ }) });
  const observeBusyGroupRow = rows.filter({ has: page.getByRole("button", { name: /192\.0\.2\.11:10291 设备组 0–7/ }) });

  await expect(observePoolRow).toHaveCount(1);
  await expect(observeIdleGroupRow).toHaveCount(1);
  await expect(observeBusyGroupRow).toHaveCount(1);

  // Must match standard multi-group / single-group pool structure: no extra intermediate .node-link rows for nodes with groups.
  await expect(rows.locator(".resource-link.node-link").filter({ hasText: "192.0.2.10:10290" })).toHaveCount(0);
  await expect(rows.locator(".resource-link.node-link").filter({ hasText: "192.0.2.11:10291" })).toHaveCount(0);
  await expect(rows.filter({ hasText: /8 卡 · 1 组/ })).toHaveCount(0);

  // Verify Pool row & group row geometry, typography, capacity text, and badges match the standard pool above.
  await expect(observePoolRow.locator("td").nth(2)).toHaveText("2 节点 · 16 卡");
  await expect(observeIdleGroupRow.locator("td").nth(2)).toHaveText("8 卡");
  await expect(observeBusyGroupRow.locator("td").nth(2)).toHaveText("8 卡");

  const standardBox = await standardGroupLink.boundingBox();
  const observeGroupLink = observeIdleGroupRow.locator(".resource-link");
  const observeBox = await observeGroupLink.boundingBox();
  expect(standardBox).not.toBeNull();
  expect(observeBox).not.toBeNull();
  expect(Math.abs(observeBox.x - standardBox.x)).toBeLessThanOrEqual(1);

  await expect(standardGroupLink).toHaveClass(/group-link/);
  await expect(observeGroupLink).toHaveClass(/group-link/);
  const standardWeight = await standardGroupLink.evaluate((el) => getComputedStyle(el).fontWeight);
  const observeWeight = await observeGroupLink.evaluate((el) => getComputedStyle(el).fontWeight);
  expect(observeWeight).toBe(standardWeight);

  const standardRowBox = await rows.filter({ hasText: "192.0.2.1:22 设备组 0–1" }).boundingBox();
  for (const row of [observePoolRow, observeIdleGroupRow, observeBusyGroupRow]) {
    await expect(row.locator(".resource-status")).toContainText("仅观测");
    await expect(row).toContainText("qrun 超时: 当前生效 30min（日 30m / 夜 22:00-8:00 120m）");
    await expect(row.getByRole("button", { name: "配置超时" })).toBeVisible();
    // 仅观测池同样可以在网站上一键排空删除（排空同时下发主机下线动作）。
    await expect(row.getByRole("button", { name: "排空删除" })).toBeVisible();
    await expect(row.getByRole("button", { name: "暂停" })).toHaveCount(0);
  }
  // 仅观测行比标准行多一个「排空删除」动作，按既有响应式规则换行成两行，行高不再与标准行对齐；
  // 这里只要求 Pool / 设备组行仍保持标准行的层级、字号与容量文案。
  const observeRowBox = await observeIdleGroupRow.boundingBox();
  expect(observeRowBox.height).toBeGreaterThan(standardRowBox.height);

  // Verify Pool-level and Node-level QrunPolicyDialog scopes.
  await observePoolRow.getByRole("button", { name: "配置超时" }).click();
  const dialog = page.locator("dialog[open]");
  await expect(dialog).toContainText("Blue / private_observe_blue（Pool 默认策略）");
  await dialog.getByRole("button", { name: "返回" }).click();

  await observeIdleGroupRow.getByRole("button", { name: "配置超时" }).click();
  await expect(dialog).toContainText("Blue / private_observe_blue · 192.0.2.10:10290");
  await dialog.getByRole("button", { name: "返回" }).click();

  // Clicking the group opens #cluster-detail with mixed-card occupancy and the 8-card NPU 0-7 table.
  await observeBusyGroupRow.locator(".resource-link").click();
  const detail = page.locator("#cluster-detail");
  await expect(detail.getByRole("heading", { name: "192.0.2.11:10291 · 设备组 0–7" })).toBeVisible();
  await expect(detail).toContainText("alice · root-workspace");
  await expect(detail).toContainText("bob · vllm-dev");
  await expect(detail).toContainText("实时各卡占用");
  for (let i = 0; i < 8; i += 1) {
    await expect(detail).toContainText(`NPU ${i}`);
  }
});

test("newly added observe-only pool renders consistently on #/pools with dominant bar and 8-card detail", async ({ page }) => {
  await loginAsSuper(page);
  await page.goto("/#/pools");

  const standardLeaf = page.locator(".tree-leaf").filter({ hasText: "192.0.2.1:22 设备组 0–1" });
  const observeLeaf = page.locator(".tree-leaf").filter({ hasText: "192.0.2.11:10291 设备组 0–7" });
  await expect(standardLeaf).toBeVisible();
  await expect(observeLeaf).toBeVisible();

  const stdLeafBox = await standardLeaf.boundingBox();
  const obsLeafBox = await observeLeaf.boundingBox();
  expect(Math.abs(obsLeafBox.x - stdLeafBox.x)).toBeLessThanOrEqual(1);

  const bar = page.locator(".occupancy-history").filter({ hasText: "alice · root-workspace (4卡) +1" });
  await expect(bar).toBeVisible();
  await bar.click();

  const detail = page.locator("#timeline-detail");
  await expect(detail.getByRole("heading", { name: "192.0.2.11:10291 · 设备组 0–7" })).toBeVisible();
  const cardsTable = detail.locator("table").filter({ hasText: "NPU 0" });
  await expect(cardsTable.locator("tr", { hasText: "NPU 0" })).toContainText("alice");
  await expect(cardsTable.locator("tr", { hasText: "NPU 3" })).toContainText("alice");
  await expect(cardsTable.locator("tr", { hasText: "NPU 4" })).toContainText("bob");
  await expect(cardsTable.locator("tr", { hasText: "NPU 5" })).toContainText("bob");
  await expect(cardsTable.locator("tr", { hasText: "NPU 6" })).toContainText("空闲");
  await expect(cardsTable.locator("tr", { hasText: "NPU 7" })).toContainText("空闲");
});

test("admin can toggle qrun only switch with tooltip and record history and audit", async ({ page }) => {
  await loginAsSuper(page);
  const createAdmin = await page.request.post("/api/v1/admin/users", {
    data: { username: "ops-ui-test" },
  });
  expect(createAdmin.ok()).toBe(true);
  const adminCreds = await createAdmin.json();
  await page.request.post("/api/v1/auth/logout");
  const adminLogin = await page.request.post("/api/v1/auth/login", {
    data: { username: adminCreds.username, secret: adminCreds.secret_once },
  });
  expect(adminLogin.ok()).toBe(true);

  await page.goto("/#/cluster");
  const rows = page.locator(".cluster-table tbody tr");
  const observePoolRow = rows.filter({ has: page.getByRole("button", { name: "Pool private_observe_blue", exact: true }) });
  const observeBusyRow = rows.filter({ has: page.getByRole("button", { name: /192\.0\.2\.11:10291 设备组 0–7/ }) });

  const expectedTooltip = "此场景下面会每10秒自动kill非Qrun拉起的进程，可以点击暂停和开始";
  const poolSwitch = observePoolRow.getByRole("switch", { name: /qrun only/ });
  const nodeSwitch = observeBusyRow.getByRole("switch", { name: /qrun only/ });
  await expect(poolSwitch).toHaveAttribute("title", expectedTooltip);
  await expect(nodeSwitch).toHaveAttribute("title", expectedTooltip);
  await expect(nodeSwitch).toHaveAttribute("aria-checked", "true");

  // Pause qrun only on 192.0.2.11:10291.
  await nodeSwitch.click();
  await expect(nodeSwitch).toHaveAttribute("aria-checked", "false");
  await expect(observeBusyRow).toContainText("qrun only: 已暂停");
  await expect(observePoolRow).toContainText("qrun only: 部分开启 (1/2)");

  const historySection = page.locator("section[aria-label='历史配置版本']");
  await expect(historySection).toContainText("发布 · qrun only 暂停（private_observe_blue / 192.0.2.11:10291）");

  const auditSection = page.locator("section[aria-label='操作审计']");
  await expect(auditSection).toContainText("ops-ui-test");
  await expect(auditSection).toContainText("qrun only 暂停（private_observe_blue / 192.0.2.11:10291）");

  // Resume qrun only on 192.0.2.11:10291.
  await nodeSwitch.click();
  await expect(nodeSwitch).toHaveAttribute("aria-checked", "true");
  await expect(auditSection).toContainText("qrun only 开始（private_observe_blue / 192.0.2.11:10291）");
});
