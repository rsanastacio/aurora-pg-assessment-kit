# Aurora PostgreSQL assessment collection kit

Scripts and documentation to collect compatibility data, metrics and load history from an Amazon Aurora PostgreSQL cluster, as input to a migration or sizing assessment.

Every collection is **read-only**, runs **at any time of day**, and reads no table rows.

## Contents

| Path | Use |
|---|---|
| `scripts/pg_assessment_collector.sh` | Collection 1 — compatibility (PostgreSQL catalog: versions, settings, extensions, tables, partitions, functions, roles) |
| `scripts/aurora_cloudwatch_collector_v2.py` | Collection 2 — CloudWatch metrics (30 days), Performance Insights counters (rows/s, commits/s, top SQL, waits) and, opt-in, Enhanced Monitoring OS metrics |
| `scripts/aurora_table_row_size.sql` | Optional — bytes per row of the 50 largest tables |
| `docs/RUNBOOK.md` | Step-by-step execution guide |
| `docs/PREREQUISITES_AND_SCOPE.md` | Prerequisites and detailed scope (for security review) |
| `docs/AURORA_CLOUDWATCH_COLLECTOR.md` | Collector reference (parameters, files, columns, errors) |

## Prerequisites

| Item | Collection 1 and optional query | Collection 2 |
|---|---|---|
| Software | `bash`, `psql` | Python 3.9+ with `boto3` |
| Access | Terminal with TCP 5432 to the cluster endpoint | HTTPS to the AWS APIs in the region (`rds`, `monitoring`, `pi`, `sts`) |
| Credential | New or existing database user with `pg_monitor` | New or current AWS credential with `rds:Describe*`, `cloudwatch:ListMetrics`/`GetMetricData`, `pi:ListAvailableResourceMetrics`/`GetResourceMetrics`/`DescribeDimensionKeys` (plus `logs:FilterLogEvents` for `--enhanced-monitoring`) |
| On the cluster | — | **Performance Insights enabled** on every instance, ideally for 7+ days |

Database user: create a dedicated one, or use the user already logged in if it has `pg_monitor` (the master user inherits it).

```sql
-- Option A: dedicated user
CREATE ROLE pg_assessment LOGIN PASSWORD '<password>' IN ROLE pg_monitor;

-- Option B: check the current user (both must be t)
SELECT pg_has_role(current_user, 'pg_monitor', 'USAGE'), has_database_privilege(current_database(), 'CONNECT');
```

AWS credential: the current profile/SSO/role works if it has the read-only permissions; permission checks are in `docs/RUNBOOK.md`, Step 1.3. Full IAM policy: `docs/AURORA_CLOUDWATCH_COLLECTOR.md`, section 1.

## Quick start

```bash
export PGPASSWORD='<password>'

# Collection 1 — compatibility (one database per run)
./scripts/pg_assessment_collector.sh \
  --host=<cluster-endpoint> --user=pg_assessment \
  --dbname=<database> --databases=<database> --db-type=aws-aurora

# Collection 2 — CloudWatch + Performance Insights
python3 scripts/aurora_cloudwatch_collector_v2.py \
  --cluster-identifier <cluster-identifier> --region <region> --profile <aws-profile>

# Collection 2 with Enhanced Monitoring (OS metrics down to 1 s + per-process CPU/memory)
python3 scripts/aurora_cloudwatch_collector_v2.py \
  --cluster-identifier <cluster-identifier> --region <region> --profile <aws-profile> \
  --enhanced-monitoring --em-days 2

# Optional — bytes per row
psql "host=<cluster-endpoint> user=pg_assessment dbname=<database> sslmode=require" \
  -f scripts/aurora_table_row_size.sql
```

| Collection | Output |
|---|---|
| 1 | `pg_assessment_<date>_<time>.zip` |
| 2 | `aurora_cw_v2_<cluster>_<date>_<time>.zip` |
| Optional | `aurora_table_row_size.csv` |

## What each collection answers

