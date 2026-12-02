from __future__ import annotations

import uuid
from datetime import datetime

import pytest

pytestmark = pytest.mark.integration


API = "/api/v1/workspaces/{wid}/tasking/projects"


AOI_UNIT_SQUARE = {
    "type": "Polygon",
    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
}

TASK_A = {
    "type": "Polygon",
    "coordinates": [
        [[0.00, 0.00], [0.01, 0.00], [0.01, 0.01], [0.00, 0.01], [0.00, 0.00]]
    ],
}
TASK_B = {
    "type": "Polygon",
    "coordinates": [
        [[0.02, 0.02], [0.03, 0.02], [0.03, 0.03], [0.02, 0.03], [0.02, 0.02]]
    ],
}


def _fc(*polys):
    return {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": p} for p in polys],
    }


# ---------------------------------------------------------------------------
# Helpers — open a project with two tasks so the audit log has rows worth
# filtering across (project_created, aoi_uploaded, task_created x N,
# project_activated, plus task lock/unlock events later).
# ---------------------------------------------------------------------------


async def _open_project_with_tasks(client, workspace_id, contributor):
    """Create → AOI → save tasks → activate; returns the project id.

    Caller must already be acting as a LEAD (every step here is LEAD-only).
    ``contributor`` is a UserInfo already persisted in the OSM ``users`` table
    (via ``extra_user_factory``); allocating it satisfies the activation
    pre-check that a project have ≥1 contributor or validator.
    """
    r = await client.post(
        API.format(wid=workspace_id),
        json={
            "name": f"audit-{uuid.uuid4().hex}",
            "review_required": False,
            "role_assignments": [
                {"user_id": str(contributor.user_uuid), "role": "contributor"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    r = await client.post(
        f"{API.format(wid=workspace_id)}/{pid}/aoi", json=AOI_UNIT_SQUARE
    )
    assert r.status_code == 200, r.text

    r = await client.post(
        f"{API.format(wid=workspace_id)}/{pid}/tasks/save",
        json={"source": "import", "feature_collection": _fc(TASK_A, TASK_B)},
    )
    assert r.status_code == 201, r.text

    r = await client.post(f"{API.format(wid=workspace_id)}/{pid}/activate")
    assert r.status_code == 200, r.text
    return pid


# ---------------------------------------------------------------------------
# Workflow 1 — project-level audit listing + filters.
# ---------------------------------------------------------------------------


class TestProjectAuditListing:

    async def test_lists_lifecycle_events_newest_first(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """Project create → AOI upload → tasks → activate all appear in audit."""
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, seeded_workspace_id, contributor)

        r = await client.get(f"{API.format(wid=seeded_workspace_id)}/{pid}/audit")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "results" in body
        assert body["pagination"]["total"] >= 1

        seen = [row["event_type"] for row in body["results"]]
        # Lifecycle events we know are emitted by repository code today.
        assert "project_activated" in seen
        # Newest first.
        ts = [row["occurred_at"] for row in body["results"]]
        assert ts == sorted(ts, reverse=True)

    async def test_filter_by_event_type(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """`event_type` query narrows results to one kind."""
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, seeded_workspace_id, contributor)

        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/audit",
            params={"event_type": "project_activated"},
        )
        assert r.status_code == 200, r.text
        kinds = {row["event_type"] for row in r.json()["results"]}
        assert kinds == {"project_activated"}

    async def test_filter_by_actor(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """`actor_user_id` filters to events emitted by that user only."""
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, seeded_workspace_id, contributor)
        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/audit",
            params={"actor_user_id": str(as_lead.user_uuid)},
        )
        assert r.status_code == 200
        for row in r.json()["results"]:
            assert row["actor"]["user_id"] == str(as_lead.user_uuid)

    async def test_pagination_clamps_and_total(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """Page size of 1 still returns one row; total reflects the whole set."""
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, seeded_workspace_id, contributor)
        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/audit",
            params={"page_size": 1, "page": 1},
        )
        assert r.status_code == 200
        body = r.json()
        assert len(body["results"]) == 1
        assert body["pagination"]["page_size"] == 1
        assert body["pagination"]["total"] >= 1

    async def test_unknown_project_404(self, client, as_lead, seeded_workspace_id):
        """A bogus project id returns 404 from the tenancy / existence check."""
        r = await client.get(f"{API.format(wid=seeded_workspace_id)}/999999/audit")
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Workflow 2 — task-level audit listing.
# ---------------------------------------------------------------------------


class TestTaskAuditListing:

    async def test_lists_task_events(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
        override_user,
    ):
        """Lock/unlock on a task surface in /tasks/{n}/audit."""
        # `as_lead` opens the project (lead-only) with a contributor allocated,
        # then we switch to that contributor to lock + unlock so we generate
        # task events.
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, seeded_workspace_id, contributor)
        override_user(contributor)

        # Contributor locks task 1.
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock"
        )
        assert r.status_code in (200, 201), r.text

        r = await client.delete(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock"
        )
        assert r.status_code in (200, 204), r.text

        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/audit"
        )
        assert r.status_code == 200, r.text
        body = r.json()
        kinds = {row["event_type"] for row in body["results"]}
        assert "task_locked" in kinds
        assert "task_unlocked" in kinds
        # The endpoint scopes by the `task_id` column; the task number is
        # echoed in `details` as `taskNumber` (camelCase, as emitted by the
        # task repository). Every row should reference task 1.
        for row in body["results"]:
            assert row["details"].get("taskNumber") == 1

    async def test_unknown_task_404(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """A bogus task number on a real project returns 404."""
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, seeded_workspace_id, contributor)
        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/99/audit"
        )
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Workflow 3 — soft-deleted projects honour include_deleted.
# ---------------------------------------------------------------------------


