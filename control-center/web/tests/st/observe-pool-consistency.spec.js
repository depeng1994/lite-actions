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
  await expect(observePoolRow.locator("td").nth(3)).toHaveText("2 节点 · 16 卡");
  await expect(observeIdleGroupRow.locator("td").nth(3)).toHaveText("8 卡");
  await expect(observeBusyGroupRow.locator("td").nth(3)).toHaveText("8 卡");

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
    await expect(row).toContainText("qrun 超时: 当前生效 30min（忙 30m / 闲 22:00-9:00及周日 120m）");
    await expect(row.getByRole("button", { name: "配置超时" })).toBeVisible();
    await expect(row.getByRole("button", { name: "排空删除" })).toBeVisible();
    await expect(row.getByRole("button", { name: "暂停" })).toHaveCount(0);
    const rowBox = await row.boundingBox();
    expect(Math.abs(rowBox.height - standardRowBox.height)).toBeLessThanOrEqual(1);
  }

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

test("clicking a CLI task occupancy bar on #/pools expands rich CLI task details with name, ID, max cards, and queue jump", async ({ page }) => {
  await loginAsSuper(page);
  const nowSec = Math.floor(Date.parse("2026-11-24T08:00:00Z") / 1000);
  const cliTaskId = "20261124-072500-x00806611-8e9d";
  const cliTask = {
    task_id: cliTaskId,
    version_id: "ver-8e9d-16p",
    user_id: "x00806611",
    task_name: "k3-16p-hccl-bench",
    pool: "private_observe_blue",
    worker: "blue",
    status: "passed",
    nnodes: 2,
    ngpus_per_node: 8,
    timeout_minute: 30,
    image_ref: "10.200.0.209:5000/x00806611/k3@sha256:" + "a".repeat(64),
    image_digest: "sha256:" + "a".repeat(64),
    gitea_repo: "x00806611/k3-bench",
    git_ref: `refs/runs/${cliTaskId}`,
    git_commit: "1234567890abcdef".repeat(2) + "12345678",
    allocated_nodes: ["192.0.2.10:10290", "192.0.2.11:10291"],
    exit_codes: { "0": 0, "1": 0 },
    result_dir: `/shared/results/${cliTaskId}`,
    assets_group: "209",
    stage_timings: { submit_ms: 4200, stage_a_ms: 11800, stage_b_ms: 28500, stage_c_ms: 6100 },
    commands: { "0": "torchrun --nnodes=2 train.py", "1": "torchrun --nnodes=2 train.py" },
    env: { global: { HCCL_BUFFSIZE: "256" } },
    queue_priority: 1,
    queue_pos: null,
    can_move_up: false,
    cancel_requested: false,
    can_start: false,
    created_at: nowSec - 2100,
    updated_at: nowSec - 120,
    started_at: nowSec - 1200,
    finished_at: nowSec - 120,
  };

  await page.route("**/api/v1/admin/timeline*", async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    const pool = payload.workers.find((w) => w.worker_id === "blue")?.pools.find((p) => p.pool_name === "private_observe_blue");
    const idleNode = pool?.nodes.find((n) => n.host_id === "192.0.2.10:10290");
    if (idleNode?.device_groups?.[0]) {
      idleNode.device_groups[0].occupancy_blocks = [{
        started_at: nowSec - 1150,
        last_busy_at: nowSec - 140,
        ended_at: nowSec - 130,
        close_reason: "idle",
        occupants: [{ username: "x00806611", container_name: `la-${cliTaskId}-n0`, cards: [0, 1, 2, 3, 4, 5, 6, 7] }],
      }];
    }
    await route.fulfill({ response, json: payload });
  });
  await page.route("**/api/v1/tasks?*", (route) => route.fulfill({ json: { tasks: [cliTask], now: nowSec } }));
  await page.route(`**/api/v1/tasks/${cliTaskId}`, (route) => route.fulfill({ json: cliTask }));

  await page.goto("/#/pools");
  const cliBar = page.locator(".occupancy-history").filter({ hasText: `x00806611 · la-${cliTaskId}-n0 (8卡)` });
  await expect(cliBar).toBeVisible();
  await cliBar.click();

  const detail = page.locator("#timeline-detail");
  await expect(detail.getByRole("heading", { name: "k3-16p-hccl-bench" })).toBeVisible();
  await expect(detail).toContainText(cliTaskId);
  await expect(detail).toContainText("16 卡（2 节点 × 8 卡/节点）");
  await expect(detail).toContainText("192.0.2.10:10290, 192.0.2.11:10291");
  await expect(detail).toContainText("x00806611/k3-bench");
  await expect(detail).toContainText("ver-8e9d-16p");
  await expect(detail).toContainText(`/shared/results/${cliTaskId}`);
  await expect(detail).toContainText("rank 0: 0 · rank 1: 0");
  await expect(detail).toContainText("提交时间");
  await expect(detail).toContainText("2026-11-24 15:25:00");
  await expect(detail).toContainText("torchrun --nnodes=2 train.py");

  // Regression: on wide viewports, full-width commands footer must not prevent the 3 detail columns
  // from expanding across the panel (CSS Grid auto-fit + grid-column: 1 / -1 bug).
  await page.setViewportSize({ width: 1920, height: 1080 });
  const layout = await detail.evaluate((panel) => {
    const grid = panel.querySelector(".inline-detail-columns");
    const cols = [...grid.querySelectorAll(":scope > .task-detail-column")].map((el) => el.getBoundingClientRect());
    const footer = panel.querySelector(".inline-detail-footer")?.getBoundingClientRect() || null;
    const gridRect = grid.getBoundingClientRect();
    const style = getComputedStyle(grid);
    const contentWidth = gridRect.width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
    return { gridRect, contentWidth, cols, footer };
  });
  expect(layout.cols).toHaveLength(3);
  expect(layout.cols[0].width).toBeGreaterThan(500);
  expect(Math.abs(layout.cols[0].width - layout.cols[2].width)).toBeLessThan(4);
  expect(layout.cols[2].right - layout.cols[0].left).toBeGreaterThan(layout.contentWidth - 8);
  expect(layout.footer).not.toBeNull();
  expect(layout.footer.top).toBeGreaterThanOrEqual(layout.cols[0].bottom - 1);

  await detail.getByRole("button", { name: /在任务队列中查看/ }).click();
  await expect(page).toHaveURL(/#\/queue$/);
  await expect(page.locator(".cli-expanded-panel")).toContainText("ver-8e9d-16p");

  // Re-open on #/pools and log out: private-pool CLI detail must disappear immediately with no leaked host/commands.
  await page.goto("/#/pools");
  await page.locator(".occupancy-history").filter({ hasText: `x00806611 · la-${cliTaskId}-n0 (8卡)` }).click();
  await expect(page.locator("#timeline-detail")).toContainText("torchrun --nnodes=2 train.py");
  await page.getByRole("button", { name: "退出登录" }).click();
  await expect(page.locator("#timeline-detail")).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("torchrun --nnodes=2 train.py");
});

