import {body, type Router} from "../router";
import {
  cancelCliTask,
  getCliTask,
  getCliTaskTimings,
  listCliTasks,
  moveCliTaskUp,
  reportWorkerCliTask,
  resubmitCliTask,
  setCliTaskTimeout,
  submitCliTask,
} from "../services/tasks";

const TASK_BODY_LIMIT = 64 * 1024;

export function taskRoutes(router: Router) {
  router.add("GET", "/api/v1/public/tasks", async context =>
    Response.json(await listCliTasks(context, {publicView: true})));
  router.add("GET", "/api/v1/public/cli-tasks/:id", async context =>
    Response.json(await getCliTask(context, context.params.id, {publicView: true})));
  router.add("GET", "/api/v1/public/task-timings", async context =>
    Response.json(await getCliTaskTimings(context)));
  router.add("POST", "/api/v1/admin/tasks/:id/move-up", async context =>
    Response.json(await moveCliTaskUp(context, context.params.id)));
  router.add("POST", "/api/v1/admin/tasks/:id/timeout", async context =>
    Response.json(await setCliTaskTimeout(context, context.params.id, await body(context))));

  router.add("POST", "/api/v1/tasks", async context => {
    const result = await submitCliTask(context, await body(context, TASK_BODY_LIMIT));
    return Response.json(result.task, {status: result.created ? 201 : 200});
  });
  router.add("GET", "/api/v1/tasks", async context =>
    Response.json(await listCliTasks(context)));
  router.add("GET", "/api/v1/tasks/:id", async context =>
    Response.json(await getCliTask(context, context.params.id)));
  router.add("POST", "/api/v1/tasks/:id/cancel", async context =>
    Response.json(await cancelCliTask(context, context.params.id)));
  router.add("POST", "/api/v1/tasks/:id/resubmit", async context => {
    const result = await resubmitCliTask(context, context.params.id, await body(context, TASK_BODY_LIMIT));
    return Response.json(
      {...result.task, source_task_id: result.source_task_id},
      {status: result.created ? 201 : 200},
    );
  });

  router.add("GET", "/api/v1/worker/tasks", async context =>
    Response.json(await listCliTasks(context, {defaultStatus: "active"})));
  router.add("GET", "/api/v1/worker/tasks/:id", async context =>
    Response.json(await getCliTask(context, context.params.id)));
  router.add("POST", "/api/v1/worker/tasks/:id/report", async context =>
    Response.json(await reportWorkerCliTask(context, context.params.id, await body(context))));
}
