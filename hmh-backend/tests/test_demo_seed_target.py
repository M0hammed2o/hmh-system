"""The demo seeder clears its database, so it must only ever accept TEST."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import seed_government_housing_test as seeder  # noqa: E402

REF = seeder.TEST_PROJECT_REF
OTHER = "abcdefghijklmnopqrst"
POOLER = "aws-0-eu-central-1.pooler.supabase.com"
GOOD = f"postgresql://postgres.{REF}:x@{POOLER}:5432/postgres"


@pytest.fixture
def hosted(monkeypatch):
    for key, value in {
        "APP_ENV": "test", "NODE_ENV": "test",
        "HMH_TEST_SEED_CONFIRM": seeder.SEED_BATCH, "HMH_TEST_SUPABASE_REF": REF,
        "HMH_TEST_DEMO_PASSWORD": "x" * 16, "HMH_TEST_DEMO_PIN": "0" * 6,
        "SUPABASE_URL": f"https://{REF}.supabase.co", "SUPABASE_SERVICE_KEY": "x",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("HMH_ALLOW_LOCAL_TEST_SEED", "HMH_TEST_SEED_DOCUMENTS"):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


@pytest.mark.parametrize("url", [GOOD, f"postgresql://postgres:x@db.{REF}.supabase.co:5432/postgres"])
def test_the_test_project_is_accepted(hosted, url):
    seeder.assert_test_target(url)


@pytest.mark.parametrize("url", [
    f"postgresql://postgres.{OTHER}:x@{POOLER}:5432/postgres",
    f"postgresql://postgres:x@db.{OTHER}.supabase.co:5432/postgres",
    f"postgresql://postgres.{OTHER}:x@{POOLER}:5432/{REF}",
    f"postgresql://postgres.{REF}:x@db.example.com:5432/postgres",
    f"postgresql://postgres:x@db.{REF}.supabase.co.example.com:5432/postgres",
])
def test_any_other_database_is_refused(hosted, url):
    with pytest.raises(SystemExit, match="REFUSED"):
        seeder.assert_test_target(url)


def test_the_environment_cannot_repoint_the_seeder(hosted):
    hosted.setenv("HMH_TEST_SUPABASE_REF", OTHER)
    with pytest.raises(SystemExit, match="pinned"):
        seeder.assert_test_target(f"postgresql://postgres.{OTHER}:x@{POOLER}:5432/postgres")


@pytest.mark.parametrize("key,value", [
    ("APP_ENV", "production"), ("NODE_ENV", "production"), ("HMH_TEST_SEED_CONFIRM", ""),
    ("HMH_TEST_DEMO_PASSWORD", ""), ("HMH_TEST_DEMO_PIN", "2468"),
    ("SUPABASE_URL", f"https://{OTHER}.supabase.co"), ("SUPABASE_SERVICE_KEY", ""),
])
def test_each_guard_refuses_on_its_own(hosted, key, value):
    hosted.setenv(key, value)
    with pytest.raises(SystemExit, match="REFUSED"):
        seeder.assert_test_target(GOOD)


def test_loopback_needs_explicit_permission(hosted):
    url = "postgresql://postgres:x@127.0.0.1:5432/demo"
    with pytest.raises(SystemExit, match="loopback"):
        seeder.assert_test_target(url)
    hosted.setenv("HMH_ALLOW_LOCAL_TEST_SEED", "true")
    seeder.assert_test_target(url)
