import os
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg2
from fastapi import APIRouter, FastAPI, HTTPException, Query
from psycopg2 import errors as pg_errors
from psycopg2.extras import RealDictCursor
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

APP_VERSION = os.getenv("APP_VERSION", "dev")

start_time = datetime.now()

app = FastAPI(title="GitRepoReco API", version=APP_VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:4200/",               # dev Angular
        "http://api.reporeco.duckdns.org/",     # site de l'api
        "http://reporeco.duckdns.org/",         # site principal
        "http://api.gitreporeco.duckdns.org/",  # API GitRepoReco
        "http://gitreporeco.duckdns.org/",      # site principal GitRepoReco
    ],
    allow_methods=["GET"],
    allow_headers=["*"],
)

def get_db_config() -> dict[str, Any]:
    return {
        "host": os.getenv("POSTGRES_HOST", "localhost"),
        "port": int(os.getenv("POSTGRES_PORT", "5432")),
        "dbname": os.getenv("POSTGRES_DB", "github_data"),
        "user": os.getenv("POSTGRES_USER", "postgres"),
        "password": os.getenv("POSTGRES_PASSWORD", "postgres"),
    }


def get_connection():
    config = get_db_config()
    return psycopg2.connect(**config, connect_timeout=10)


def _serialize_value(v: Any) -> Any:
    if isinstance(v, timedelta):
        total = int(v.total_seconds())
        sign = "-" if total < 0 else ""
        h, rem = divmod(abs(total), 3600)
        m, s = divmod(rem, 60)
        return f"{sign}{h:02d}:{m:02d}:{s:02d}"
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    return v


def _serialize_row(row: dict) -> dict:
    return {k: _serialize_value(v) for k, v in row.items()}


def _serialize_rows(rows: list) -> list:
    return [_serialize_row(dict(r)) for r in rows]


@app.get("/")
def read_root() -> dict[str, Any]:
    return {
        "service": "GitRepoReco API",
        "message": "Use /repositories or /repositories/top to fetch the top GitHub repositories.",
    }


@app.get("/health")
def healthcheck() -> dict[str, Any]:
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return {"status": "ok", "uptime": str(datetime.now() - start_time)}
    except Exception as exc:  # pragma: no cover - defensive guard for runtime DB failure
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc


@app.get("/repositories")
@app.get("/repositories/top")
def list_top_repositories(
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict[str, Any]:
    query = "SELECT * FROM github.repositories ORDER BY stars DESC, updated_at DESC LIMIT %s"

    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, (limit,))
                rows = cur.fetchall()

        return {
            "limit": limit,
            "count": len(rows),
            "items": [dict(row) for row in rows],
        }
    except Exception as exc:  # pragma: no cover - defensive guard for runtime DB failure
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc

README_MAX_CHARS = 300_000       # safeguard: a few READMEs are several MB; the website only needs a readable text


