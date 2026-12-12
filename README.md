# sport-suite

[![ci](https://github.com/untitled114/sport-suite/actions/workflows/ci.yml/badge.svg)](https://github.com/untitled114/sport-suite/actions/workflows/ci.yml)

A data platform for NBA and MLB player statistics: it loads games, box scores, rosters and
pitch-level data from public sources into PostgreSQL, builds features from them, projects
MLB player stat lines, and keeps the reference data needed to check features for drift.

In numbers: 37 named SQL queries (21 NBA, 16 MLB), 14 schema files, 13 dated migrations and
2,135 tests, which cover 99% of the code and, but for the query-planning check, need no
database and no network.

Much of the work is SQL. The schemas, the dated migrations, the dbt models and 37 named
analytical queries are all in this repository, and [docs/SQL.md](docs/SQL.md) is the guide to
them: what each file holds, which technique it shows, and which function runs it.

This repository is the public part of a larger system that runs in production. Some parts of
that system are private and are not described here, so a few schemas that the
configuration names have no definition in this repository. That is why the numbered schema files in
`docker/sportsuite_db/` skip a number: the missing file belongs to the private system.

## SQL

PostgreSQL does a large share of the work: it stores the data, enforces its rules, and answers
the questions the features are built from. The main analytical queries are files, not strings
inside Python (short lookups and single-row writes stay beside the code that runs them):

```python
from nba.sql import named_query

cur.execute(named_query("team_season_pace_and_shooting"), (season,))
```

[docs/SQL.md](docs/SQL.md) is a guide to all of it: where the SQL lives, how the code uses it,
which file shows which technique (window functions, `DISTINCT ON`, `LATERAL`, upserts,
hypertables, self-checking migrations and more), and a catalogue of every named query.

## What is here

| Area | Path | What it does |
|---|---|---|
| NBA loaders | `nba/scripts/` | Games, team and player box scores, rosters and injuries, with backfills for missing dates |
| MLB loaders | `mlb/scripts/` | Games, batter and pitcher game logs, lineups, handedness and Statcast pitch data, with backfills |
| Source clients | `nba/scripts/utilities/`, `mlb/scripts/utilities/` | Thin wrappers over the official stats clients, MLB Stats API and Statcast |
| Features | `nba/features/`, `mlb/features/` | One extractor per source of signal over a base class per sport, a feature schema for MLB and a feature store |
| Models | `nba/models/`, `mlb/models/` | A stat projection for MLB, a game-context adjustment for NBA, and MLflow experiment tracking. The NBA projection models themselves are part of the private system |
| Monitoring | `nba/core/` | Reference distributions of training features and a service that compares current features with them |
| Named queries | `nba/sql/`, `mlb/sql/` | The analytical queries the code runs, one documented `.sql` file each, loaded by name |
| Database | `docker/sportsuite_db/`, `mlb/db/`, `scripts/ops/migrations/` | Schema definitions for the NBA players, games, teams, injury-report and feature-store tables and for the MLB tables, dated migrations, and a compose file that builds a database from them |
| Transformations | `dbt/` | A staging model and an intermediate rolling-stats model over the player game logs, with data tests |
| Scheduling | `airflow/dags/` | A nightly backup job and the shared failure callbacks |
| Operations | `scripts/ops/` | The backup script the nightly job runs (dump, verify, optional off-server copy, prune only after a clean night) and backfills |
| Infrastructure | `terraform/aws/` | Network, compute, storage and access for the single-host deployment the platform first ran on; production has since moved to another host |
| Tests | `tests/unit/` | Unit tests for the loaders, feature extractors, tracking and helpers |

## Design notes

- **Reruns are safe.** Loaders check for or upsert on natural keys (a player and a game date, a
  game id), so a rerun or a backfill does not store a game twice.
- **Features look backwards.** Rolling features are computed from games before the one being
  described.
- **Queries are files.** Each main analytical query is a `.sql` file with a header saying what it
  answers, its parameters and the function that runs it; a test keeps the files and the code in
  step.
- **A name key in the database.** `players.name_key` normalises a player name (case, accents,
  punctuation, suffixes) so that feeds spelling a name differently can be matched to one player.
- **Credentials from the environment.** Database credentials are read from the environment and
  are never written into the code.
- **Recorded responses as fixtures.** The fixture folder holds recordings of real responses, with
  a note saying what was recorded and when; most unit tests use small inline inputs and mocks.

More detail is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Running the checks

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m pytest tests -q
```

Apart from the query-planning check below, which skips itself without a database, the tests
need no database and no network.

To check the SQL against a real database, start one from the schema files and have it plan every
named query:

```bash
DB_PASSWORD=choose-one docker compose up -d --wait
DB_PASSWORD=choose-one DB_USER=postgres python -m pytest tests/unit/test_named_queries_plan.py -q
```

CI runs both: the unit tests, and this check on a database built from the schema files. The formatting and lint
checks run locally with `pip install -r requirements-dev.txt` and then `black --check .`,
`isort --check-only .` and `flake8 .`, or on every commit through `pre-commit install`.

Airflow and dbt are not in `requirements.txt`: the DAG in `airflow/dags/` and the models in
`dbt/` are here to be read as code, and they run where those tools are installed.

## Operations and delivery

Every push and pull request runs four jobs in [CI](.github/workflows/ci.yml), none of which
needs a secret or a cloud account:

| Job | What it checks |
|-----|----------------|
| `lint` | black, isort and flake8 at pinned versions, and shellcheck on the shell scripts |
| `tests` | the unit tests; the job fails if line coverage of the whole tree drops below 96% |
| `sql` | a database built from the schema files, on which PostgreSQL plans every named query |
| `terraform` | `terraform fmt -check` and `terraform validate`, with no backend and no plan |

The actions are pinned by commit, the workflow's token is read-only, and Dependabot proposes
updates to the actions and the Python packages once a month.

Backups are a script, [scripts/ops/backup_databases.sh](scripts/ops/backup_databases.sh), run
nightly by [a DAG](airflow/dags/ops_db_backup.py). Each dump is written to a temporary name,
checked by having `pg_restore` read its table of contents, and only then given its final name;
a deployment can then copy it off the server. Older dumps are pruned only after a night in which every step
succeeded, so a failing night never removes the last good copy. A failure reaches the operator
through the DAG's callbacks.

Deployment is a reviewed manual step, not a pipeline: the tree is synced to the host, the
sync's dry run is read first for anything it would delete, and services are restarted outside
game hours. The Terraform in `terraform/aws/` describes the
first deployment's network, compute, storage and access.

## Related

[cephalon-fleet](https://github.com/untitled114/cephalon-fleet) holds the Discord services that
deliver this platform's data.

## Licence

MIT. See [LICENSE](LICENSE).