test("running CLI task without host NPU occupancy still renders as a LEASED bar on #/pools and opens CLI detail", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await loginAsSuper(page);
  const nowSec = Math.floor(Date.parse("2026-11-24T08:00:00Z") / 1000);
  const cliTaskId = "20261124-074500-z00894965-ccb4";
  const cliTask = {
    task_id: cliTaskId,
    version_id: "ver-ccb4-probe",
    user_id: "z00894965",
    task_name: "bf-probe",
    pool: "blue_pool",
    worker: "blue",
    status: "running",
    nnodes: 1,
    ngpus_per_node: 2,
    timeout_minute: 4,
    image_ref: "10.200.0.209:5000/test/torchtitan@sha256:" + "b".repeat(64),
    image_digest: "sha256:" + "b".repeat(64),
    gitea_repo: "z00894965/bf-probe-repo",
    git_ref: `refs/runs/${cliTaskId}`,
    git_commit: "187549b57fa81234567890abcdef1234567890ab",
    allocated_nodes: ["192.0.2.1:22"],
    exit_codes: {},
    result_dir: null,
    assets_group: null,
    stage_timings: { submit_ms: 49 },
    commands: { "0": "sleep 180" },
    env: {},
    queue_priority: 1,
    queue_pos: null,
    can_move_up: false,
    cancel_requested: false,
    can_start: false,
    created_at: nowSec - 900,
    updated_at: nowSec - 120,
    started_at: nowSec - 600,
    finished_at: null,
  };

  await page.route("**/api/v1/admin/timeline*", async (route) => {
    const response = await route.fetch();
    const payload = await response.json();
    const pool = payload.workers.find((w) => w.worker_id === "blue")?.pools.find((p) => p.pool_name === "blue_pool");
    const targetNode = pool?.nodes.find((n) => n.host_id === "192.0.2.1:22");
    const targetGroup = targetNode?.device_groups?.find((g) => g.devices.join(",") === "8,9");
    if (targetNode && targetGroup) {
      targetGroup.state = "LEASED";
      // Also attach a matching single-occupant occupancy block to verify it is deduplicated behind the CLI lease bar.
      targetGroup.occupancy_blocks = [{
        started_at: cliTask.started_at + 10,
        last_busy_at: nowSec - 10,
        ended_at: null,
        close_reason: null,
        occupants: [{ username: "z00894965", container_name: `la-${cliTaskId}-n0`, cards: [8, 9] }],
      }];
      targetGroup.solid_blocks = [{
        task_uid: `cli:${cliTaskId}`,
        start_at: cliTask.started_at,
        total_cards: 2,
        is_primary_row: true,
        group_count: 1,
      }];
      payload.cli_tasks = [{
        task_id: cliTaskId,
        task_name: cliTask.task_name,
        user_id: cliTask.user_id,
        gitea_repo: cliTask.gitea_repo,
        worker_id: "blue",
        pool: "blue_pool",
        status: "running",
        nnodes: 1,
        ngpus_per_node: 2,
        timeout_minute: 4,
        started_at: cliTask.started_at,
        finished_at: null,
        allocation: [{
          node_ref: targetNode.node_ref,
          display_host_id: targetNode.display_host_id,
          host_id: targetNode.host_id,
          devices: targetGroup.devices,
        }],
      }];
    }
    await route.fulfill({ response, json: payload });
  });
  await page.route("**/api/v1/tasks?*", (route) => route.fulfill({ json: { tasks: [cliTask], now: nowSec } }));
  await page.route(`**/api/v1/tasks/${cliTaskId}`, (route) => route.fulfill({ json: cliTask }));

  await page.goto("/#/pools");
  const targetLeaf = page.locator(".tree-leaf").filter({ hasText: "192.0.2.1:22 设备组 8–9" });
  await expect(targetLeaf.locator(".occupancy-leased")).toBeVisible();

  const cliLease = page.getByRole("button", { name: new RegExp(`CLI · bf-probe \\(${cliTaskId}\\) · 运行中`) });
  await expect(cliLease).toHaveCount(1);
  await expect(cliLease).toHaveClass(/lease-cli/);
  await expect(cliLease).toBeVisible();
  // Matching single-occupant occupancy bar must not render a duplicate button underneath the CLI lease bar.
  await expect(page.locator(".occupancy-history").filter({ hasText: `la-${cliTaskId}-n0` })).toHaveCount(0);

  // Zoom in until the 10-minute bar exits compact mode and verify visible CLI label text.
  const zoomIn = page.getByRole("button", { name: "W 放大" });
  for (let i = 0; i < 4; i += 1) await zoomIn.click();
  await expect(cliLease).toContainText("CLI");
  await expect(cliLease).toContainText("bf-probe");
  await expect(cliLease).toContainText("z00894965/bf-probe-repo");
  await cliLease.click();
  await expect(page.locator('[aria-pressed="true"]')).toHaveCount(1);

  const detail = page.locator("#timeline-detail");
  await expect(detail.getByRole("heading", { name: "bf-probe" })).toBeVisible();
  await expect(detail).toContainText(cliTaskId);
  await expect(detail).toContainText("z00894965/bf-probe-repo");
  await expect(detail).toContainText("192.0.2.1:22");
  await expect(detail).toContainText("sleep 180");
});

