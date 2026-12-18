"""Discover complete, verified resource allocations for the scheduler."""

from collections.abc import Iterable
from dataclasses import dataclass
from ipaddress import ip_address
from itertools import combinations, groupby, islice, product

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
    active_hosts = [
        host
        for host in sorted(
            pool["nodes"], key=lambda node: (node.get("priority", 0), node["host_id"])
        )
        if not host.get("probe_unavailable")
        and (include_paused or node_scheduling_mode(pool, host) == "lite-actions")
        and (include_paused or not host.get("paused"))
    ]
    eligible = []
    for host in active_hosts:
        host_id = host["host_id"]
        for group in host.get("allocation_groups", []):
            if group.get("probe_unavailable"):
                continue
            if group.get("paused") and not include_paused:
                continue
            devices = group["devices"]
            if group.get("verified") and len(devices) == ngpu:
                if excluded and any((host_id, d) in excluded for d in devices):
                    continue
                eligible.append({"host_id": host_id, "devices": list(devices)})
    if nodes == 1 and not eligible:
        for host in active_hosts:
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
                host_id = host["host_id"]
                if excluded and any((host_id, d) in excluded for d in combined):
                    continue
                eligible.append({"host_id": host_id, "devices": combined})
    return eligible


def _open_multinode_buckets(eligible: list[dict], hosts: dict) -> list[list[dict]]:
    # Group directly by parsed node_ip: since each host_id has one node_ip,
    # picking `nodes` distinct buckets guarantees both distinct host_id and
    # distinct node_ip without spinning through duplicate-IP combinations.
    by_ip: dict[object, list[dict]] = {}
    for group in eligible:
        raw_ip = hosts[group["host_id"]].get("node_ip")
        if not isinstance(raw_ip, str):
            continue
        try:
            parsed_ip = ip_address(raw_ip)
        except ValueError:
            continue
        by_ip.setdefault(parsed_ip, []).append(group)
    return list(by_ip.values())


def _iter_open_multinode(eligible: list[dict], hosts: dict, nodes: int):
    buckets = _open_multinode_buckets(eligible, hosts)
    count = len(buckets)
    if count < nodes:
        return
    # Yield disjoint slices first (e.g. [0..7], [8..15] on a 16-node pool), then
    # cyclic rotated windows so bounded callers (claim, queue_telemetry) cover
    # every host without prefix-locking even when count is not a multiple of nodes.
    seen: set[tuple[int, ...]] = set()
    seeds: list[tuple[int, ...]] = []
    for start in range(0, count - nodes + 1, nodes):
        idxs = tuple(range(start, start + nodes))
        seen.add(idxs)
        seeds.append(idxs)
    for start in range(1, count):
        idxs = tuple(sorted((start + offset) % count for offset in range(nodes)))
        if idxs not in seen:
            seen.add(idxs)
            seeds.append(idxs)
    for idxs in seeds:
        for bundle in product(*(buckets[i] for i in idxs)):
            yield [
                {"host_id": g["host_id"], "devices": list(g["devices"])} for g in bundle
            ]
    for idxs in combinations(range(count), nodes):
        if idxs in seen:
            continue
        for bundle in product(*(buckets[i] for i in idxs)):
            yield [
                {"host_id": g["host_id"], "devices": list(g["devices"])} for g in bundle
            ]


def _host_device_ids(host: dict) -> list[int]:
    return host.get("device_ids") or [
        d for g in host.get("allocation_groups", []) for d in g.get("devices", [])
    ]


def busy_resources_for_pool(
    pool: dict,
    active_allocations: Iterable[list[dict]],
    *,
    extra_busy: Iterable[tuple[str, int]] = (),
) -> set[tuple[str, int]]:
    """Return all (host_id, device_id) keys unavailable due to leases or host budget."""
    busy = set(extra_busy)
    host_jobs: dict[str, int] = {}
    for alloc in active_allocations:
        if not alloc:
            continue
        seen_hosts = set()
        for entry in alloc:
            host_id = entry["host_id"]
            seen_hosts.add(host_id)
            for d in entry["devices"]:
                busy.add((host_id, d))
        for host_id in seen_hosts:
            host_jobs[host_id] = host_jobs.get(host_id, 0) + 1
    max_jobs = pool.get("max_jobs_per_host", 1)
    if max_jobs >= 1 and host_jobs:
        for host in pool.get("nodes", []):
            host_id = host["host_id"]
            if host_jobs.get(host_id, 0) >= max_jobs:
                for d in _host_device_ids(host):
                    busy.add((host_id, d))
    return busy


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
    if limit is not None and limit <= 0:
        return []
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
    known = list(pool.get("verified_multinode_allocations") or [])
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


