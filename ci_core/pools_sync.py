"""Validate published Pools and calculate removals before a scheduler switch."""

import copy
import hashlib
import json

from ci_core import transport
from ci_core.config import checked_pools, node_scheduling_mode, resolve_stage_root
from ci_core.resources import resource_keys

# 排空即标准下线（停 NPU Collector / Qrun Only 与 Root Workspace 自动拉起并停容器），恢复调度时反向拉起。
HOST_ACTIONS = {
    "DRAIN": "systemctl disable --now npu-collector 2>/dev/null;"
    " docker inspect root-workspace >/dev/null 2>&1 || exit 0;"
    " docker update --restart=no root-workspace && docker stop root-workspace",
    "RESUME": "systemctl enable --now npu-collector 2>/dev/null;"
    " docker inspect root-workspace >/dev/null 2>&1 || exit 0;"
    " docker update --restart=unless-stopped root-workspace"
    " && docker start root-workspace",
}


def removed_groups(worker, old, new):
    def groups(pools):
        return {
            (name, node["host_id"], tuple(sorted(group["devices"])))
            for name, pool in pools.items()
            if pool["owner"] == worker
            for node in pool["nodes"]
            for group in node.get("allocation_groups", [])
        }

    return groups(old) - groups(new)


def verify(worker, workers, old, envelope, command):
    revision = command["revision"]
    if (
        type(revision) is not int
        or envelope["revision"] != revision
        or envelope["sha256"] != command["sha256"]
    ):
        raise ValueError("POOL_REVISION_MISMATCH")
    doc = {
        "revision": revision,
        "sha256": envelope["sha256"],
        "pools": envelope["config"],
    }
    if "config_json" in envelope:
        doc["config_json"] = envelope["config_json"]
    new = checked_pools(doc, workers)
    local = {
        node["host_id"]: (pool, node)
        for pool in old.values()
        if pool["owner"] == worker
        for node in pool["nodes"]
    }
    failed = False
    unavailable = []

    def reason(error):
        value = str(error).strip().replace("\n", " ")
        return (value or type(error).__name__)[:200]

    def mark_unavailable(node, failure_reason):
        unavailable.append({"host_id": node["host_id"], "reason": failure_reason})
        node.pop("probe_stage_root", None)
        node["paused"] = True
        node["probe_paused"] = True
        node["probe_unavailable"] = True
        node["probe_status"] = "unavailable"
        node["probe_reason"] = failure_reason
        for group in node.get("allocation_groups", []):
            group["paused"] = True
            group["probe_paused"] = True
            group["probe_unavailable"] = True
            group["verified"] = False
            group["probe_reason"] = failure_reason

    def clear_probe_marker(node):
        if node.pop("probe_paused", False):
            node.pop("paused", None)
        node.pop("probe_unavailable", None)
        node.pop("probe_status", None)
        node.pop("probe_reason", None)
        for group in node.get("allocation_groups", []):
            if group.pop("probe_paused", False):
                group.pop("paused", None)
            group.pop("probe_unavailable", None)
            group.pop("probe_reason", None)

    for pool in new.values():
        if pool["owner"] != worker or pool.get("observe_only"):
            continue
        for node in pool["nodes"]:
            fingerprint = node.get("machine_fingerprint")
            host = node["host_id"]
            former_pool, former = local.get(host, ({}, {}))
            stage_root = resolve_stage_root(pool, node)
            environments = node.get("environments", {})
            if node_scheduling_mode(pool, node) != "lite-actions":
                if former.get("probe_unavailable"):
                    mark_unavailable(
                        node,
                        former.get("probe_reason", "previous probe failed"),
                    )
                continue
            binding_fields = (
                "ssh",
                "host_ssh",
                "node_ip",
                "device_ids",
                "environments",
                "machine_fingerprint",
            )
            stage_root_unverified = bool(environments) and (
                former.get("probe_stage_root") != stage_root
            )
            entering_lite_actions = (
                bool(former)
                and node_scheduling_mode(former_pool, former) != "lite-actions"
            )
            changed = (
                entering_lite_actions
                or stage_root_unverified
                or any(node.get(field) != former.get(field) for field in binding_fields)
            )
            if not changed:
                if "probe_stage_root" in former:
                    node["probe_stage_root"] = former["probe_stage_root"]
                if former.get("probe_unavailable"):
                    mark_unavailable(
                        node,
                        former.get("probe_reason", "previous probe failed"),
                    )
                continue
            try:
                from scripts.preflight import probe_machine, probe_node

                if not fingerprint:
                    raise ValueError("MACHINE_FINGERPRINT_REQUIRED")
                if environments:
                    for environment in environments:
                        probe_node(node, environment, stage_root=stage_root)
                else:
                    probe_machine(node)
                clear_probe_marker(node)
                if environments:
                    node["probe_stage_root"] = stage_root
            except Exception as error:
                failed = True
                mark_unavailable(node, reason(error))

    published_json = doc.get("config_json")
    if published_json is None:
        published_json = json.dumps(
            doc["pools"], ensure_ascii=False, separators=(",", ":")
        )
    effective_json = json.dumps(new, ensure_ascii=False, separators=(",", ":"))
    if failed or effective_json != published_json:
        doc = copy.deepcopy(doc)
        doc["source_sha256"] = doc["sha256"]
        doc["pools"] = new
        doc["config_json"] = effective_json
        doc["sha256"] = hashlib.sha256(effective_json.encode()).hexdigest()
    if unavailable:
        doc["unavailable_nodes"] = unavailable
    action = HOST_ACTIONS.get(command.get("drain_action"))
    if action and command.get("drain_target"):
        owner, scope, pool, host, _ = json.loads(command["drain_target"])
        for node in (
            new[pool]["nodes"] if owner == worker and scope != "device_group" else []
        ):
            if host in (None, node["host_id"]):
                try:
                    transport.run(
                        node.get("host_ssh") or node["ssh"], action, timeout=120
                    )
                except Exception as error:
                    # 排空失败则不回 APPLIED，沿用 RESOURCE_NOT_DRAINED 门禁阻止删除；恢复为尽力而为。
                    if command["drain_action"] == "DRAIN":
                        raise ValueError(
                            f"HOST_ACTION_FAILED: {node['host_id']}: {reason(error)}"
                        )
    return doc


def affected_resources(groups):
    return set(
        resource_keys(
            [{"host_id": host, "devices": list(ids)} for _, host, ids in groups]
        )
    )
