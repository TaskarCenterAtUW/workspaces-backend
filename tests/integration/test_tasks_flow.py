from __future__ import annotations

import random

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = pytest.mark.integration


API = "/api/v1/workspaces/{wid}/tasking/projects"


# AOI that comfortably contains all task polygons below.
AOI_UNIT_SQUARE = {
    "type": "Polygon",
    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
}

# Small (~1 km²) task polygons that fit inside the AOI and stay below the
# default grid-size warning threshold (5000 m → 25 km²).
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
TASK_C = {
    "type": "Polygon",
    "coordinates": [
        [[0.04, 0.04], [0.05, 0.04], [0.05, 0.05], [0.04, 0.05], [0.04, 0.04]]
    ],
}

# A "fat" polygon (1°×1° ≈ 12 000 km²) — triggers the grid-size warning.
TASK_FAT = AOI_UNIT_SQUARE


def _fc(*polys: dict) -> dict:
    return {
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "geometry": p} for p in polys],
    }


# ---------------------------------------------------------------------------
# Common setup helper — used by most test classes to land a project in the
# ``open`` state with N tasks saved and a contributor + validator allocated.
# ---------------------------------------------------------------------------


async def _create_open_project(
    client,
    workspace_id: int,
    *,
    contributor_uuid,
    validator_uuid,
    task_polygons: list[dict],
    review_required: bool = True,
    name_suffix: str = "",
) -> int:
    """Create -> AOI -> save tasks -> activate. Returns the project id.

    Caller must already be acting as a LEAD (the route is LEAD-only).
    The two role UUIDs satisfy the activation pre-check (≥1 contributor
    or validator). Both users must exist in the OSM ``users`` table.
    """
    name = f"flow-{id(task_polygons)}{name_suffix}"
    r = await client.post(
        API.format(wid=workspace_id),
        json={
            "name": name,
            "review_required": review_required,
            "role_assignments": [
                {"user_id": str(contributor_uuid), "role": "contributor"},
                {"user_id": str(validator_uuid), "role": "validator"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    r = await client.post(
        f"{API.format(wid=workspace_id)}/{pid}/aoi",
        json=AOI_UNIT_SQUARE,
    )
    assert r.status_code == 200, r.text

    r = await client.post(
        f"{API.format(wid=workspace_id)}/{pid}/tasks/save",
        json={"source": "import", "feature_collection": _fc(*task_polygons)},
    )
    assert r.status_code == 201, r.text

    r = await client.post(f"{API.format(wid=workspace_id)}/{pid}/activate")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "open"
    return pid


# ---------------------------------------------------------------------------
# Activation role requirement.
# ---------------------------------------------------------------------------


class TestActivationRoles:
    async def test_creator_auto_lead_satisfies_activation_requirement(
        self, client, as_lead, seeded_workspace_id
    ):
        """The creator's auto-LEAD allocation is sufficient for activation."""
        r = await client.post(
            API.format(wid=seeded_workspace_id),
            json={"name": "lead-only-activation", "aoi": AOI_UNIT_SQUARE},
        )
        assert r.status_code == 201, r.text
        pid = r.json()["id"]

        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/save",
            json={"source": "import", "feature_collection": _fc(TASK_A)},
        )
        assert r.status_code == 201, r.text

        r = await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/activate")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "open"


# ---------------------------------------------------------------------------
# Workflow 0 — Server-side grid generation.
# ---------------------------------------------------------------------------


class TestGridGeneration:
    """LEAD: upload AOI, generate a grid, post the grid back through /tasks/save."""

    async def test_grid_then_save_round_trip(
        self, client, as_lead, seeded_workspace_id, reset_tasking
    ):
        """Grid generates clipped cells over the AOI; same payload commits via /tasks/save."""
        r = await client.post(
            API.format(wid=seeded_workspace_id),
            json={"name": "grid-flow"},
        )
        pid = r.json()["id"]
        await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/aoi",
            json=AOI_UNIT_SQUARE,
        )

        # 1 km² cells over a 1° × 1° AOI ≈ 110 × 110 grid → ~12 000 cells.
        # Use 25 km cells (~5x5 grid) so the test stays fast.
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/grid?cell_size_meters=25000"
        )
        assert r.status_code == 200, r.text
        fc = r.json()
        assert fc["type"] == "FeatureCollection"
        assert len(fc["features"]) > 0
        # Every cell is a Polygon and inside the unit-square AOI bounds.
        for feat in fc["features"]:
            assert feat["geometry"]["type"] == "Polygon"
            for ring in feat["geometry"]["coordinates"]:
                for lon, lat in ring:
                    assert 0 <= lon <= 1 and 0 <= lat <= 1

        # Round-trip: hand the same payload to /tasks/save with source=grid.
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/save",
            json={"source": "grid", "feature_collection": fc},
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["task_count"] == len(fc["features"])
        assert body["task_boundary_type"] == "grid"

    async def test_grid_blocked_without_aoi(
        self, client, as_lead, seeded_workspace_id, reset_tasking
    ):
        """Project AOI must be set before /tasks/grid will produce cells."""
        r = await client.post(
            API.format(wid=seeded_workspace_id),
            json={"name": "grid-no-aoi"},
        )
        pid = r.json()["id"]

        r = await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/grid")
        assert r.status_code == 422, r.text
        assert "aoi" in r.json()["detail"].lower()

    async def test_grid_blocked_outside_draft(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
        reset_tasking,
    ):
        """/tasks/grid is rejected once the project leaves draft."""
        contributor = await extra_user_factory("contributor")
        validator = await extra_user_factory("validator")
        pid = await _create_open_project(
            client,
            seeded_workspace_id,
            contributor_uuid=contributor.user_uuid,
            validator_uuid=validator.user_uuid,
            task_polygons=[TASK_A],
            name_suffix="-grid-state",
        )

        r = await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/grid")
        assert r.status_code == 422, r.text
        assert "draft" in r.json()["detail"].lower()

    async def test_grid_multipolygon_straddling_cell_splits(
        self, client, as_lead, seeded_workspace_id, reset_tasking
    ):
        """A cell that straddles two disjoint AOI lobes is split into one Polygon per lobe.

        AOI is two 0.1°×0.1° lobes separated by a 0.1° east-west gap
        (total east-west extent 0.3° ≈ 33 km at the equator). With a
        50 km cell (~0.45°), the entire AOI fits inside a single grid
        cell whose intersection with the AOI is a MultiPolygon of two
        pieces — the endpoint must surface those as two separate
        Polygon features (one per lobe), not a single MultiPolygon.
        """
        two_lobe_aoi = {
            "type": "MultiPolygon",
            "coordinates": [
                # Lobe A — west.
                [[[0.0, 0.0], [0.1, 0.0], [0.1, 0.1], [0.0, 0.1], [0.0, 0.0]]],
                # Lobe B — same latitude band, east of the gap.
                [[[0.2, 0.0], [0.3, 0.0], [0.3, 0.1], [0.2, 0.1], [0.2, 0.0]]],
            ],
        }

        r = await client.post(
            API.format(wid=seeded_workspace_id),
            json={"name": "grid-multipolygon"},
        )
        pid = r.json()["id"]
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/aoi",
            json=two_lobe_aoi,
        )
        assert r.status_code == 200

        # 50 km cell ≈ 0.45° — large enough to envelop both lobes
        # (0.3° east-west extent) in a single straddling cell, forcing
        # the MultiPolygon split path.
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/grid?cell_size_meters=50000"
        )
        assert r.status_code == 200, r.text
        fc = r.json()

        assert fc["type"] == "FeatureCollection"
        # The straddling cell produces exactly one Polygon per lobe.
        assert len(fc["features"]) == 2, [f["geometry"] for f in fc["features"]]
        for feat in fc["features"]:
            assert feat["geometry"]["type"] == "Polygon", (
                "straddling cell was not split — got " f"{feat['geometry']['type']}"
            )

        # The two output polygons should align with the two lobes —
        # check each lies entirely within one lobe's x-range.
        lobe_a_xs, lobe_b_xs = [], []
        for feat in fc["features"]:
            xs = [pt[0] for ring in feat["geometry"]["coordinates"] for pt in ring]
            if max(xs) <= 0.11:
                lobe_a_xs.append(xs)
            elif min(xs) >= 0.19:
                lobe_b_xs.append(xs)
        assert len(lobe_a_xs) == 1 and len(lobe_b_xs) == 1, (
            "expected one polygon per lobe, got "
            f"{len(lobe_a_xs)} in lobe A, {len(lobe_b_xs)} in lobe B"
        )

        # Round-trip: the split features must persist cleanly via /tasks/save.
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/save",
            json={"source": "grid", "feature_collection": fc},
        )
        assert r.status_code == 201, r.text
        assert r.json()["task_count"] == 2

    async def test_grid_contributor_forbidden(
        self,
        client,
        as_contributor,
        seeded_workspace_id,
        reset_tasking,
    ):
        """/tasks/grid is LEAD-only — contributors get 403 (no project needed for the gate)."""
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/999999/tasks/grid"
        )
        assert r.status_code == 403, r.text


