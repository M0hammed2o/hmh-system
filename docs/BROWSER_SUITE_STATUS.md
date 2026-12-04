# The browser suite: what runs, what does not, and exactly why

**2026-12-02, updated 2026-12-03.** Nine Playwright specs, 68 cases, run
against a throwaway database on a local stack. This file exists because "ten
cases are not runnable" is not a useful statement on its own — it does not say
what they need, or whether supplying it would mean inventing records.

**58 of the 68 are runnable**, and the ten that are not are all in
`full-system-audit`, all wanting a fixture no committed seeder provides; the
section below says exactly what, and that none of it is client data.

What has actually been observed, rather than inferred: the 54 pre-existing
runnable cases passed on **2026-12-02**, and the four `mr-email` cases passed on
**2026-12-03**. The later change touched `ProcurementPage.tsx`, which the
`pending-charges` spec also loads, so that group is re-run after any change to
it rather than assumed — a passing count from yesterday is evidence about
yesterday's code.

The `mr-email` group added on 2026-12-03 earned its place immediately: it
failed 2 of 4 and the failure was a real defect the API tests could not see.
Skipping the supplier email completed step 3 and left step 4 `WAITING`, and the
pipeline hides its quote entry box while a step is `WAITING` — so the request
moved off step 3 and still offered no way to record the quotation, which is the
whole point of skipping. The API test asserted `current_step > 3`, which was
true. **That is the argument for keeping a browser suite at all.**

## How to run it

The specs' fixtures are **mutually exclusive**, which is why they had never all
run in one pass. `pending-charges` asks for the mixed batch seeded against an
empty database; `full-system-audit` needs the connected demo, whose extra
projects and documents are precisely what breaks `pending-charges`. So they run
in groups, each against a freshly rebuilt `hmh_audit`:

| Group | Specs | Cases | Seeders |
|---|---|---|---|
| procurement | external-procurement, money-position, batch-review, pending-charges | 36 | `seed_external_procurement_audit`, `seed_mixed_batch_demo` |
| mr-email | skip-supplier-email | 4 | `seed_procurement_demo` |
| fuel | fuel-storage-manage | 11 | `seed_fuel_storage_audit` |
| vehicle | vehicle-cost-delete, cost-editing | 7 | `seed_vehicle_cost_audit` |
| full-system | full-system-audit | 10 | **none yet** — see below |

The credential now comes from the environment on both sides: one value seeds the
account and is passed as `AUDIT_PASSWORD`. That is deliberate. Before, the
password was whatever `seed_owner.py` hardcoded, so the suite depended on a
literal in a script — and when that literal went away the suite would have
broken for a reason that looks like a product fault.

Set `AUDIT_EMAIL`, `AUDIT_PASSWORD`, `AUDIT_BASE_URL`, and for
`full-system-audit` also `AUDIT_BACKEND_ORIGIN`.

## Defects in the harness, not the product

**The login cascade.** `auth_service` locks an account for 30 minutes after 5
failed attempts, and every spec logs in once *per case*. So one early failure
burns five attempts and every later case fails at `waitForURL` with no hint
why — a whole run reading as a product regression caused by one transient. The
fix is not to weaken the lockout. It is to **prove the credential works once,
before any spec starts**: the runner logs in over HTTP and stops the run if that
fails, so a failure after that point is known not to be a credential problem.

**The login rate limiter, which was the bigger half of the "login cascade"
above** (found 2026-12-04). `AUTH_RATE_LIMIT_PER_MINUTE` is 10 per IP per
minute and covers `/auth/login` and `/auth/refresh` *together*, while signing
in calls both — so one sign-in costs two. A 36-case group spends about 72 in
five minutes and runs out again and again. The refused case stays on the login
screen until `waitForURL` gives up at 30 seconds, which reads as a failure of
whatever that case was testing.

It is distinguishable from the lockout by the account row: when this is the
cause, `failed_login_attempts` is 0 and `locked_until` is NULL. Three
consecutive runs failed three *different* sets of cases, which is the tell —
**a stable defect fails the same case; a wandering one points at a shared
budget.** The runner now raises the limit for the throwaway stack only; the
product default stays 10 and the limiter is still enforced there.

It also exposed a real product defect, which is the clearest argument for
keeping this suite: the 429 body is `{"detail": ...}` while auth errors are
`{"message": ...}`, and the sign-in screen read only `message` — so every
rate-limited sign-in told the user their password was wrong. Fixed, with
tests, in the same change.

**`DEBUG` inherited from the developer's `.env`.** `hmh-backend/.env` sets
`DEBUG=true`, and the runner starts uvicorn from that directory, so pydantic
loaded it. That turns on SQLAlchemy echo: 13.7MB of SQL written synchronously
to stdout from inside the event loop in a five-minute run — measured, not
estimated. The runner now forces `DEBUG=false`, which also made the group 1.5
minutes faster.

