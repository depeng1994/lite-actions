"""Host retire / revive: the standard decommission actions run over SSH.

A DRAIN publish (the first half of the website "排空删除" button) enqueues a
RETIRE_HOST command for the pool owner. The zone worker executes the same three
steps an operator would run by hand before a machine leaves the pool:

  retire
    1. Root Workspace 自动拉起: docker update --restart=no root-workspace
    2. Qrun Only / NPU Collector 自动拉起: systemctl disable --now npu-collector.service
       并把 /var/log/npu-collector/qrun-only.json 置 false
    3. docker stop root-workspace

  revive
    反向恢复: systemctl enable --now、docker update --restart=unless-stopped、
    docker start root-workspace，用于「排空后恢复调度」。

The remote script is idempotent and reports every step as a LITE_STEP line
(name, exit code, optional extra word), so a missing container or unit is
reported as skipped instead of failing the whole command. Only the compact
per-host verdict travels back to the control center
({"h": host_id, "st": "APPLIED"|"FAILED", "err": ...}), keeping the upload
packet small.
"""

from ci_core import transport

CONTAINER = "root-workspace"
COLLECTOR = "npu-collector.service"
QRUN_STATE = "/var/log/npu-collector/qrun-only.json"

_PROBE = """set +e
CONTAINER={container}
COLLECTOR={collector}
QRUN_STATE={state}
has_container=0
if command -v docker >/dev/null 2>&1 && docker inspect "$CONTAINER" >/dev/null 2>&1; then
  has_container=1
fi
"""

_RETIRE = """\
# 1) Root Workspace 自动拉起（docker restart policy）
if [ "$has_container" = "1" ]; then
  docker update --restart=no "$CONTAINER" >/dev/null 2>&1
  echo "LITE_STEP autostart_root_workspace $?"
else
  echo "LITE_STEP autostart_root_workspace 0 skipped"
fi
# 2) Qrun Only / NPU Collector 自动拉起
if systemctl list-unit-files 2>/dev/null | grep -q "^$COLLECTOR"; then
  systemctl disable --now "$COLLECTOR" >/dev/null 2>&1
  echo "LITE_STEP autostart_npu_collector $?"
else
  echo "LITE_STEP autostart_npu_collector 0 skipped"
fi
if [ -f "$QRUN_STATE" ]; then
  printf '{"qrun_only": false, "updated_at": %s}' "$(date +%s)" > "$QRUN_STATE" 2>/dev/null
  echo "LITE_STEP qrun_only_off $?"
else
  echo "LITE_STEP qrun_only_off 0 skipped"
fi
# 3) 停容器
if [ "$has_container" = "1" ]; then
  docker stop --time 30 "$CONTAINER" >/dev/null 2>&1
  rc=$?
  state=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null)
  echo "LITE_STEP stop_root_workspace $rc $state"
else
  echo "LITE_STEP stop_root_workspace 0 skipped"
fi
"""

_REVIVE = """\
if systemctl list-unit-files 2>/dev/null | grep -q "^$COLLECTOR"; then
  systemctl enable --now "$COLLECTOR" >/dev/null 2>&1
  echo "LITE_STEP autostart_npu_collector $?"
else
  echo "LITE_STEP autostart_npu_collector 0 skipped"
fi
if [ -f "$QRUN_STATE" ]; then
  printf '{"qrun_only": true, "updated_at": %s}' "$(date +%s)" > "$QRUN_STATE" 2>/dev/null
  echo "LITE_STEP qrun_only_on $?"
else
  echo "LITE_STEP qrun_only_on 0 skipped"
fi
if [ "$has_container" = "1" ]; then
  docker update --restart=unless-stopped "$CONTAINER" >/dev/null 2>&1
  echo "LITE_STEP autostart_root_workspace $?"
  docker start "$CONTAINER" >/dev/null 2>&1
  rc=$?
  state=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null)
  echo "LITE_STEP start_root_workspace $rc $state"
else
  echo "LITE_STEP start_root_workspace 0 skipped"
fi
"""


def script(action: str) -> str:
    """Return the remote shell script for "retire" or "revive"."""

    if action not in ("retire", "revive"):
        raise ValueError("unsupported host action")
    probe = _PROBE.format(container=CONTAINER, collector=COLLECTOR, state=QRUN_STATE)
    return probe + (_RETIRE if action == "retire" else _REVIVE)


def parse_steps(output):
    """Parse LITE_STEP lines: name, exit code and an optional verdict word."""

    steps = []
    for line in (output or "").splitlines():
        parts = line.strip().split()
        if len(parts) < 3 or parts[0] != "LITE_STEP":
            continue
        try:
            code = int(parts[2])
        except ValueError:
            code = 1
        steps.append(
            {"step": parts[1], "rc": code, "detail": parts[3] if len(parts) > 3 else ""}
        )
    return steps


def execute(action, hosts, *, runner=None, timeout=180):
    """Run the action for every host entry ({"host_id", "ssh"})."""

    run = runner or transport.run
    rows = []
    for entry in hosts or []:
        host_id = str((entry or {}).get("host_id") or "").strip()
        if not host_id:
            continue
        ssh = str((entry or {}).get("ssh") or host_id).strip()
        rows.append(_run_one(ssh, host_id, action, run, timeout))
    status = (
        "APPLIED" if rows and all(row["st"] == "APPLIED" for row in rows) else "FAILED"
    )
    return {"st": status, "hosts": rows}


def _run_one(ssh, host_id, action, run, timeout):
    try:
        proc = run(ssh, script(action), timeout=timeout, check=False)
    except Exception as exc:  # SSH 失败按主机粒度回报，不影响同批其他主机
        return {"h": host_id, "st": "FAILED", "err": type(exc).__name__}
    steps = parse_steps(getattr(proc, "stdout", "") or "")
    failed = [step for step in steps if step["rc"]]
    if getattr(proc, "returncode", 0) != 0 or not steps or failed:
        detail = failed[0]["step"] if failed else "NO_STEPS"
        return {"h": host_id, "st": "FAILED", "err": str(detail)[:60]}
    return {"h": host_id, "st": "APPLIED"}