# ---------------------------------------------------------------------------
# Workflow 1 — Validate + Save round-trip.
# ---------------------------------------------------------------------------


class TestValidateAndSave:
    """LEAD: upload AOI, validate, save, list, get a task."""

    project_id: int | None = None

    async def test_01_create_draft_with_aoi(self, client, as_lead, seeded_workspace_id):
        """Create a draft project and upload the project AOI."""
        r = await client.post(
            API.format(wid=seeded_workspace_id),
            json={"name": "validate-save"},
        )
        assert r.status_code == 201, r.text
        TestValidateAndSave.project_id = r.json()["id"]

        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/aoi",
            json=AOI_UNIT_SQUARE,
        )
        assert r.status_code == 200, r.text

    async def test_02_validate_inside_aoi(self, client, as_lead, seeded_workspace_id):
        """Two in-AOI polygons validate cleanly with no warnings."""
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/validate",
            json=_fc(TASK_A, TASK_B),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["valid"] is True
        assert body["warnings"] == []
        assert body["source"] == "import"

    async def test_03_validate_polygon_outside_aoi_rejected(
        self, client, as_lead, seeded_workspace_id
    ):
        """A polygon outside the project AOI is rejected with 422."""
        outside = {
            "type": "Polygon",
            "coordinates": [[[5, 5], [5.1, 5], [5.1, 5.1], [5, 5.1], [5, 5]]],
        }
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/validate",
            json=_fc(outside),
        )
        assert r.status_code == 422, r.text

    async def test_04_validate_oversize_warns(
        self, client, as_lead, seeded_workspace_id
    ):
        """A polygon larger than the grid-size threshold emits a warning but stays valid."""
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/validate",
            json=_fc(TASK_FAT),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["valid"] is True
        assert len(body["warnings"]) == 1
        assert body["warnings"][0]["issue"] == "polygon_exceeds_grid_size"
        assert body["warnings"][0]["task_index"] == 0

    async def test_05_save_persists_two_tasks(
        self, client, as_lead, seeded_workspace_id
    ):
        """Save round-trips: returns task count, sequential numbering, sets boundary type."""
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/save",
            json={"source": "import", "feature_collection": _fc(TASK_A, TASK_B)},
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["task_count"] == 2
        assert body["task_boundary_type"] == "import"
        assert [t["task_number"] for t in body["tasks"]] == [1, 2]
        # First task starts in to_map with no lock and no last_mapper.
        assert body["tasks"][0]["status"] == "to_map"
        assert body["tasks"][0]["lock"] is None
        assert body["tasks"][0]["last_mapper"] is None

    async def test_06_double_save_rejected(self, client, as_lead, seeded_workspace_id):
        """A second save into a project that already has tasks 409s."""
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/save",
            json={"source": "import", "feature_collection": _fc(TASK_A)},
        )
        assert r.status_code == 409, r.text

    async def test_07_list_tasks_returns_geometry(
        self, client, as_lead, seeded_workspace_id
    ):
        """GET /tasks paginates and always includes geometry."""
        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks"
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["pagination"]["total"] == 2
        assert len(body["tasks"]) == 2
        assert body["tasks"][0]["geometry"]["type"] == "Polygon"

    async def test_08_get_single_task(self, client, as_lead, seeded_workspace_id):
        """GET /tasks/{n} returns one task with geometry + metadata."""
        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1"
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["task_number"] == 1
        assert body["status"] == "to_map"

    async def test_09_aoi_replace_wipes_tasks(
        self, client, as_lead, seeded_workspace_id
    ):
        """Re-uploading the AOI hard-deletes existing tasks (matches spec)."""
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/aoi",
            json=AOI_UNIT_SQUARE,
        )
        assert r.status_code == 200

        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks"
        )
        assert r.status_code == 200
        assert r.json()["pagination"]["total"] == 0


