import {body, optionalBody, type Router} from "../router";
import {
  cancelCliTask,
  getCliTask,
  listCliTasks,
  moveCliTaskUp,
  reportWorkerCliTask,
  resubmitCliTask,
  submitCliTask,
} from "../services/tasks";

const TASK_BODY_LIMIT = 64 * 1024;

export function taskRoutes(router: Router) {
  // Public & admin queue reads for the web UI
  router.add("GET", "/api/v1/public/tasks", async context =>
    Response.json(await listCliTasks(context, {publicView: true})));
  router.add("GET", "/api/v1/admin/tasks", async context =>
    Response.json(await listCliTasks(context)));
  router.add("POST", "/api/v1/admin/tasks/:id/move-up", async context =>
    Response.json(await moveCliTaskUp(context, context.params.id)));
  router.add("POST", "/api/v1/admin/tasks/:id/cancel", async context =>
    Response.json(await cancelCliTask(context, context.params.id, await optionalBody(context, TASK_BODY_LIMIT))));

  // Agent / CLI / admin task API
  router.add("POST", "/api/v1/tasks", async context => {
    const result = await submitCliTask(context, await body(context, TASK_BODY_LIMIT));
    return Response.json(result.task, {status: result.created ? 201 : 200});
  });
  router.add("GET", "/api/v1/tasks", async context =>
    Response.json(await listCliTasks(context)));
  router.add("GET", "/api/v1/tasks/:id", async context =>
    Response.json(await getCliTask(context, context.params.id)));
  router.add("POST", "/api/v1/tasks/:id/cancel", async context =>
    Response.json(await cancelCliTask(context, context.params.id, await optionalBody(context, TASK_BODY_LIMIT))));
  router.add("POST", "/api/v1/tasks/:id/resubmit", async context => {
    const result = await resubmitCliTask(context, context.params.id, await optionalBody(context, TASK_BODY_LIMIT));
    return Response.json(
      {...result.task, source_task_id: result.source_task_id},
      {status: result.created ? 201 : 200},
    );
  });
  router.add("POST", "/api/v1/tasks/:id/move-up", async context =>
    Response.json(await moveCliTaskUp(context, context.params.id)));

  // Worker-facing endpoints for ControlCenterTaskClient polling & reporting
  router.add("GET", "/api/v1/worker/tasks", async context =>
    Response.json(await listCliTasks(context, {defaultStatus: "active"})));
  router.add("GET", "/api/v1/worker/tasks/:id", async context =>
    Response.json(await getCliTask(context, context.params.id)));
  router.add("POST", "/api/v1/worker/tasks/:id/report", async context =>
    Response.json(await reportWorkerCliTask(context, context.params.id, await body(context, TASK_BODY_LIMIT))));
}
