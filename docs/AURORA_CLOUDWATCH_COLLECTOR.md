# `aurora_cloudwatch_collector_v2.py` — Aurora metrics collector

Version: **2.3.0**

Collects, in a single run and **at any time of day**, the metric history of an Aurora PostgreSQL cluster for the **30 days before the run**, and produces one ZIP file.

| Source | What it provides |
|---|---|
| CloudWatch | Every Aurora metric (CPU, memory, IOPS, throughput, commits/s, latencies, storage) per cluster, role and instance |
| Performance Insights | PostgreSQL counters per minute: **rows inserted/updated/deleted/read per second**, commits/s, storage vs cache block reads, sessions; top SQL and top waits by load |
| Enhanced Monitoring (opt-in) | OS metrics at the instance's monitoring interval, **down to 1 s**, plus **per-process CPU and memory**, read from the `RDSOSMetrics` CloudWatch Logs group |

| Does | Does not |
|---|---|
| Read cluster and instance configuration (`rds:Describe*`) | Connect to the database |
| Read CloudWatch, Performance Insights and (opt-in) Enhanced Monitoring metrics | Read table data |
| Write local files (CSV, JSON) and a ZIP | Change anything in the AWS account |

## 1. Prerequisites

| Item | Requirement |
|---|---|
| Python | 3.9 or later (tested on 3.9.6 and 3.12) |
| Library | `boto3` (`python3 -m pip install --user boto3`) |
| Network | HTTPS to the AWS APIs in the cluster region (`rds`, `monitoring`, `pi`, `sts`, and `logs` with `--enhanced-monitoring`) |
| Disk | ~500 MB free (temporary files before the ZIP) |
| AWS credential | Profile, SSO or role with the policy below |
| Performance Insights | **Recommended enabled** on every cluster instance. Without it, rows/s are not collected (see 1.1) |

IAM policy (read-only):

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

With `--enhanced-monitoring`, add one more statement (the log group holds the Enhanced Monitoring output):

```json
{
  "Effect": "Allow",
  "Action": "logs:FilterLogEvents",
  "Resource": "arn:aws:logs:<region>:<account-id>:log-group:RDSOSMetrics:*"
}
```

`sts:GetCallerIdentity` is called to validate the credential and requires no permission. If Performance Insights data is encrypted with a customer-managed KMS key, the credential also needs `kms:Decrypt` on that key.

### 1.1 Performance Insights

Check whether it is enabled:

```bash
aws rds describe-db-instances --region <region> --profile <aws-profile> \
  --filters Name=db-cluster-id,Values=<cluster-identifier> \
  --query 'DBInstances[].[DBInstanceIdentifier,PerformanceInsightsEnabled,PerformanceInsightsRetentionPeriod]' \
  --output table
```

| Situation | Effect on the collection |
|---|---|
| Enabled, 7-day retention (free default) | Collects the last 7 days at 1 min |
| Enabled, longer retention | Collects up to 30 days |
| Disabled | The instance shows as `SKIPPED — Performance Insights disabled` and the collection continues with CloudWatch only |

Enabling it requires no restart, but history starts at activation. Enable it at least 7 days before the collection to capture a weekly cycle.

docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_PerfInsights.Overview.cost.html

## 2. Running

```bash
python3 aurora_cloudwatch_collector_v2.py \
  --cluster-identifier <cluster-identifier> \
  --region <region> \
  --profile <aws-profile>
```