@app.get("/repositories/readme")
def get_repository_readme(
    id: str | None = Query(default=None, max_length=100, description="Repository id (github.repositories.id)"),
    full_name: str | None = Query(default=None, max_length=200, description="owner/repo, used when no id is given"),
) -> dict[str, Any]:
    """Latest collected README of a repository (markdown text), by `id` or by `full_name`.
    404 if the repository is unknown or has no README; `truncated` is true when the text was cut at README_MAX_CHARS."""
    if not id and not full_name:
        raise HTTPException(status_code=422, detail="Provide `id` or `full_name`.")
    where, param = ("r.id = %s", id) if id else ("lower(r.full_name) = lower(%s)", full_name)
    query = f"""
        SELECT r.id AS repository_id, r.full_name, d.commit_sha, d.collected_at,
               left(d.content, %s) AS content, length(d.content) AS size
        FROM github.repositories r
        JOIN LATERAL (
            SELECT commit_sha, collected_at, content FROM github.readmes
            WHERE repository_id = r.id AND content IS NOT NULL AND content <> ''
            ORDER BY collected_at DESC NULLS LAST, id DESC LIMIT 1
        ) d ON TRUE
        WHERE {where}
        LIMIT 1
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query, (README_MAX_CHARS, param))
                row = cur.fetchone()
    except Exception as exc:  # pragma: no cover - defensive guard for runtime DB failure
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc
    if row is None:
        raise HTTPException(status_code=404, detail="No README collected for this repository.")
    out = _serialize_row(dict(row))
    out["truncated"] = out["size"] > README_MAX_CHARS
    return JSONResponse(out, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/version")
async def get_version():
    return {
        "version": APP_VERSION
    }


# ---------------------------------------------------------------------------
# Profils GitHub (lecture seule)
#
# Un administrateur demande la synchronisation d'un compte GitHub (POST /profiles de l'API de l'analyseur) ; le collecteur
# récupère ses repos (mis en favori, possédés, suivis) et les écrit dans github.repositories + profiles.profile_repos.
# Ces routes ne font que LIRE le résultat (schéma `profiles`, créé par GitRepoSetup : 05_schema_profiles.sql).
# ---------------------------------------------------------------------------

PROFILE_LOGIN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,38}$")      # identique à la contrainte CHECK du schéma
PROFILE_RELATIONS = ("starred", "owned", "watching")

profiles_router = APIRouter(prefix="/profiles", tags=["profiles"])


def _profile_key(login: str) -> str:
    key = login.strip().lstrip("@").lower()
    if not PROFILE_LOGIN_RE.match(key):
        raise HTTPException(status_code=422, detail="Invalid GitHub username (letters, digits, '-' and '_' only, 39 characters max).")
    return key


def _profiles_unavailable(exc: Exception) -> HTTPException:
    if isinstance(exc, (pg_errors.UndefinedTable, pg_errors.InvalidSchemaName, pg_errors.InsufficientPrivilege)):
        return HTTPException(status_code=503, detail="Profiles are not available yet: the database schema is not up to date "
                                                      "(05_schema_profiles.sql and role scripts from GitRepoSetup).")
    return HTTPException(status_code=503, detail=f"Unable to query database: {exc}")


@profiles_router.get("/{login}")
def get_profile(login: str) -> dict[str, Any]:
    """Profil GitHub synchronisé : identité et nombre de repos par type de lien (starred, owned, watching).
    404 si ce compte n'a pas (encore) été synchronisé."""
    key = _profile_key(login)
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT login, display_name, avatar_url, html_url, synced_at FROM profiles.profiles WHERE login = %s", (key,))
                profile = cur.fetchone()
                if profile is None:
                    raise HTTPException(status_code=404, detail="Unknown profile: not synchronized yet.")
                cur.execute("SELECT relation, count(*) AS n FROM profiles.profile_repos WHERE login = %s GROUP BY relation", (key,))
                counts = {r: 0 for r in PROFILE_RELATIONS}
                counts.update({row["relation"]: row["n"] for row in cur.fetchall()})
                cur.execute("SELECT count(DISTINCT repository_id) FROM profiles.profile_repos WHERE login = %s", (key,))
                counts["total"] = cur.fetchone()["count"]
        return {**_serialize_row(dict(profile)), "repos": counts}
    except HTTPException:
        raise
    except Exception as exc:
        raise _profiles_unavailable(exc) from exc


