"""
A locally stored document must be readable by the thing that processes it.

The defect
----------
`_save_to_disk` returns a *web* path -- "/uploads/<relative>" -- while the bytes
go to `UPLOAD_DIR/<relative>`. Those are different strings, and the extraction
pipeline treated the stored path as a filesystem path. Because "/uploads/..."
begins with a slash, `os.path.isabs` calls it absolute, so no `UPLOAD_DIR` join
was ever attempted; the file was not found; processing fell through to fetching
a signed URL, which exists only for `supabase://` paths; and every document
failed with a message about signed URLs for a file sitting on the same disk.

How it stayed hidden: the measurements that mattered called `analyse_document`
directly with the bytes already in hand, which skips the storage round trip
entirely. Running the real `upload_document` then `process_document` against a
populated database is what showed it -- 20 documents, 20 failures, every one
reading `create_signed_url only supports private 'supabase://' stored paths`.
With the fix, the same 20 produce 18 classifications and 34 line items.

Production sets Supabase, so this never broke the live site. It broke every
deployment without it, which is every developer and every CI run.
"""

import os

import pytest

from app.core import storage


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.settings, "UPLOAD_DIR", str(tmp_path), raising=False)
    return tmp_path


def test_a_saved_file_can_be_found_again(upload_dir):
    """
    The round trip, which is the whole property: save bytes, get a stored path
    back, and be able to open the file that path refers to.
    """
    stored = storage._save_to_disk(b"%PDF-1.4 invoice", "ai_import/batch-1/doc.pdf")
    assert stored.startswith("/uploads/"), stored

    resolved = storage.local_path_for(stored)
    assert resolved is not None, "a path that was just written resolved to nothing"
    assert os.path.isfile(resolved)
    with open(resolved, "rb") as fh:
        assert fh.read() == b"%PDF-1.4 invoice"


def test_the_stored_path_is_not_a_filesystem_path(upload_dir):
    """
    Naming the trap directly, because it is the reason the bug existed: the
    stored path looks absolute and is not, and treating it as a filesystem
    path finds nothing.
    """
    stored = storage._save_to_disk(b"x", "ai_import/batch-1/doc.pdf")
    assert os.path.isabs(stored), "the trap is that this looks absolute"
    assert not os.path.isfile(stored), "and that opening it directly fails"
    assert os.path.isfile(storage.local_path_for(stored))


@pytest.mark.parametrize("hostile", [
    "/uploads/../../etc/passwd",
    "/uploads/ai_import/../../../secrets.env",
    "/uploads/..%2f..%2fetc%2fpasswd",
])
def test_a_stored_path_cannot_escape_the_upload_directory(upload_dir, hostile):
    """
    A stored path is data. The resolver has to refuse one that climbs out,
    the same way the delete path always has -- it would now be used to *read*
    files, which makes it worth its own test.
    """
    assert storage.local_path_for(hostile) in (None, ) or \
        storage.local_path_for(hostile).startswith(os.path.realpath(str(upload_dir)))


def test_a_remote_path_is_not_mistaken_for_a_local_one(upload_dir):
    assert storage.local_path_for("supabase://ai_import/batch/doc.pdf") is None
    assert storage.local_path_for("https://example.invalid/doc.pdf") is None
    assert storage.local_path_for("") is None


def test_the_import_service_reads_a_locally_stored_document(upload_dir, monkeypatch):
    """
    The end the pipeline actually calls. `_local_copy` has to return both a
    path and the bytes: the deterministic parser and the OCR strategy read
    from a path, and vision reads bytes, so a missing path quietly reduced the
    pipeline to whichever strategy took bytes.
    """
    from app.services import ai_import_service as svc

    monkeypatch.setattr(svc.settings, "UPLOAD_DIR", str(upload_dir), raising=False)
    stored = storage._save_to_disk(b"%PDF-1.4 delivery note",
                                   "ai_import/batch-2/dn.pdf")

    class _Doc:
        stored_path = stored
        file_name = "dn.pdf"

    path, content = svc._local_copy(_Doc())
    assert content == b"%PDF-1.4 delivery note"
    assert path and os.path.isfile(path)


def test_a_missing_local_file_does_not_claim_a_signed_url_is_the_problem(
    upload_dir, monkeypatch
):
    """
    When the file genuinely is not there, the failure should not be reported
    as a signed-URL problem -- that message sent this investigation in the
    wrong direction for a while.
    """
    from app.services import ai_import_service as svc

    monkeypatch.setattr(svc.settings, "UPLOAD_DIR", str(upload_dir), raising=False)

    class _Doc:
        stored_path = "/uploads/ai_import/batch-3/never-written.pdf"
        file_name = "never-written.pdf"

    path, content = svc._local_copy(_Doc())
    assert path is None and content is None