| Parameter | Required | Default | Use |
|---|---|---|---|
| `--cluster-identifier` | Yes | — | Aurora cluster identifier (not the instance one) |
| `--region` | Yes | — | Cluster region |
| `--profile` | No | `AWS_PROFILE` / default profile | AWS profile |
| `--output-dir` | No | current directory | Where to write the ZIP |
| `--resolutions` | No | `60:15,300:30,3600:30` | CloudWatch `period_s:days` pairs. Days are capped at 30; above that the script refuses before calling AWS |
| `--percentiles` | No | `p50,p90,p99` | CloudWatch percentiles; `""` disables |
| `--no-usage` | No | off | Skip `AWS/Usage` (account RDS quotas) |
| `--no-pi` | No | off | Skip Performance Insights |
| `--no-sql-text` | No | off | Omit query text from `pi_top_sql.csv` (keeps `sql_id`) |
| `--enhanced-monitoring` | No | off | Also collect Enhanced Monitoring OS metrics from CloudWatch Logs |
| `--em-days` | No | `2` | Days of Enhanced Monitoring to read (1–30). Volume grows fast with a small monitoring interval |
| `--em-raw-process-list` | No | off | One row per process ID, with the **full** process name (includes database user, database and client IP). The default aggregates by a sanitised name |
| `--workers` | No | `8` | Parallel CloudWatch queries |

Run once, at any time. Peak history is already stored in CloudWatch and Performance Insights.

### Expected output

```
Aurora CloudWatch collector v2.2.0 — cluster <cluster> (<region>)
AWS identity: arn:aws:sts::<account>:assumed-role/<role>/<user>
Collecting inventory (RDS Describe*) ...
  <instance-1>: <class> WRITER <az>
  <instance-2>: <class> READER <az>
Building metric catalog (ListMetrics + documented metrics) ...
  <N> series (<M> with recent data)
  statistics: Average, Maximum, Minimum, Sum, SampleCount, p50, p90, p99
Resolution 60s, last 15 days ...
Resolution 300s, last 30 days ...
Resolution 3600s, last 30 days ...
Performance Insights (1-min counters, top SQL and waits) ...
  <instance-1>: <K> PI metrics, last <D> days at 60s ...
  <instance-1>: <K>/<K> metrics with data, <rows> rows
Series with data: <M> of <N>; rows: <rows>
GetMetricData metrics requested: <n> (~US$ <cost>)
Output: aurora_cw_v2_<cluster>_<date>_<time>.zip (<size> MB) — send this file
Done.
```

### Exit codes

| Code | Meaning | Action |
|---|---|---|
| 0 | Collection complete (instances without PI show as `SKIPPED`, not an error) | Share the ZIP |
| 1 | Failure before collection (credential, cluster not found, invalid parameter). No file is produced | Fix and run again |
| 2 | Collection finished with errors (`FAILED: N errors recorded in manifest.json`), e.g. missing `pi:*` permission | Share the ZIP; fix the permission and run again if possible |

## 3. What is collected

### CloudWatch

| Item | Coverage |
|---|---|
| Namespaces | `AWS/RDS` (cluster and instances) and `AWS/Usage` (`Service=RDS`) |
| Metrics | 15 cluster + 91 instance metrics from the AWS docs, plus anything `ListMetrics` finds. Full list in `PREREQUISITES_AND_SCOPE.md`, sections 3.6 and 3.7 |
| Dimensions | `DBClusterIdentifier`; `DBClusterIdentifier` + `Role` (WRITER/READER); `DBInstanceIdentifier` |
| Statistics | Average, Maximum, Minimum, Sum, SampleCount, p50, p90, p99 |
| Resolution | 1 min for the last 15 days (CloudWatch retention); 5 min and 1 h for the last 30 days |

docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html

### Performance Insights (per instance)

| Item | Coverage |
|---|---|
| Counters | Every `db.*` and `os.*` returned by `ListAvailableResourceMetrics` (129 in the test), plus `db.load` |
| Key ones for sizing | `db.SQL.tup_inserted`, `tup_updated`, `tup_deleted` (rows written/s), `tup_returned`, `tup_fetched` (rows read/s), `db.Transactions.xact_commit` (commits/s), `commit_latency`, `db.IO.storage_blks_read`, `db.Cache.blks_hit` |
| Statistics | `avg` and `max` of each minute |
| Window | The lower of PI retention and 30 days |
| Top SQL | 25 queries with the highest DB load (tokenized text, no literal values; up to 300 characters) |
| Top waits | 25 wait events with the highest DB load |

docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_PerfInsights_Counters.html

