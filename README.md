# GitRepoAPI

API FastAPI permettant d'exposer les repositories GitHub les plus populaires depuis PostgreSQL.

## Configuration

Copier le fichier d'exemple et renseigner les identifiants de la base de données :

```bash
cp .env.example .env
```

Variables attendues :

```env
POSTGRES_HOST=postgres
POSTGRES_PORT=5432
POSTGRES_DB=github_data
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgres
API_PORT=8000
```

## Démarrage

```bash
docker compose up --build
```

L'API est disponible sur :

```text
http://localhost:8000
```

## Endpoint

L'API expose le résultat de la requête suivante :

```sql
SELECT * FROM github.repositories
ORDER BY stars DESC, updated_at DESC
LIMIT 100;
```

via l'endpoint :

```http
GET /repositories
GET /repositories/top
```

Exemple :

```bash
curl "http://localhost:8000/repositories?limit=100"
```

Le service renvoie un JSON contenant les champs de `github.repositories` triés par `stars` puis `updated_at`.


## Profils GitHub (lecture seule)

Un administrateur demande la synchronisation d'un compte GitHub (`POST /profiles` de l'API de l'analyseur) ; le collecteur
écrit ses repos dans `github.repositories` et les liens dans `profiles.profile_repos`. L'API ne fait que lire le résultat
(schéma `profiles` créé par GitRepoSetup, `05_schema_profiles.sql` ; le rôle lecteur y a déjà accès en lecture).

```http
GET /profiles/{login}
GET /profiles/{login}/repositories?relation=starred|owned|watching&limit=100
```

- `{login}` : nom d'utilisateur GitHub (casse et `@` ignorés). Invalide → 422, profil pas encore synchronisé → 404.
- `/profiles/{login}` : identité (`display_name`, `avatar_url`, `html_url`, `synced_at`) et nombre de repos par lien dans `repos`
  (`starred`, `owned`, `watching`, `total` = repos distincts).
- `/profiles/{login}/repositories` : mêmes champs que `/repositories`, plus `relations` (liste des liens de ce profil avec le repo)
  et `interacted_at` (date la plus récente connue, `null` si inconnue). Un repo présent dans plusieurs listes n'apparaît qu'une fois.
  Tri : interaction la plus récente d'abord, puis étoiles. `limit` : 1 à 500 (100 par défaut).
- Si le schéma `profiles` n'est pas encore installé (API déployée avant GitRepoSetup), ces deux routes répondent 503 avec un message
  explicite ; le reste de l'API n'est pas affecté.

### Tests

```bash
pip install -r requirements-dev.txt
PROFILES_TEST_DB=1 POSTGRES_HOST=... POSTGRES_DB=... POSTGRES_USER=github_reader POSTGRES_PASSWORD=... pytest tests
```

Les tests demandent une base jetable initialisée par GitRepoSetup (compte administrateur `TEST_ADMIN_USER` / `TEST_ADMIN_PASSWORD`,
par défaut `postgres`, pour créer les données de test). Sans `PROFILES_TEST_DB=1`, ils sont ignorés.

## README of a repository

```http
GET /repositories/readme?id=<repository id>
GET /repositories/readme?full_name=owner/repo
```

Latest collected README (`github.readmes`, most recent `collected_at`) as markdown text: `{repository_id, full_name, commit_sha, collected_at, content, size, truncated}`.
`content` is cut at 300,000 characters (`truncated: true`). 404 if the repository is unknown or has no README, 422 if neither parameter is given.
The response is cacheable for one hour. Tests: `tests/test_readme.py` (same switches as the profile tests).