def eligible_resource_keys(
    case: dict,
    pools: dict,
    *,
    include_paused: bool = False,
    exclude_resources=(),
) -> set[tuple[str, int]]:
    """Return the full union of resource keys participating in valid topologies."""
    spec = case["resources"]
    nodes, ngpu = spec["nodes"], spec["devices_per_node"]
    if nodes < 1 or ngpu < 1:
        raise ValueError("invalid requested topology")
    pool = pools[case["pool"]]
    known = list(pool.get("verified_multinode_allocations") or [])
    if nodes == 1 or known:
        keys: set[tuple[str, int]] = set()
        for alloc in candidates(
            case,
            pools,
            include_paused=include_paused,
            exclude_resources=exclude_resources,
        ):
            keys.update(resource_keys(alloc))
        return keys
    eligible = _eligible_groups(
        pool,
        nodes,
        ngpu,
        include_paused=include_paused,
        exclude_resources=exclude_resources,
    )
    if not eligible:
        return set()
    hosts = {host["host_id"]: host for host in pool["nodes"]}
    buckets = _open_multinode_buckets(eligible, hosts)
    if len(buckets) < nodes:
        return set()
    return {
        (g["host_id"], d) for bucket in buckets for g in bucket for d in g["devices"]
    }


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
    known = list(pool.get("verified_multinode_allocations") or [])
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


@dataclass(frozen=True)
class HeadReservation:
    shadow_time: float | None
    shield_keys: frozenset[tuple[str, int]] = frozenset()
    atomic_release: bool = False


def plan_head_reservation(
    case: dict,
    target_pools: dict,
    leases: Iterable[tuple[tuple[dict, ...], float | None]],
    *,
    static_excluded: Iterable[tuple[str, int]] = (),
    blocked_resources: Iterable[tuple[str, int]] = (),
) -> HeadReservation | None:
    """Compute a logical EASY-backfill shadow reservation, or None if impossible."""
    pool = target_pools[case["pool"]]
    static = set(static_excluded)
    if not candidates(case, target_pools, exclude_resources=static, limit=1):
        return None
    pinned = static | set(blocked_resources)
    all_leases = list(leases)
    unknown = [alloc for alloc, end in all_leases if end is None]
    known = sorted(
        ((alloc, end) for alloc, end in all_leases if end is not None),
        key=lambda item: item[1],
    )
    now_busy = busy_resources_for_pool(
        pool, (alloc for alloc, _ in all_leases), extra_busy=pinned
    )
    # Untracked external lock or transient hold -> stay strictly FIFO without shielding.
    if candidates(case, target_pools, exclude_resources=now_busy, limit=1):
        return HeadReservation(shadow_time=None)
    all_pool_keys = {
        (host["host_id"], d)
        for host in pool.get("nodes", [])
        for d in _host_device_ids(host)
    }
    remaining = len(known)
    for batch_end, group in groupby(known, key=lambda item: item[1]):
        batch = [alloc for alloc, _ in group]
        remaining -= len(batch)
        still_active = (
            *unknown,
            *(alloc for alloc, _ in known[len(known) - remaining :]),
        )
        sim_busy = busy_resources_for_pool(pool, still_active, extra_busy=pinned)
        opts = candidates(case, target_pools, exclude_resources=sim_busy, limit=32)
        if not opts:
            continue
        chosen = None
        atomic = False
        for alloc in batch:
            atomic_exclude = (all_pool_keys - set(resource_keys(alloc))) | sim_busy
            atomic_opts = candidates(
                case, target_pools, exclude_resources=atomic_exclude, limit=1
            )
            if atomic_opts:
                chosen, atomic = atomic_opts[0], True
                break
        if chosen is None:
            chosen = max(
                opts,
                key=lambda alloc: sum(
                    1 for key in resource_keys(alloc) if key not in now_busy
                ),
            )
        chosen_hosts = {entry["host_id"] for entry in chosen}
        shield_keys = frozenset(
            key
            for key in busy_resources_for_pool(pool, (*still_active, chosen))
            if key[0] in chosen_hosts
        )
        return HeadReservation(
            shadow_time=batch_end, shield_keys=shield_keys, atomic_release=atomic
        )
    return HeadReservation(shadow_time=None)