### Enhanced Monitoring (per instance, opt-in with `--enhanced-monitoring`)

Enhanced Monitoring is written by RDS to the **`RDSOSMetrics` CloudWatch Logs group** (one JSON event per interval, one log stream per instance), not to CloudWatch metrics. That is why it needs a separate flag and the `logs:FilterLogEvents` permission.

| Item | Coverage |
|---|---|
| Groups | `cpuUtilization` (guest, idle, irq, nice, steal, system, total, user, wait), `memory` (16 fields incl. huge pages), `swap`, `tasks`, `loadAverageMinute`, `network` (per interface), `fileSys` (per mount point), `diskIO` (two entries: Aurora cluster volume and local `rdstemp`), `numVCPUs` |
| **`processList`** | **CPU and memory per process** — the one thing Performance Insights does not expose. Process names are sanitised by default (see section 6) |
| Granularity | The instance's monitoring interval: 1, 5, 10, 15, 30 or 60 s |
| Window | `--em-days`, default 2 days (the log group keeps 30 days by default) |
| Instance with `MonitoringInterval = 0` | Shown as `SKIPPED — Enhanced Monitoring disabled`, no error |

Measured by an agent inside the instance, while CloudWatch measures from the hypervisor, so the values can differ slightly. The `os.*` counters already collected from Performance Insights mirror every group above **except `processList`**, at 1-minute granularity — so use this flag when you need sub-minute detail or per-process attribution.

docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_Monitoring-Available-OS-Metrics.html

### Inventory

`DescribeDBClusters` and `DescribeDBInstances` responses; cluster and instance parameters changed from the default. `MonitoringInterval` tells you whether Enhanced Monitoring is enabled and at which interval.

## 4. ZIP contents

| File | Content |
|---|---|
| `inventory.json` | Cluster and instance configuration and changed parameters |
| `metric_catalog.csv` | One row per CloudWatch series queried |
| `datapoints_60s.csv.gz` / `_300s` / `_3600s` | CloudWatch points per resolution |
| `pi_catalog.csv` | One row per PI counter and instance, with unit, description and number of points |
| `pi_datapoints_60s.csv.gz` | PI 1-min points |
| `pi_top_sql.csv` | Top 25 SQL by DB load, per instance |
| `pi_top_waits.csv` | Top 25 wait events by DB load, per instance |
| `em_datapoints.csv.gz` | Enhanced Monitoring OS metrics, long format (only with `--enhanced-monitoring`) |
| `em_process_list.csv.gz` | Enhanced Monitoring per-process rows, aggregated by process name by default (only with `--enhanced-monitoring`) |
| `summary.csv` | Summary per series, resolution and statistic (CloudWatch, PI and Enhanced Monitoring) |
| `manifest.json` | Version, parameters, counts, PI status per instance, estimated cost and errors |

### Columns

