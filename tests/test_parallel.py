"""Bounded-parallel scheduler tests.

Covers the requirements that:

* at most 3 create requests are outstanding at the simulated target per
  ticket, even when many independent roots are ready at once;
* free slots are immediately used by other branches whose owner condition is
  already satisfied, while an earlier branch is still waiting on its receipt;
* a child is never created before the owner's NEW target UID is confirmed, and
  a lost-receipt owner is only unblocked by retrying the ORIGINAL ticket;
* a foreign collision skips just that object and its descendants while
  parallel independent branches keep restoring;
* progress (in-flight objects, per-object configured delay) is observable
  while a pass is still running.
"""
from __future__ import annotations

import threading
import time

from tests.factories import dep_rs_pod, status_map


def _roots(prefix: str, n: int, namespace: str = "shop") -> list[dict]:
    return [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": f"{prefix}-{i}", "namespace": namespace, "uid": f"src-{prefix}-{i}"},
            "data": {"i": i},
        }
        for i in range(n)
    ]


def test_at_most_three_creates_in_flight(client):
    # Five independent roots, each taking 0.4s. With a cap of 3, the
    # simulator's high-water mark must never exceed three outstanding creates.
    delays = [
        {"object_key": f"ConfigMap/root-{i}", "delay_seconds": 0.4}
        for i in range(5)
    ]
    resp = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-parallel-cap",
            "namespace": "shop",
            "objects": _roots("root", 5),
            "delays": delays,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "completed", body
    assert body["max_in_flight_creates"] == 3

    stats = client.get("/api/target/inflight").json()
    assert stats["max_inflight_seen"] <= 3, stats
    assert stats["max_inflight_seen"] == 3, stats  # the cap was actually used
    assert stats["inflight_creates"] == 0

    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    assert len(target) == 5

    # Every object reports its configured delay back in the view.
    for obj in body["objects"]:
        assert obj["configured_delay_seconds"] == 0.4
        assert obj["in_flight"] is False


def test_independent_branch_uses_free_slot_while_another_waits(client):
    # The ReplicaSet's receipt is lost: its create occupies a slot and then
    # stays unconfirmed. The independent ConfigMap must still be created in
    # the SAME pass via another slot instead of queuing behind it.
    objects = dep_rs_pod()
    objects.append(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "side", "namespace": "shop", "uid": "src-cm"},
            "data": {"a": "b"},
        }
    )
    resp = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-slot",
            "namespace": "shop",
            "objects": objects,
            "faults": [{"object_key": "ReplicaSet/web-rs", "lose_receipt_times": 1}],
            "delays": [
                {"object_key": "ReplicaSet/web-rs", "delay_seconds": 0.3},
                {"object_key": "ConfigMap/side", "delay_seconds": 0.3},
            ],
        },
    )
    body = resp.json()
    assert body["status"] == "incomplete"
    st = status_map(body)
    assert st["ReplicaSet/web-rs"]["status"] == "receipt_lost"
    assert st["Pod/web-pod"]["status"] == "waiting_owner"
    # Independent branch made progress in the same pass.
    assert st["ConfigMap/side"]["status"] == "created"
    assert st["Deployment/web"]["status"] == "created"


def test_child_waits_for_owner_new_uid_even_under_parallelism(client):
    resp = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-gate",
            "namespace": "shop",
            "objects": dep_rs_pod(),
            "delays": [
                {"object_key": "Deployment/web", "delay_seconds": 0.4},
                {"object_key": "ReplicaSet/web-rs", "delay_seconds": 0.2},
                {"object_key": "Pod/web-pod", "delay_seconds": 0.2},
            ],
        },
    )
    body = resp.json()
    assert body["status"] == "completed", body
    st = status_map(body)
    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    by_name = {o["name"]: o for o in target}
    # Owner-first invariant still holds with parallel workers.
    assert (
        by_name["web-rs"]["manifest"]["metadata"]["ownerReferences"][0]["uid"]
        == st["Deployment/web"]["target_uid"]
    )
    assert (
        by_name["web-pod"]["manifest"]["metadata"]["ownerReferences"][0]["uid"]
        == st["ReplicaSet/web-rs"]["target_uid"]
    )
    assert st["Pod/web-pod"]["attempts"] == 1


