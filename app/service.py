"""Application service: opening tickets and assembling views."""
from __future__ import annotations

from typing import Any

from .config import JOB_PENDING, JOB_RUNNING, MAX_IN_FLIGHT_CREATES
from .db import Store
from .kube import new_uid
from .restore import (
    JobValidationError,
    inflight_keys,
    plan_objects,
    request_hash,
    try_run_job,
)
from .target import SimulatedTarget


def job_view(store: Store, job_id: str) -> dict[str, Any] | None:
    job = store.get_job(job_id)
    if job is None:
        return None
    objects = store.list_objects(job_id)
    counts: dict[str, int] = {}
    inflight = inflight_keys(job_id)
    object_views = []
    for o in objects:
        view = o.view()
        view["in_flight"] = o.object_key in inflight
        view["configured_delay_seconds"] = store.get_delay(job_id, o.object_key)
        object_views.append(view)
        counts[o.status] = counts.get(o.status, 0) + 1
    return {
        **job,
        "max_in_flight_creates": MAX_IN_FLIGHT_CREATES,
        "inflight_creates": len(inflight),
        "counts": counts,
        "objects": object_views,
    }


def job_summaries(store: Store) -> list[dict[str, Any]]:
    out = []
    for j in store.list_jobs():
        objects = store.list_objects(j["job_id"])
        counts: dict[str, int] = {}
        for o in objects:
            counts[o.status] = counts.get(o.status, 0) + 1
        inflight = inflight_keys(j["job_id"])
        out.append(
            {
                **j,
                "max_in_flight_creates": MAX_IN_FLIGHT_CREATES,
                "inflight_creates": len(inflight),
                "counts": counts,
            }
        )
    return out


def _resolve_rules(
    rules: list[dict[str, Any]],
    planned_keys: set[str],
    *,
    field: str,
    value_field: str,
) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for rule in rules:
        key = rule.get("object_key") or (
            f"{rule['kind']}/{rule['name']}" if rule.get("kind") and rule.get("name") else None
        )
        if not key:
            raise JobValidationError(
                [f"each {field} rule needs 'object_key' ('Kind/name') or kind+name"]
            )
        if key not in planned_keys:
            raise JobValidationError(
                [f"{field} rule targets {key}, which is not part of the object package"]
            )
        resolved.append({"object_key": key, value_field: rule[value_field]})
    return resolved


def open_job(
    store: Store,
    target: SimulatedTarget,
    *,
    job_id: str | None,
    namespace: str | None,
    objects: list[Any],
    faults: list[dict[str, Any]] | None,
    delays: list[dict[str, Any]] | None = None,
    auto_run: bool,
) -> tuple[dict[str, Any], bool]:
    """Create a ticket (or replay an identical one) and maybe run it.

    Returns ``(job_view, newly_created)``. Raises JobValidationError or
    ValueError (ticket id reused with a different request).
    """
    faults = faults or []
    delays = delays or []
    ns, planned = plan_objects(namespace, objects)

    planned_keys = {p.key for p in planned}
    resolved_faults = _resolve_rules(
        faults, planned_keys, field="fault", value_field="lose_receipt_times"
    )
    resolved_faults = [
        {"object_key": r["object_key"], "lose_receipt_times": int(r["lose_receipt_times"])}
        for r in resolved_faults
    ]
    resolved_delays = _resolve_rules(
        delays, planned_keys, field="delay", value_field="delay_seconds"
    )
    resolved_delays = [
        {"object_key": r["object_key"], "delay_seconds": float(r["delay_seconds"])}
        for r in resolved_delays
    ]

    req_hash = request_hash(namespace, objects, resolved_faults, resolved_delays)
    if not job_id:
        job_id = f"restore-{new_uid().replace('-', '')[:12]}"

    existing = store.get_job(job_id)
    if existing is not None:
        if existing["request_hash"] != req_hash:
            raise ValueError(
                f"ticket {job_id} already exists with a different request body"
            )
        # Re-POST of the same ticket behaves like a retry/reconciliation.
        try_run_job(store, target, job_id)
        view = job_view(store, job_id)
        assert view is not None
        return view, False

    store.create_job(
        job_id=job_id,
        namespace=ns,
        status=JOB_RUNNING if auto_run else JOB_PENDING,
        request_hash=req_hash,
        fault_config=resolved_faults,
    )
    for p in planned:
        store.insert_object(
            job_id=job_id,
            seq=p.seq,
            key=p.key,
            api_version=p.api_version,
            kind=p.kind,
            namespace=p.namespace,
            name=p.name,
            source_uid=p.source_uid,
            owner_key=p.owner_key,
            manifest=p.manifest,
        )
    for f in resolved_faults:
        store.add_fault_rule(job_id, f["object_key"], f["lose_receipt_times"])
    for d in resolved_delays:
        store.add_delay_rule(job_id, d["object_key"], d["delay_seconds"])

    if auto_run:
        try_run_job(store, target, job_id)

    view = job_view(store, job_id)
    assert view is not None
    return view, True