| File | Columns |
|---|---|
| `datapoints_*.csv.gz` | `timestamp` (UTC), `namespace`, `metric`, `scope` (`cluster`, `cluster_role`, `instance`, `other`), `dimensions`, `period_s`, `Average` … `p99` |
| `metric_catalog.csv` | `namespace`, `metric`, `scope`, `dimensions`, `source` (`doc`/`listmetrics`), `unit_doc`, `periods_with_data` (empty = no data) |
| `pi_datapoints_60s.csv.gz` | `timestamp` (UTC), `instance`, `role`, `metric`, `avg`, `max` |
| `pi_catalog.csv` | `instance`, `role`, `metric`, `unit`, `description`, `points` |
| `pi_top_sql.csv` | `instance`, `role`, `rank`, `sql_id`, `db_load_total`, `statement_300` |
| `pi_top_waits.csv` | `instance`, `role`, `rank`, `wait_event_type`, `wait_event`, `db_load_total` |
| `em_datapoints.csv.gz` | `timestamp` (UTC), `instance`, `role`, `metric` (flattened path, e.g. `cpuUtilization.total`, `diskIO.rdstemp.util`, `memory.free`), `value` |
| `em_process_list.csv.gz` | Default: `timestamp`, `instance`, `role`, `name` (**sanitised**), `processes`, `cpuUsedPc_sum`, `memoryUsedPc_sum`, `rss_kb_sum`. With `--em-raw-process-list`: `timestamp`, `instance`, `role`, `name` (**full, unsanitised**), `id`, `parentID`, `tgid`, `cpuUsedPc`, `memoryUsedPc`, `rss_kb`, `vss_kb` |
| `summary.csv` | `namespace` (`AWS/RDS`, `AWS/Usage`, `PerformanceInsights`, `EnhancedMonitoring`), `metric`, `scope`, `dimensions`, `period_s`, `stat`, `unit_doc`, `points`, `avg`, `p50`, `p95`, `p99`, `max`, `max_at`, `first`, `last` |
| `manifest.json` | `version`, `cluster_identifier`, `region`, `started_at`, `finished_at`, `resolutions`, `statistics`, `series_in_catalog`, `series_with_data`, `timestamp_rows`, `getmetricdata_metrics_requested`, `estimated_cloudwatch_cost_usd`, `performance_insights` (per instance: `enabled`, `retention_days`, `window_days`, `metrics`, `metrics_with_data`, `rows`, `skipped` or `error`), `enhanced_monitoring` (per instance: `enabled`, `monitoring_interval_s`, `window_days`, `events`, `metrics`, `rows`, `process_rows`, `skipped` or `error`), `errors` |

## 5. Time, cost and size

| Item | Test (1 db.r6i.large instance, Aurora PG 17.11, PI 7 days) | Production cluster |
|---|---|---|
| Time | 159 s (CloudWatch ~130 s + PI ~30 s) | Proportional to the number of instances |
| CloudWatch cost | ~US$ 0.10 (US$ 0.01 per 1,000 metrics) | Printed at the end |
| PI cost | Covered by the free tier of 1 million API requests/month | — |
| ZIP | 18.7 MB (15 days of CloudWatch; PI with a few minutes of history) | Estimate of 100–250 MB with 2 instances, 30 days of CloudWatch and 7 days of PI |
| Enhanced Monitoring | Opt-in; adds CloudWatch Logs read charges. Measured: 68 metrics/event and ~17 process rows/event, with events exactly 1 s apart at a 1 s interval | ~68 metric rows per event. At 60 s, 2 days ≈ 2,900 events/instance; **at 1 s, 2 days ≈ 172,800 events/instance** (~12 M metric rows). Start with `--em-days 1` on a 1 s interval |

docs: https://aws.amazon.com/cloudwatch/pricing/

## 6. Privacy

| File | Sensitive content | How to reduce it |
|---|---|---|
| `inventory.json` | Endpoints, ARNs (account ID), VPC/subnet/SG IDs, KMS key ARN, IAM roles, `MasterUsername`, tags. No password | Remove those fields before sharing. Sizing needs only `DBInstanceClass`, `Engine`, `EngineVersion`, `PerformanceInsightsEnabled` and the role of each instance |
| `pi_top_sql.csv` | Query text **tokenized** by Performance Insights (literals replaced by `?`), up to 300 characters. Shows table and column names | Run with `--no-sql-text` |
| `em_process_list.csv.gz` | OS process names. A raw PostgreSQL backend name carries the **database user, database name, client IP and the running command**, e.g. `postgres: appuser orders 10.0.1.23(5544) REFRESH MATERIALIZED VIEW`. **By default the collector strips user, database, client IP and PIDs**, keeping `postgres: REFRESH MATERIALIZED VIEW` | Keep the default. `--em-raw-process-list` writes the full, unsanitised names |

