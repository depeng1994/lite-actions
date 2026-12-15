"""Discover complete, verified resource allocations for the scheduler."""

from ipaddress import ip_address
from itertools import combinations, islice, product

from ci_core.config import node_scheduling_mode
from ci_core.resources import resource_keys


def _distinct_node_ips(nodes):
    try:
        addresses = {
            ip_address(n["node_ip"]) for n in nodes if isinstance(n.get("node_ip"), str)
        }
    except ValueError:
        return False
    return len(addresses) == len(nodes)


def _eligible_groups(
    pool: dict,
    nodes: int,
    ngpu: int,
    *,
    include_paused: bool = False,
    exclude_resources=(),
) -> list[dict] | None:
    if pool.get("observe_only"):
        return None
    if not pool.get("enabled", True) and not include_paused:
        return None
    if pool.get("paused") and not include_paused:
        return None
    excluded = set(exclude_resources)
    ordered_hosts = sorted(
        pool["nodes"], key=lambda node: (node.get("priority", 0), node["host_id"])
    )
    eligible = []
    for host in ordered_hosts:
        if host.get("probe_unavailable"):
            continue
        if not include_paused and node_scheduling_mode(pool, host) != "lite-actions":
            continue
        if host.get("paused") and not include_paused:
            continue
        for group in host.get("allocation_groups", []):
            if group.get("probe_unavailable"):
                continue
            if group.get("paused") and not include_paused:
                continue
            devices = group["devices"]
            if group.get("verified") and len(devices) == ngpu:
                entry = {"host_id": host["host_id"], "devices": list(devices)}
                if excluded and excluded.intersection(resource_keys([entry])):
                    continue
                eligible.append(entry)
    if nodes == 1 and not eligible:
        for host in ordered_hosts:
            if host.get("probe_unavailable"):
                continue
            if (
                not include_paused
                and node_scheduling_mode(pool, host) != "lite-actions"
            ):
                continue
            if host.get("paused") and not include_paused:
                continue
            groups = host.get("allocation_groups", [])
            if len(groups) < 2 or not all(
                group.get("verified")
                and not group.get("probe_unavailable")
                and (not group.get("paused") or include_paused)
                for group in groups
            ):
                continue
            combined = sorted({d for g in groups for d in g["devices"]})
            if len(combined) == ngpu and combined == sorted(host.get("device_ids", [])):
                entry = {"host_id": host["host_id"], "devices": combined}
                if excluded and excluded.intersection(resource_keys([entry])):
                    continue
                eligible.append(entry)
    return eligible


def _iter_open_multinode(eligible: list[dict], hosts: dict, nodes: int):
    by_host: dict[str, list[dict]] = {}
    for group in eligible:
        by_host.setdefault(group["host_id"], []).append(group)
    host_entries = []
    for host_id, groups in by_host.items():
        raw_ip = hosts[host_id].get("node_ip")
        if not isinstance(raw_ip, str):
            continue
        try:
            parsed_ip = ip_address(raw_ip)
        except ValueError:
            continue
        host_entries.append((parsed_ip, groups))
    for combo in combinations(host_entries, nodes):
        if len({ip for ip, _ in combo}) != nodes:
            continue
        for bundle in product(*(groups for _, groups in combo)):
            yield [
                {"host_id": g["host_id"], "devices": list(g["devices"])} for g in bundle
            ]


def candidates(
    case: dict,
    pools: dict,
    *,
    include_paused: bool = False,
    exclude_resources=(),
    limit: int | None = None,
) -> list[list[dict]]:
    spec = case["resources"]
    nodes, ngpu = spec["nodes"], spec["devices_per_node"]
    if nodes < 1 or ngpu < 1:
        raise ValueError("invalid requested topology")
    pool = pools[case["pool"]]
    eligible = _eligible_groups(
        pool,
        nodes,
        ngpu,
        include_paused=include_paused,
        exclude_resources=exclude_resources,
    )
    if eligible is None:
        return []
    if nodes == 1:
        # Round-robin verified groups across hosts before taking a second
        # group on one host. This works even when two workers allocate at the
        # same instant, before either has persisted its state record.
        group_index: dict[str, int] = {}
        spread = []
        for group in eligible:
            host = group["host_id"]
            ordinal = group_index.get(host, 0)
            group_index[host] = ordinal + 1
            spread.append((ordinal, group))
        ordered = [[group] for _, group in sorted(spread, key=lambda pair: pair[0])]
        return ordered[:limit] if limit is not None else ordered
    # Explicit verified_multinode_allocations acts as an optional allowlist
    # (used by heterogeneous pools like A3). When empty/omitted, any combination
    # of distinct eligible hosts with distinct node_ips is allowed.
    known = list(pool.get("verified_multinode_allocations", []))
    hosts = {host["host_id"]: host for host in pool["nodes"]}
    if not known:
        return list(islice(_iter_open_multinode(eligible, hosts, nodes), limit))
    allowed_groups = {(g["host_id"], tuple(g["devices"])) for g in eligible}
    result = []
    for bundle in known:
        if (
            len(bundle) == nodes
            and len({g["host_id"] for g in bundle}) == nodes
            and all(
                len(g["devices"]) == ngpu
                and (g["host_id"], tuple(g["devices"])) in allowed_groups
                for g in bundle
            )
        ):
            # Check only the hosts used together; independent pools and
            # single-node allocations may legitimately reuse an address.
            if not _distinct_node_ips([hosts[g["host_id"]] for g in bundle]):
                continue
            result.append(
                [
                    {"host_id": g["host_id"], "devices": list(g["devices"])}
                    for g in bundle
                ]
            )
            if limit is not None and len(result) >= limit:
                break
    return result


def validate_allocation(
    case: dict, pools: dict, allocation: list[dict], *, include_paused: bool = False
) -> None:
    expected = resource_keys(allocation)
    if not expected:
        raise ValueError("allocation outside verified topology or pool")
    spec = case["resources"]
    nodes, ngpu = spec["nodes"], spec["devices_per_node"]
    if nodes < 1 or ngpu < 1:
        raise ValueError("invalid requested topology")
    pool = pools[case["pool"]]
    known = list(pool.get("verified_multinode_allocations", []))
    if nodes == 1 or known:
        if not any(
            resource_keys(item) == expected
            for item in candidates(case, pools, include_paused=include_paused)
        ):
            raise ValueError("allocation outside verified topology or pool")
        return
    eligible = _eligible_groups(pool, nodes, ngpu, include_paused=include_paused)
    if not eligible:
        raise ValueError("allocation outside verified topology or pool")
    hosts = {host["host_id"]: host for host in pool["nodes"]}
    allowed_group_keys = {resource_keys([g]) for g in eligible}
    if (
        len(allocation) != nodes
        or len({g["host_id"] for g in allocation}) != nodes
        or not all(
            len(g["devices"]) == ngpu and resource_keys([g]) in allowed_group_keys
            for g in allocation
        )
        or not _distinct_node_ips([hosts[g["host_id"]] for g in allocation])
    ):
        raise ValueError("allocation outside verified topology or pool")