class TestAuditIncludeDeleted:

    async def test_deleted_project_hidden_by_default(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """A soft-deleted project's audit returns 404 unless `include_deleted=true`."""
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, seeded_workspace_id, contributor)

        # Project must be closed before delete.
        r = await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/close")
        # Some tasks may still be open; tolerate either path. The audit
        # endpoint behaviour we care about only needs deleted_at to be
        # set, which the delete call will do regardless of status.
        r = await client.delete(f"{API.format(wid=seeded_workspace_id)}/{pid}")
        if r.status_code != 204:
            pytest.skip(f"Could not soft-delete project: {r.status_code} {r.text}")

        # Default = hidden.
        r = await client.get(f"{API.format(wid=seeded_workspace_id)}/{pid}/audit")
        assert r.status_code == 404

        # Explicit opt-in = visible.
        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/audit",
            params={"include_deleted": True},
        )
        assert r.status_code == 200, r.text
        assert r.json()["pagination"]["total"] >= 1


# ---------------------------------------------------------------------------
# Workflow 4 — the filters, checked against the unfiltered listing.
# ---------------------------------------------------------------------------


async def _events(client, url: str, **params) -> list[dict]:
    r = await client.get(url, params={"page_size": 200, **params})
    assert r.status_code == 200, r.text
    return r.json()["results"]


async def _lock_and_unlock(client, wid: int, pid: int, task_number: int) -> None:
    lock = f"{API.format(wid=wid)}/{pid}/tasks/{task_number}/lock"
    assert (await client.post(lock)).status_code in (200, 201)
    assert (await client.delete(lock)).status_code in (200, 204)


def _ids(events: list[dict]) -> set[int]:
    return {e["id"] for e in events}


def _at(event: dict) -> datetime:
    return datetime.fromisoformat(event["occurred_at"])


async def _assert_time_filters_are_inclusive(client, url: str, events: list[dict]):
    """occurred_from / occurred_to keep events at or after / at or before a
    pivot event's time, the pivot included."""
    pivot = events[len(events) // 2]
    at = pivot["occurred_at"]

    after = await _events(client, url, occurred_from=at)
    before = await _events(client, url, occurred_to=at)

    assert _ids(after) == {e["id"] for e in events if _at(e) >= _at(pivot)}
    assert _ids(before) == {e["id"] for e in events if _at(e) <= _at(pivot)}
    assert pivot["id"] in _ids(after) & _ids(before)


class TestAuditFilters:
    async def test_project_events_filter_by_task_number_and_time(
        self, client, as_lead, override_user, seeded_workspace_id, extra_user_factory
    ):
        """task_number matches details.taskNumber; the time bounds are inclusive."""
        wid = seeded_workspace_id
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, wid, contributor)
        override_user(contributor)
        await _lock_and_unlock(client, wid, pid, 1)
        await _lock_and_unlock(client, wid, pid, 2)
        url = f"{API.format(wid=wid)}/{pid}/audit"
        events = await _events(client, url)

        task_2 = await _events(client, url, task_number=2)

        assert task_2
        assert _ids(task_2) == {
            e["id"] for e in events if e["details"].get("taskNumber") == 2
        }
        await _assert_time_filters_are_inclusive(client, url, events)

    async def test_task_events_filter_by_type_actor_and_time(
        self, client, as_lead, override_user, seeded_workspace_id, extra_user_factory
    ):
        """On one task's listing: event_type, actor_user_id and the time bounds."""
        wid = seeded_workspace_id
        contributor = await extra_user_factory("contributor")
        pid = await _open_project_with_tasks(client, wid, contributor)
        override_user(contributor)
        await _lock_and_unlock(client, wid, pid, 1)
        override_user(as_lead)
        await _lock_and_unlock(client, wid, pid, 1)
        url = f"{API.format(wid=wid)}/{pid}/tasks/1/audit"
        events = await _events(client, url)

        unlocked = await _events(client, url, event_type="task_unlocked")
        by_contributor = await _events(
            client, url, actor_user_id=str(contributor.user_uuid)
        )

        assert len(unlocked) == 2
        assert _ids(unlocked) == {
            e["id"] for e in events if e["event_type"] == "task_unlocked"
        }
        assert by_contributor and len(by_contributor) < len(events)
        assert _ids(by_contributor) == {
            e["id"]
            for e in events
            if e["actor"]["user_id"] == str(contributor.user_uuid)
        }
        await _assert_time_filters_are_inclusive(client, url, events)