# ---------------------------------------------------------------------------
# Workflow 2 — Idempotent save.
# ---------------------------------------------------------------------------


class TestSaveIdempotency:
    """Idempotency-Key header: replay vs. key-reuse-with-different-body."""

    async def test_idempotent_save_lifecycle(
        self, client, as_lead, seeded_workspace_id, reset_tasking
    ):
        """Same key + body → 200 replayed; same key + different body → 409."""
        r = await client.post(
            API.format(wid=seeded_workspace_id),
            json={"name": "idem"},
        )
        pid = r.json()["id"]
        await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/aoi",
            json=AOI_UNIT_SQUARE,
        )

        body_a = {"source": "import", "feature_collection": _fc(TASK_A)}
        body_b = {"source": "import", "feature_collection": _fc(TASK_B)}
        key = "idem-key-001"

        r1 = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/save",
            json=body_a,
            headers={"Idempotency-Key": key},
        )
        assert r1.status_code == 201
        first_tasks = r1.json()["tasks"]

        # Replay: same key + same body returns 200 + replayed=true + same payload.
        r2 = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/save",
            json=body_a,
            headers={"Idempotency-Key": key},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["replayed"] is True
        assert r2.json()["tasks"] == first_tasks

        # Same key with a different body → 409.
        r3 = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/save",
            json=body_b,
            headers={"Idempotency-Key": key},
        )
        assert r3.status_code == 409, r3.text


# ---------------------------------------------------------------------------
# Workflow 3 — Lock acquire / release / extend / force-release / one-per-user.
# ---------------------------------------------------------------------------


