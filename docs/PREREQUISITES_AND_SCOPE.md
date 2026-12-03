# Data collection — prerequisites and scope

Target: provisioned Amazon Aurora PostgreSQL. Two collections, both read-only. Neither reads table rows, changes configuration, or writes to the database.

| Collection | Script | Source | Output file |
|---|---|---|---|
| 1. Compatibility | `pg_assessment_collector.sh` (v2.0) | PostgreSQL catalog, via `psql` | `pg_assessment_<date>.zip` |
| 2. Metrics | `aurora_cloudwatch_collector_v2.py` (v2.3.0) | AWS APIs (RDS, CloudWatch, Performance Insights and, opt-in, CloudWatch Logs); does not connect to the database | `aurora_cw_v2_<cluster-identifier>_<date>.zip` |
| Optional: bytes per row | `aurora_table_row_size.sql` | Catalog statistics (`pg_class`), via `psql` | `aurora_table_row_size.csv` |

All outputs are compressed text files (CSV, JSON, TXT). Open and review them before sharing if internal policy requires it.

---

## 1. Prerequisites

### 1.1 Execution machine

| Item | Collection 1 | Collection 2 |
|---|---|---|
| OS | Linux or macOS with `bash` | Linux, macOS or Windows |
| Software | `psql` client (`apt install postgresql-client` / `brew install libpq`) and `zip` (if missing, the script produces `.tar.gz`) | Python 3.9+ and `boto3` (`pip install boto3`) |
| Machine | Terminal with database access (TCP 5432 to the cluster endpoint) | Terminal with HTTPS access to the AWS APIs in the cluster region (`rds`, `monitoring`, `pi`, `sts`, and `logs` with `--enhanced-monitoring`) |
| Free disk | < 50 MB | ~500 MB (temporary files before the ZIP) |
| Performance Insights | — | **Recommended enabled** on every instance, for at least 7 days. Without it, rows written/read per second are not collected (the collection continues with CloudWatch only) |

### 1.2 Credentials

**Collection 1 — database user**

Either create a dedicated read-only user, or use an existing user (including the one already logged in) that has `pg_monitor` directly or inherited. The master user qualifies (it inherits `pg_monitor` through `rds_superuser`).

```sql
CREATE ROLE pg_assessment LOGIN PASSWORD '<password>' IN ROLE pg_monitor;
```

Tested on Aurora PostgreSQL 17.11 with 3 user levels:

| User | Result |
|---|---|
| `LOGIN` only | Runs, but **loses `databases.csv` and `database_size.csv`** (`permission denied for database rdsadmin`), the state of other users' connections and other users' query statistics. The compatibility report is incomplete |
| `LOGIN` + `pg_monitor` | **Complete collection**, no errors |
| Master (`rds_superuser`) | Complete collection, no errors |

- `pg_monitor` only grants read access to statistics and settings. It grants no access to table data.
- The user needs `CONNECT` on the application database (PostgreSQL grants it to `PUBLIC` by default; check it was not revoked).
- Pass the password through `PGPASSWORD`. It is not written to the output files.
- To check an existing user: `SELECT pg_has_role(current_user, 'pg_monitor', 'USAGE'), has_database_privilege(current_database(), 'CONNECT');` — both must be `t`.

**Collection 2 — IAM permissions (read-only)**