| Assessment question | Source |
|---|---|
| PostgreSQL version, settings, extensions, data types, unsupported features | Collection 1 |
| Total and per-table size, partitions, tables without primary key | Collection 1 (`table_sizes.csv`, `partitions.csv`, `tables_without_pk.csv`) and Collection 2 (`VolumeBytesUsed`) |
| Rows written/read per second and commits/s at peak | Collection 2, Performance Insights (`db.SQL.tup_*`, `db.Transactions.xact_commit`), 1 min |
| Bytes written per second | Collection 2, CloudWatch (`WriteThroughput`) |
| Bytes per row (to convert rows/s into MB/s) | Optional query |
| CPU, memory, cache, working set | Collection 2 (CloudWatch + `db.IO.storage_blks_read`, `db.Cache.blks_hit`) |
| Heaviest queries and waits | Collection 2 (`pi_top_sql.csv`, `pi_top_waits.csv`) |
| Sub-minute spikes and CPU/memory per OS process | Collection 2 with `--enhanced-monitoring` (`em_datapoints.csv.gz`, `em_process_list.csv.gz`) |
| Writer vs reader | Collection 2 (per-role and per-instance dimensions) |

## Using the kit on a new cluster

1. Clone the repository and check the collector version:
   ```bash
   git clone https://github.com/rsanastacio/aurora-pg-assessment-kit.git
   grep 'VERSION =' aurora-pg-assessment-kit/scripts/aurora_cloudwatch_collector_v2.py
   ```
2. Before the collection, confirm:
   - Aurora cluster identifier, region and PostgreSQL version;
   - application database name;
   - whether Performance Insights is enabled, and its retention (command in `docs/RUNBOOK.md`, Step 1.3). If it is disabled, enable it 7+ days before the collection.
3. Hand the team running the collection: `scripts/` + `docs/RUNBOOK.md` + `docs/PREREQUISITES_AND_SCOPE.md` (the latter for security review).
4. When the outputs come back:
   - Collection 1: review compatibility in the bundle (`extensions.csv`, `settings.csv`, `tables_without_pk.csv`, `unlogged_tables.csv`, `fdw.csv`, `functions.csv`, `roles.csv`).
   - Collection 2: read `manifest.json` (errors, PI status per instance) and `summary.csv` (mean, p95, p99 and time of max of every metric).
5. Never commit collection outputs to this repository: `.gitignore` blocks them.

## Notes

- **Collection 1:** use `--databases` with one database per run, so each bundle maps to a single application database.
- **Collection 2:** CloudWatch is capped at 30 days before the run (1 min only for the last 15 days). Performance Insights: window = configured retention (7 days by default), up to 30 days. Instances without PI show as `SKIPPED`.
- **Enhanced Monitoring:** off by default. The `os.*` counters from Performance Insights already mirror the same OS groups at 1-minute granularity; use `--enhanced-monitoring` only for sub-minute detail or per-process attribution. Volume grows fast at a 1 s monitoring interval — start with `--em-days 1`.
- **WAL:** Aurora does not expose WAL volume in SQL (`pg_stat_wal` unsupported, `wal_bytes` = 0). Use `WriteThroughput` (CloudWatch) and rows/s (PI).
- **Privacy:** `inventory.json` contains endpoints, ARNs, network IDs and tags; `pi_top_sql.csv` contains tokenized query text (use `--no-sql-text` to omit it); Enhanced Monitoring process names are sanitised by default (`--em-raw-process-list` keeps the raw names, which include database user, database and client IP). Details in `docs/AURORA_CLOUDWATCH_COLLECTOR.md`, section 6.

## Tests

Validated on provisioned Aurora PostgreSQL 17.11 (db.r6i.large), Performance Insights with 7-day retention:

| Collection | Result |
|---|---|
| 1 | exit 0; 19 catalog files per database; user with only `pg_monitor` produces a complete bundle |
| 2 | exit 0, 0 errors, 159 s; 175 CloudWatch series with data; 129/129 PI counters with data; PI rows/s and commits/s consistent with the test load; Python 3.9 and 3.12; "PI disabled" and "no `pi:*` permission" paths tested |
| Optional | 50 largest tables with bytes/row, 0 errors |

## Versions

| Script | Version |
|---|---|
| `pg_assessment_collector.sh` | 2.0 |
| `aurora_cloudwatch_collector_v2.py` | 2.3.0 |
| `aurora_table_row_size.sql` | 1.0 |