class TestLockLifecycle:
    """Lock acquire, extend, release; one-active-lock-per-user-per-project."""

    project_id: int | None = None
    contributor = None
    validator = None

    async def test_01_setup_open_project(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
    ):
        """Set up a project with 3 tasks + contributor + validator, then activate."""
        contributor = await extra_user_factory("contributor")
        validator = await extra_user_factory("validator")
        TestLockLifecycle.contributor = contributor
        TestLockLifecycle.validator = validator

        TestLockLifecycle.project_id = await _create_open_project(
            client,
            seeded_workspace_id,
            contributor_uuid=contributor.user_uuid,
            validator_uuid=validator.user_uuid,
            task_polygons=[TASK_A, TASK_B, TASK_C],
            name_suffix="-lock",
        )

    async def test_02_contributor_locks_task_1(
        self, client, override_user, seeded_workspace_id
    ):
        """Contributor acquires the lock on task 1 — task now reports the lock."""
        override_user(self.contributor)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["lock"] is not None
        assert body["lock"]["user_id"] == str(self.contributor.user_uuid)  # type: ignore[union-attr]

    async def test_03_contributor_cannot_lock_second_task(
        self, client, override_user, seeded_workspace_id
    ):
        """One-active-lock-per-user-per-project: locking task 2 returns 409 with existing-lock summary."""
        override_user(self.contributor)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/2/lock"
        )
        assert r.status_code == 409, r.text
        detail = r.json()["detail"]
        assert detail["existing_lock"]["task_number"] == 1

    async def test_04_another_contributor_cannot_lock_task_1(
        self,
        client,
        override_user,
        seeded_workspace_id,
        extra_user_factory,
    ):
        """A different contributor cannot lock a task that is already locked (409)."""
        other = await extra_user_factory("contributor")
        override_user(other)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 409, r.text

    async def test_05_extend_slides_expiry(
        self, client, override_user, seeded_workspace_id
    ):
        """The lock holder can extend; expires_at moves forward."""
        override_user(self.contributor)
        before = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1"
        )
        expires_before = before.json()["lock"]["expires_at"]

        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/extend"
        )
        assert r.status_code == 200, r.text
        assert r.json()["lock"]["expires_at"] > expires_before

    async def test_06_release_own_lock(
        self, client, override_user, seeded_workspace_id
    ):
        """Caller releases their own lock — 204, lock gone on the task."""
        override_user(self.contributor)
        r = await client.delete(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 204

        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1"
        )
        assert r.json()["lock"] is None

    async def test_07_force_release_requires_lead(
        self,
        client,
        override_user,
        seeded_workspace_id,
    ):
        """force=true is LEAD-only; contributor gets 403 even for someone else's lock."""
        # Contributor re-locks task 1 first.
        override_user(self.contributor)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 200

        # Validator tries to force-release (not a workspace LEAD) → 403.
        override_user(self.validator)
        r = await client.delete(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock?force=true"
        )
        assert r.status_code == 403, r.text

    async def test_08_lead_force_release_succeeds(
        self, client, as_lead, seeded_workspace_id
    ):
        """LEAD force-releases the contributor's lock; release_reason='lead_release'."""
        r = await client.delete(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock?force=true"
        )
        assert r.status_code == 204
        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1"
        )
        assert r.json()["lock"] is None

    async def test_09_unlock_without_active_lock_is_409(
        self, client, override_user, seeded_workspace_id
    ):
        """Releasing an unlocked task returns 409."""
        override_user(self.contributor)
        r = await client.delete(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 409, r.text


# ---------------------------------------------------------------------------
# Workflow 4 — Submit "Done?" flow through review.
# ---------------------------------------------------------------------------


class TestSubmitReviewFlow:
    """to_map -> contributor submit -> to_review -> validator submit -> completed."""

    project_id: int | None = None
    contributor = None
    validator = None

    async def test_01_setup_open_project(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
    ):
        """Set up an open project with one task + a contributor and validator."""
        contributor = await extra_user_factory("contributor")
        validator = await extra_user_factory("validator")
        TestSubmitReviewFlow.contributor = contributor
        TestSubmitReviewFlow.validator = validator
        TestSubmitReviewFlow.project_id = await _create_open_project(
            client,
            seeded_workspace_id,
            contributor_uuid=contributor.user_uuid,
            validator_uuid=validator.user_uuid,
            task_polygons=[TASK_A],
            name_suffix="-submit",
        )

    async def test_02_contributor_lock_and_submit_done(
        self, client, override_user, seeded_workspace_id
    ):
        """Contributor locks task 1 then submits done=true → status becomes to_review, lock auto-released."""
        override_user(self.contributor)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 200

        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/submit",
            json={"done": True},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "to_review"
        assert body["lock"] is None
        assert body["last_mapper"]["user_id"] == str(self.contributor.user_uuid)  # type: ignore[union-attr]

    async def test_03_contributor_cannot_lock_for_review(
        self, client, override_user, seeded_workspace_id
    ):
        """to_review tasks reject contributor-role lock attempts (validator/lead only)."""
        override_user(self.contributor)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 403, r.text

    async def test_04_validator_locks_to_review(
        self, client, override_user, seeded_workspace_id
    ):
        """Validator can lock a to_review task they did not last map."""
        override_user(self.validator)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/lock"
        )
        assert r.status_code == 200, r.text

    async def test_05_validator_submit_done_no_feedback_completes(
        self, client, override_user, seeded_workspace_id
    ):
        """Validator submit done=true + no feedback → status=completed."""
        override_user(self.validator)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{self.project_id}/tasks/1/submit",
            json={"done": True},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "completed"
        assert body["lock"] is None


