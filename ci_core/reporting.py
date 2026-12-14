"""Identity-bound, byte-budgeted result outbox and metadata-only progress."""

import json
from itertools import islice

from ci_core.contract import CLI_PROVIDER, REPO, worker_zone
from ci_core.logs import clean, sanitized_lines, yellow_lines


def result_sha(run):
    if run.get("_ci_provider") == "gitcode" and run.get("_ci_execution_sha"):
        return run["_ci_execution_sha"]
    return run["head_sha"]


def marker(run, item):
    dispatch = f":{run['_ci_dispatch_id']}" if run.get("_ci_dispatch_id") else ""
    return f"Lite-CI-V3 {run['id']}:{run.get('run_attempt', 1)}{dispatch}:{item['case_id']}"


def report(
    run,
    item,
    plan_digest,
    status,
    rc,
    lines,
    cleanup_verified=True,
    *,
    cli_result=None,
    assets_group=None,
    allocation=None,
):
    result = dict(
        schema=3,
        repo=run.get("_ci_repo", REPO),
        workflow=run["path"].rsplit("/", 1)[-1],
        run_id=run["id"],
        attempt=run.get("run_attempt", 1),
        sha=result_sha(run),
        plan_digest=plan_digest,
        case_id=item["case_id"],
        test_id=item["test_id"],
        worker=item["worker"],
        target_pool=item["target_pool"],
        docker=item["docker"],
        resources=item["resources"],
        status=status,
        exit_code=rc,
        cleanup_verified=cleanup_verified,
        last_20_lines=[clean(x) for x in islice(sanitized_lines(lines), 20)],
    )
    if run.get("_ci_dispatch_id"):
        result["dispatch_id"] = run["_ci_dispatch_id"]
    if run.get("_ci_source"):
        result["native_source"] = run["_ci_source"]
    if item.get("kind") == "cli" or cli_result is not None:
        meta = cli_result if isinstance(cli_result, dict) else {}
        result["exit_codes"] = dict(meta.get("exit_codes") or {})
        if meta.get("result_dir") is not None:
            result["result_dir"] = meta["result_dir"]
        if meta.get("timings"):
            result["timings"] = dict(meta["timings"])
        if allocation:
            result["allocated_nodes"] = [a["host_id"] for a in allocation]
    if assets_group:
        result["assets_group"] = assets_group
    return result


def cli_result_payload(result, *, local_worker=None):
    from ci_core.control_tasks import REPORT_STATUS_MAP

    if local_worker is not None and result["worker"] != local_worker:
        raise ValueError("STATE_OWNER_MISMATCH")
    return {
        k: v
        for k, v in {
            "status": REPORT_STATUS_MAP[result["status"]],
            "allocated_nodes": list(result.get("allocated_nodes") or ()),
            "exit_codes": dict(result.get("exit_codes") or {}),
            "result_dir": result.get("result_dir"),
            "assets_group": result.get("assets_group"),
            "stage_timings": dict(result.get("timings") or {}),
            "finished_at": result.get("finished_at"),
        }.items()
        if v is not None
    }


def body_for(run, item, result, *, local_worker=None):
    result = {**result, "last_20_lines": list(result["last_20_lines"])}
    if local_worker is not None and result["worker"] != local_worker:
        raise ValueError("STATE_OWNER_MISMATCH")
    if local_worker is not None and worker_zone(local_worker) == "yellow":
        result["last_20_lines"] = yellow_lines(result["last_20_lines"])
        if "native_source" in result:
            from ci_core.contract import digest

            result["source_digest"] = digest(result.pop("native_source"))
    while True:
        body = (
            marker(run, item)
            + "\n"
            + json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        )
        request = json.dumps({"body": body}, separators=(",", ":"))
        if local_worker is not None and worker_zone(local_worker) == "yellow":
            # Yellow's final request-size policy must see the intact metadata first;
            # it removes optional diagnostics atomically or refuses the whole request.
            return body
        if len(body.encode()) <= 6100 and len(request.encode()) <= 7000:
            return body
        if result.get("diagnostics"):
            result["diagnostics"] = result["diagnostics"][:-1]
            result["inline_truncated"] = True
            continue
        if not result["last_20_lines"]:
            raise ValueError("metadata exceeds upload budget")
        result["last_20_lines"].pop()


def _post_cli(client, run, result, *, local_worker=None, verify_only=False):
    task_id = str(run["id"])
    if verify_only:
        if client.workflow_status(task_id).get("status") == "completed":
            return
        raise ValueError("UNCONFIRMED_MANUAL_RECOVERY")
    client.send_result(task_id, cli_result_payload(result, local_worker=local_worker))


def post(
    client,
    run,
    item,
    result,
    author,
    *,
    local_worker=None,
    cache=None,
    verify_only=False,
    retry=False,
):
    if run.get("_ci_provider") == CLI_PROVIDER:
        _post_cli(
            client, run, result, local_worker=local_worker, verify_only=verify_only
        )
        return
    body = body_for(run, item, result, local_worker=local_worker)
    prefix = marker(run, item) + "\n"
    cache = {} if cache is None else cache
    sha = result_sha(run)
    key = (id(client), sha)
    if key not in cache:
        cache[key] = client.commit_comments(
            sha,
            category="old_result_replay_lookup"
            if verify_only
            else ("terminal_retry_lookup" if retry else "terminal_replay_lookup"),
        )
    prior = [
        c
        for c in cache[key]
        if c.get("user", {}).get("login") == author
        and c.get("body", "").startswith(prefix)
    ]
    if prior:
        if any(c["body"] != body for c in prior):
            raise ValueError("conflicting existing result")
        return
    if verify_only:
        raise ValueError("UNCONFIRMED_MANUAL_RECOVERY")
    client.send_result(sha, body, category="terminal_retry" if retry else "terminal")


def progress_body(run, item, digest, phase):
    return "Lite-CI-PROGRESS " + json.dumps(
        dict(
            run_id=run["id"],
            attempt=run.get("run_attempt", 1),
            case_id=item["case_id"],
            worker=item["worker"],
            plan_digest=digest,
            phase=phase,
            **(
                {"dispatch_id": run["_ci_dispatch_id"]}
                if run.get("_ci_dispatch_id")
                else {}
            ),
        ),
        separators=(",", ":"),
    )


def progress(
    client, run, item, digest, phase, comment_id=None, *, retry=False, allocation=None
):
    if run.get("_ci_provider") == CLI_PROVIDER:
        nodes = [a["host_id"] for a in allocation] if allocation is not None else None
        client.send_progress(str(run["id"]), phase, allocation=nodes)
        return comment_id or f"cli:{run['id']}"
    body = progress_body(run, item, digest, phase)
    if comment_id:
        client.request("PATCH", f"/comments/{comment_id}", {"body": body})
        return comment_id
    return client.send_result(
        result_sha(run),
        body,
        category=(
            "ack_retry"
            if retry and phase == "QUEUED"
            else ("ack" if phase == "QUEUED" else "progress")
        ),
    )["id"]


def case_passed(log, test_id):
    if not log.is_file():
        return False
    events = [
        line
        for line in log.read_text(errors="replace").splitlines()
        if line.startswith("CASE_RESULT " + test_id + " ")
    ]
    return events == [f"CASE_RESULT {test_id} PASS 0"]
