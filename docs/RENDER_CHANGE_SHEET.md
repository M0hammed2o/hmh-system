# Render change sheet — deploying the merged backend

**For whoever holds Render dashboard access.** Every step is a dashboard action
or a `curl`. Nothing here needs the codebase open, and nothing here prints a
secret.

Service: **`hmh-backend`** · `https://hmh-backend-uhzu.onrender.com`
Deploys from: **`main`** · Target commit: **`c4bdd00`** (merge `1d0a776`)

---

## Where things stand right now

Verified read-only against production, 2026-12-04 01:00 UTC:

| | |
|---|---|
| Backend serving | `b518d6fc1e08` — the PR #14 merge of 3 Dec 06:33 |
| Database revision | `0088` applied, `migration_in_sync: true` |
| `/health/ready` | **404** — the new gate is not deployed yet |
| `/material-requests/{id}/skip-email` | **404** — the new route is not deployed yet |
| Frontend (Vercel) | **already serving `c4bdd00`** |

The frontend is one release ahead of the backend. That is survivable by design
— the new buttons turn a 404 into a plain sentence — but the material request
that prompted this work stays stuck on step 3 until the backend deploys.

**`main`'s Alembic head is 0088 and production already has 0088.** This release
contains no schema change. The migration step will do nothing, which is the
safest possible first outing for it.

---

## 0. Pre-flight — do these two checks BEFORE deploying

### 0a. `SECRET_KEY` — this one can stop the deploy dead

The new build **refuses to start** if `SECRET_KEY` looks like a development
placeholder. That is deliberate: the old default is 59 characters and published
in the repository, so a service that never set `SECRET_KEY` would have booted
and signed every token with a value anyone can read.

In **Environment**, confirm `SECRET_KEY` is set and that it:

- is **not** the repository's development default;
- contains **none** of: `dev_secret`, `change_before_production`, `changeme`,
  `change-me`, `not-a-real-secret`, `not_a_real_secret`, `placeholder`,
  `your-secret`, `secret-key-here`;
- is at least **32 characters**;
- uses at least **8 distinct characters**.

**Do not paste the value anywhere, including back to me.** Just confirm it
passes.

If it fails any of those, it must be replaced **before** deploying — and
replacing it **signs out every user immediately**, because tokens are stateless
and verified against this key. Do that at a quiet moment and tell staff to
expect one sign-in.

> If the deploy is attempted with a failing key, the build starts, the app
> refuses to boot, the health check never passes and **Render keeps the current
> version serving**. So the failure mode is a failed deploy, not an outage —
> but it is avoidable by checking first.

### 0b. Database backup

Take a backup and **confirm it is restorable** before step 3. This release
migrates nothing, so the risk is low, but the backup is the rollback for
everything else.

---

## 1. Pre-Deploy Command  *(set now — affects the next deploy only)*

**Settings → Build & Deploy → Pre-Deploy Command:**

```
alembic upgrade head
```

This is the fix for the 3 December authentication outage: new code met an old
schema because nothing ran migrations on deploy. A pre-deploy command runs
**once per deploy** and fails the deploy on its own.

**Do not** chain it onto the Start Command instead. A start command runs on
every start — including an autoscale event or a platform restart — so chaining
it lets an unrelated restart begin a migration.

---

## 2. Start Command  *(confirm only — no change expected)*

```
uvicorn main:app --host 0.0.0.0 --port $PORT
```

If it currently contains `alembic upgrade head &&`, remove that part — step 1
is where migrations now live.

---

## 3. Health Check Path — **leave it as `/health` for now**

This is the trap in this release. `/health/ready` **does not exist** on the
running build (confirmed 404 above). Point the health check at it before
deploying and the live, working service instantly starts failing its own health
check.

**It gets changed in step 6, after the build that serves it is live.**

---

## 4. Auto-Deploy — leave **off**

The frontend auto-deploys from the same branch and the backend has to go first.

---

## 5. Deploy

**Manual Deploy → Deploy latest commit** (`c4bdd00`).

Watch for: pre-deploy runs and reports nothing to do (expected at 0088), then
the app starts. If it exits at startup complaining about configuration, that is
step 0a — the previous version keeps serving.

---

## 6. Verify, then switch the health check

```bash
curl -s https://hmh-backend-uhzu.onrender.com/health/ready
```

Expect **HTTP 200** and `"migration_in_sync": true`.

- **404** → still deploying. Wait. Do not change the health check.
- **503** → read the body. It says whether the revision mismatches or the
  reading is stale. Do not change the health check.

Only once it answers 200: **Settings → Health & Alerts → Health Check Path**:

```
/health/ready
```

From then on a build whose schema does not match never takes traffic — the
previous version keeps serving instead. That is the permanent guard against a
repeat of 3 December.

---

## 7. Confirm the release

```bash
# the new commit is serving
curl -s https://hmh-backend-uhzu.onrender.com/health/db

# the route that unsticks the material request now exists.
# 401 is the correct answer here — it proves the route is present.
# 404 means it is still missing.
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  https://hmh-backend-uhzu.onrender.com/api/v1/material-requests/00000000-0000-0000-0000-000000000000/skip-email
```

Then, signed in as an office user, open the Cornubia request that was stuck on
step 3 and press **Skip Email**. It should move to step 4 and record the skip.
That is the end-to-end confirmation that matters.

---

## 8. Optional, and a spending decision — AI extraction

Extraction currently runs degraded on purpose: documents are stored, hashed,
de-duplicated and queued for human review, and read with local OCR only.
Measured on the twenty historical documents: 18/20 classified, 34/55 material
lines, and **no figure returned that disagrees with the document** — it declines
rather than guesses.

To enable the AI path, add in **Environment**:

| Key | Value |
|---|---|
| `ANTHROPIC_API_KEY` | the key — dashboard only, never in a file |
| `ANTHROPIC_WORKSPACE_ID` | **only** if the key is organisation-scoped rather than created inside a workspace |

An organisation-scoped key without the workspace id is refused with
HTTP 400 *"not scoped to a workspace"*.

Leave **`AI_IMPORT_AUTO_POST_ENABLED=false`**. Nothing reaches stock, supplier
balances or the ledger without a person approving it, and turning that on is a
business decision taken on measured accuracy, not a deployment setting.

Afterwards, signed in, check:

```
GET /api/v1/ai-import/service-status
```

It reports exactly which integrations are configured.

---

## 9. One thing I could not verify, and you can

`GET /api/v1/ai-import/service-status` needs a signed-in user, which I do not
have. Please read it after the deploy and confirm `storage` reports Supabase
rather than local disk.

The strong indication is that it already does: the build refuses to start
outside development unless `SUPABASE_URL` and `SUPABASE_SERVICE_KEY` are both
set, that guard has been in the code since August and is in the running build,
and the service is up with `APP_ENV=production`. So Supabase must be
configured. Worth seeing stated by the service rather than inferred.

---

## Rollback

| Symptom | Action |
|---|---|
| App will not start | Previous version is still serving. Fix the configuration; do not change the health check. |
| Started but misbehaving | **Manual Deploy → Deploy a specific commit → `b518d6fc1e08`**. Safe: this release changes no schema, so the old code fits the current database. |
| Health check switched too early | Set Health Check Path back to `/health`. |

Because there is no migration in this release, rollback is a code rollback
only. The database needs no restore.