# ---------------------------------------------------------------------------
# Workflow 5 — Submit done=false slides the lock; status unchanged.
# ---------------------------------------------------------------------------


class TestSubmitDoneFalseSlides:
    async def test_submit_done_false_slides_expiry(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
        override_user,
        reset_tasking,
    ):
        """done=false: state unchanged, lock expires_at slides to NOW + lock_timeout_hours."""
        contributor = await extra_user_factory("contributor")
        validator = await extra_user_factory("validator")
        pid = await _create_open_project(
            client,
            seeded_workspace_id,
            contributor_uuid=contributor.user_uuid,
            validator_uuid=validator.user_uuid,
            task_polygons=[TASK_A],
            name_suffix="-slide",
        )

        override_user(contributor)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock"
        )
        assert r.status_code == 200
        expiry_before = r.json()["lock"]["expires_at"]

        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/submit",
            json={"done": False},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "to_map"  # unchanged
        assert body["lock"] is not None  # still locked
        # New expiry is at-or-after submitted_at + lock_timeout, so > original.
        assert body["lock"]["expires_at"] >= expiry_before


# ---------------------------------------------------------------------------
# Workflow 6 — Validator-feedback remap loop.
# ---------------------------------------------------------------------------


class TestRemapFlow:
    async def test_remap_loop(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
        override_user,
        reset_tasking,
    ):
        """to_review + feedback → to_remap; feedback row is persisted."""
        contributor = await extra_user_factory("contributor")
        validator = await extra_user_factory("validator")
        pid = await _create_open_project(
            client,
            seeded_workspace_id,
            contributor_uuid=contributor.user_uuid,
            validator_uuid=validator.user_uuid,
            task_polygons=[TASK_A],
            name_suffix="-remap",
        )

        # Contributor maps → to_review.
        override_user(contributor)
        await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock")
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/submit",
            json={"done": True},
        )
        assert r.json()["status"] == "to_review"

        # Validator validates with feedback → to_remap.
        override_user(validator)
        await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock")
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/submit",
            json={
                "done": True,
                "feedback": {
                    "reason_category": "incomplete_mapping",
                    "notes": "Please finish the missing footways on the north side.",
                },
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "to_remap"
        assert r.json()["lock"] is None

        # Contributor re-locks the remapped task (allowed on to_remap).
        override_user(contributor)
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock"
        )
        assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# Workflow 7 — Self-validation guard.
# ---------------------------------------------------------------------------


class TestSelfValidationGuard:
    async def test_validator_cannot_validate_own_last_mapping(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
        override_user,
        reset_tasking,
    ):
        """A validator who is also the task's last_mapper cannot lock to_review."""
        validator = await extra_user_factory("validator")
        # Need a second worker to satisfy the activation pre-check; the
        # validator is doing double-duty (validator + mapper).
        contributor = await extra_user_factory("contributor")
        pid = await _create_open_project(
            client,
            seeded_workspace_id,
            contributor_uuid=contributor.user_uuid,
            validator_uuid=validator.user_uuid,
            task_polygons=[TASK_A],
            name_suffix="-self",
        )

        # Validator maps the task themselves (validators can also lock to_map).
        override_user(validator)
        await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock")
        await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/submit",
            json={"done": True},
        )

        # Now they try to validate their own work → 403.
        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock"
        )
        assert r.status_code == 403, r.text


# ---------------------------------------------------------------------------
# Workflow 8 — Per-task reset by LEAD.
# ---------------------------------------------------------------------------