**A spec that hardcoded half of its environment.** Three `full-system-audit`
cases called `http://127.0.0.1:8010` directly while the page base came from
`AUDIT_BASE_URL`. Those three called a port nothing was listening on and failed
for a reason unrelated to what they were written to check. The API base now
comes from the environment like everything else.

## The ten cases: exactly what they need

Every requirement below is **synthetic and satisfiable**. None of it requires
genuine client business records — the spec itself asks for descriptions reading
`Synthetic audit repair <n>`, which is the strongest possible evidence that
whoever wrote it intended a fabricated fixture.

| # | Case | Fixture required |
|---|---|---|
| 1 | five companies are real records | Company rows named `HMH Group`, `Minerat Construction & Civils`, `Kukhanya Kabusha`, `Premium Structures`, `Ophezulu` |
| 2 | project company selector is driven by the companies table | the same five, plus at least one project referencing one of them |
| 3 | repair history paginates | vehicle `ND 411 AUD` with **35** repairs, each described `Synthetic audit repair <n>`, enough to fill more than one page |
| 4 | an older repair can be edited and persists | one of those 35, on a page after the first |
| 5 | R5 000 settled in two instalments | vehicle `ND 722 AUD` to exist. The case creates the repair and prices it at 5 000 **through the API itself**, so only the vehicle is needed |
| 6 | tyre and licence costs are not owed to the mechanic | a repair described `Service and new tyres (audit mixed costs)` carrying both a labour and a parts component |
| 7 | fuel timeline past the first ten | more than **10** fuel entries against `ND 411 AUD`, so the pager appears |
| 8 | Bypass Orders in the sidebar with its real service status | nothing — passes already |
| 9 | key screens render at 390×844 | nothing — passes already |
| 10 | one delivery reported once despite two BOQ rows | a BOQ with **two rows for the same item** totalling 500 allocated, and one delivery of 100 against it |

**Measured 2026-12-04, whole suite, one group at a time on a quiet machine**
(after the rate limiter and `DEBUG` were fixed in the harness):

| Group | Cases | Result |
|---|---|---|
| procurement | 36 | **36 passed** |
| mr-email | 4 | **4 passed** |
| fuel | 11 | **11 passed** |
| vehicle | 7 | **7 passed** |
| full-system-audit | 10 | 4 passed, **6 failed** |
| **Total** | **68** | **62 passed, 6 failed** |

The six failures are cases **3, 4, 5, 6, 7 and 10** in the table above — the
documented missing-fixture set, every one of them. Nothing else fails anywhere
in the suite, and no failure is a product defect.

Two figures in this file were wrong before and are now corrected: the fuel
group was recorded as 10/11 with its destructive cases blamed for consuming
each other's tanks, and it is **11/11**; the procurement group was recorded as
33/36. Both were the login rate limiter, not the specs. Four of the ten cases
below now pass rather than three.

Three of the ten used to pass incidentally, because they assert things the
connected demo happens to provide.

`seed_vehicle_cost_audit.py`, written for the vehicle group, already creates
`ND 411 AUD` — so cases 3, 4 and 7 need repairs and fuel entries added to a
vehicle that now exists, rather than a vehicle invented from scratch.

**Verdict: no genuine client information is required.** The remaining work is
one seeder of perhaps 150 lines: five companies, 35 synthetic repairs and 11
fuel entries on an existing vehicle, a second vehicle, one mixed-cost repair,
and a BOQ with a deliberately duplicated row. It is bounded, it is worth doing,
and it is not done here — which is a better statement than a green suite built
on assertions bent to fit whatever the demo seeder happened to leave behind.

## Known non-determinism, and what it actually is

- **The fuel group's destructive cases consume each other's fixtures.** Its later
  cases delete and deactivate tanks, and the seeder is idempotent *by name*, so
  it will not recreate a tank it still finds in a deactivated state. Whichever
  destructive case runs last fails for want of a tank. The honest fix is one
  tank per destructive case; re-seeding between cases would hide the ordering
  dependency rather than remove it.
- **Order within a spec matters** with `workers: 1`: Playwright runs a file in
  source order, so a read-only case placed after the destructive ones looks for
  data the spec has just removed. One such case was moved above them.
- **`aria-label` wins the accessible name.** Several buttons show "External
  invoice" and carry `aria-label="Capture an external supplier invoice"`, so a
  `name: /^External invoice$/` locator matches nothing. Tab buttons append their
  count, so `/^Money position$/` fails where `/^Money position/` works. Neither
  is a product fault; both read as one.

## Screenshots

Every spec takes its destination from an environment variable with a temporary
directory default. Five of them used to write into tracked repository
directories, so a browser run left PNGs of real-looking financial data in the
working tree where a careless `git add -A` would have committed them to a public
repository.
