# Runbook — Aurora PostgreSQL data collection for a migration assessment

**Audience:** DBA and cloud team that operate the Aurora cluster
**Estimated time:** 30–45 min (including preparation)
**Impact:** read-only. No script reads table rows, changes configuration, or writes to the database.

The detailed scope (every view, field and metric read) is in `PREREQUISITES_AND_SCOPE.md`.

## Kit files

| File | Use |
|---|---|
| `pg_assessment_collector.sh` | Collection 1 — compatibility (PostgreSQL catalog) |
| `aurora_cloudwatch_collector_v2.py` | Collection 2 — CloudWatch and Performance Insights metrics |
| `aurora_table_row_size.sql` | Optional — bytes per row of the largest tables |
| `PREREQUISITES_AND_SCOPE.md` | Detailed scope, for security review |
| `AURORA_CLOUDWATCH_COLLECTOR.md` | Collector reference (parameters, output files, columns, errors) |
| `RUNBOOK.md` | This document |

---

## Step 1 — Preparation

### 1.1 Checklist

| # | Item | Owner | OK |
|---|---|---|---|
| 1 | Machine with a terminal (Linux or macOS, `bash`) and database access: TCP 5432 to the Aurora cluster endpoint | Infra | ☐ |
| 2 | On the same machine (or another one), HTTPS access to the AWS APIs in the cluster region | Cloud | ☐ |
| 3 | `psql` installed (`psql --version`) | Infra | ☐ |
| 4 | Python 3.9+ with `boto3` (`python3 -c "import boto3; print(boto3.__version__)"`) | Infra | ☐ |
| 5 | Database user with `pg_monitor`: new or existing (1.2) | DBA | ☐ |
| 6 | AWS credential with the read-only permissions: new or current (1.3) | Cloud | ☐ |
| 6a | Performance Insights enabled on every cluster instance, ideally for 7+ days (command in 1.3) | Cloud | ☐ |
| 7 | Name of the application database (the one with the main tables) | DBA | ☐ |

Install what is missing:

```bash
# psql
sudo apt install -y postgresql-client      # Debian/Ubuntu
sudo yum install -y postgresql             # Amazon Linux/RHEL
brew install libpq && export PATH="$(brew --prefix libpq)/bin:$PATH"   # macOS

# boto3
python3 -m pip install --user boto3
```

### 1.2 Database user: create one or use an existing one

Pick one option.

**Option A — create a dedicated user (recommended).** Connect with an admin user and run:

```sql
CREATE ROLE pg_assessment LOGIN PASSWORD '<strong-password>' IN ROLE pg_monitor;
```

**Option B — use the user you are already logged in with.** It works if the user has `pg_monitor`, directly or inherited (the master user inherits it through `rds_superuser`). Check it:

```sql
SELECT current_user,
       pg_has_role(current_user, 'pg_monitor', 'USAGE')        AS has_pg_monitor,
       has_database_privilege(current_database(), 'CONNECT')   AS can_connect;
```

Both columns must be `t`. If `has_pg_monitor` is `f`, an admin can run `GRANT pg_monitor TO <user>;`, or use Option A.

- `pg_monitor` is a built-in PostgreSQL role: it reads statistics and settings, with no access to table data.
- Without `pg_monitor`, the collection runs but is incomplete (`Databases` and `Database size` fail).
- In the commands below, replace `pg_assessment` with your user if you chose Option B.

### 1.3 AWS credential: create one or use the current one

Use the AWS credential you are already logged in with (profile, SSO or role), or create one for the collection. Either way, it needs the read-only permissions below. If you create one, attach this policy:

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

With `--enhanced-monitoring`, add one more statement:

```json
{
  "Effect": "Allow",
  "Action": "logs:FilterLogEvents",
  "Resource": "arn:aws:logs:<region>:<account-id>:log-group:RDSOSMetrics:*"
}
```

Check the credential and its permissions (each command must return a value, not `AccessDenied`):

```bash
aws sts get-caller-identity --profile <aws-profile>

RID=$(aws rds describe-db-instances --region <region> --profile <aws-profile> \
  --filters Name=db-cluster-id,Values=<cluster-identifier> \
  --query 'DBInstances[0].DbiResourceId' --output text) && echo "rds OK"

aws cloudwatch list-metrics --region <region> --profile <aws-profile> --namespace AWS/RDS \
  --dimensions Name=DBClusterIdentifier,Value=<cluster-identifier> --max-items 1 \
  --query 'Metrics[0].MetricName' --output text

aws pi list-available-resource-metrics --region <region> --profile <aws-profile> \
  --service-type RDS --identifier "$RID" --metric-types db --max-results 1 \
  --query 'Metrics[0].Metric' --output text
```