def test_lost_receipt_only_reclaimed_by_retrying_original_ticket(client):
    resp = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-lost-parallel",
            "namespace": "shop",
            "objects": dep_rs_pod(),
            "faults": [{"object_key": "Deployment/web", "lose_receipt_times": 1}],
        },
    )
    body = resp.json()
    assert body["status"] == "incomplete"
    st = status_map(body)
    assert st["Deployment/web"]["status"] == "receipt_lost"
    # Owner unconfirmed: the whole dependent branch stays blocked.
    assert st["ReplicaSet/web-rs"]["status"] == "waiting_owner"
    assert st["Pod/web-pod"]["status"] == "waiting_owner"
    assert st["Deployment/web"]["attempts"] == 1

    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    dep = [o for o in target if o["name"] == "web"][0]
    real_uid = dep["uid"]

    # Retry the ORIGINAL ticket: adopt the committed object, no duplicate create.
    retry = client.post("/api/restore-jobs/j-lost-parallel/retry").json()
    assert retry["status"] == "completed"
    st2 = status_map(retry)
    assert st2["Deployment/web"]["status"] == "adopted"
    assert st2["Deployment/web"]["target_uid"] == real_uid
    assert st2["Deployment/web"]["attempts"] == 1
    assert st2["ReplicaSet/web-rs"]["status"] == "created"
    assert st2["Pod/web-pod"]["status"] == "created"

    target2 = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    assert len(target2) == 3


def test_collision_skips_only_conflicting_subtree_in_parallel_run(client):
    plant = client.post(
        "/api/target/objects",
        json={
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "root", "namespace": "shop", "uid": "foreign-uid"},
        },
    )
    assert plant.status_code == 201

    objs = [
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "root", "namespace": "shop", "uid": "u-root"}},
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "child", "namespace": "shop", "uid": "u-child",
                      "ownerReferences": [{"kind": "ConfigMap", "name": "root", "uid": "u-root"}]}},
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "ind-a", "namespace": "shop", "uid": "u-a"}},
        {"apiVersion": "v1", "kind": "ConfigMap",
         "metadata": {"name": "ind-b", "namespace": "shop", "uid": "u-b"}},
    ]
    body = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-collide-parallel",
            "namespace": "shop",
            "objects": objs,
            "delays": [{"object_key": f"ConfigMap/{n}", "delay_seconds": 0.25}
                       for n in ("root", "child", "ind-a", "ind-b")],
        },
    ).json()
    assert body["status"] == "completed_with_conflicts"
    st = status_map(body)
    assert st["ConfigMap/root"]["status"] == "conflict"
    assert st["ConfigMap/child"]["status"] == "skipped_conflict"
    assert st["ConfigMap/ind-a"]["status"] == "created"
    assert st["ConfigMap/ind-b"]["status"] == "created"

    names = {o["name"] for o in client.get("/api/target/objects", params={"namespace": "shop"}).json()}
    assert names == {"root", "ind-a", "ind-b"}


def test_live_progress_visible_during_running_pass(db_path):
    # Exercise the scheduler in-process (TestClient's anyio portal is not
    # safe to share across threads) with a background coordinator and poll
    # the service-layer view while the pass is still running.
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.service import job_view, open_job

    app = create_app(db_path, resume_stale=False)
    with TestClient(app) as client:
        store = app.state.store
        target = app.state.target
        payload = {
            "job_id": "j-progress",
            "namespace": "shop",
            "objects": _roots("prog", 4),
            "delays": [
                {"object_key": f"ConfigMap/prog-{i}", "delay_seconds": 0.5} for i in range(4)
            ],
        }

        def submit() -> None:
            open_job(
                store,
                target,
                job_id=payload["job_id"],
                namespace=payload["namespace"],
                objects=payload["objects"],
                faults=[],
                delays=payload["delays"],
                auto_run=True,
            )

        t = threading.Thread(target=submit)
        t.start()

        observed_inflight = 0
        saw_running = False
        deadline = time.time() + 8
        while time.time() < deadline and t.is_alive():
            view = job_view(store, "j-progress")
            if view is not None and view["status"] == "running":
                saw_running = True
                observed_inflight = max(observed_inflight, view["inflight_creates"])
                assert view["inflight_creates"] <= 3
                flags = [o["in_flight"] for o in view["objects"]]
                assert sum(1 for f in flags if f) == view["inflight_creates"]
            time.sleep(0.02)
        t.join(timeout=10)

        assert saw_running, "job never observed in running state"
        assert observed_inflight == 3, observed_inflight
        final = job_view(store, "j-progress")
        assert final is not None and final["status"] == "completed"
        assert final["inflight_creates"] == 0
        # The HTTP view exposes the same progress fields.
        http_view = client.get("/api/restore-jobs/j-progress").json()
        assert http_view["max_in_flight_creates"] == 3