## 7. Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `boto3 is required` | `boto3` not installed | `python3 -m pip install --user boto3` |
| `Could not create an AWS session: The config profile (...) could not be found` | Profile name wrong or not configured | `aws configure list-profiles` |
| `AWS authentication failed: ... Token has expired` | Expired SSO session | `aws sso login --profile <profile>` and run again |
| `Cluster not found: <id>` | Wrong name, region or account | Check `--cluster-identifier`, `--region`, `--profile` |
| `<id> is not an Aurora cluster` | Non-Aurora RDS cluster identifier | Use the Aurora cluster |
| `AccessDenied` on `rds:` or `cloudwatch:` | Incomplete IAM policy | Attach the policy from section 1 |
| `ERROR collecting Performance Insights: ... AccessDeniedException ... pi:` | Missing `pi:*` permission (or `kms:Decrypt` on the PI key) | Attach the policy from section 1 and run again |
| `SKIPPED — Performance Insights disabled` | PI disabled on the instance | Enable PI (section 1.1) and collect after a few days, or continue without rows/s |
| `--resolutions: days_back must be 1..30` | Window above 30 days | Use at most 30 days |
| `SKIPPED — Enhanced Monitoring disabled` | `MonitoringInterval = 0` on the instance | Enable Enhanced Monitoring (no restart needed) and collect later, or drop the flag |
| `SKIPPED — RDSOSMetrics log group or stream not found` | Enhanced Monitoring never enabled, or log group deleted | Same as above |
| `ERROR collecting Enhanced Monitoring: ... AccessDeniedException ... logs:` | Missing `logs:FilterLogEvents` | Add the optional statement from section 1 |
| `--em-days must be 1..30` | Window out of range | Use 1–30 |
| `FAILED: N errors recorded in manifest.json` | Some queries failed (e.g. throttling) | Share the ZIP; if there are many errors, run again with `--workers 4` |

## 8. Tests

| Test | Result |
|---|---|
| Full collection, Python 3.12 | exit 0, 0 errors, 159 s; 175/300 CloudWatch series with data; 129/129 PI counters with data |
| PI during the test load window (21:15–21:20 UTC) | `tup_inserted` up to 63.7/s, `tup_updated` 6.1/s, `xact_commit` 26.6/s; top SQL and waits match the load |
| Python 3.9.6 with `--no-sql-text` | exit 0; `statement_300` empty, `sql_id` kept |
| Enhanced Monitoring at a 1 s interval (real cluster) | exit 0; 555 events, 68 metrics, 37,738 metric rows, 7,545 process rows; events exactly 1 s apart |
| Process-name sanitising | 0 rows leaking database user, database name or client IP; 19 distinct names instead of near-unique ones, with `postgres: REFRESH MATERIALIZED VIEW` correctly ranked as the top PostgreSQL consumer |
| Instance with Enhanced Monitoring disabled (simulated) | `SKIPPED`, recorded in the manifest, no error |
| Enhanced Monitoring | Opt-in; adds CloudWatch Logs read charges. Measured: 68 metrics/event and ~17 process rows/event, with events exactly 1 s apart at a 1 s interval | ~68 metric rows per event. At 60 s, 2 days ≈ 2,900 events/instance; **at 1 s, 2 days ≈ 172,800 events/instance** (~12 M metric rows). Start with `--em-days 1` on a 1 s interval |
| No `pi:*` permission (simulated) | Error recorded in the manifest, exit 2 |

## 9. Version history

| Version | Change |
|---|---|
| 2.3.0 | Opt-in `--enhanced-monitoring`: OS metrics from the `RDSOSMetrics` CloudWatch Logs group at the instance interval (down to 1 s) and per-process CPU/memory, with process names sanitised by default; `--em-days`, `--em-raw-process-list`. Clean errors for an unknown AWS profile and a cluster that does not exist |
| 2.2.0 | Performance Insights: 1-min `db.*`/`os.*` counters, top SQL and top waits by DB load; `--no-pi`, `--no-sql-text`; `pi:*` permissions |
| 2.1.1 | Output directory created only after authentication and cluster lookup |
| 2.1.0 | Window capped at 30 days; default resolution 60s/15d, 300s/30d, 3600s/30d |
| 2.0.0 | First version: every metric from the AWS docs, 3 dimension scopes, percentiles, AWS/Usage; UTC timestamps |