@profiles_router.get("/{login}/repositories")
def get_profile_repositories(
    login: str,
    relation: str | None = Query(default=None, description="starred, owned or watching; omit for all"),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    """Repos d'un profil, avec les mêmes champs que /repositories (github.repositories) plus `relations` (liens de CE profil
    avec le repo) et `interacted_at` (date la plus récente connue : mise en favori, création...). Les plus récents d'abord."""
    key = _profile_key(login)
    if relation is not None and relation not in PROFILE_RELATIONS:
        raise HTTPException(status_code=422, detail=f"Invalid relation: expected one of {', '.join(PROFILE_RELATIONS)}.")
    having = "HAVING %s = ANY(array_agg(relation))" if relation else ""
    query = f"""
        SELECT r.*, p.relations, p.interacted_at
        FROM (
            SELECT repository_id,
                   array_agg(relation ORDER BY relation) AS relations,
                   max(interacted_at)                    AS interacted_at
            FROM profiles.profile_repos
            WHERE login = %s
            GROUP BY repository_id
            {having}
        ) p
        JOIN github.repositories r ON r.id = p.repository_id
        ORDER BY p.interacted_at DESC NULLS LAST, r.stars DESC, r.id
        LIMIT %s
    """
    params: tuple[Any, ...] = (key, relation, limit) if relation else (key, limit)
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT 1 FROM profiles.profiles WHERE login = %s", (key,))
                if cur.fetchone() is None:
                    raise HTTPException(status_code=404, detail="Unknown profile: not synchronized yet.")
                cur.execute(query, params)
                rows = cur.fetchall()
        return {"login": key, "relation": relation, "limit": limit, "count": len(rows), "items": [dict(row) for row in rows]}
    except HTTPException:
        raise
    except Exception as exc:
        raise _profiles_unavailable(exc) from exc


app.include_router(profiles_router)


# ---------------------------------------------------------------------------
# Monitoring router
# ---------------------------------------------------------------------------

monitoring_router = APIRouter(prefix="/monitoring", tags=["monitoring"])


@monitoring_router.get("/general")
def monitoring_general() -> dict[str, Any]:
    """Informations générales sur l'instance PostgreSQL."""
    query = """
        SELECT
            version()                              AS version,
            pg_postmaster_start_time()             AS start_time,
            NOW() - pg_postmaster_start_time()     AS uptime,
            current_setting('max_connections')::int AS max_connections,
            (SELECT count(*) FROM pg_stat_activity WHERE state = 'active') AS active_connections,
            (SELECT count(*) FROM pg_stat_activity)                        AS total_connections
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                row = cur.fetchone()
        return _serialize_row(dict(row))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc


@monitoring_router.get("/databases")
def monitoring_databases() -> dict[str, Any]:
    """Taille des bases de données."""
    query = """
        SELECT
            datname                                              AS database,
            pg_database_size(datname)                           AS size_bytes,
            pg_size_pretty(pg_database_size(datname))           AS size
        FROM pg_database
        WHERE datistemplate = false
        ORDER BY pg_database_size(datname) DESC
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                rows = cur.fetchall()
        return {"count": len(rows), "items": _serialize_rows(rows)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc


@monitoring_router.get("/schemas")
def monitoring_schemas() -> dict[str, Any]:
    """Nombre de tables par schéma."""
    query = """
        SELECT
            schemaname,
            count(*) AS table_count
        FROM pg_tables
        WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
        GROUP BY schemaname
        ORDER BY schemaname
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                rows = cur.fetchall()
        return {"count": len(rows), "items": _serialize_rows(rows)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc


@monitoring_router.get("/tables")
def monitoring_tables() -> dict[str, Any]:
    """Statistiques des tables utilisateur, y compris sans droits de lecture."""
    query = """
        SELECT
            schemaname,
            relname                                                                   AS table_name,
            has_table_privilege(format('%I.%I', schemaname, relname), 'SELECT')      AS can_read,
            n_live_tup                                                                AS estimated_rows,
            n_dead_tup                                                                AS dead_rows,
            seq_scan,
            idx_scan,
            n_tup_ins                                                                 AS inserts,
            n_tup_upd                                                                 AS updates,
            n_tup_del                                                                 AS deletes,
            CASE
                WHEN has_table_privilege(format('%I.%I', schemaname, relname), 'SELECT')
                THEN pg_total_relation_size(quote_ident(schemaname) || '.' || quote_ident(relname))
                ELSE NULL
            END                                                                       AS total_size_bytes,
            CASE
                WHEN has_table_privilege(format('%I.%I', schemaname, relname), 'SELECT')
                THEN pg_indexes_size(quote_ident(schemaname) || '.' || quote_ident(relname))
                ELSE NULL
            END                                                                       AS index_size_bytes
        FROM pg_stat_user_tables
        ORDER BY total_size_bytes DESC NULLS LAST
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                rows = cur.fetchall()
        return {"count": len(rows), "items": _serialize_rows(rows)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc


@monitoring_router.get("/cache")
def monitoring_cache() -> dict[str, Any]:
    """Taux de cache (buffer hit ratio) global."""
    query = """
        SELECT
            sum(blks_hit)   AS cache_hits,
            sum(blks_read)  AS disk_reads,
            ROUND(
                100.0 * sum(blks_hit) /
                NULLIF(sum(blks_hit) + sum(blks_read), 0),
                2
            ) AS cache_hit_ratio
        FROM pg_stat_database
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                row = cur.fetchone()
        return _serialize_row(dict(row))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc


@monitoring_router.get("/active-queries")
def monitoring_active_queries() -> dict[str, Any]:
    """Requêtes actuellement en cours d'exécution."""
    query = """
        SELECT
            pid,
            datname,
            usename,
            state,
            now() - query_start          AS duration,
            wait_event_type,
            wait_event,
            LEFT(query, 200)             AS query
        FROM pg_stat_activity
        WHERE state = 'active'
          AND pid <> pg_backend_pid()
        ORDER BY query_start
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                rows = cur.fetchall()
        return {"count": len(rows), "items": _serialize_rows(rows)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc


@monitoring_router.get("/rate-limit/latest")
def monitoring_rate_limit_latest() -> dict[str, Any]:
    """Dernière entrée de monitoring.rate_limit_usage."""
    query = """
        SELECT
            id,
            timestamp,
            limit_value,
            remaining,
            used,
            cost,
            reset_at,
            operation_name
        FROM monitoring.rate_limit_usage
        ORDER BY timestamp DESC
        LIMIT 1
    """
    try:
        with get_connection() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(query)
                row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="No rate limit data found")
        return _serialize_row(dict(row))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Unable to query database: {exc}") from exc


app.include_router(monitoring_router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
    )