class TestTaskReset:
    async def test_reset_releases_lock_and_resets_status(
        self,
        client,
        as_lead,
        seeded_workspace_id,
        extra_user_factory,
        override_user,
        reset_tasking,
    ):
        """LEAD reset on a locked to_review task: lock cleared, status back to to_map."""
        contributor = await extra_user_factory("contributor")
        validator = await extra_user_factory("validator")
        pid = await _create_open_project(
            client,
            seeded_workspace_id,
            contributor_uuid=contributor.user_uuid,
            validator_uuid=validator.user_uuid,
            task_polygons=[TASK_A],
            name_suffix="-rst",
        )

        # Contributor maps → to_review.
        override_user(contributor)
        await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock")
        await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/submit",
            json={"done": True},
        )
        # Validator picks it up.
        override_user(validator)
        await client.post(f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/lock")

        # Switch back to a LEAD token to invoke /reset. The integration
        # `as_lead` fixture already inserted a lead users row, so the
        # helper here just builds a UserInfo to bind to the override.
        from api.core.security import validate_token
        from api.main import app
        from tests.conftest import SEED_PROJECT_GROUP_ID, _make_user

        lead = _make_user(
            role="lead",
            workspace_id=seeded_workspace_id,
            pg_id=SEED_PROJECT_GROUP_ID,
        )
        app.dependency_overrides[validate_token] = lambda: lead

        r = await client.post(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1/reset"
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "to_map"
        assert body["lock"] is None
        assert body["last_mapper"] is None


# ---------------------------------------------------------------------------
# Task boundary GeoJSON, changeset submission, and lock guards.
# ---------------------------------------------------------------------------


async def _sql(url: str, sql: str, **params) -> list:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            return list((await conn.execute(text(sql), params)).all())
    finally:
        await engine.dispose()


async def _open_with(client, wid, extra_user_factory, suffix, *tasks, review=True):
    """An open project with these tasks, plus its contributor and validator."""
    contributor = await extra_user_factory("contributor")
    validator = await extra_user_factory("validator")
    pid = await _create_open_project(
        client,
        wid,
        contributor_uuid=contributor.user_uuid,
        validator_uuid=validator.user_uuid,
        task_polygons=list(tasks),
        review_required=review,
        name_suffix=suffix,
    )
    return pid, contributor, validator


def _changeset_id() -> int:
    # Each submitted id stays recorded against the shared seed workspace, and
    # a repeat is refused, so every test uses fresh ids.
    return random.randint(10**6, 10**9)


@pytest.fixture
async def workspace_changesets(_pg_url):
    """``await add(workspace_id, changeset_id, user)`` makes an OSM changeset
    by ``user`` exist in that workspace's schema.

    The test database has no OSM Rails tables, so each schema gets a bare
    ``changesets`` table with the two columns submit_changeset reads. The
    schemas are dropped afterwards.
    """
    engine = create_async_engine(_pg_url)
    schemas: set[str] = set()

    async def add(workspace_id: int, changeset_id: int, user) -> None:
        schema = f"workspace-{int(workspace_id)}"
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
            await conn.execute(
                text(
                    f'CREATE TABLE IF NOT EXISTS "{schema}".changesets '
                    "(id bigint PRIMARY KEY, user_id bigint NOT NULL)"
                )
            )
            await conn.execute(
                text(
                    f'INSERT INTO "{schema}".changesets (id, user_id) '
                    "SELECT :cs, id FROM public.users WHERE auth_uid = :uid"
                ),
                {"cs": changeset_id, "uid": str(user.user_uuid)},
            )
        schemas.add(schema)

    yield add
    async with engine.begin() as conn:
        for schema in schemas:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    await engine.dispose()


class TestTaskBoundaryGeojson:
    async def test_returns_the_task_polygon_and_number(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """A FeatureCollection holding one Feature: the task's polygon."""
        pid, _, _ = await _open_with(
            client, seeded_workspace_id, extra_user_factory, "-geojson", TASK_A, TASK_B
        )

        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/2/boundary.geojson"
        )

        assert r.status_code == 200, r.text
        body = r.json()
        assert body["type"] == "FeatureCollection"
        [feature] = body["features"]
        assert feature["properties"] == {"taskNumber": 2}
        assert feature["geometry"] == TASK_B

    async def test_unknown_task_is_404(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """A task number the project doesn't have."""
        pid, _, _ = await _open_with(
            client, seeded_workspace_id, extra_user_factory, "-geojson404", TASK_A
        )

        r = await client.get(
            f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/99/boundary.geojson"
        )

        assert r.status_code == 404, r.text

    async def test_answers_without_a_token(
        self, client, as_lead, seeded_workspace_id, extra_user_factory
    ):
        """Public on purpose: the map editor fetches it without the user's token."""
        from api.core.security import validate_token
        from api.main import app

        pid, _, _ = await _open_with(
            client, seeded_workspace_id, extra_user_factory, "-geojson-public", TASK_A
        )
        tasks = f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks"
        # Nobody signed in from here on: the real token check runs, and the
        # client sends no Authorization header.
        app.dependency_overrides.pop(validate_token, None)

        r = await client.get(f"{tasks}/1/boundary.geojson")

        assert r.status_code == 200, r.text
        assert r.json()["features"][0]["geometry"] == TASK_A
        # A neighbouring route does need a token, so the caller really has none.
        assert (await client.get(f"{tasks}/1")).status_code in (401, 403)


class TestSubmitChangeset:
    async def test_lock_holder_records_a_changeset(
        self,
        client,
        as_lead,
        override_user,
        seeded_workspace_id,
        extra_user_factory,
        workspace_changesets,
        _pg_url,
    ):
        """The caller's own changeset in this workspace is stored against the
        task and the caller's active lock, audited, and its row id returned."""
        wid = seeded_workspace_id
        pid, contributor, _ = await _open_with(
            client, wid, extra_user_factory, "-changeset", TASK_A
        )
        cs = _changeset_id()
        await workspace_changesets(wid, cs, contributor)
        override_user(contributor)
        base = f"{API.format(wid=wid)}/{pid}/tasks/1"
        assert (await client.post(f"{base}/lock")).status_code == 200

        r = await client.post(f"{base}/submit-changeset", json={"osm_changeset_id": cs})

        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["osm_changeset_id"], body["task_number"]) == (cs, 1)
        rows = await _sql(
            _pg_url,
            "SELECT c.id, c.user_auth_uid, c.osm_changeset_id, t.task_number, "
            "l.released_at IS NULL "
            "FROM tasking_changesets c "
            "JOIN tasking_tasks t ON t.id = c.task_id "
            "JOIN tasking_locks l ON l.id = c.lock_id "
            "WHERE c.project_id = :pid",
            pid=pid,
        )
        assert rows == [(body["inserted_id"], str(contributor.user_uuid), cs, 1, True)]
        r = await client.get(
            f"{base}/audit", params={"event_type": "changeset_submitted"}
        )
        [event] = r.json()["results"]
        assert event["details"] == {"taskNumber": 1, "osmChangesetId": cs}
        assert event["actor"]["user_id"] == str(contributor.user_uuid)

    async def test_only_the_lock_holder_can_submit(
        self, client, as_lead, override_user, seeded_workspace_id, extra_user_factory
    ):
        """403 for someone else's lock, and for a task nobody has locked."""
        wid = seeded_workspace_id
        pid, contributor, validator = await _open_with(
            client, wid, extra_user_factory, "-changeset403", TASK_A, TASK_B
        )
        tasks = f"{API.format(wid=wid)}/{pid}/tasks"
        override_user(contributor)
        assert (await client.post(f"{tasks}/1/lock")).status_code == 200
        override_user(validator)

        for task_number in (1, 2):
            r = await client.post(
                f"{tasks}/{task_number}/submit-changeset",
                json={"osm_changeset_id": _changeset_id()},
            )
            assert r.status_code == 403, (task_number, r.text)

    async def test_refused_unless_the_project_is_open(
        self, client, as_lead, seeded_workspace_id
    ):
        """A draft project's tasks take no changesets."""
        projects = API.format(wid=seeded_workspace_id)
        r = await client.post(projects, json={"name": "changeset-in-draft"})
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        await client.post(f"{projects}/{pid}/aoi", json=AOI_UNIT_SQUARE)
        r = await client.post(
            f"{projects}/{pid}/tasks/save",
            json={"source": "import", "feature_collection": _fc(TASK_A)},
        )
        assert r.status_code == 201, r.text

        r = await client.post(
            f"{projects}/{pid}/tasks/1/submit-changeset",
            json={"osm_changeset_id": _changeset_id()},
        )

        assert r.status_code == 409, r.text
        assert "not open" in r.json()["detail"]

    async def test_the_changeset_must_exist_in_this_workspace(
        self,
        client,
        as_lead,
        override_user,
        seeded_workspace_id,
        extra_user_factory,
        workspace_changesets,
    ):
        """422 for an id this workspace has no changeset for, even when another
        workspace has one by that id."""
        wid = seeded_workspace_id
        pid, contributor, _ = await _open_with(
            client, wid, extra_user_factory, "-changeset422", TASK_A
        )
        elsewhere, missing = _changeset_id(), _changeset_id()
        await workspace_changesets(wid, _changeset_id(), contributor)
        await workspace_changesets(wid + 100_000, elsewhere, contributor)
        override_user(contributor)
        task = f"{API.format(wid=wid)}/{pid}/tasks/1"
        assert (await client.post(f"{task}/lock")).status_code == 200

        for cs in (missing, elsewhere):
            r = await client.post(
                f"{task}/submit-changeset", json={"osm_changeset_id": cs}
            )
            assert r.status_code == 422, (cs, r.text)
            assert "doesn't exist in this workspace" in r.json()["detail"]

    async def test_a_workspace_with_no_osm_data_is_a_422(
        self, client, as_lead, override_user, seeded_workspace_id, extra_user_factory
    ):
        """No ``"workspace-<id>".changesets`` table at all (dev has tasking
        projects in such workspaces): still a 422, not a 500 from the missing
        table."""
        wid = seeded_workspace_id
        pid, contributor, _ = await _open_with(
            client, wid, extra_user_factory, "-changeset-noschema", TASK_A
        )
        override_user(contributor)
        task = f"{API.format(wid=wid)}/{pid}/tasks/1"
        assert (await client.post(f"{task}/lock")).status_code == 200

        r = await client.post(
            f"{task}/submit-changeset", json={"osm_changeset_id": _changeset_id()}
        )

        assert r.status_code == 422, r.text
        assert "doesn't exist in this workspace" in r.json()["detail"]
        assert (await client.delete(f"{task}/lock")).status_code == 204

    async def test_the_changeset_must_be_the_callers(
        self,
        client,
        as_lead,
        override_user,
        seeded_workspace_id,
        extra_user_factory,
        workspace_changesets,
    ):
        """403 for a changeset another user made."""
        wid = seeded_workspace_id
        pid, contributor, validator = await _open_with(
            client, wid, extra_user_factory, "-changeset-owner", TASK_A
        )
        cs = _changeset_id()
        await workspace_changesets(wid, cs, validator)
        override_user(contributor)
        task = f"{API.format(wid=wid)}/{pid}/tasks/1"
        assert (await client.post(f"{task}/lock")).status_code == 200

        r = await client.post(f"{task}/submit-changeset", json={"osm_changeset_id": cs})

        assert r.status_code == 403, r.text
        assert "another user" in r.json()["detail"]

    async def test_a_changeset_counts_once_per_workspace(
        self,
        client,
        as_lead,
        override_user,
        seeded_workspace_id,
        extra_user_factory,
        workspace_changesets,
    ):
        """409 for a changeset already submitted, whether for the same task or
        for a task in another project of the workspace."""
        wid = seeded_workspace_id
        contributor = await extra_user_factory("contributor")
        validator = await extra_user_factory("validator")
        first, second = [
            await _create_open_project(
                client,
                wid,
                contributor_uuid=contributor.user_uuid,
                validator_uuid=validator.user_uuid,
                task_polygons=[TASK_A],
                name_suffix=f"-changeset-once-{n}",
            )
            for n in (1, 2)
        ]
        cs = _changeset_id()
        await workspace_changesets(wid, cs, contributor)
        override_user(contributor)
        projects = API.format(wid=wid)
        for pid in (first, second):
            r = await client.post(f"{projects}/{pid}/tasks/1/lock")
            assert r.status_code == 200, r.text
        body = {"osm_changeset_id": cs}
        r = await client.post(f"{projects}/{first}/tasks/1/submit-changeset", json=body)
        assert r.status_code == 200, r.text

        for pid in (first, second):
            r = await client.post(
                f"{projects}/{pid}/tasks/1/submit-changeset", json=body
            )
            assert r.status_code == 409, (pid, r.text)
            assert "already been submitted" in r.json()["detail"]


class TestLockGuards:
    async def test_cannot_lock_in_a_project_that_is_not_open(
        self, client, as_lead, seeded_workspace_id
    ):
        """Tasks in a draft project can't be locked yet."""
        projects = API.format(wid=seeded_workspace_id)
        r = await client.post(projects, json={"name": "lock-in-draft"})
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        await client.post(f"{projects}/{pid}/aoi", json=AOI_UNIT_SQUARE)
        r = await client.post(
            f"{projects}/{pid}/tasks/save",
            json={"source": "import", "feature_collection": _fc(TASK_A)},
        )
        assert r.status_code == 201, r.text

        r = await client.post(f"{projects}/{pid}/tasks/1/lock")

        assert r.status_code == 409, r.text
        assert "not open" in r.json()["detail"]

    async def test_cannot_lock_a_completed_task(
        self, client, as_lead, override_user, seeded_workspace_id, extra_user_factory
    ):
        """Completed is terminal: no one can lock it again."""
        pid, contributor, _ = await _open_with(
            client,
            seeded_workspace_id,
            extra_user_factory,
            "-terminal",
            TASK_A,
            review=False,
        )
        task = f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1"
        override_user(contributor)
        assert (await client.post(f"{task}/lock")).status_code == 200
        r = await client.post(f"{task}/submit", json={"done": True})
        assert r.json()["status"] == "completed", r.text

        r = await client.post(f"{task}/lock")

        assert r.status_code == 403, r.text
        assert "terminal" in r.json()["detail"]

    async def test_extend_needs_an_active_lock_held_by_the_caller(
        self, client, as_lead, override_user, seeded_workspace_id, extra_user_factory
    ):
        """409 with no lock to extend; 403 for someone else's lock."""
        pid, contributor, validator = await _open_with(
            client, seeded_workspace_id, extra_user_factory, "-extend", TASK_A
        )
        task = f"{API.format(wid=seeded_workspace_id)}/{pid}/tasks/1"
        override_user(contributor)

        r = await client.post(f"{task}/extend")
        assert r.status_code == 409, r.text

        assert (await client.post(f"{task}/lock")).status_code == 200
        override_user(validator)
        r = await client.post(f"{task}/extend")
        assert r.status_code == 403, r.text
