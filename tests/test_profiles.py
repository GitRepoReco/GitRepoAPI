"""Tests des routes /profiles (lecture seule) sur un vrai PostgreSQL initialisé par GitRepoSetup (05_schema_profiles.sql).

Activés par PROFILES_TEST_DB=1 + POSTGRES_* (compte LECTEUR, comme en production) + TEST_ADMIN_* (compte administrateur de la
base jetable : sert uniquement à créer les données de test). Les tests créent des lignes `api-*` / `API_*` et ne suppriment que celles-là."""
import os
import sys

import pytest

if os.getenv("PROFILES_TEST_DB") != "1":
    pytest.skip("PROFILES_TEST_DB=1 + POSTGRES_* (base jetable initialisée par GitRepoSetup)", allow_module_level=True)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import psycopg2                                                          # noqa: E402
from fastapi.testclient import TestClient                                # noqa: E402

from app.main import app                                                 # noqa: E402


def _admin():
    return psycopg2.connect(host=os.environ["POSTGRES_HOST"], port=int(os.getenv("POSTGRES_PORT", "5432")), dbname=os.environ["POSTGRES_DB"],
                            user=os.getenv("TEST_ADMIN_USER", "postgres"), password=os.getenv("TEST_ADMIN_PASSWORD", "postgres"))


def _wipe(cur):
    cur.execute("DELETE FROM profiles.profile_repos WHERE login LIKE 'api-%'")
    cur.execute("DELETE FROM profiles.profiles WHERE login LIKE 'api-%'")
    cur.execute("DELETE FROM profiles.requests WHERE login LIKE 'api-%'")
    cur.execute("DELETE FROM github.repositories WHERE id LIKE 'API_%'")


@pytest.fixture(scope="module", autouse=True)
def data():
    conn = _admin()
    cur = conn.cursor()
    _wipe(cur)
    for i in (1, 2, 3, 35, 36, 37, 38):
        cur.execute("INSERT INTO github.repositories (id, name, full_name, description, stars, forks, language, topics, languages, owner_login, "
                    "created_at, updated_at) VALUES (%s, %s, %s, %s, %s, 1, 'Python', %s, '[]'::jsonb, 'someone', now(), now())",
                    (f"API_{i}", f"repo{i}", f"someone/repo{i}", f"Dépôt n°{i} — é à ü", {1: 1000, 2: 900, 3: 940}.get(i, 5 * i), ["ml", "web"]))
    cur.execute("INSERT INTO profiles.requests (login, status, n_repos, finished_at) VALUES ('api-maelig', 'done', 6, now()) RETURNING id")
    rid = cur.fetchone()[0]
    cur.execute("INSERT INTO profiles.profiles (login, display_name, avatar_url, html_url, request_id) "
                "VALUES ('api-maelig', 'Maelig', 'https://a/m.png', 'https://github.com/api-maelig', %s)", (rid,))
    cur.executemany("INSERT INTO profiles.profile_repos (login, repository_id, relation, interacted_at) VALUES ('api-maelig', %s, %s, %s)", [
        ("API_1", "starred", "2026-03-01T10:00:00Z"), ("API_2", "starred", "2026-02-01T10:00:00Z"), ("API_3", "starred", None),
        ("API_1", "owned", "2025-01-01T00:00:00Z"), ("API_35", "owned", "2024-05-05T00:00:00Z"),
        ("API_36", "watching", None), ("API_37", "watching", None)])
    cur.execute("INSERT INTO profiles.profiles (login, display_name) VALUES ('api-vide', NULL)")
    cur.execute("INSERT INTO profiles.requests (login, status) VALUES ('api-attente', 'pending')")     # demandé, pas encore synchronisé
    conn.commit()
    yield
    _wipe(conn.cursor())
    conn.commit()
    conn.close()


@pytest.fixture(scope="module")
def client():
    return TestClient(app)


def ids(resp):
    return [r["id"] for r in resp.json()["items"]]


class TestProfile:
    def test_identite_et_comptes(self, client):
        r = client.get("/profiles/api-maelig")
        assert r.status_code == 200
        body = r.json()
        assert body["login"] == "api-maelig" and body["display_name"] == "Maelig" and body["html_url"] == "https://github.com/api-maelig"
        assert body["repos"] == {"starred": 3, "owned": 2, "watching": 2, "total": 6}      # API_1 est à la fois starred et owned
        assert body["synced_at"].startswith("20")

    def test_login_insensible_a_la_casse_et_a_l_arobase(self, client):
        assert client.get("/profiles/API-Maelig").json()["login"] == "api-maelig"
        assert client.get("/profiles/%40api-maelig").status_code == 200

    def test_profil_sans_repo(self, client):
        r = client.get("/profiles/api-vide")
        assert r.status_code == 200 and r.json()["repos"] == {"starred": 0, "owned": 0, "watching": 0, "total": 0}
        assert r.json()["display_name"] is None

    def test_inconnu_ou_pas_encore_synchronise(self, client):
        assert client.get("/profiles/api-inconnu").status_code == 404
        assert client.get("/profiles/api-attente").status_code == 404                       # demande en cours : pas encore de profil

    @pytest.mark.parametrize("bad", ["bad%20login", "-x", "a" * 40, "%24%24"])
    def test_login_invalide(self, client, bad):
        assert client.get(f"/profiles/{bad}").status_code == 422
        assert client.get(f"/profiles/{bad}/repositories").status_code == 422