test("Pools sidebar shows resource notes uniformly across pools and supports drag-resizing without row drift", async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 1080 });
  await loginAsSuper(page);
  const setNote = async (pool, host_id, group, note) => {
    const res = await page.request.put("/api/v1/admin/cluster/note", { data: { pool, host_id, group, note } });
    expect(res.ok()).toBe(true);
  };
  const observeNote = "A5-Private 209组专属回归调试环境";
  const sharedNote = "A3共享池主线回归备注";
  try {
    await setNote("private_observe_blue", "192.0.2.10:10290", "0–7", observeNote);
    await page.goto("/#/pools");

    const sidebar = page.locator(".timeline-fixed");
    const scroll = page.locator(".timeline-scroll");
    const splitter = page.getByRole("separator", { name: "调整资源侧边栏宽度" });
    const observeLeaf = page.locator(".tree-leaf").filter({ hasText: "192.0.2.10:10290 设备组 0–7" });
    const standardLeaf = page.locator(".tree-leaf").filter({ hasText: "192.0.2.1:22 设备组 6–7" });

    // Only rows with notes render .resource-note, positioned between group name and (8P), fully visible by default.
    const observeNoteEl = observeLeaf.locator(".resource-note");
    await expect(observeNoteEl).toContainText(observeNote);
    await expect(observeNoteEl).toHaveAttribute("title", observeNote);
    await expect(standardLeaf.locator(".resource-note")).toHaveCount(0);
    await expect(splitter).toHaveAttribute("aria-valuemin", "180");
    await expect(splitter).toHaveAttribute("aria-valuenow", /\d+/);
    await expect(page.locator(".timeline-board")).toHaveCSS("overflow-x", "clip");

    const defaultMetrics = await observeLeaf.evaluate((leaf) => {
      const name = leaf.querySelector(".resource-group-name");
      const note = leaf.querySelector(".resource-note");
      const size = leaf.querySelector(".resource-group-size");
      const occ = leaf.querySelector(".resource-occupancy");
      const nb = name.getBoundingClientRect();
      const rb = note.getBoundingClientRect();
      const sb = size.getBoundingClientRect();
      const ob = occ.getBoundingClientRect();
      return {
        orderOk: nb.right <= rb.left + 1 && rb.right <= sb.left + 1 && sb.right <= ob.left + 1 && ob.right <= leaf.getBoundingClientRect().right + 1,
        nameUntruncated: name.scrollWidth <= name.clientWidth + 1,
        noteUntruncated: note.scrollWidth <= note.clientWidth + 1,
      };
    });
    expect(defaultMetrics).toEqual({ orderOk: true, nameUntruncated: true, noteUntruncated: true });

    const defaultSidebarWidth = (await sidebar.boundingBox()).width;
    const defaultScrollWidth = (await scroll.boundingBox()).width;

    // Drag splitter left to shrink sidebar and hide part of the note while keeping left/right rows aligned.
    const box = await splitter.boundingBox();
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width / 2 - 220, box.y + box.height / 2, { steps: 6 });
    await page.mouse.up();

    const shrunkSidebarWidth = (await sidebar.boundingBox()).width;
    const shrunkScrollWidth = (await scroll.boundingBox()).width;
    expect(shrunkSidebarWidth).toBeLessThan(defaultSidebarWidth - 150);
    expect(shrunkScrollWidth).toBeGreaterThan(defaultScrollWidth + 150);

    const shrunkState = await page.evaluate(() => {
      const axisHeight = document.querySelector(".axis-label").getBoundingClientRect().height;
      const resources = [...document.querySelectorAll(".resources .resource")];
      const lanes = [...document.querySelectorAll(".lanes .lane")];
      const maxDrift = Math.max(...resources.map((el, i) => {
        const rb = el.getBoundingClientRect();
        const lb = lanes[i].getBoundingClientRect();
        return Math.max(Math.abs(rb.top - lb.top), Math.abs(rb.height - lb.height));
      }));
      const note = [...document.querySelectorAll(".resource-note")][0];
      const leaf = note.closest(".tree-leaf");
      const size = leaf.querySelector(".resource-group-size").getBoundingClientRect();
      const occ = leaf.querySelector(".resource-occupancy").getBoundingClientRect();
      return {
        axisHeight,
        maxDrift,
        noteTruncated: note.scrollWidth > note.clientWidth,
        statusInsideLeaf: occ.left >= size.right && occ.right <= leaf.getBoundingClientRect().right + 1,
      };
    });
    expect(Math.abs(shrunkState.axisHeight - 61)).toBeLessThanOrEqual(1);
    expect(shrunkState.maxDrift).toBeLessThanOrEqual(1);
    expect(shrunkState.noteTruncated).toBe(true);
    expect(shrunkState.statusInsideLeaf).toBe(true);

    // Drag splitter right to widen again, test keyboard resize (ArrowLeft/Home/End), and double-click reset.
    const box2 = await splitter.boundingBox();
    await page.mouse.move(box2.x + box2.width / 2, box2.y + box2.height / 2);
    await page.mouse.down();
    await page.mouse.move(box2.x + box2.width / 2 + 120, box2.y + box2.height / 2, { steps: 5 });
    await page.mouse.up();
    expect((await sidebar.boundingBox()).width).toBeGreaterThan(shrunkSidebarWidth + 90);

    await splitter.press("Home");
    await expect(splitter).toHaveAttribute("aria-valuenow", "180");
    await splitter.press("ArrowRight");
    await expect(splitter).toHaveAttribute("aria-valuenow", "204");
    await splitter.press("End");
    expect(Math.abs((await sidebar.boundingBox()).width - defaultSidebarWidth)).toBeLessThanOrEqual(2);

    await splitter.press("Home");
    await splitter.dblclick();
    expect(Math.abs((await sidebar.boundingBox()).width - defaultSidebarWidth)).toBeLessThanOrEqual(2);
    expect(await observeNoteEl.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true);

    // Adding a note to another pool (isolated group 6–7) renders uniformly without pool-specific branching.
    await setNote("blue_pool", "192.0.2.1:22", "6–7", sharedNote);
    await page.reload();
    await expect(standardLeaf.locator(".resource-note")).toContainText(sharedNote);
    await expect(observeLeaf.locator(".resource-note")).toContainText(observeNote);
  } finally {
    await setNote("private_observe_blue", "192.0.2.10:10290", "0–7", "");
    await setNote("blue_pool", "192.0.2.1:22", "6–7", "");
  }
});

