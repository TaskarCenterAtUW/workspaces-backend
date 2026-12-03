# CLAUDE.md

Guidance for working in this repo. Focused on the test infrastructure and
conventions established for it; see `README.md` for app setup, and `AGENTS.md`
for the mechanics of finishing a change (always run `./scripts/ci.sh` — passing
tests alone are not a green build).

## Permission Structure

Project Group Admin ("POC")
* Superuser for the whole project group
* Implied by "poc" role in TDEI

Lead/Owner/Workspace Admin
* Admin-level access for a workspace
* Configures workspace settings and quest definitions
* Assigns users to workspace teams
* Ability to merge changes from other workspace
* Exports data to TDEI (with appropriate TDEI core roles)
* Granted by Workspaces setting.

Contributor/Data Generator
* Modifies workspace data--all modifications need validation
* Implied by membership in TDEI project group

Validator
* Modifies workspace data and approves changes from contributors
* Granted by Workspaces setting.

Viewer/Member/Everyone Else
* Read-only access to workspace data
* With express TDEI sign-up, the need for this access level diminishes greatly
* Granted by Workspaces setting.

## What Each Role Can Do

Project Lead
* Edit Metadata
* Edit Longform Quests
* Toggle App-Enabled Flag
* Delete Workspace
* Define User Teams
* Define Groups or Roles
* Export to TDEI
* Validate Changeset
* Move Workspace from Project Group to Project Group
* Edit POSM Element

Validator
* Export to TDEI 
* Validate Changeset
* Edit POSM Element

Contributor
* Edit POSM Element

Authenticated User With PG/Workspace Association
* Edit POSM Element

### What this backend actually enforces (vs. the matrix above)

The matrix above is the intended product model. It is only **partially**
enforced in `api/` — this service is a proxy in front of the OSM website,
cgimap, and TDEI, so several capabilities are enforced downstream (or not yet
at all). Validated against the code:

**Enforced here, Lead-gated (`isWorkspaceLead` → 403).** POC inherits these
(POC on the owning project group satisfies `isWorkspaceLead`):

| Capability | Endpoint |
|---|---|
| Edit Metadata | PATCH `/workspaces/{id}` |
| Edit Longform Quests | PATCH `/workspaces/{id}/quests/long/settings` |
| Toggle App-Enabled Flag | PATCH `/workspaces/{id}` (`externalAppAccess`) |
| Delete Workspace | DELETE `/workspaces/{id}` |
| Define User Teams | `/workspaces/{id}/teams...` (create/update/delete/members) |
| Define Groups or Roles | PUT/DELETE `/workspaces/{id}/users/{user_id}...` |

**Not enforced / not present here:**

* **Export to TDEI** — no endpoint exists in this backend.
* **Move Workspace PG→PG** — not possible; `WorkspacePatch` has no
  `tdeiProjectGroupId` field, so no route can change a workspace's project group.
* **Edit POSM Element** — goes through the OSM proxy catch-all
  (`api/main.py`), which gates *every* proxied operation on
  `isWorkspaceContributor` alone. There is no Validator- or Lead-level check on
  proxied traffic. Raw changeset commits (proxied `PUT /api/0.6/changeset/...`)
  are likewise Contributor-gated; the proxy only *tags* a contributor's new
  changeset with `review_requested=yes` when the workspace has `autoFlagReview`
  set — it does not enforce validation.

**Enforced here, Validator-gated (`isWorkspaceLead || isWorkspaceValidator` →
403).** This is a native FastAPI route, not proxied traffic. Leads (and POC via
`isWorkspaceLead`) inherit it:

| Capability | Endpoint |
|---|---|
| Resolve/Validate Changeset | PUT `/workspaces/{id}/changesets/{changeset_id}/resolve` |

Resolving clears the `review_requested` tag and stamps `reviewed_by` with the
reviewer's UUID. The gate is enforced both in the route
(`api/src/osm/routes.py`) and, defensively, inside
`OSMRepository.resolveChangeset` (`api/src/osm/repository.py`).

**The Validator role grants exactly one thing at this layer:** the ability to
resolve changesets via the endpoint above. Aside from that, a Validator and a
Contributor have identical permissions in this backend. `isWorkspaceValidator`
otherwise only appears in the `role` field of `WorkspaceResponse`.

