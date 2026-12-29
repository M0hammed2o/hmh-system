"""Storage must work with legacy service_role JWTs and new sb_secret_ keys.

The stand-in server applies Supabase's documented rule: an opaque key is only
valid in `apikey`, and one in the bearer header is refused as a bad JWT.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from app.core import storage  # noqa: E402
from app.core.config import settings  # noqa: E402
from verify_supabase_storage import run_checks  # noqa: E402

LEGACY = "eyJ.legacy.jwt"
SECRET = "sb_secret_for_this_test_only"


@pytest.fixture
def supabase(monkeypatch, tmp_path):
    objects, valid = {}, {"keys": {LEGACY, SECRET}}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body=b""):
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorised(self):
            bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
            apikey = self.headers.get("apikey", "")
            if bearer:
                return bearer.startswith("eyJ") and bearer in valid["keys"]
            return apikey.startswith("sb_secret_") and apikey in valid["keys"]

        def handle_any(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            route = self.path.removeprefix("/storage/v1")
            if route.startswith("/object/public/hmh-uploads/") and self.command == "GET":
                found = objects.get(route.removeprefix("/object/public/"))
                return self.reply(200, found) if found else self.reply(404)
            if route.startswith("/object/sign/") and self.command == "GET":
                name, _, token = route.removeprefix("/object/sign/").partition("?token=")
                found = objects.get(name) if token == "signed-token" else None
                return self.reply(200, found) if found else self.reply(400)
            if not self.authorised():
                return self.reply(401, b'{"message":"Invalid Compact JWS"}')
            if route.startswith("/bucket/"):
                return self.reply(200, json.dumps({"public": route.endswith("hmh-uploads")}).encode())
            if route.startswith("/object/sign/"):
                name = route.removeprefix("/object/sign/")
                if name not in objects:
                    return self.reply(400, b'{"code":"NoSuchKey"}')
                return self.reply(200, json.dumps({"signedURL": f"/object/sign/{name}?token=signed-token"}).encode())
            name = route.removeprefix("/object/")
            if self.command == "PUT":
                objects[name] = body
            elif self.command == "DELETE":
                objects.pop(name, None)
            return self.reply(200, b"{}")

        do_GET = do_PUT = do_POST = do_DELETE = handle_any

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "SUPABASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(settings, "SUPABASE_PRIVATE_BUCKET", "hmh-evidence-private")
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path))
    yield monkeypatch, objects, valid
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("key", [LEGACY, SECRET, f" {SECRET}\n"])
def test_every_storage_operation_works(supabase, key):
    monkeypatch, objects, _ = supabase
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_KEY", key)
    results = run_checks()
    assert len(results) == 12
    assert [label for label, passed in results if not passed] == []
    assert objects == {}, "the check left objects behind"


def test_each_key_travels_in_one_header_only(monkeypatch):
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_KEY", LEGACY)
    assert storage._auth_headers() == {"Authorization": f"Bearer {LEGACY}"}
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_KEY", SECRET)
    assert storage._auth_headers() == {"apikey": SECRET}


def test_a_revoked_key_is_reported_rather_than_hidden(supabase):
    monkeypatch, _, valid = supabase
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_KEY", LEGACY)
    valid["keys"] = {SECRET}
    results = dict(run_checks())
    assert results["private upload reaches Supabase, not local disk"] is False