The `pi` command fails if Performance Insights is disabled on that instance; see the next check.

Check that Performance Insights is enabled on every instance:

```bash
aws rds describe-db-instances --region <region> --profile <aws-profile> \
  --filters Name=db-cluster-id,Values=<cluster-identifier> \
  --query 'DBInstances[].[DBInstanceIdentifier,PerformanceInsightsEnabled,PerformanceInsightsRetentionPeriod]' \
  --output table
```

If any instance shows `False`, enable Performance Insights (no restart required) and wait at least 7 days before Collection 2, so the history covers a full weekly cycle.

---

## Step 2 — Collection 1: compatibility

1. Copy `pg_assessment_collector.sh` to the machine and make it executable:
   ```bash
   chmod +x pg_assessment_collector.sh
   ```
2. Export the password of the user created in 1.2:
   ```bash
   export PGPASSWORD='<strong-password>'
   ```
3. Run it, replacing `<application_database>` in both parameters:
   ```bash
   ./pg_assessment_collector.sh \
     --host=<cluster-endpoint>.<region>.rds.amazonaws.com \
     --user=pg_assessment \
     --dbname=<application_database> \
     --databases=<application_database> \
     --db-type=aws-aurora
   ```
4. Check the end of the output:
   ```
   ▸ Creating bundle ...
     ✓ Bundle created: pg_assessment_<date>_<time>.zip
   ═══════════════════════════════════════════════════════════
     Assessment data collected successfully
   ═══════════════════════════════════════════════════════════
     PostgreSQL version : <version>
     Source type        : aws-aurora
     Databases profiled : 1
   ```
   Every collection line should show `✓`. Lines with `–` mean a skipped item (see Troubleshooting).
5. Keep the file `pg_assessment_<date>_<time>.zip`.
6. If there is more than one application database, repeat step 3 for each one.

**Notes**

- In `--host`, use the **cluster** (writer) endpoint, not the reader endpoint.
- Pass **one database per run** in `--databases`. With several databases in the same bundle, the analysis tool keeps only one of them.
- The message `Some queries were skipped — see .../error.log` appears even without errors. Open `error.log`: if it only has `--- database: <name> ---` lines, nothing failed.
- Test run time: ~2 min for 55 tables. With thousands of tables and partitions, expect a few minutes.

---

## Step 3 — Collection 2: CloudWatch and Performance Insights metrics

1. Copy `aurora_cloudwatch_collector_v2.py` to the machine.
2. Run it:
   ```bash
   python3 aurora_cloudwatch_collector_v2.py \
     --cluster-identifier <cluster-identifier> \
     --region <region> \
     --profile <aws-profile>
   ```
   Without `--profile`, the script uses `AWS_PROFILE` or the default profile.
3. Follow the output. Test example (1 instance):
   ```
   Aurora CloudWatch collector v2.2.0 — cluster <cluster> (<region>)
   AWS identity: arn:aws:sts::<account>:assumed-role/<role>/<user>
   Collecting inventory (RDS Describe*) ...
     <instance>: db.r6i.large WRITER <az>
   Building metric catalog (ListMetrics + documented metrics) ...
     300 series (175 with recent data)
     statistics: Average, Maximum, Minimum, Sum, SampleCount, p50, p90, p99
   Resolution 60s, last 15 days ...
   Resolution 300s, last 30 days ...
   Resolution 3600s, last 30 days ...
   Performance Insights (1-min counters, top SQL and waits) ...
     <instance>: 129 PI metrics, last 7 days at 60s ...
     <instance>: 129/129 metrics with data, <rows> rows
   GetMetricData metrics requested: 9,600 (~US$ 0.1)
   Output: aurora_cw_v2_<cluster>_<date>_<time>.zip (18.7 MB) — send this file
   Done.
   ```
   Every cluster instance should appear with its role (WRITER or READER). An instance with Performance Insights disabled shows as `SKIPPED — Performance Insights disabled`: the collection continues, without rows/s for that instance.
4. Check that the last line is `Done.` and the exit code is 0:
   ```bash
   echo $?
   ```
5. Keep the file `aurora_cw_v2_<cluster-identifier>_<date>_<time>.zip`.

#### Optional — Enhanced Monitoring

Only if you need sub-minute OS detail or CPU/memory per OS process. It is off by default, needs `logs:FilterLogEvents` and only works on instances whose `MonitoringInterval` is not 0.