**Team invites: a campaign code authorizes joining instead of membership**
(AB#4680). A TDEI campaign (TDEI calls it a referral code) can be linked to a
team (`teams.campaign_id` / `campaign_code`). **Only a POC of the workspace's
project group may link one**, not every lead (`verify_campaign_link` in
`api/src/teams/routes.py` → 403). TDEI lets only POCs and TDEI admins list a
group's codes (`GET project-group/{id}/referral-codes`), and that list is the
only way to confirm a code belongs to this group. A code from another group
would add everyone who joins through the QR to *that* group. Any lead may
unlink a campaign, and leads see it in team responses, so they can still show
and print the QR. The team's invite QR carries the code, so someone *outside* the
project group can join:

| Endpoint | Gate |
|---|---|
| GET `/workspaces/{id}/teams/{team_id}/invite?code=` | the code matches the team's campaign; read-only |
| POST `/workspaces/{id}/teams/{team_id}/members` with `{campaignCode}` | the same; a caller outside the PG is first added to it via TDEI `POST referral-codes/apply/{code}` |
| POST `/workspaces/{id}/teams/{team_id}/members` with no body | unchanged: any PG member may join any team |

* Both skip `getById` (which would 404 an outsider) and use
  `WorkspaceRepository.getByIdUnchecked`. Check the code before using it, and
  return only what the flow needs.
* A wrong code, a team without a campaign, and a team in another workspace all
  return the same 404. An expired code is 403 on join; on the invite it's
  `campaignActive: false`.
* After applying a code, the route calls `evict_user_from_cache`. Project
  groups come from TDEI and are cached per user, so without the eviction the
  new group isn't seen until the TTL runs out.

**"Contributor" and "Authenticated User With PG/Workspace Association" are the
same gate.** `isWorkspaceContributor` simply checks whether the workspace is in
one of the user's project groups (`accessibleWorkspaceIds`), i.e. PG/workspace
association — so both rows collapse to the same check.

Changeset *resolution* is Validator/Lead-gated here (see above). But the
Validator/Lead distinction on raw changeset *commits* and TDEI export is not
enforced at this layer; if required, it must be enforced downstream
(`workspaces-openstreetmap-website/`, `workspaces-cgimap/`) — that has not been
audited here.

**Enforced here, TDEI-role-gated: Create Workspace.** Creation isn't in the
matrix above because it happens before any workspace role exists. It is gated
on the caller's TDEI roles *in the target project group*
(`UserInfo.canCreateWorkspace`, via `_CREATABLE_WORKSPACE_TYPES` in
`api/core/security.py`), and enforced in `WorkspaceRepository._authorize_create`
(`api/src/workspaces/repository.py`) → 403:

| TDEI role in the target PG | May create |
|---|---|
| `poc` | any workspace type |
| `osw_data_generator` | OSW only |
| `flex_data_generator` | Flex only |
| `pathways_data_generator` | Pathways only |
| `member` (alone) | nothing |

* Roles are a list, so a `member` who also holds a qualifying role can create.
* **`tdei-admin` gets no extra rights.** An admin can't be a POC, only a
  member, so the member rule applies. It is not in `_CREATABLE_WORKSPACE_TYPES`.
* **Creating from a TDEI dataset** (`tdeiRecordId` set) also looks the dataset
  up on TDEI (`fetch_tdei_dataset`, against `TDEI_API_BACKEND_URL`, a required
  setting with no default) and checks:
  * the dataset exists and the caller can see it, or 404;
  * its `data_type` matches the workspace type, or 403. Otherwise an OSW
    generator could open a Flex/Pathways dataset as an OSW workspace;
  * a **released** dataset (`status == "Publish"`) may come from any project
    group, but an **unreleased** one only from the project group the workspace
    is created in, or 403
    (`UserInfo.canCreateWorkspaceFromDataset`).
* Dataset and project-group ids are compared as parsed UUIDs (`same_uuid`), so
  case and hyphens don't matter.
* If TDEI is unreachable, rejects the token, or returns an unusable body, the
  result is **502**, not 401. `validate_token` has already accepted the token,
  so a TDEI rejection here is a config mismatch, not an expired session.
* `POST /workspaces/check-create` runs the same `_authorize_create` as a
  pre-flight and returns `{canCreate, reason}` instead of a 403/404. A TDEI
  failure still propagates as 502, because "TDEI is down" isn't a denial.

## The OSM proxy layer: routing, auth, and user provisioning

This service is a reverse proxy in front of `osm-web`, which in turn fronts the
OSM website (`osm-rails`) and cgimap. The non-obvious parts, learned the hard
way:

### Deployment routing

**The compose files are not the deployed system.** Production is currently
provisioned **by hand on Azure**, so the `workspaces-stack` compose files and
`docs/old/docker-compose.az.yml` (retired to `docs/old/` for this reason)
describe intent, not reality. Do not infer routing from them — they disagree
with the live system (e.g. at
`workspaces-stack@main` the api container's traefik rule is only
`Host(${WS_NEW_API_HOST})` and `osm-web` has its own router, which is *not* how
production behaves). Verify against the live host instead.

The **api container (this backend) serves the public OSM host**
(`osm.workspaces...`) alongside the API hosts. Verified empirically: `/health`
and `/docs` answer there with `Server: uvicorn`. So **every OSM call the
frontend makes routes through this backend**: `validate_token`, the
`X-Workspace` gate, and the CORS middleware all apply.

The backend then proxies to `WS_OSM_HOST` (config default `http://osm-web` — the
internal service, *not* the public domain; the deployment does not override it).

**`osm-web` runs lighttpd, not nginx.** A response from the OSM host carries two
`Server` headers — `uvicorn` (this backend) and `lighttpd/1.4.64` (osm-web) —
because the proxy forwards the upstream's `Server`/`Date` rather than stripping
them. lighttpd owns the rails-vs-cgimap split: a fixed set of heavy `/api/0.6`
paths (map, node/way/relation reads and history, `/full`, changeset
show/create/close/upload/download, bulk `nodes|ways|relations`) is rewritten to
`dispatch.map` and handed to cgimap over FastCGI; everything else is proxied to
osm-rails. The config is vendored at `docs/deploy/lighttpd.conf`; see the README
section "What is actually deployed at the OSM edge".

**Trap:** `workspaces-stack` also contains an `osm-web/nginx.conf` whose own
header claims it replaced lighttpd. It is **not deployed**, and the two configs
are not equivalent — only nginx.conf implements the `/workspace/{id}/` path
prefix, the `x_workspace` query parameter, and Basic-auth TDEI tokens. Those
features are live nowhere. Deploying nginx.conf alone would not enable them
either: `catch_all` returns 400 for a missing `X-Workspace` and `HTTPBearer`
rejects a non-Bearer scheme, both before the request reaches `osm-web`.

The frontend (`services/osm.ts`) calls the OSM host directly with
`credentials: 'include'` + a Bearer TDEI token. Because it's *credentialed*
CORS, `CORS_ORIGINS` must list the exact frontend origin (no `*`;
`allow_credentials` is on). The stack supplies `WS_API_CORS_ORIGINS` as a **JSON
array** (`["https://..."]`), while older config comma-split it — a JSON array
would then become one malformed origin. `api/main.py` therefore reads
`settings.cors_origins_list`, which parses **both** a JSON array and a
comma-separated string (and `*`); set `CORS_ORIGINS` in either form.

### Two databases; the OSM schema is defined by OSM Rails

`TASK_DATABASE_URL` (`alembic_task` tree) holds workspaces / tasking-manager
tables; `OSM_DATABASE_URL` (`alembic_osm` tree) holds OSM data, `users`, and the
`tasking_*` tables. The **OSM schema, `users` included, is defined by the OSM
Rails website**: this service's own tables FK to `users`, and integration tests
stub it (`tests/integration/conftest.py`). The deploy never runs Rails'
migrations, so **`alembic_osm` ports each upstream Rails migration** —
statement for statement from upstream `db/structure.sql` — and records its
version in `schema_migrations` so Rails treats it as done (first:
`6dafe2da5f69`). **Before upgrading osm-rails or cgimap from upstream, follow
[docs/upgrading-osm-rails-and-cgimap.md](docs/upgrading-osm-rails-and-cgimap.md).**
The backend provisions `users` rows itself
via raw SQL with `auth_provider='TDEI'` and `auth_uid = str(<JWT sub>)` (the OSM
`auth_uid` **is** the token's `sub` claim).

### Workspace schemas are clones of `public`: only ever `SET LOCAL search_path`

Each workspace's OSM data lives in its own schema, `"workspace-<id>"`. osm-rails
creates it with Apartment, whose `use_sql = true` mode **`pg_dump`s `public` and
loads the result into the new schema**. So every table in `public` has a
same-named copy in each workspace schema, and so does every table this service
adds to `public`. That includes Rails' shared tables (`oauth_access_tokens`,
`user_roles`, …) and, unless they are dropped, this service's own (`jobs`,
`tasking_*`, `user_workspace_roles`, …). Rails drops only its `users` copy
(`WorkspacesController#create`); the others are empty and never meant to be read.

