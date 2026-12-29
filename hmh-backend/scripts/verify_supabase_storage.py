"""Prove the configured Supabase key works for everything the app stores.

Uses the app's own storage functions against the TEST project, on throwaway
objects it deletes again. Prints the kind of key, never the key. Needs
APP_ENV=test, SUPABASE_URL and SUPABASE_SERVICE_KEY; exits 1 on any failure.
"""

import os
import sys
import uuid
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

TEST_URL = "https://agihftzrdoamlvmwxjsb.supabase.co"


def run_checks() -> list[tuple[str, bool]]:
    from app.core import storage
    from app.core.config import settings
    from app.core.exceptions import StorageError

    base = settings.SUPABASE_URL.rstrip("/")
    name = f"attachments/storage-check/{uuid.uuid4().hex}.pdf"
    first, second = b"%PDF-1.4 first", b"%PDF-1.4 second"
    private_object = f"{base}/storage/v1/object/{settings.SUPABASE_PRIVATE_BUCKET}/{name}"
    results: list[tuple[str, bool]] = []
    stored: list[str] = []

    def check(label: str, passed: bool) -> None:
        results.append((label, bool(passed)))

    def served(url: str) -> bytes | None:
        response = httpx.get(url, timeout=30)
        return response.content if response.status_code == 200 else None

    def signable(path: str) -> bool:
        try:
            storage.create_signed_url(path)
            return True
        except StorageError:
            return False

    try:
        check("public bucket reachable", storage.verify_supabase_connection()["ok"])
        check("private bucket reachable and private", storage.verify_private_storage()["ok"])

        path = storage.save_upload(first, name, private=True)
        stored.append(path)
        in_supabase = path == f"supabase://{name}"
        check("private upload reaches Supabase, not local disk", in_supabase)
        if in_supabase:
            check("signed URL downloads the same bytes", served(storage.create_signed_url(path)) == first)
            storage.save_upload(second, name, private=True)
            signed = storage.create_signed_url(path)
            check("overwrite replaces the content", served(signed) == second)
            check("tampered signed URL refused", served(signed[:-6] + "AAAAAA") is None)
            check("private object refused without a key", served(private_object) is None)
            check("private object has no public URL",
                  served(private_object.replace("/object/", "/object/public/", 1)) is None)
            check("private delete succeeds", storage.delete_upload(path))
            stored.remove(path)
            # Ask storage itself. A link opened before the delete can be served
            # from Supabase's cache for a short while (about 30 seconds when
            # measured on 2026-12-29), so it says nothing about the object.
            check("deleted object is gone from storage", not signable(path))

        public = storage.save_upload(first, name)
        stored.append(public)
        check("public upload reaches Supabase and downloads", public.startswith(base) and served(public) == first)
        check("public delete succeeds", storage.delete_upload(public))
        stored.remove(public)
    finally:
        for path in stored:
            storage.delete_upload(path)
    return results


def main() -> int:
    if os.getenv("APP_ENV", "").lower() != "test" or os.getenv("SUPABASE_URL", "").rstrip("/") != TEST_URL:
        raise SystemExit("REFUSED: this check only runs against the TEST project with APP_ENV=test.")
    key = os.getenv("SUPABASE_SERVICE_KEY", "")
    print("key type:", "new secret key" if key.startswith("sb_secret_") else
          "legacy JWT" if key.startswith("eyJ") else "unrecognised")
    results = run_checks()
    for label, passed in results:
        print("PASS" if passed else "FAIL", label)
    return 0 if all(passed for _, passed in results) else 1


if __name__ == "__main__":
    sys.exit(main())