def test_retry_while_running_returns_409(db_path):
    # A second concurrent pass on the same ticket must be rejected (409 at
    # the HTTP layer). Driven in-process because TestClient's portal cannot
    # be shared across threads.
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.restore import try_run_job
    from app.service import open_job

    app = create_app(db_path, resume_stale=False)
    with TestClient(app) as client:
        store = app.state.store
        target = app.state.target
        open_job(
            store,
            target,
            job_id="j-409b",
            namespace="shop",
            objects=_roots("slow", 1),
            faults=[],
            delays=[{"object_key": "ConfigMap/slow-0", "delay_seconds": 0.8}],
            auto_run=False,
        )

        t = threading.Thread(target=try_run_job, args=(store, target, "j-409b"))
        t.start()
        time.sleep(0.25)
        try:
            assert try_run_job(store, target, "j-409b") is False
            # The HTTP retry endpoint maps that rejection to 409.
            resp = client.post("/api/restore-jobs/j-409b/retry")
            assert resp.status_code == 409
        finally:
            t.join(timeout=10)


def test_delay_rule_unknown_object_rejected(client):
    r = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-bad-delay",
            "namespace": "shop",
            "objects": _roots("ok", 1),
            "delays": [{"object_key": "ConfigMap/nope", "delay_seconds": 1}],
        },
    )
    assert r.status_code == 400
    assert any("not part of the object package" in i for i in r.json()["detail"]["issues"])


def test_delay_survives_retry_and_runs_again(client):
    body = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-delay-retry",
            "namespace": "shop",
            "objects": _roots("d", 1),
            "delays": [{"object_key": "ConfigMap/d-0", "delay_seconds": 0.15}],
        },
    ).json()
    assert body["objects"][0]["configured_delay_seconds"] == 0.15
    again = client.post("/api/restore-jobs/j-delay-retry/retry").json()
    assert again["objects"][0]["configured_delay_seconds"] == 0.15
    assert again["status"] == "completed"


def test_many_roots_never_exceed_cap_and_all_complete(client):
    n = 12
    resp = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-many",
            "namespace": "shop",
            "objects": _roots("many", n),
            "delays": [
                {"object_key": f"ConfigMap/many-{i}", "delay_seconds": 0.12}
                for i in range(n)
            ],
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "completed"
    assert len(body["objects"]) == n
    assert all(o["status"] == "created" for o in body["objects"])
    stats = client.get("/api/target/inflight").json()
    assert stats["max_inflight_seen"] <= 3
    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    assert len(target) == n


def test_parallel_owner_chain_child_only_after_owner_uid(client):
    # A three-level chain where the root is deliberately slow: neither
    # descendant may start (or get a rewritten UID) before its owner confirms.
    objects = dep_rs_pod(prefix="chain")
    body = client.post(
        "/api/restore-jobs",
        json={
            "job_id": "j-chain",
            "namespace": "shop",
            "objects": objects,
            "delays": [
                {"object_key": "Deployment/chain", "delay_seconds": 0.6},
                {"object_key": "ReplicaSet/chain-rs", "delay_seconds": 0.1},
                {"object_key": "Pod/chain-pod", "delay_seconds": 0.1},
            ],
        },
    ).json()
    assert body["status"] == "completed", body
    st = status_map(body)
    dep_uid = st["Deployment/chain"]["target_uid"]
    rs_uid = st["ReplicaSet/chain-rs"]["target_uid"]
    target = client.get("/api/target/objects", params={"namespace": "shop"}).json()
    by_name = {o["name"]: o for o in target}
    assert by_name["chain-rs"]["manifest"]["metadata"]["ownerReferences"][0]["uid"] == dep_uid
    assert by_name["chain-pod"]["manifest"]["metadata"]["ownerReferences"][0]["uid"] == rs_uid
    # Each object created exactly once despite parallel scheduling.
    assert all(o["attempts"] == 1 for o in body["objects"])