class TestRepositories:
    def test_tous_les_repos_tries_du_plus_recent_au_plus_ancien(self, client):
        r = client.get("/profiles/api-maelig/repositories")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 6 and body["relation"] is None and body["login"] == "api-maelig"
        # 1 (2026-03) > 2 (2026-02) > 35 (2024) puis sans date : par étoiles décroissantes (3: 940, 37: 185, 36: 180)
        assert ids(r) == ["API_1", "API_2", "API_35", "API_3", "API_37", "API_36"]

    def test_un_repo_present_dans_deux_listes_n_apparait_qu_une_fois_avec_ses_deux_liens(self, client):
        items = {x["id"]: x for x in client.get("/profiles/api-maelig/repositories").json()["items"]}
        assert items["API_1"]["relations"] == ["owned", "starred"]
        assert items["API_1"]["interacted_at"].startswith("2026-03-01")                       # la plus récente des deux dates
        assert items["API_36"]["relations"] == ["watching"] and items["API_36"]["interacted_at"] is None

    @pytest.mark.parametrize("relation, expected", [
        ("starred", ["API_1", "API_2", "API_3"]), ("owned", ["API_1", "API_35"]), ("watching", ["API_37", "API_36"])])
    def test_filtre_par_lien(self, client, relation, expected):
        r = client.get(f"/profiles/api-maelig/repositories?relation={relation}")
        assert ids(r) == expected and r.json()["relation"] == relation
        if relation == "owned":                                  # le filtre ne cache pas les autres liens du repo
            assert {x["id"]: x["relations"] for x in r.json()["items"]}["API_1"] == ["owned", "starred"]

    def test_limite(self, client):
        assert ids(client.get("/profiles/api-maelig/repositories?limit=2")) == ["API_1", "API_2"]
        assert client.get("/profiles/api-maelig/repositories?limit=0").status_code == 422
        assert client.get("/profiles/api-maelig/repositories?limit=501").status_code == 422

    def test_relation_invalide(self, client):
        assert client.get("/profiles/api-maelig/repositories?relation=forked").status_code == 422

    def test_profil_vide_ou_inconnu(self, client):
        r = client.get("/profiles/api-vide/repositories")
        assert r.status_code == 200 and r.json()["items"] == [] and r.json()["count"] == 0
        assert client.get("/profiles/api-inconnu/repositories").status_code == 404

    def test_meme_forme_que_la_liste_des_repos(self, client):
        """Le front réutilise les mêmes cartes : chaque repo a EXACTEMENT les champs de /repositories, plus deux."""
        profile_item = client.get("/profiles/api-maelig/repositories?limit=1").json()["items"][0]
        top_item = client.get("/repositories?limit=1").json()["items"][0]
        assert set(profile_item) - set(top_item) == {"relations", "interacted_at"}
        assert set(top_item) <= set(profile_item)
        assert profile_item["topics"] == ["ml", "web"] and "é à ü" in profile_item["description"]

    def test_ne_modifie_rien(self, client):
        with _admin() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM profiles.profile_repos WHERE login = 'api-maelig'")
            before = cur.fetchone()[0]
        client.get("/profiles/api-maelig"); client.get("/profiles/api-maelig/repositories")
        with _admin() as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM profiles.profile_repos WHERE login = 'api-maelig'")
            assert cur.fetchone()[0] == before


class TestBaseNonPreteOuDroitsAbsents:
    """API déployée avant la mise à jour de GitRepoSetup : message clair, et le reste de l'API continue de répondre."""

    def test_schema_absent(self, client, monkeypatch):
        monkeypatch.setenv("POSTGRES_DB", "postgres")           # une base où le schéma `profiles` n'existe pas
        monkeypatch.setenv("POSTGRES_USER", os.getenv("TEST_ADMIN_USER", "postgres"))
        monkeypatch.setenv("POSTGRES_PASSWORD", os.getenv("TEST_ADMIN_PASSWORD", "postgres"))
        for url in ("/profiles/api-maelig", "/profiles/api-maelig/repositories"):
            r = client.get(url)
            assert r.status_code == 503 and "GitRepoSetup" in r.json()["detail"], r.text
        assert client.get("/version").status_code == 200

    def test_role_sans_droit_sur_profiles(self, client, monkeypatch):
        with _admin() as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("DROP ROLE IF EXISTS api_noaccess")
                cur.execute("CREATE ROLE api_noaccess LOGIN PASSWORD 'x'")
                cur.execute("SELECT format('GRANT CONNECT ON DATABASE %I TO api_noaccess', current_database())")
                cur.execute(cur.fetchone()[0])
        try:
            monkeypatch.setenv("POSTGRES_USER", "api_noaccess")
            monkeypatch.setenv("POSTGRES_PASSWORD", "x")
            r = client.get("/profiles/api-maelig")
            assert r.status_code == 503 and "GitRepoSetup" in r.json()["detail"], r.text
        finally:
            with _admin() as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    cur.execute("DROP OWNED BY api_noaccess")
                    cur.execute("DROP ROLE api_noaccess")
