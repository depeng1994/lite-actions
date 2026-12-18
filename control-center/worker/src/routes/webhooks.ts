import type {Router} from "../router";
import {handleGitHubWebhook} from "../services/githubWebhook";

export function webhookRoutes(router: Router) {
  router.add("POST", "/api/v1/webhooks/github", async context => {
    const result = await handleGitHubWebhook(context);
    return Response.json(result, {status: result.dispatched ? 202 : 200});
  });
}
