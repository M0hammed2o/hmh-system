# Deploying HMH Construction OS

How a release reaches production without breaking it. This is the standing
process; `docs/RELEASE_PLAN_0088.md` is the worked example for one specific
release.

Written for whoever is deploying — the owner, or a developer with dashboard
access.

---

## The one rule

**The backend and its migrations go first. Always.**

Not a preference. The frontend calls routes that only exist in a newer backend,
and the backend needs a schema that only exists after its migrations. Deploy in
any other order and production serves a frontend asking for things that are not
there.

---

## Why this needs writing down: the platforms behave differently

| | Platform | Deploys on a merge to `main`? |
|---|---|---|
| Frontend | Vercel (`app.hmhgroup.co.za`) | **Yes, automatically** |
| Backend | Render (`hmh-backend`) | **No** — `autoDeploy` is off |

That asymmetry is the whole problem. **A merge to `main` ships the frontend and
nothing else.** The backend stays exactly where it was until somebody deploys it
by hand, and nothing anywhere complains.

It has caused a production incident twice:

- **2026-12-02.** PR #12 merged. The frontend began calling four routes the
  backend did not serve. Each returned 404.
- **2026-12-03.** Worse, and not actually caused by the merge — see the incident
  below. Every login returned 500.

---

## The sequence

### 0. Before you merge anything

**Check whether the frontend in this release needs a backend that is not live
yet.** If it does, the window between the Vercel deploy and your backend deploy
is a window of 404s.

```bash
# What the live backend serves
curl -s https://hmh-backend-uhzu.onrender.com/openapi.json \
  | python -c "import sys,json; print(len(json.load(sys.stdin)['paths']))"

# What this build expects it to serve
python scripts/dump_openapi.py . /tmp/paths.json   # see docs/DEPLOYMENT_BASELINE_2026-12-02.md
```

If those differ, the release has new routes, and you want **the backend deployed
before the merge lands**, or the frontend build held back (below).

### 1. Back up the database

Take a snapshot of the Render Postgres instance and **confirm it completed**.

This is the only rollback for a migration. `alembic downgrade` is **not** one:
0088's downgrade drops `credit_note_allocations`, and 0086's drops
`user_company_access` and `users.company_scope`.

### 2. Deploy the backend

With `preDeployCommand: alembic upgrade head` set (see **Dashboard settings**),
the migration runs before the new version takes traffic, and a migration failure
fails the deploy rather than leaving a running service on a stale schema.

Watch the deploy log for:

```
migration=IN_SYNC applied=0088 expects=0088
```

A mismatch is logged as `ERROR migration=MISMATCH` and names both revisions.

### 3. Confirm the backend before letting the frontend near it

```bash
curl -s https://hmh-backend-uhzu.onrender.com/health/ready
```

- **200** with `"migration_in_sync": true` → good.
- **503** → the schema is not what this build expects. The body names both
  revisions and what to run. **Do not deploy the frontend.**

Then confirm the route set is the one you expect, and that an ordinary request
works:

```bash
# A real login should give 401 on a bad password -- never 500.
# A 500 here means the schema is wrong even if /health says ok.
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  https://hmh-backend-uhzu.onrender.com/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  --data '{"email":"nobody@example.invalid","password":"wrong"}'
```

That single check is what the 2026-12-03 incident needed and nobody had.

### 4. Deploy or promote the frontend

If Vercel already auto-deployed it on the merge, it is live and this step is
already done — which is exactly why step 0 matters.

### 5. Confirm the pair

```bash
curl -s https://hmh-backend-uhzu.onrender.com/health      # commit + expects
curl -s https://hmh-backend-uhzu.onrender.com/health/db   # applied + in_sync
```

Both should name the same commit you just deployed, and `migration_in_sync`
must be `true`.

---

## Dashboard settings — `render.yaml` is not applied automatically

**The `hmh-backend` service was created in the Render dashboard, not from the
blueprint.** Nothing in `render.yaml` reaches it. Treat the file as the intended
configuration and keep the dashboard matching it by hand.

This is not a theoretical gap. `render.yaml` declared a fail-closed start
command of `alembic upgrade head && uvicorn ...` for months. The service's
actual Start Command was `uvicorn main:app --host 0.0.0.0 --port $PORT`. Anybody
reading the repository would have concluded migrations ran on every deploy. They
had not run for at least two releases.

Three settings, each marked `FIX` in `render.yaml`:

| Setting | Value | Why |
|---|---|---|
| Pre-Deploy Command | `alembic upgrade head` | Migrations get their own step that fails the deploy on its own. Needs a paid instance type. |
| Health Check Path | `/health/ready` | The release gate. `/health` reports liveness and answered `"ok"` for the entire 2026-12-03 incident. |
| Start Command | `uvicorn main:app --host 0.0.0.0 --port $PORT` | Plain, now that migrations have their own step. |

**Why the migration is not chained onto the start command.** A start command
runs on *every* start — an autoscale event, a platform-initiated restart, a
crash loop — so chaining means an unrelated restart can begin a migration. A
pre-deploy command runs once per deploy.

If the service is on a plan without pre-deploy commands, run
`alembic upgrade head` from the Render shell as a deliberate step **before**
promoting the new build. Never chain it onto the start command.

`tests/test_deployment_readiness.py` asserts all three in `render.yaml`, so the
file cannot drift back silently — but no test can see your dashboard.

---

## Releasing PR #15 — the exact order

> ### Where this release actually is, as at 2026-12-04 01:00 UTC
>
> **PR #15 was merged at 2026-12-03 22:55 UTC** (merge commit `1d0a776`, final
> branch commit `c4bdd00`). So steps 1-5 below are partly history: the merge has
> happened and **we are inside the Step 5 window** — frontend live, backend not.
>
> Verified against production, read-only, at 01:00 UTC:
>
> | Check | Result |
> |---|---|
> | Backend commit serving | `b518d6fc1e08` — the pre-PR-#15 build |
> | `GET /health` | 200, `env=production`, `expects_migration=0088` |
> | `GET /health/db` | `applied_migration=0088`, `migration_in_sync=true` |
> | `GET /health/ready` | **404** — not deployed yet, exactly as predicted |
> | `POST /material-requests/{id}/skip-email` | **404** — route absent |
> | Frontend bundle | Vercel has shipped `c4bdd00`: the Skip Email button, the `skip-email` call and its 404 guard are all present and serving |
>
> So the window's cost is confirmed in the live system rather than assumed: the
> button is visible, its route is absent, and the guard sentence is the one that
> renders. **Nothing in production is broken by this state** — but the material
> request that prompted the work is still stuck on step 3 until the backend
> deploys, because the endpoint that unsticks it is in that build.
>
> One risk is now measured and gone: `main`'s Alembic head is **0088** and
> production has 0088 applied, so the new Pre-Deploy Command migrates nothing on
> this deploy. There is no schema change in this release at all.
>
> **Remaining actions: steps 1, 3, 6, 7, 8.** Step 5's merge is done.

This release is the awkward one, because it **introduces** the health check it
wants the platform to use. Getting the order wrong takes production down.

> **The trap.** `/health/ready` does not exist on the release currently running.
> Point the Health Check Path at it *before* deploying, and the live service
> starts failing its own health check immediately — on a build that is working
> fine. Render then treats a healthy service as unhealthy.
>
> **So the health check path is changed last, after the build that serves it is
> live and answering.**

The service is dashboard-managed on a paid Starter instance, so pre-deploy
commands are available.

### Step 1 — set the Pre-Deploy Command (safe to do now)

```
alembic upgrade head
```

Affects the *next* deploy only; nothing changes about the running service. On
this deploy it is a no-op, because production is already at 0088 — which is the
best possible first outing for it.

### Step 2 — leave the Health Check Path alone

It stays `/health` for now. Changing it here is the trap above.

### Step 3 — confirm the Start Command

It should already be exactly:

```
uvicorn main:app --host 0.0.0.0 --port $PORT
```

No change is expected. **Do not** add `alembic upgrade head &&` to it — step 1
is where migrations now live.

### Step 4 — leave Auto-Deploy off

Still off, deliberately, until the release automation exists. The backend must
be able to go first, and auto-deploy would race the frontend it has to precede.

### Step 5 — merge PR #15, then deploy the backend immediately

Merging ships the frontend at once via Vercel. The backend does not ship until
you deploy it, and Render deploys from `main`, so the merge has to come first.
**That window is unavoidable; it is bounded by how fast you start the backend
deploy.**

What the window actually costs, which is little:

- The **Skip Email** button is visible and its route is not there yet. Pressing
  it changes nothing and shows: *"Skipping the supplier email is not available
  on the server yet — it arrives with the next backend deployment. Nothing has
  been changed."* A 404 or 405 is turned into that sentence specifically so this
  window is safe rather than confusing.
