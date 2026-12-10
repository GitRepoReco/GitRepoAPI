"""Tests of GET /repositories/readme on a real PostgreSQL initialized by GitRepoSetup (same switches as test_profiles.py)."""
import os
import sys

import pytest

if os.getenv("PROFILES_TEST_DB") != "1":
    pytest.skip("PROFILES_TEST_DB=1 + POSTGRES_* (disposable database initialized by GitRepoSetup)", allow_module_level=True)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import psycopg2                                                          # noqa: E402
from fastapi.testclient import TestClient                                # noqa: E402

from app import main                                                     # noqa: E402


def _admin():
    return psycopg2.connect(host=os.environ["POSTGRES_HOST"], port=int(os.getenv("POSTGRES_PORT", "5432")), dbname=os.environ["POSTGRES_DB"],
                            user=os.getenv("TEST_ADMIN_USER", "postgres"), password=os.getenv("TEST_ADMIN_PASSWORD", "postgres"))


def _wipe(cur):
    cur.execute("DELETE FROM github.readmes WHERE repository_id LIKE 'RDM_%'")
    cur.execute("DELETE FROM github.repositories WHERE id LIKE 'RDM_%'")


@pytest.fixture(scope="module", autouse=True)
def data():
    conn = _admin()
    cur = conn.cursor()
    _wipe(cur)
    for i in (1, 2, 3):
        cur.execute("INSERT INTO github.repositories (id, name, full_name, stars, forks, language, topics, languages, owner_login, created_at, updated_at) "
                    "VALUES (%s, %s, %s, 1, 1, 'Python', %s, '[]'::jsonb, 'someone', now(), now())", (f"RDM_{i}", f"readme{i}", f"Someone/Readme{i}", ["x"]))
    cur.executemany("INSERT INTO github.readmes (repository_id, commit_sha, content, collected_at) VALUES (%s, %s, %s, %s)", [
        ("RDM_1", "aaa", "# Old title", "2026-01-01T00:00:00"),
        ("RDM_1", "bbb", "# New title\n\nCaf\u00e9 \u2014 text", "2026-02-01T00:00:00"),
        ("RDM_3", "ccc", "", "2026-02-01T00:00:00"),                    # empty README: same as none
    ])
    conn.commit()
    yield
    _wipe(conn.cursor())
    conn.commit()
    conn.close()


@pytest.fixture(scope="module")
def client():
    return TestClient(main.app)


def test_latest_readme_by_id(client):
    r = client.get("/repositories/readme", params={"id": "RDM_1"})
    assert r.status_code == 200
    b = r.json()
    assert b["content"].startswith("# New title") and "Caf\u00e9" in b["content"] and b["commit_sha"] == "bbb"
    assert b["full_name"] == "Someone/Readme1" and b["truncated"] is False and b["size"] == len(b["content"])
    assert "max-age" in r.headers["cache-control"]


def test_by_full_name_ignores_case(client):
    assert client.get("/repositories/readme", params={"full_name": "someone/README1"}).json()["repository_id"] == "RDM_1"


def test_missing_cases(client):
    assert client.get("/repositories/readme", params={"id": "RDM_2"}).status_code == 404         # repository without README
    assert client.get("/repositories/readme", params={"id": "RDM_3"}).status_code == 404         # empty README
    assert client.get("/repositories/readme", params={"id": "nope"}).status_code == 404
    assert client.get("/repositories/readme").status_code == 422


def test_long_readme_is_truncated(client, monkeypatch):
    monkeypatch.setattr(main, "README_MAX_CHARS", 5)
    b = client.get("/repositories/readme", params={"id": "RDM_1"}).json()
    assert b["content"] == "# New" and b["truncated"] is True and b["size"] > 5
