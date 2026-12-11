import assert from "node:assert/strict";
import {test} from "node:test";
import {
  canCancelCliTask,
  canMoveUpCliTask,
  cliStatusLabel,
  cliStatusTone,
  cliTaskShape,
  filterCliTasks,
  formatAllocatedNodes,
  sortCliTasks,
} from "../src/cli-tasks.js";

test("CLI task queue ordering matches backend priority and keeps active tasks ahead of history", () => {
  const unordered = [
    {task_id: "t-done-old", status: "passed", queue_priority: 1, created_at: 100, finished_at: 200},
    {task_id: "t-q2", status: "queued", queue_priority: 5, queue_pos: 2, can_move_up: true, created_at: 110},
    {task_id: "t-run", status: "running", queue_priority: 2, created_at: 105, started_at: 120},
    {task_id: "t-q1", status: "queued", queue_priority: 3, queue_pos: 1, can_move_up: false, created_at: 115},
    {task_id: "t-done-new", status: "cancelled", queue_priority: 4, created_at: 112, finished_at: 250},
  ];
  const sorted = sortCliTasks(unordered);
  assert.deepEqual(sorted.map(t => t.task_id), ["t-run", "t-q1", "t-q2", "t-done-new", "t-done-old"]);
  assert.equal(canMoveUpCliTask(sorted[1]), false);
  assert.equal(canMoveUpCliTask(sorted[2]), true);
  assert.equal(canMoveUpCliTask(sorted[0]), false);
  assert.equal(canCancelCliTask(sorted[0]), true);
  assert.equal(canCancelCliTask(sorted[1]), true);
  assert.equal(canCancelCliTask(sorted[3]), false);
});

test("CLI task formatting and filtering handle pool, user, status, shape, and node allocation", () => {
  const tasks = [
    {
      task_id: "20261211-093015-a00888888",
      user_id: "a00888888",
      task_name: "base-accuracy",
      pool: "a5_400g_blue",
      status: "running",
      nnodes: 2,
      ngpus_per_node: 8,
      allocated_nodes: ["server5", "server9"],
    },
    {
      task_id: "20261211-094420-b00777777",
      user_id: "b00777777",
      task_name: "ep-tune",
      pool: "a5_400g_blue",
      status: "queued",
      nnodes: 4,
      ngpus_per_node: 8,
      allocated_nodes: [],
    },
    {
      task_id: "20261211-090000-a00888888",
      user_id: "a00888888",
      task_name: "old-run",
      pool: "other_pool",
      status: "timed_out",
      nnodes: 1,
      ngpus_per_node: 4,
      allocated_nodes: [{host_id: "server1", devices: [0, 1, 2, 3]}],
    },
  ];
  assert.equal(cliTaskShape(tasks[0]), "2x8");
  assert.equal(formatAllocatedNodes(tasks[0].allocated_nodes), "server5, server9");
  assert.equal(formatAllocatedNodes(tasks[1].allocated_nodes), "—");
  assert.equal(formatAllocatedNodes(tasks[2].allocated_nodes), "server1(0,1,2,3)");
  assert.equal(cliStatusLabel("timed_out"), "超时");
  assert.equal(cliStatusTone("timed_out"), "red");
  assert.equal(cliStatusLabel("cancelling"), "取消中");
  assert.equal(cliStatusTone("cancelling"), "amber");

  assert.deepEqual(filterCliTasks(tasks, {pool: "a5_400g_blue", user: "a008"}).map(t => t.task_id), ["20261211-093015-a00888888"]);
  assert.deepEqual(filterCliTasks(tasks, {status: "active"}).map(t => t.task_id), [
    "20261211-093015-a00888888",
    "20261211-094420-b00777777",
  ]);
  assert.deepEqual(filterCliTasks(tasks, {status: "finished"}).map(t => t.task_id), ["20261211-090000-a00888888"]);
});
