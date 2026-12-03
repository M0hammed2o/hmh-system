"""
Print this build's API route list, without a database or a network.

Why this exists
---------------
"Which commit is production actually running?" has no easy answer here.
`/health` reported a hardcoded `"version": "1.0.0"` for a long time and `/docs`
is disabled, so neither identifies a build. On 2026-12-02 the only way to
establish it was to compare the live `/openapi.json` against candidate commits
built offline -- and that comparison is what revealed the production backend
running pre-0083 code behind a frontend built from a much later merge, with
every invoice line item call on the live site returning 404.

The comparison identifies a commit rather than merely agreeing with one,
because the candidates differ: the live backend matched `origin/main` exactly at
473 paths while the feature branch differed by 9 routes and PR #12 by 12.

Two uses:

1. **Before a merge**, to see whether the release adds routes the live backend
   does not serve yet -- which is the window of 404s that
   `docs/DEPLOYMENT_PROCESS.md` step 0 is about.
2. **After a deploy**, to confirm the live route set is the one you shipped.

Usage
-----
    cd hmh-backend
    python scripts/dump_openapi.py                 # count and write paths.json
    python scripts/dump_openapi.py --out /tmp/p.json
    python scripts/dump_openapi.py --compare https://hmh-backend-uhzu.onrender.com

`--compare` fetches that host's live `/openapi.json` and prints the set
difference both ways. It needs network access; the default mode needs none.

FastAPI will build `app.openapi()` against a dummy `DATABASE_URL` without
connecting to anything, which is what makes this safe to run anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)


def build_paths() -> list[str]:
    """This build's sorted route list. No database, no network."""
    os.chdir(BACKEND)
    sys.path.insert(0, BACKEND)
    # Values chosen only to satisfy configuration validators. Nothing connects:
    # the port is unroutable on purpose, so a bug that tried to would fail loudly
    # rather than quietly reading a real database.
    os.environ.setdefault("APP_ENV", "test")
    os.environ.setdefault("DATABASE_URL", "postgresql+psycopg2://u:p@127.0.0.1:1/x")
    os.environ.setdefault("SECRET_KEY", "x" * 40)
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")

    import main  # noqa: E402  -- imported after the environment is set

    return sorted(main.app.openapi().get("paths", {}))


def live_paths(base_url: str) -> list[str]:
    import httpx

    url = base_url.rstrip("/") + "/openapi.json"
    response = httpx.get(url, timeout=60.0)
    response.raise_for_status()
    return sorted(response.json().get("paths", {}))


def main_() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="paths.json", help="where to write the path list")
    parser.add_argument(
        "--compare",
        metavar="BASE_URL",
        help="also fetch this host's live /openapi.json and diff the two sets",
    )
    args = parser.parse_args()

    mine = build_paths()
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(mine, handle, indent=0)
    print(f"this build serves {len(mine)} paths -> {args.out}")

    if not args.compare:
        return 0

    try:
        theirs = live_paths(args.compare)
    except Exception as exc:  # noqa: BLE001 - a failed fetch is a reportable result
        print(f"could not read {args.compare}: {exc}", file=sys.stderr)
        return 2

    here, there = set(mine), set(theirs)
    print(f"live serves {len(there)} paths")

    if here == there:
        print("EXACT MATCH -- the deployed build serves this build's route set")
        return 0

    missing = sorted(here - there)
    extra = sorted(there - here)
    if missing:
        print(f"\nnot live yet ({len(missing)}) -- a frontend calling these would 404:")
        for path in missing:
            print("  +", path)
    if extra:
        print(f"\nlive but not in this build ({len(extra)}) -- live is AHEAD of you:")
        for path in extra:
            print("  -", path)
    # A difference is the finding, not a failure of this script.
    return 1


if __name__ == "__main__":
    raise SystemExit(main_())