- The **company access panel** silently renders nothing, because it treats a
  404 as "nothing to show".
- Everything already in production is untouched. This release adds routes; it
  changes no existing one.

### Step 6 — verify the new build before changing the health check

```bash
curl -s https://hmh-backend-uhzu.onrender.com/health/ready
```

Expect **200** with `"migration_in_sync": true` and the new commit. If this 404s,
the backend has not finished deploying — **wait**. If it 503s, read the reason;
do not proceed.

### Step 7 — now switch the Health Check Path

```
/health/ready
```

Safe only now, because the running build serves it. From here on, a build whose
migrations have not run never becomes healthy.

### Step 8 — confirm nothing broke

```bash
curl -s https://hmh-backend-uhzu.onrender.com/health      # liveness, commit
curl -s https://hmh-backend-uhzu.onrender.com/health/db   # applied revision
```

Then press **Skip Email** on a test request and confirm it moves to step 4.

### If step 7 goes wrong

Set the Health Check Path back to `/health`. It is a dashboard field, takes
effect immediately, and needs no deploy. That is the entire rollback for this
step, which is why it is last.

---

## The gate, and what it does not cover

`GET /health/ready` returns **503** whenever the applied Alembic revision is not
the one the running build expects. With `healthCheckPath` pointed at it, an
un-migrated build never becomes healthy, so the platform keeps the previous
version serving.

What it protects: deploying code ahead of its schema. What it does **not**
protect:

- **The frontend running ahead of the backend.** Different platform, no gate.
  Step 0 is the only control.
- **A schema change made by hand** under a running build. It is noticed within
  60 seconds and the gate closes, which is right, but by then it has happened.
- **Anything in the Vercel project.** No equivalent check exists there.

---

## Holding the frontend back

When a release has frontend changes that need a backend that is not live yet,
and you cannot deploy the backend first, stop Vercel from shipping on merge.

`Likely:` in the Vercel project, under Git settings, either turn off automatic
deployment for the production branch or set an Ignored Build Step, then promote
the build by hand once the backend is confirmed. I have not been able to verify
the exact control names — that dashboard is not something I can read — so treat
the names as a pointer and the intent as the instruction.

`hmh-frontend/vercel.json` has no `git` section, so **nothing in the repository
currently governs this.** It is entirely a project setting.

---

## When it goes wrong

| Symptom | Likely cause | Action |
|---|---|---|
| `/health/ready` 503, names two revisions | Migrations did not run | Run `alembic upgrade head` in the Render shell. Check the Pre-Deploy Command. |
| Login returns 500 | Schema behind the code — a column the ORM declares is missing | Same. Read `/health/db` for the applied revision. |
| Scattered 404s on new screens | Frontend ahead of backend | Deploy the backend. |
| Deploy fails at the pre-deploy step | A migration failed | Read the log. **Do not** bypass the step. The migrations are guarded with `IF NOT EXISTS`, so a corrected re-run is normally safe. |
| `/health` fine, features broken | You are looking at the wrong check | `/health` is liveness only. Use `/health/ready` and `/health/db`. |

---

## The 2026-12-03 incident, as the worked example

Every control above exists because of one of these links in the chain.

1. `render.yaml` declared a migration step. The service did not use it. **Nobody
   could see the difference.**
2. So migrations stopped running on deploy, and nothing noticed for two
   releases.
3. The database sat at **0082** while `main` moved to **0088**.
4. The database revision was recorded in a handover as `Derived: 0085` —
   reasoned from the start command being fail-closed, never read. That reasoning
   was wrong in exactly the way that the missing step made it wrong.
5. PR #14 merged. Vercel shipped the frontend. Render did not ship the backend.
6. The backend was later deployed, reaching code that expects 0088 against a
   schema at 0082.
7. Migration 0086 adds `users.company_scope`. The ORM declares it; every
   authenticated request reads `users`. **Every login returned 500.**
8. `/health` reported `"status": "ok"` throughout.

The fix was `alembic upgrade head` — forward, additive, about a minute. The
diagnosis was fast only because PR #12 had added the applied revision to
`/health/db` days earlier, and that endpoint shipped in the very deploy that
exposed the problem.

**The lesson worth keeping** is item 4. A derived number stood in for a reading
for two releases, and the derivation rested on the one assumption that was
false. Read the revision. It is one HTTP request.