```bash
python3 aurora_cloudwatch_collector_v2.py \
  --cluster-identifier <cluster-identifier> \
  --region <region> \
  --profile <aws-profile> \
  --enhanced-monitoring --em-days 2
```

Instances with Enhanced Monitoring disabled show as `SKIPPED — Enhanced Monitoring disabled` and the rest of the collection continues. On a 1-second monitoring interval the volume is large: start with `--em-days 1`.

**Notes**

- Run once, **at any time of day**: the script reads the history of the **30 days before the run**. CloudWatch: 1 min for the last 15 days, 5 min and 1 h for 30 days. Performance Insights: 1 min over the retention period (7 days by default), up to 30 days.
- To leave the top SQL text out, add `--no-sql-text`.
- API cost: the script prints the CloudWatch estimate at the end (test: ~US$ 0.10 for 1 instance). Performance Insights calls fall within the free tier of 1 million API requests/month.
- Test run time: ~160 s for 1 instance. With more instances, time grows proportionally.
- `--enhanced-monitoring` adds time and output size proportional to the monitoring interval and `--em-days`.
- Expected file size: tens to hundreds of MB.

### Optional — bytes per row

Run at any time, with the same user as Step 2:

```bash
psql "host=<cluster-endpoint>.<region>.rds.amazonaws.com user=pg_assessment dbname=<application_database> sslmode=require" \
  -f aurora_table_row_size.sql
```

Check for the last line `Done. File: aurora_table_row_size.csv` and keep the CSV.

---

## Step 4 — Review and hand-off

1. (Optional) Review the content before sharing. The ZIPs contain only CSV, JSON and TXT:
   ```bash
   unzip -l pg_assessment_<date>_<time>.zip
   unzip -l aurora_cw_v2_<cluster-identifier>_<date>_<time>.zip
   ```
2. (Optional) If internal policy does not allow sharing endpoints, ARNs, VPC/SG IDs, KMS key or tags, remove those fields from `inventory.json` (inside the Collection 2 ZIP). The metrics do not depend on them.
3. Share the 2 ZIPs (and `aurora_table_row_size.csv`, if generated) with the team running the assessment, through the agreed channel (e.g., a restricted shared folder).

## Step 5 — Cleanup

If you created a dedicated database user (Option A), drop it after the hand-off:

```sql
DROP ROLE pg_assessment;
```

If you created an AWS policy/credential only for this collection, remove it too.

---

## Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| `psql: command not found` | PostgreSQL client not installed | Install it (Step 1.1) |
| `connection ... failed: Operation timed out` | No route, or blocked by the security group | Allow TCP 5432 from the machine IP on the cluster SG |
| `– Databases (skipped — insufficient privileges)` and `permission denied for database rdsadmin` | User without `pg_monitor` | `GRANT pg_monitor TO pg_assessment;` and run again |
| `– Query stats (pg_stat_statements, optional) (skipped ...)` | `pg_stat_statements` extension not created in the database | Optional item; the collection continues |
| `password authentication failed` | Wrong password, or `PGPASSWORD` not exported in the same session | Export it again and run |
| `AWS authentication failed: ... Token has expired` | Expired SSO session | `aws sso login --profile <aws-profile>` and run again |
| `AccessDenied` / `not authorized to perform: rds:Describe...` or `cloudwatch:...` | Incomplete IAM policy | Attach the policy from Step 1.3 |
| `Cluster not found: <cluster-identifier>` | Wrong name, region or account | Check `--cluster-identifier`, `--region` and `--profile` |
| `Could not create an AWS session: The config profile (...) could not be found` | Profile name wrong or not configured | `aws configure list-profiles` |
| `FAILED: N errors recorded in manifest.json` (exit 2) | Some queries failed | Share the ZIP anyway; the errors are in `manifest.json` |
| `SKIPPED — Performance Insights disabled` | Performance Insights disabled on the instance | Enable it (Step 1.3) and collect after a few days, or continue without rows/s |
| `ERROR collecting Performance Insights: ... AccessDeniedException` | Missing `pi:*` permission (or `kms:Decrypt` on the PI key) | Attach the policy from Step 1.3 and run again |
| `SKIPPED — Enhanced Monitoring disabled` | `MonitoringInterval = 0` on the instance | Enable Enhanced Monitoring (no restart needed) and collect later, or drop the flag |
| `ERROR collecting Enhanced Monitoring: ... AccessDeniedException ... logs:` | Missing `logs:FilterLogEvents` | Add the optional statement from Step 1.3 |
| `boto3 is required` | `boto3` not installed | `python3 -m pip install --user boto3` |