test("admin sets final CLI task timeout in #/queue and anonymous visitors can read queue task & change history without edit controls", async ({ page, browser }) => {
  const taskId = "20261229-160000-u009-to99";
  const digest = "sha256:" + "d".repeat(64);
  const submit = await page.request.post("/api/v1/tasks", {
    headers: {
      Authorization: "Bearer browser-fixture-worker-key-host",
      "X-Lite-User-Id": "u009",
    },
    data: {
      task_id: taskId,
      version_id: "a1b2c3d4e5f6",
      task_name: "admin-timeout-e2e",
      pool: "private_observe_blue",
      nnodes: 1,
      ngpus_per_node: 8,
      timeout_minute: 60,
      image_ref: `10.200.0.209:5000/u009/bench@${digest}`,
      image_digest: digest,
      gitea_repo: "u009/bench",
      git_ref: `refs/runs/${taskId}`,
      git_commit: "e".repeat(40),
      commands: { "0": "python3 bench.py --steps 100" },
      env: { global: { BENCH_MODE: "full" } },
    },
  });
  expect(submit.status()).toBe(201);

  try {
    // 1. Anonymous user opens #/queue: sees authenticated-pool CLI task & command, but NO timeout edit button.
    await page.goto("/#/queue");
    const row = page.getByRole("row", { name: `CLI 任务 ${taskId}`, exact: true });
    await expect(row).toBeVisible();
    await expect(row).toContainText("30 分钟");
    await expect(row.getByRole("button", { name: `设置任务 ${taskId} 超时时间` })).toHaveCount(0);

    await row.click();
    const expanded = page.locator(".cli-expanded-panel");
    await expect(expanded).toBeVisible();
    await expect(expanded).toContainText("python3 bench.py --steps 100");
    await expect(expanded.locator(".cli-timeout-history")).toContainText("暂无管理员修改记录");

    // 2. Admin signs in, sets final timeout to 240m via dialog, verifies badge & history timeline.
    await loginAsSuper(page);
    await page.reload();
    const adminRow = page.getByRole("row", { name: `CLI 任务 ${taskId}`, exact: true });
    await expect(adminRow).toBeVisible();
    await adminRow.getByRole("button", { name: `设置任务 ${taskId} 超时时间` }).click();

    const dialog = page.getByRole("dialog", { name: "设置任务最终超时" });
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: "4h (240m)" }).click();
    await dialog.getByRole("button", { name: "保存最终超时" }).click();
    await expect(dialog).toBeHidden();

    await expect(adminRow).toContainText("240 分钟");
    await expect(adminRow).toContainText("管理员");

    await adminRow.click();
    const adminHistory = page.locator(".cli-timeout-history");
    await expect(adminHistory).toBeVisible();
    await expect(adminHistory).toContainText("1 次修改");
    await expect(adminHistory).toContainText("super");
    await expect(adminHistory).toContainText("30 → 240 分钟");

    // 3. A fresh anonymous visitor sees the updated 240m timeout & history immediately
    // (server publicCache invalidated on write), has no edit button, and still cannot see private_observe_blue on #/cluster.
    const anonContext = await browser.newContext();
    try {
      const anonPage = await anonContext.newPage();
      await anonPage.goto("/#/queue");
      const anonRow = anonPage.getByRole("row", { name: `CLI 任务 ${taskId}`, exact: true });
      await expect(anonRow).toContainText("240 分钟");
      await expect(anonRow.getByRole("button", { name: `设置任务 ${taskId} 超时时间` })).toHaveCount(0);
      await anonRow.click();
      await expect(anonPage.locator(".cli-timeout-history")).toContainText("30 → 240 分钟");
      await expect(anonPage.locator(".cli-timeout-history")).toContainText("super");

      await anonPage.goto("/#/cluster");
      await expect(anonPage.locator("body")).not.toContainText("private_observe_blue");
    } finally {
      await anonContext.close();
    }
  } finally {
    await loginAsSuper(page);
    await page.request.post(`/api/v1/tasks/${taskId}/cancel`, { data: {} });
    await page.request.post("/api/v1/auth/logout");
  }
});
