"""Identity-bound, byte-budgeted result outbox and metadata-only progress."""

import json
from itertools import islice

from ci_core.contract import CLI_PROVIDER, REPO, worker_zone
from ci_core.logs import clean, sanitized_lines, yellow_lines


def allocated_node_labels(allocation) -> list[str]:
    if not allocation:
        return []
    labels = []
    for entry in allocation:
        if isinstance(entry, str) and entry:
            labels.append(entry)
        elif isinstance(entry, dict) and entry.get("host_id"):
            labels.append(str(entry["host_id"]))
    return labels


def summarize_assets_group(assets_groups):
    if not assets_groups:
        return None
    unique = sorted({str(v) for v in assets_groups.values() if v})
    if not unique:
        return None
    return unique[0] if len(unique) == 1 else "mixed"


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
    assets_groups=None,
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
    cli_meta = item.get("cli") if isinstance(item.get("cli"), dict) else None
    if item.get("kind") == "cli" or cli_result is not None:
        meta = cli_result if isinstance(cli_result, dict) else {}
        version_id = meta.get("version_id") or (cli_meta or {}).get("version_id")
        if version_id:
            result["version_id"] = version_id
        result["exit_codes"] = dict(meta.get("exit_codes") or {})
        if meta.get("result_dir") is not None:
            result["result_dir"] = meta["result_dir"]
        timings = dict(meta.get("timings") or {})
        if (
            "submit_ms" not in timings
            and cli_meta is not None
            and cli_meta.get("submit_ms") is not None
        ):
            timings["submit_ms"] = cli_meta["submit_ms"]
        if timings:
            result["timings"] = timings
        allocated = allocated_node_labels(
            allocation if allocation is not None else meta.get("allocated_nodes")
        )
        if allocated:
            result["allocated_nodes"] = allocated
    if assets_groups:
        clean_groups = {
            str(host): str(group) for host, group in assets_groups.items() if group
        }
        if clean_groups:
            result["assets_groups"] = clean_groups
            summary = summarize_assets_group(clean_groups)
            if summary:
                result["assets_group"] = summary
    return result


def cli_result_payload(run, item, result, *, local_worker=None, max_bytes=1350):
    if local_worker is not None and result["worker"] != local_worker:
        raise ValueError("STATE_OWNER_MISMATCH")
    cli_meta = item.get("cli") if isinstance(item.get("cli"), dict) else {}
    lines = list(result.get("last_20_lines") or [])
    if local_worker is not None and worker_zone(local_worker) == "yellow":
        lines = yellow_lines(lines)
    payload = {
        "task_id": str(run["id"]),
        "status": result["status"],
        "exit_code": result["exit_code"],
        "exit_codes": dict(result.get("exit_codes") or {}),
        "allocated_nodes": allocated_node_labels(result.get("allocated_nodes")),
        "result_dir": result.get("result_dir"),
        "version_id": result.get("version_id") or cli_meta.get("version_id"),
        "timings": dict(result.get("timings") or {}),
        "cleanup_verified": bool(result["cleanup_verified"]),
        "worker": result["worker"],
        "target_pool": result["target_pool"],
        "last_20_lines": lines,
    }
    if result.get("finished_at") is not None:
        payload["finished_at"] = result["finished_at"]
    if result.get("assets_group"):
        payload["assets_group"] = result["assets_group"]
    if result.get("assets_groups"):
        payload["assets_groups"] = dict(result["assets_groups"])
    while True:
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        if len(encoded) <= max_bytes:
            return payload
        if payload["last_20_lines"]:
            payload["last_20_lines"].pop()
            continue
        if "assets_groups" in payload:
            payload.pop("assets_groups", None)
            continue
        raise ValueError("CLI result metadata exceeds upload budget")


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


def _post_cli(
    client,
    run,
    item,
    result,
    *,
    local_worker=None,
    verify_only=False,
    retry=False,
):
    payload = cli_result_payload(run, item, result, local_worker=local_worker)
    task_id = str(run["id"])
    if verify_only:
        current = client.workflow_status(task_id)
        if current.get("status") == "completed":
            return
        raise ValueError("UNCONFIRMED_MANUAL_RECOVERY")
    client.send_result(
        task_id, payload, category="terminal_retry" if retry else "terminal"
    )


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
            client,
            run,
            item,
            result,
            local_worker=local_worker,
            verify_only=verify_only,
            retry=retry,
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
        if hasattr(client, "send_progress"):
            nodes = (
                allocated_node_labels(allocation) if allocation is not None else None
            )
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
