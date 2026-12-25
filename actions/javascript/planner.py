"""Place independent build targets without repeating shared upstream tasks."""

import math
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Unit:
    key: str
    needs: tuple[str, ...] = ()
    estimate_ms: float = 1


def turbo_units(dry_run, estimates=None):
    """Consume turbo run --dry=json. Keep dependency chains on the same VM."""
    estimates = estimates or {}
    items = dry_run.get("tasks", [])
    if not items:
        raise ValueError("empty dry run")
    units = []
    for item in items:
        key = item["taskId"]
        if not re.fullmatch(r"[@\w./-]+#[\w:.-]+", key):
            raise ValueError("unsupported Turbo task")
        if item.get("resolvedTaskDefinition", {}).get("persistent"):
            raise ValueError("persistent targets require a separate lifecycle")
        units.append(Unit(key, tuple(item["dependencies"]), estimates.get(key, 1)))
    # Turbo includes transit nodes for workspaces with no build script. They
    # produce nothing. Carry their *real* prerequisites through to consumers.
    # Do not infer transit nodes from missing fields or arbitrary empty scripts.
    transit = {t["taskId"] for t in items if t.get("command") == "<NONEXISTENT>"}
    if not transit:
        return units
    ordering = buckets(units, [0])[0]
    by_id = {u.key: u for u in units}
    parent_ids = {}
    actual = []
    for task in ordering:
        u = by_id[task]
        parents = tuple(sorted({k for dep in u.needs for k in parent_ids[dep]}))
        if task in transit:
            parent_ids[task] = parents
        else:
            parent_ids[task] = (task,)
            actual.append(Unit(task, parents, u.estimate_ms))
    if not actual:
        raise ValueError("no executable tasks")
    return actual


def buckets(units, hosts, speeds=None):
    """Keep connected components together, then pack longest components first.

    A cross-worker dependency needs transfer and a verified output contract.
    Without one the safe placement is to keep its producer and consumer together.
    """
    if not hosts or len(set(hosts)) != len(hosts):
        raise ValueError("expected distinct hosts")
    if speeds is None:
        speeds = dict.fromkeys(hosts, 1)
    if any(
        h not in speeds or not math.isfinite(speeds[h]) or speeds[h] <= 0 for h in hosts
    ):
        raise ValueError("invalid host throughput")
    by_key = {u.key: u for u in units}
    if not units or len(by_key) != len(units):
        raise ValueError("empty or duplicate tasks")
    adjacent = {u.key: set() for u in units}
    children = {u.key: [] for u in units}
    pending = {}
    for u in units:
        if not math.isfinite(u.estimate_ms) or u.estimate_ms <= 0:
            raise ValueError("invalid duration")
        pending[u.key] = len(u.needs)
        for dep in u.needs:
            if dep not in by_key:
                raise ValueError("missing dependency")
            children[dep].append(u.key)
            adjacent[dep].add(u.key)
            adjacent[u.key].add(dep)
    ready = [k for k, v in pending.items() if not v]
    for k in ready:
        for child in children[k]:
            pending[child] -= 1
            if pending[child] == 0:
                ready.append(child)
    if len(ready) != len(units):
        raise ValueError("dependency cycle")
    component = {}
    groups = []
    for key in ready:
        if key not in component:
            groups.append([])
            queue = [key]
            component[key] = len(groups) - 1
            for k in queue:
                for linked in adjacent[k]:
                    if linked not in component:
                        component[linked] = component[key]
                        queue.append(linked)
        groups[component[key]].append(key)
    assigned = {h: [] for h in hosts}
    cost = dict.fromkeys(hosts, 0)

    def weight(keys):
        return sum(by_key[k].estimate_ms for k in keys)

    for keys in sorted(groups, key=weight, reverse=True):
        size = weight(keys)
        h = min(hosts, key=lambda host: (cost[host] + size) / speeds[host])
        assigned[h].extend(keys)
        cost[h] += size
    return {h: tasks for h, tasks in assigned.items() if tasks}