The current AWS credential (profile, SSO or role) can be used if it already has these permissions; otherwise create one with this policy. Permission check commands: `RUNBOOK.md`, Step 1.3.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "rds:DescribeDBClusters",
        "rds:DescribeDBInstances",
        "rds:DescribeDBClusterParameters",
        "rds:DescribeDBParameters",
        "cloudwatch:ListMetrics",
        "cloudwatch:GetMetricData",
        "pi:ListAvailableResourceMetrics",
        "pi:GetResourceMetrics",
        "pi:DescribeDimensionKeys"
      ],
      "Resource": "*"
    }
  ]
}
```

The script also calls `sts:GetCallerIdentity` to validate the credential; this call requires no permission. If Performance Insights data is encrypted with a customer-managed KMS key, the credential also needs `kms:Decrypt` on that key.

### 1.3 Time, cost and impact

| Item | Collection 1 | Collection 2 |
|---|---|---|
| Time | Proportional to the number of objects (55 tables: ~2 min in the test). With thousands of tables and partitions, expect a few minutes | ~160 s in the test with 1 instance (CloudWatch + PI); grows with the number of instances |
| Cost | None | CloudWatch API: US$ 0.01 per 1,000 metrics requested; the script prints the amount at the end (test: ~US$ 0.10 for 1 instance). Performance Insights API: within the free tier of 1 million requests/month |
| Database load | Catalog queries and statistics views; no table scans | None (does not connect to the database) |
| Output size | < 1 MB | Test: 18.7 MB for 1 instance. Estimate for 2 instances with 30 days of CloudWatch and 7 days of PI: ~100–250 MB |

docs: CloudWatch pricing https://aws.amazon.com/cloudwatch/pricing/

---

## 2. Collection 1 — what `pg_assessment_collector.sh` captures

### 2.1 Instance level (once)

| File | Source | Content |
|---|---|---|
| `version.txt`, `version_num.txt` | `version()`, `server_version_num` | PostgreSQL version |
| `databases.csv` | `pg_database` | Name, size, encoding and collation of each database |
| `database_size.csv` | `pg_database_size()` | Size of each database in bytes |
| `roles.csv` | `pg_roles` | Role name and flags (superuser, createrole, createdb, replication, login, connection limit). **No password hashes** |
| `tablespaces.csv` | `pg_tablespace` | Tablespace name and location |
| `settings.csv` | `pg_settings` | 25 parameters: connections, memory, WAL, replication, timeouts, parallelism, autovacuum, `synchronous_commit` |
| `replication_slots.csv` | `pg_replication_slots` | Slot name, plugin, type and status |
| `streaming_replicas.csv` | `pg_stat_replication` | Application name, **replication client IP**, state and lag in bytes |
| `ha_hint.csv` | `current_setting()` | `synchronous_commit`, `synchronous_standby_names`, `wal_level`, number of replicas |
| `connections.csv` | `pg_stat_activity` | Connection count by state and longest duration. No query text, user or IP |
| `prepared_transactions.csv` | `pg_prepared_xacts` | Pending 2PC transactions (id, date, owner, database) |
| `database_activity.csv` | `pg_stat_database` | Per-database counters: commits, rollbacks, cache hit, tuples read/inserted/updated/deleted, temp files, deadlocks |
| `workload_signal.csv` | `pg_stat_database` | Total tuple reads and writes and read/write ratio |
| `uptime.csv` | `pg_postmaster_start_time()` | Server start time and uptime |
| `query_stats.csv` | `pg_stat_statements` (optional) | Aggregates only: distinct queries, calls, total time, rows. **No query text** |
| `metadata.json` | script | Collection date, script version, source type (`aws-aurora`), PG version, port, database names. **No host, user or password** |
| `error.log` | script | Queries that failed (usually permissions) |

### 2.2 Database level (for each database in `--databases`)

| File | Source | Content |
|---|---|---|
| `extensions.csv` | `pg_extension` | Extensions, version and schema |
| `extension_usage.csv` | `pg_depend` | Number of objects depending on each extension |
| `extension_type_columns.csv` | `pg_attribute`, `pg_type` | Number of columns and tables using extension types |
| `extension_indexes.csv` | `pg_index`, `pg_opclass` | Number and size of indexes using extension operators |
| `table_sizes.csv` | `pg_class` | **Schema, name and size of each table**, tablespace |
| `partitions.csv` | `pg_inherits` | Partitioned tables and number of partitions |
| `tables_without_pk.csv` | `pg_constraint` | Tables without a primary key and their size |
| `unlogged_tables.csv` | `pg_class` | `UNLOGGED` tables and their size |
| `functions.csv` | `pg_proc` | **Function schema and name**, language, return type, SECURITY DEFINER, volatility. **No source code** |
| `generated_columns.csv` | `information_schema.columns` | Generated columns, including the **generation expression** |
| `object_counts.csv` | catalog | Counts of tables, indexes, views, materialized views, functions, triggers and sequences |
| `fdw.csv` | `pg_foreign_data_wrapper` | Foreign data wrappers |
| `languages.csv` | `pg_language` | Procedural languages |
| `event_triggers.csv` | `pg_event_trigger` | Event triggers and their function |
| `publications.csv` | `pg_publication` | Logical replication publications |
| `collations.csv` | `pg_collation` | User-created collations (up to 30) |
| `large_objects.txt` | `pg_largeobject_metadata` | Number of large objects |
| `query_stats.csv` | `pg_stat_statements` (optional) | Database aggregates (as in 2.1) |
| `dbname.txt` | script | Database name |

### 2.3 What Collection 1 does not capture

- Any row of any table.
- Password hashes, credentials, certificates.
- Source code of functions, procedures, views or triggers.
- Query text (neither from `pg_stat_activity` nor from `pg_stat_statements`).
- Server host and connection user.

---

## 3. Collection 2 — what `aurora_cloudwatch_collector_v2.py` captures

### 3.1 API calls

| API | Use |
|---|---|
| `sts:GetCallerIdentity` | Validate the credential (printed on screen only, not saved) |
| `rds:DescribeDBClusters` | Cluster configuration |
| `rds:DescribeDBInstances` | Configuration of each cluster instance |
| `rds:DescribeDBClusterParameters`, `rds:DescribeDBParameters` | Parameters **changed** from the default (cluster and instance) |
| `cloudwatch:ListMetrics` | Discover series with data (`AWS/RDS` for the cluster and instances; `AWS/Usage` with `Service=RDS`) |
| `cloudwatch:GetMetricData` | Time series |
| `pi:ListAvailableResourceMetrics` | List the Performance Insights counters of each instance |
| `pi:GetResourceMetrics` | 1-min series of the counters |
| `pi:DescribeDimensionKeys` | Top SQL and top wait events by DB load |
| `logs:FilterLogEvents` | Enhanced Monitoring events in the `RDSOSMetrics` log group (only with `--enhanced-monitoring`) |

### 3.2 Output files

| File | Content |
|---|---|
| `inventory.json` | Full `DescribeDBClusters` and `DescribeDBInstances` responses + changed parameters (see 3.3) |
| `metric_catalog.csv` | Every series queried: namespace, metric, scope, dimensions, origin (AWS docs or `ListMetrics`), unit, resolutions with data |
| `datapoints_60s.csv.gz` | 1 row per minute per series, last 15 days |
| `datapoints_300s.csv.gz` | 1 row per 5 min per series, last 30 days |
| `datapoints_3600s.csv.gz` | 1 row per hour per series, last 30 days |
| `summary.csv` | Per series, resolution and statistic (Average, Maximum): mean, p50, p95, p99, max, time of max, first and last point |
| `pi_catalog.csv` | Performance Insights counters per instance: unit, description, number of points |
| `pi_datapoints_60s.csv.gz` | 1 row per minute per counter and instance (`avg`, `max`); window = the lower of PI retention and 30 days |
| `pi_top_sql.csv` | Top 25 SQL by DB load per instance (**tokenized** text, up to 300 characters; omitted with `--no-sql-text`) |
| `pi_top_waits.csv` | Top 25 wait events by DB load per instance |
| `em_datapoints.csv.gz` | Enhanced Monitoring OS metrics (only with `--enhanced-monitoring`): one row per timestamp, instance and metric path |
| `em_process_list.csv.gz` | Enhanced Monitoring process data (only with `--enhanced-monitoring`): aggregated by **sanitised** process name, or per process ID with the full name using `--em-raw-process-list` |
| `manifest.json` | Version, run parameters, counts, PI status per instance, estimated cost and error list |

`datapoints_*.csv.gz` columns: `timestamp` (UTC, ISO 8601), `namespace`, `metric`, `scope`, `dimensions`, `period_s`, `Average`, `Maximum`, `Minimum`, `Sum`, `SampleCount`, `p50`, `p90`, `p99`. Other files: see `AURORA_CLOUDWATCH_COLLECTOR.md`, section 4.

### 3.3 `inventory.json` fields

Full content of the AWS `Describe*` responses. Infrastructure identifiers present in the file:

| Category | Fields |
|---|---|
| Identification | `DBClusterIdentifier`, `DBInstanceIdentifier`, `DBClusterArn`, `DBInstanceArn` (contain the **AWS account ID**), `DbClusterResourceId`, `DbiResourceId` |
| Network | `Endpoint`, `ReaderEndpoint`, `Port`, `HostedZoneId`, `DBSubnetGroup` (VPC and subnets), `VpcSecurityGroups`, `PubliclyAccessible`, `AvailabilityZone(s)`, `NetworkType` |
| Security | `KmsKeyId` (key ARN), `StorageEncrypted`, `IAMDatabaseAuthenticationEnabled`, `AssociatedRoles` (IAM ARNs), `CACertificateIdentifier`, `CertificateDetails`, **`MasterUsername`** |
| Capacity | `DBInstanceClass`, `Engine`, `EngineVersion`, `EngineMode`, `StorageType`, `AllocatedStorage`, `StorageThroughput`, `PromotionTier`, `DBClusterMembers` (writer/reader) |
| Operations | `BackupRetentionPeriod`, `PreferredBackupWindow`, `PreferredMaintenanceWindow`, `EarliestRestorableTime`, `LatestRestorableTime`, `DeletionProtection`, `AutoMinorVersionUpgrade`, `MonitoringInterval`, `PerformanceInsightsEnabled`, `DatabaseInsightsMode`, `ActivityStreamStatus` |
| Groups | `DBClusterParameterGroup`, `DBParameterGroups`, `OptionGroupMemberships` |
| Tags | `TagList` (all cluster and instance tags) |
| Parameters | Changed ones only: `ParameterName`, `ParameterValue`, `Description`, `Source`, `ApplyType`, `DataType`, `AllowedValues`, `IsModifiable`, `ApplyMethod` |

The AWS response contains no password. If internal policy does not allow sharing endpoints, ARNs or tags, remove those fields from `inventory.json` before sharing; the metrics do not depend on them.

### 3.4 Dimensions queried

| Scope | Dimensions | Use |
|---|---|---|
| `cluster` | `DBClusterIdentifier` | Volume and backup metrics; cluster aggregate |
| `cluster_role` | `DBClusterIdentifier` + `Role` (`WRITER`, `READER`) | Writer separated from readers |
| `instance` | `DBInstanceIdentifier` (each instance) | Each cluster instance (writer and readers) separately |
| `other` | `AWS/Usage`: `Service`, `Type`, `Resource`, `Class` | RDS quota usage in the account |

### 3.5 Statistics and resolutions

| Statistics | Average, Maximum, Minimum, Sum, SampleCount, p50, p90, p99 |
|---|---|

Percentiles are probed at start; if CloudWatch does not return them, the script drops them and logs it.

| Resolution | Window | CloudWatch retention |
|---|---|---|
| 1 min | last 15 days | 1-min data is kept for 15 days (CloudWatch limit) |
| 5 min | last 30 days | script limit (30 days) |
| 1 h | last 30 days | script limit (30 days) |

The script refuses windows above 30 days (`--resolutions` with `days_back` > 30 fails before any AWS call).

docs: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html

### 3.6 Cluster metrics (`AWS/RDS`, dimension `DBClusterIdentifier`)

Source: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html

| Metric | Unit |
|---|---|
| `AuroraGlobalDBDataTransferBytes` | Bytes |
| `AuroraGlobalDBProgressLag` | Milliseconds |
| `AuroraGlobalDBReplicatedWriteIO` | Count |
| `AuroraGlobalDBReplicationLag` | Milliseconds |
| `AuroraGlobalDBRPOLag` | Milliseconds |
| `AuroraVolumeBytesLeftTotal` | Bytes |
| `BacktrackChangeRecordsCreationRate` | Count |
| `BacktrackChangeRecordsStored` | Count |
| `BackupRetentionPeriodStorageUsed` | Bytes |
| `ServerlessDatabaseCapacity` | Count |
| `SnapshotStorageUsed` | Bytes |
| `TotalBackupStorageBilled` | Bytes |
| `VolumeBytesUsed` | Bytes |
| `VolumeReadIOPs` | Count |
| `VolumeWriteIOPs` | Count |

### 3.7 Instance metrics (`AWS/RDS`, per-instance and per-role dimensions)

Metrics exclusive to Aurora MySQL, Global Database, Serverless or T instances are queried but return no data on a provisioned Aurora PostgreSQL cluster. They appear in `metric_catalog.csv` with an empty `periods_with_data`.

| Metric | Unit |
|---|---|
| `AbortedClients` | Count |
| `ActiveTransactions` | Count/Second |
| `ACUUtilization` | Percent |
| `AuroraBinlogReplicaLag` | Seconds |
| `AuroraDMLRejectedMasterFull` | Count |
| `AuroraDMLRejectedWriterFull` | Count |
| `AuroraEstimatedSharedMemoryBytes` | Bytes |
| `AuroraMemoryHealthState` | None |
| `AuroraMemoryNumDeclinedSqlTotal` | Count |
| `AuroraMemoryNumKillConnTotal` | Count |
| `AuroraMemoryNumKillQueryTotal` | Count |
| `AuroraMillisecondsSpentInOomRecovery` | Milliseconds |
| `AuroraNumOomRecoverySuccessful` | Count |
| `AuroraNumOomRecoveryTriggered` | Count |
| `AuroraOptimizedReadsCacheHitRatio` | Percent |
| `AuroraReplicaLag` | Milliseconds |
| `AuroraReplicaLagMaximum` | Milliseconds |
| `AuroraReplicaLagMinimum` | Milliseconds |
| `AuroraSlowConnectionHandleCount` | Count |
| `AuroraSlowHandshakeCount` | Count |
| `BacktrackWindowActual` | Minutes |
| `BacktrackWindowAlert` | Count |
| `BlockedTransactions` | Count/Second |
| `BufferCacheHitRatio` | Percent |
| `CommitLatency` | Milliseconds |
| `CommitThroughput` | Count/Second |
| `ConnectionAttempts` | Count |
| `CPUCreditBalance` | Count |
| `CPUCreditUsage` | Count |
| `CPUSurplusCreditBalance` | Count |
| `CPUSurplusCreditsCharged` | Count |
| `CPUUtilization` | Percent |
| `DatabaseConnections` | Count |
| `DDLLatency` | Milliseconds |
| `DDLThroughput` | Count/Second |
| `Deadlocks` | Count/Second |
| `DeleteLatency` | Milliseconds |
| `DeleteThroughput` | Count/Second |
| `DiskQueueDepth` | Count |
| `DMLLatency` | Milliseconds |
| `DMLThroughput` | Count/Second |
| `EngineUptime` | Seconds |
| `FreeableMemory` | Bytes |
| `FTSCacheMemoryUsed` | Bytes |
| `FreeEphemeralStorage` | Bytes |
| `FreeLocalStorage` | Bytes |
| `InsertLatency` | Milliseconds |
| `InsertThroughput` | Count/Second |
| `LoginFailures` | Count/Second |
| `MaximumUsedTransactionIDs` | Count |
| `NetworkReceiveThroughput` | Bytes/Second |
| `NetworkThroughput` | Bytes/Second |
| `NetworkTransmitThroughput` | Bytes/Second |
| `NumBinaryLogFiles` | Count |
| `NumUndoRowOperations` | Count |
| `OldestReplicationSlotLag` | Bytes |
| `PurgeBoundary` | Count |
| `PurgeFinishedPoint` | Count |
| `Queries` | Count/Second |
| `RDSToAuroraPostgreSQLReplicaLag` | Seconds |
| `ReadIOPS` | Count/Second |
| `ReadIOPSEphemeralStorage` | Count/Second |
| `ReadLatency` | Seconds |
| `ReadLatencyEphemeralStorage` | Seconds |
| `ReadThroughput` | Bytes/Second |
| `ReadThroughputEphemeralStorage` | Bytes/Second |
| `ReplicationSlotDiskUsage` | Bytes |
| `ResultSetCacheHitRatio` | Percent |
| `RollbackSegmentHistoryListLength` | Count |
| `RowLockTime` | Milliseconds |
| `SelectLatency` | Milliseconds |
| `SelectThroughput` | Count/Second |
| `ServerlessDatabaseCapacity` | Count |
| `StorageNetworkReceiveThroughput` | Bytes/Second |
| `StorageNetworkThroughput` | Bytes/Second |
| `StorageNetworkTransmitThroughput` | Bytes/Second |
| `SumBinaryLogSize` | Bytes |
| `SwapUsage` | Bytes |
| `TempStorageIOPS` | Count/Second |
| `TempStorageThroughput` | Bytes/Second |
| `TransactionAgeMaximum` | Seconds |
| `TransactionLogsDiskUsage` | Bytes |
| `TruncateFinishedPoint` | Count |
| `UpdateLatency` | Milliseconds |
| `UpdateThroughput` | Count/Second |
| `WriteIOPS` | Count/Second |
| `WriteIOPSEphemeralStorage` | Count/Second |
| `WriteLatency` | Seconds |
| `WriteLatencyEphemeralStorage` | Seconds |
| `WriteThroughput` | Bytes/Second |
| `WriteThroughputEphemeralStorage` | Bytes/Second |

In addition to the list above, the script includes any other metric that `ListMetrics` returns for the cluster or its instances.

### 3.7.1 Performance Insights counters (per instance, 1 min)

The script collects every `db.*` and `os.*` counter that Performance Insights exposes for the instance (129 in the Aurora PG 17.11 test), plus `db.load`. The main ones for sizing:

| Counter | Unit | Use |
|---|---|---|
| `db.SQL.tup_inserted`, `db.SQL.tup_updated`, `db.SQL.tup_deleted` | Rows per second | Write rate |
| `db.SQL.tup_returned`, `db.SQL.tup_fetched` | Rows per second | Read rate |
| `db.Transactions.xact_commit`, `db.Transactions.commit_latency` | Commits/s, microseconds | Commit rate and latency |
| `db.IO.storage_blks_read`, `db.IO.blks_read`, `db.Cache.blks_hit` | Blocks | Storage reads vs cache (working set) |
| `db.state.active_count`, `db.User.numbackends` | Sessions | Concurrency and connections |
| `db.load` | Average active sessions | Database load; basis for top SQL and top waits |
| `os.cpuUtilization.*`, `os.memory.*`, `os.diskIO.auroraStorage.*` | % / bytes / IOPS | OS-level CPU, memory and storage usage |

docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_PerfInsights_Counters.html

### 3.7.2 Enhanced Monitoring (per instance, opt-in)

Only collected with `--enhanced-monitoring`. RDS writes these metrics to the **`RDSOSMetrics` CloudWatch Logs group** (one JSON event per monitoring interval, one log stream per instance), not to CloudWatch metrics.

| Group | Fields |
|---|---|
| `cpuUtilization` | `guest`, `idle`, `irq`, `nice`, `steal`, `system`, `total`, `user`, `wait` |
| `memory` | `active`, `buffers`, `cached`, `dirty`, `free`, `hugePagesFree/Rsvd/Size/Surp/Total`, `inactive`, `mapped`, `pageTables`, `slab`, `total`, `writeback` |
| `swap` | `total`, `in`, `out`, `free`, `cached` |
| `tasks` | `blocked`, `running`, `sleeping`, `stopped`, `total`, `zombie` |
| `loadAverageMinute` | `one`, `five`, `fifteen` |
| `network` (per interface) | `rx`, `tx` |
| `fileSys` (per mount point) | `maxFiles`, `total`, `used`, `usedFilePercent`, `usedFiles`, `usedPercent` |
| `diskIO` — Aurora cluster volume | `readIOsPS`, `writeIOsPS`, `readLatency`, `writeLatency`, `readThroughput`, `writeThroughput`, `diskQueueDepth` |
| `diskIO` — local storage (`rdstemp`) | `readIOsPS`, `writeIOsPS`, `readKb`, `readKbPS`, `writeKb`, `writeKbPS`, `avgQueueLen`, `avgReqSz`, `await`, `rrqmPS`, `wrqmPS`, `tps`, `util` |
| **`processList`** | `name`, `id`, `parentID`, `tgid`, `cpuUsedPc`, `memoryUsedPc`, `rss`, `vss` — **per process** |

Granularity is the instance's monitoring interval (1, 5, 10, 15, 30 or 60 s); window is `--em-days` (default 2). Metrics are measured by an agent inside the instance, so they can differ slightly from the hypervisor-measured CloudWatch values.

**Process names and privacy.** A raw PostgreSQL backend process name carries the database user, database name, client IP and the running command, for example `postgres: appuser orders 10.0.1.23(5544) REFRESH MATERIALIZED VIEW`. **By default the collector removes the user, database, client IP and PIDs** and aggregates by the remaining name (`postgres: REFRESH MATERIALIZED VIEW`), so no connection identity is written. `--em-raw-process-list` writes one row per process ID with the full, unsanitised name — use it only when per-process detail is required and the content has been cleared for sharing.

docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_Monitoring-Available-OS-Metrics.html

### 3.8 What Collection 2 does not capture

- Database connections or any table data.
- Logs (CloudWatch Logs, PostgreSQL logs).
- Enhanced Monitoring, unless `--enhanced-monitoring` is passed (see 3.7.2).
- Performance Insights for instances with PI disabled (shown as `SKIPPED` in the manifest).
- Full query text: top SQL has only the text tokenized by Performance Insights, up to 300 characters.
- Credentials, passwords, Secrets Manager content.
- Resources outside the given cluster, except RDS `AWS/Usage` quota metrics for the account/region.

---

## 4. Optional query — `aurora_table_row_size.sql`

One query, at any time, same user as Collection 1 (`pg_monitor`). Converts the rows/s from Performance Insights into write bytes/s.

| Reads | Writes | Output columns |
|---|---|---|
| `pg_class`, `pg_namespace`, `pg_partition_tree()`, `pg_index`, `pg_attribute`, size functions | `aurora_table_row_size.csv` (local) | `schema`, `table_name`, `partitions`, `est_rows`, `total_bytes`, `heap_bytes`, `index_bytes`, `heap_bytes_per_row`, `total_bytes_per_row`, `indexes`, `columns` (50 largest tables, partitions aggregated) |

It reads no table rows: `est_rows` comes from the `reltuples` statistic.
