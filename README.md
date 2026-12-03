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

The examples below use these fictitious-but-realistic values. Replace them with your own.

| Placeholder | Example used below | Where to find it |
|---|---|---|
| Cluster identifier | `billing-prod-apg` | `aws rds describe-db-clusters --query 'DBClusters[].DBClusterIdentifier'` |
| Writer endpoint | `billing-prod-apg.cluster-c7xk2plmn9qd.us-east-1.rds.amazonaws.com` | Same command, field `Endpoint` (use the **cluster**, not the reader endpoint) |
| Region | `us-east-1` | Region of the cluster |
| Application database | `billing` | `\l` in `psql`, or `databases.csv` after Collection 1 |
| Database user | `pg_assessment` | Created in Prerequisites, or your current user |
| AWS profile | `prod-readonly` | `aws configure list-profiles` |

Never put the password on the command line. Export it so it stays out of the shell history and the process list:

```bash
read -rs -p 'DB password: ' PGPASSWORD && export PGPASSWORD
```

### Collection 1 — compatibility

```bash
./scripts/pg_assessment_collector.sh \
  --host=billing-prod-apg.cluster-c7xk2plmn9qd.us-east-1.rds.amazonaws.com \
  --user=pg_assessment \
  --dbname=billing \
  --databases=billing \
  --db-type=aws-aurora
```

| Parameter | Required | What it is for |
|---|---|---|
| `--host` | Yes | Writer endpoint of the cluster. The script connects over the network; it never runs on the instance |
| `--user` | Yes | Database user with `pg_monitor`. The password comes from `PGPASSWORD` |
| `--dbname` | No (default `postgres`) | Database used for the **first** connection. Point it at the application database so the run works even if `postgres` is locked down |
| `--databases` | No (default: all) | Restricts the collection to these databases. **Use one database per run** so each bundle maps to a single application database |
| `--db-type` | No (default `generic`) | Source platform, recorded in the bundle metadata. Use `aws-aurora` here. Other values: `aws-rds`, `azure-flexible`, `azure-single`, `gcp-cloudsql`, `supabase` |
| `--port` | No (default `5432`) | Port, if the cluster does not use the default |
| `--ssl-mode` | No (default `require`) | `disable`, `prefer`, `require` or `verify-full` |
| `--exclude-databases` | No | Inverse of `--databases`: collects everything except the listed ones |
| `--connection-string` | No | Replaces `--host`/`--user`/`--dbname` with a single URI |

Output: `pg_assessment_<date>_<time>.zip`

### Collection 2 — CloudWatch and Performance Insights

```bash
python3 scripts/aurora_cloudwatch_collector_v2.py \
  --cluster-identifier billing-prod-apg \
  --region us-east-1 \
  --profile prod-readonly
```

| Parameter | Required | What it is for |
|---|---|---|
| `--cluster-identifier` | Yes | Aurora **cluster** identifier, not an instance one. The script discovers every instance and its role (writer/reader) |
| `--region` | Yes | Region of the cluster |
| `--profile` | No | AWS profile. Without it, the script uses `AWS_PROFILE` or the default credential chain |
| `--output-dir` | No (default `.`) | Where to write the ZIP |
| `--resolutions` | No (default `60:15,300:30,3600:30`) | `period_seconds:days` pairs. The default reads 1 min for 15 days, 5 min and 1 h for 30 days. Lower it to shorten the run: `--resolutions 300:7` |
| `--percentiles` | No (default `p50,p90,p99`) | CloudWatch percentiles. `--percentiles ""` disables them |
| `--no-usage` | No | Skips the account-level RDS quota metrics (`AWS/Usage`) |
| `--no-pi` | No | Skips Performance Insights. Use it if the credential has no `pi:*` permission |
| `--no-sql-text` | No | Keeps the top-SQL ranking but drops the query text |
| `--workers` | No (default `8`) | Parallel CloudWatch queries. Lower it to `4` if you hit throttling |

Output: `aurora_cw_v2_billing-prod-apg_<date>_<time>.zip`

A shorter, lighter run — 7 days at 5 min, no account metrics, no query text:

```bash
python3 scripts/aurora_cloudwatch_collector_v2.py \
  --cluster-identifier billing-prod-apg \
  --region us-east-1 \
  --profile prod-readonly \
  --resolutions 300:7 \
  --no-usage \
  --no-sql-text \
  --output-dir ./collection
```

### Collection 2 with Enhanced Monitoring

Add this only when you need OS detail below one minute, or CPU and memory per OS process. It requires `logs:FilterLogEvents` and an instance whose `MonitoringInterval` is not 0.

```bash
python3 scripts/aurora_cloudwatch_collector_v2.py \
  --cluster-identifier billing-prod-apg \
  --region us-east-1 \
  --profile prod-readonly \
  --enhanced-monitoring \
  --em-days 1
```

| Parameter | Required | What it is for |
|---|---|---|
| `--enhanced-monitoring` | Yes, to enable it | Reads the `RDSOSMetrics` CloudWatch Logs group. Off by default |
| `--em-days` | No (default `2`) | Days to read, 1 to 30. **At a 1-second interval, 1 day is already ~86,000 events per instance** — start at 1 |
| `--em-raw-process-list` | No | One row per process ID with the **full** process name. The default aggregates by a sanitised name, dropping database user, database and client IP |

### Optional — bytes per row

Converts rows/s from Performance Insights into write bytes/s. Runs at any time, with the same user as Collection 1.

```bash
psql "host=billing-prod-apg.cluster-c7xk2plmn9qd.us-east-1.rds.amazonaws.com user=pg_assessment dbname=billing sslmode=require" \
  -f scripts/aurora_table_row_size.sql
```

Output: `aurora_table_row_size.csv`

### What to share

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