That makes the `search_path` dangerous. Anything unqualified resolves to the
first match, so with `workspace-<id>` ahead of `public` a read or write
silently hits the copy.

* **Use `SET LOCAL`, never plain `SET`.** A plain `SET search_path` outlives the
  transaction and stays on the pooled connection, so an unrelated later request
  inherits it. Go through `OSMRepository._use_workspace_schema`, which scopes
  it to the transaction. This leaked in production until 2026-09-25 and caused
  two failures:
  * **Creates returned 500** with `Could not refresh instance '<Job …>'`: the
    insert reached `public.jobs`, and the refresh read the copy.
  * **OSM writes returned 401 while reads worked.** The token bridge's
    unqualified insert landed in a workspace copy of `oauth_access_tokens`,
    which Rails never reads, and the validation cache stopped it retrying
    until the token rotated. 444 tokens for 37 users were stranded this way.
* **Recognising it:** a row that was "written" but can't be found, or the
  bridge logging `Mirrored TDEI token…` while Rails still 401s. Look for the
  row in `workspace-*` schemas, not just `public`.
* **This service's copies are dropped** after a successful
  `PUT /api/0.6/workspaces/{id}` (`catch_all` →
  `OSMRepository.dropServiceTableCopies`, following Rails' `users` drop), and
  migration `b7d4e2a9c1f0` removed the ones made before that. **Add any new
  `public` table or enum type to `SERVICE_TABLES` / `SERVICE_ENUMS`** in
  `api/src/osm/repository.py`, or new workspaces will carry copies of it.
  This is for this service's own tables only: tables ported from Rails stay
  out of it, because Rails may use their workspace copies (the notification
  tables in `6dafe2da5f69` must exist in every workspace schema).
* **Gap:** workspaces created from TDEI or from a file get their schema from
  `workspaces-importer`, which calls osm-rails through the gateway
  (`osm.internal…`), not this proxy, so the drop does not run for them yet
  (AB#4368).
* **A migration that touches every workspace schema must commit per schema.**
  There are ~1,900 of them on prod. The first version of `b7d4e2a9c1f0` did all
  its work in Alembic's one transaction, which holds a lock on every table,
  index, sequence and type it drops until commit. On prod (2026-10-02) that
  overflowed the lock table at ~250 schemas -- `out of shared memory`, i.e.
  `max_locks_per_transaction` -- and rolled everything back. Migrations run at
  startup (`run_migrations`), so the app exited with code 3 and Azure kept
  restarting it: prod was down ~4 hours, until pinned back to its previous
  image. Do each schema on its own connection and transaction
  (`merge_and_drop_copies` shows the pattern). That makes each schema atomic,
  lets an interrupted run resume, and lets one bad schema be reported without
  blocking startup. Visit only the schemas that need work, too: each costs a
  connection inside the startup time limit (`WEBSITES_CONTAINER_START_TIME_LIMIT`,
  230s by default).
* **Stage passing is not proof at prod's scale.** Stage had 161 copied schemas
  and the one-transaction migration fit; prod had ~250 and did not. For anything
  whose cost grows with the number of workspaces, test at least prod's count --
  `tests/integration/test_drop_workspace_table_copies.py` builds 200 schemas,
  which fails on the old code with prod's exact error. Before restarting prod
  onto a new migration, snapshot what it will change, and know the image to
  roll back to (images are tagged by commit).

### How OSM authenticates, and the TDEI token bridge

* **osm-rails** authenticates API calls *only* via **doorkeeper OAuth2**: it
  looks the bearer token up in `oauth_access_tokens` (`token` →
  `resource_owner_id` → `users.id`). Doorkeeper stores tokens **plaintext**
  (`SecretStoring::Plain`), so the raw JWT matches directly. It has **no**
  TDEI/JWT auth path.
* **cgimap** has both: the oauth2 lookup *and* a custom TDEI path
  (`get_user_id_for_tdei_token`, which verifies the JWT and matches
  `users.auth_uid`).

To make TDEI tokens work against osm-rails without forking it, the **token
bridge** (`_bridge_token_to_osm` in `api/core/security.py`) mirrors a validated
TDEI JWT into `oauth_access_tokens` — on the cache-miss path of `validate_token`
(so ~once per token, not per request). Gated by `WS_OSM_TOKEN_BRIDGE_ENABLED`.
It auto-provisions everything: a dedicated **system user** (`WS_OSM_SYSTEM_USER_*`)
to own the doorkeeper `oauth_applications` row it creates (keyed by
`WS_OSM_OAUTH_CLIENT_UID`; `oauth_applications.owner_id` is a NOT-NULL FK to
`users`, hence the system user), the caller's `users` row, and the plaintext
`oauth_access_tokens` row (`expires_in` from the JWT `exp`;
`ON CONFLICT (token) DO UPDATE` so re-presenting reactivates it). On token
rotation (new `jti`) the superseded token is revoked. Since the token then lives
in `oauth_access_tokens`, both osm-rails and cgimap authenticate it via plain
OAuth2 — cgimap's custom TDEI path becomes redundant.

### Provisioning gotcha: `pass_crypt` must be 8..255 chars

The OSM `User` model has `validates :pass_crypt, :length => 8..255`. When the
backend provisions a `users` row, **`pass_crypt` must be 8–255 chars** (use a
random throwaway — TDEI manages auth, so it's never used to log in). A too-short
value (the old `'none'`) makes the user *invalid*. This is silent for **cgimap**
operations — cgimap runs no Rails validations — but breaks any **osm-rails**
operation that re-validates the author via `validates :author, :associated =>
true`: notably `POST /api/0.6/changeset/{id}/comment` and note comments. The
comment fails to save (no `id`), then rendering it throws *"Unable to serialize
… without an id"*. Both provisioning paths (`_ensure_osm_user`,
`_provision_users_from_tdei`) set a valid `pass_crypt`; migration
`alembic_osm/versions/f3a7b9c1d2e4` heals legacy short rows. General principle:
a backend-provisioned `users` row must satisfy OSM's `User` validations (also
`display_name` 3..255 + unique, `email` present + unique) or Rails operations
that touch it will fail even though cgimap operations succeed.

## Testing

Two layers, both fast and dependency-free (no Postgres, PostGIS, Docker, or
network). `tests/README.md` has the full reference; the essentials:

* **Unit** (`tests/unit/`) — pure logic and individual classes (permission
  rules, schema/DTO behavior, a repository in isolation).
* **Integration** (`tests/integration/`) — real HTTP requests driven through
  the real FastAPI app: routing, auth wiring, repositories, serialization.

### The mocking boundary is the "data fetcher", not the repository

Integration tests run the **real** routes and repositories. Only three things
are swapped out, via `app.dependency_overrides` and a fake:

1. `get_task_session` / `get_osm_session` → a `FakeSession` (in
   `tests/support/fakes.py`) that returns pre-programmed `FakeResult`s instead
   of running SQL. This is the data-fetcher boundary: everything above the
   `AsyncSession` runs for real.
2. `validate_token` → a real `UserInfo` built by `tests/support/factories.py`
   (skips JWT decode + the TDEI call; the permission logic is still real).
3. `api.main._osm_client` → a streamable mock transport (proxy tests only;
   `tests/support/http.py`).

Because the mock is at the session level, **queue results in the order the
repository issues queries**. Routes that touch both DBs queue on both
`task_session` and `osm_session`. Builders: `rows()`, `empty()`, `affected(n)`,
`mappings()`, `scalar(v)`, and `raises(exc)` (drives 500 paths). The
`error_client` fixture turns unhandled exceptions into 500 responses (httpx's
ASGI transport re-raises by default).

### `@test:` comment outlines

Modules carry `# @test:` comments describing intended coverage. They are the
spec for the test suite; when adding behavior, add matching `@test:` lines and
tests. Treat the docstring/attribute comments as authoritative when they and
the code disagree — file a fix rather than silently matching the code.

### Known behavior discrepancy: read endpoints return 404, not 403

Several `@test:` comments on read endpoints (get workspace, list teams, quest
and imagery GETs) specify a **403** when the caller lacks access. The code
enforces access via `WorkspaceRepository.getById`, which raises **404
NotFound** when the workspace is missing *or* inaccessible — so "not a member"
currently surfaces as 404 on those routes. The tests assert the actual 404
behavior and flag this in their docstrings. If 403 is the intended contract,
that is a code change in the read routes, not a test change.

### SQLModel + Pyright

SQLModel declares columns as plain annotations (e.g. `id: int | None`) rather
than `Mapped[int]`, so Pyright reads `Column == value` as `bool` and flags
`where()`/`exec()`/`select()`/`selectinload` calls and `result.rowcount`. These
are framework false positives. Suppress them with **targeted, inline**
`# pyright: ignore[<rule>]` comments at the specific offending call sites (e.g.
`# pyright: ignore[reportArgumentType]` on a `.where(Column == value)` line) —
not blanket file-level `# pyright:` directives, which would hide genuine errors
of those rules elsewhere in the file. Note Black may wrap a long query line and
move a trailing comment off the flagged line; place the ignore on the line
Pyright actually reports (often the inner `== value` line) so it survives
formatting. Keep `api/` and `tests/` at zero Pyright errors.

### Alembic enum migrations

Postgres `ENUM` types must be created/dropped idempotently. Declare the enum
with `create_type=False` and manage it explicitly with
`enum.create(op.get_bind(), checkfirst=True)` / `enum.drop(..., checkfirst=True)`
so a migration is safe whether or not the type already exists (and never
double-creates it via implicit table DDL).

