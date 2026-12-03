#!/usr/bin/env python3
"""Aurora CloudWatch collector v2: collects every CloudWatch metric of one Aurora cluster in a single run.

Read-only: uses only RDS Describe*, CloudWatch ListMetrics/GetMetricData, Performance Insights read APIs
and (opt-in) CloudWatch Logs FilterLogEvents.
Never connects to the database.

Coverage
  - Namespace AWS/RDS, every metric of the Aurora metrics page (cluster- and instance-level),
    plus anything ListMetrics discovers for the cluster/instances.
  - Dimensions: DBClusterIdentifier, DBClusterIdentifier+Role (WRITER/READER), DBInstanceIdentifier (each member).
  - Namespace AWS/Usage (Service=RDS) account-level quota usage.
  - Statistics: Average, Maximum, Minimum, Sum, SampleCount (+ percentiles when CloudWatch returns them).
  - Window: last 30 days before the run (hard cap). Resolutions 60s/15d (1-min retention limit), 300s/30d, 3600s/30d.
  - Performance Insights (per instance, when enabled): every os.*/db.* counter at 1 min (rows inserted/updated/
    deleted/s, commits/s, blocks read/hit...) for min(PI retention, 30) days, plus top SQL and waits by DB load.
  - Enhanced Monitoring (opt-in, --enhanced-monitoring): OS metrics at the instance's monitoring interval
    (down to 1s) from the RDSOSMetrics CloudWatch Logs group, including per-process CPU and memory.

Output: one ZIP with inventory, metric catalog, datapoints per resolution (CSV.gz), summary and manifest.

Usage
  python3 aurora_cloudwatch_collector_v2.py --cluster-identifier <id> --region <region> [--profile <p>]
"""
from __future__ import annotations

import argparse
import csv
import gzip
import re
import json
import shutil
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError:
    sys.exit("boto3 is required: pip install boto3")

VERSION = "2.3.0"

# Every metric in AWS/RDS for Aurora (cluster-level + instance-level).
# docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMonitoring.Metrics.html
CLUSTER_METRICS = {
    "AuroraGlobalDBDataTransferBytes": "Bytes", "AuroraGlobalDBProgressLag": "Milliseconds",
    "AuroraGlobalDBReplicatedWriteIO": "Count", "AuroraGlobalDBReplicationLag": "Milliseconds",
    "AuroraGlobalDBRPOLag": "Milliseconds", "AuroraVolumeBytesLeftTotal": "Bytes",
    "BacktrackChangeRecordsCreationRate": "Count", "BacktrackChangeRecordsStored": "Count",
    "BackupRetentionPeriodStorageUsed": "Bytes", "ServerlessDatabaseCapacity": "Count",
    "SnapshotStorageUsed": "Bytes", "TotalBackupStorageBilled": "Bytes", "VolumeBytesUsed": "Bytes",
    "VolumeReadIOPs": "Count", "VolumeWriteIOPs": "Count",
}
INSTANCE_METRICS = {
    "AbortedClients": "Count", "ActiveTransactions": "Count/Second", "ACUUtilization": "Percent",
    "AuroraBinlogReplicaLag": "Seconds", "AuroraDMLRejectedMasterFull": "Count",
    "AuroraDMLRejectedWriterFull": "Count", "AuroraEstimatedSharedMemoryBytes": "Bytes",
    "AuroraMemoryHealthState": "None", "AuroraMemoryNumDeclinedSqlTotal": "Count",
    "AuroraMemoryNumKillConnTotal": "Count", "AuroraMemoryNumKillQueryTotal": "Count",
    "AuroraMillisecondsSpentInOomRecovery": "Milliseconds", "AuroraNumOomRecoverySuccessful": "Count",
    "AuroraNumOomRecoveryTriggered": "Count", "AuroraOptimizedReadsCacheHitRatio": "Percent",
    "AuroraReplicaLag": "Milliseconds", "AuroraReplicaLagMaximum": "Milliseconds",
    "AuroraReplicaLagMinimum": "Milliseconds", "AuroraSlowConnectionHandleCount": "Count",
    "AuroraSlowHandshakeCount": "Count", "BacktrackWindowActual": "Minutes", "BacktrackWindowAlert": "Count",
    "BlockedTransactions": "Count/Second", "BufferCacheHitRatio": "Percent", "CommitLatency": "Milliseconds",
    "CommitThroughput": "Count/Second", "ConnectionAttempts": "Count", "CPUCreditBalance": "Count",
    "CPUCreditUsage": "Count", "CPUSurplusCreditBalance": "Count", "CPUSurplusCreditsCharged": "Count",
    "CPUUtilization": "Percent", "DatabaseConnections": "Count", "DDLLatency": "Milliseconds",
    "DDLThroughput": "Count/Second", "Deadlocks": "Count/Second", "DeleteLatency": "Milliseconds",
    "DeleteThroughput": "Count/Second", "DiskQueueDepth": "Count", "DMLLatency": "Milliseconds",
    "DMLThroughput": "Count/Second", "EngineUptime": "Seconds", "FreeableMemory": "Bytes",
    "FTSCacheMemoryUsed": "Bytes", "FreeEphemeralStorage": "Bytes", "FreeLocalStorage": "Bytes",
    "InsertLatency": "Milliseconds", "InsertThroughput": "Count/Second", "LoginFailures": "Count/Second",
    "MaximumUsedTransactionIDs": "Count", "NetworkReceiveThroughput": "Bytes/Second",
    "NetworkThroughput": "Bytes/Second", "NetworkTransmitThroughput": "Bytes/Second",
    "NumBinaryLogFiles": "Count", "NumUndoRowOperations": "Count", "OldestReplicationSlotLag": "Bytes",
    "PurgeBoundary": "Count", "PurgeFinishedPoint": "Count", "Queries": "Count/Second",
    "RDSToAuroraPostgreSQLReplicaLag": "Seconds", "ReadIOPS": "Count/Second",
    "ReadIOPSEphemeralStorage": "Count/Second", "ReadLatency": "Seconds",
    "ReadLatencyEphemeralStorage": "Seconds", "ReadThroughput": "Bytes/Second",
    "ReadThroughputEphemeralStorage": "Bytes/Second", "ReplicationSlotDiskUsage": "Bytes",
    "ResultSetCacheHitRatio": "Percent", "RollbackSegmentHistoryListLength": "Count",
    "RowLockTime": "Milliseconds", "SelectLatency": "Milliseconds", "SelectThroughput": "Count/Second",
    "ServerlessDatabaseCapacity": "Count", "StorageNetworkReceiveThroughput": "Bytes/Second",
    "StorageNetworkThroughput": "Bytes/Second", "StorageNetworkTransmitThroughput": "Bytes/Second",
    "SumBinaryLogSize": "Bytes", "SwapUsage": "Bytes", "TempStorageIOPS": "Count/Second",
    "TempStorageThroughput": "Bytes/Second", "TransactionAgeMaximum": "Seconds",
    "TransactionLogsDiskUsage": "Bytes", "TruncateFinishedPoint": "Count", "UpdateLatency": "Milliseconds",
    "UpdateThroughput": "Count/Second", "WriteIOPS": "Count/Second", "WriteIOPSEphemeralStorage": "Count/Second",
    "WriteLatency": "Seconds", "WriteLatencyEphemeralStorage": "Seconds", "WriteThroughput": "Bytes/Second",
    "WriteThroughputEphemeralStorage": "Bytes/Second",
}
DOC_UNITS = {**CLUSTER_METRICS, **INSTANCE_METRICS}

BASE_STATS = ["Average", "Maximum", "Minimum", "Sum", "SampleCount"]
DEFAULT_PERCENTILES = ["p50", "p90", "p99"]

# CloudWatch retention tiers.
# docs: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html
MAX_DAYS_BACK = 30
# 1-minute datapoints are retained only 15 days, so 60s stops at 15.
DEFAULT_RESOLUTIONS = [(60, 15), (300, 30), (3600, 30)]

# GetMetricData returns at most 100,800 datapoints per call.
# docs: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html
MAX_DATAPOINTS_PER_CALL = 100_800
MAX_QUERIES_PER_CALL = 500


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def to_jsonable(obj):
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(type(obj))


def dims_key(dims: list[dict]) -> str:
    return ";".join(f"{d['Name']}={d['Value']}" for d in sorted(dims, key=lambda d: d["Name"]))


def dims_scope(dims: list[dict]) -> str:
    names = {d["Name"] for d in dims}
    if names == {"DBInstanceIdentifier"}:
        return "instance"
    if names == {"DBClusterIdentifier", "Role"}:
        return "cluster_role"
    if names == {"DBClusterIdentifier"}:
        return "cluster"
    return "other"


# ---------------------------------------------------------------- inventory

def collect_inventory(rds, cluster_id: str) -> dict:
    try:
        clusters = rds.describe_db_clusters(DBClusterIdentifier=cluster_id)["DBClusters"]
    except ClientError as exc:
        # describe_db_clusters raises DBClusterNotFoundFault instead of returning an empty list.
        if exc.response.get("Error", {}).get("Code") == "DBClusterNotFoundFault":
            raise SystemExit(f"Cluster not found: {cluster_id} (check --cluster-identifier, --region and --profile)")
        raise SystemExit(f"Could not read the cluster: {exc}")
    if not clusters:
        raise SystemExit(f"Cluster not found: {cluster_id}")
    cluster = clusters[0]
    if not str(cluster.get("Engine", "")).startswith("aurora"):
        raise SystemExit(f"{cluster_id} is not an Aurora cluster (engine={cluster.get('Engine')})")

    instances = []
    for member in cluster.get("DBClusterMembers", []):
        inst = rds.describe_db_instances(DBInstanceIdentifier=member["DBInstanceIdentifier"])["DBInstances"][0]
        inst["_IsClusterWriter"] = member.get("IsClusterWriter")
        instances.append(inst)

    def modified_params(fn, **kw):
        out = []
        for page in rds.get_paginator(fn).paginate(**kw):
            out.extend(p for p in page["Parameters"] if p.get("Source") in ("user", "modified"))
        return out

    cluster_params = modified_params(
        "describe_db_cluster_parameters", DBClusterParameterGroupName=cluster["DBClusterParameterGroup"])
    instance_params = {}
    for inst in instances:
        for pg in inst.get("DBParameterGroups", []):
            name = pg["DBParameterGroupName"]
            if name not in instance_params:
                instance_params[name] = modified_params("describe_db_parameters", DBParameterGroupName=name)

    for secret_field in ("MasterUserPassword",):
        cluster.pop(secret_field, None)
    return {
        "cluster": cluster,
        "instances": instances,
        "cluster_parameters_modified": cluster_params,
        "instance_parameters_modified": instance_params,
    }


# ---------------------------------------------------------------- catalog

def list_all(cw, **kw) -> list[dict]:
    out = []
    for page in cw.get_paginator("list_metrics").paginate(**kw):
        out.extend(page["Metrics"])
    return out


def build_catalog(cw, cluster_id: str, instances: list[dict], include_usage: bool) -> list[dict]:
    """Return unique (namespace, metric, dims) series: discovered via ListMetrics + documented list."""
    series: dict[tuple, dict] = {}

    def add(ns, name, dims, source):
        key = (ns, name, dims_key(dims))
        if key in series:
            series[key]["source"] = "listmetrics+doc" if source != series[key]["source"] else source
            return
        series[key] = {"namespace": ns, "metric": name, "dimensions": dims, "source": source,
                       "unit_doc": DOC_UNITS.get(name, "")}

    # ListMetrics filter matches any dimension set that contains the filter; keep the exact set returned.
    for m in list_all(cw, Namespace="AWS/RDS", Dimensions=[{"Name": "DBClusterIdentifier", "Value": cluster_id}]):
        add("AWS/RDS", m["MetricName"], m["Dimensions"], "listmetrics")
    for inst in instances:
        iid = inst["DBInstanceIdentifier"]
        for m in list_all(cw, Namespace="AWS/RDS", Dimensions=[{"Name": "DBInstanceIdentifier", "Value": iid}]):
            add("AWS/RDS", m["MetricName"], m["Dimensions"], "listmetrics")

    # ListMetrics only returns metrics with data in the last 2 weeks; add documented ones explicitly.
    # docs: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_ListMetrics.html
    cluster_dims = [{"Name": "DBClusterIdentifier", "Value": cluster_id}]
    for name in CLUSTER_METRICS:
        add("AWS/RDS", name, cluster_dims, "doc")
    roles = sorted({"WRITER" if i["_IsClusterWriter"] else "READER" for i in instances})
    for name in INSTANCE_METRICS:
        for role in roles:
            add("AWS/RDS", name, cluster_dims + [{"Name": "Role", "Value": role}], "doc")
        for inst in instances:
            add("AWS/RDS", name, [{"Name": "DBInstanceIdentifier", "Value": inst["DBInstanceIdentifier"]}], "doc")

    if include_usage:
        for m in list_all(cw, Namespace="AWS/Usage", Dimensions=[{"Name": "Service", "Value": "RDS"}]):
            add("AWS/Usage", m["MetricName"], m["Dimensions"], "listmetrics")

    return sorted(series.values(), key=lambda s: (s["namespace"], s["metric"], dims_key(s["dimensions"])))


# ---------------------------------------------------------------- datapoints

def probe_percentiles(cw, cluster_id: str, writer_id: str, percentiles: list[str]) -> list[str]:
    """Keep only percentiles CloudWatch returns for AWS/RDS (checked against Maximum on CPUUtilization)."""
    if not percentiles:
        return []
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=1)
    dims = [{"Name": "DBInstanceIdentifier", "Value": writer_id}]
    stats = ["Maximum"] + percentiles
    q = [{"Id": f"p{i}", "MetricStat": {"Metric": {"Namespace": "AWS/RDS", "MetricName": "CPUUtilization",
                                                   "Dimensions": dims}, "Period": 300, "Stat": s}}
         for i, s in enumerate(stats)]
    res = {r["Id"]: r for r in cw.get_metric_data(MetricDataQueries=q, StartTime=start, EndTime=end)["MetricDataResults"]}
    if not res["p0"]["Values"]:
        log("  percentile probe inconclusive (no CPUUtilization data in last 24h); keeping percentiles")
        return percentiles
    kept = [s for i, s in enumerate(stats) if i > 0 and res[f"p{i}"]["Values"]]
    dropped = sorted(set(percentiles) - set(kept))
    if dropped:
        log(f"  percentiles not returned by CloudWatch, dropped: {', '.join(dropped)}")
    return kept


def time_chunks(start: datetime, end: datetime, period: int, n_stats: int) -> list[tuple[datetime, datetime]]:
    max_points = MAX_DATAPOINTS_PER_CALL // n_stats
    step = timedelta(seconds=period * max_points)
    chunks, cur = [], start
    while cur < end:
        nxt = min(cur + step, end)
        chunks.append((cur, nxt))
        cur = nxt
    return chunks


def fetch_series(cw, s: dict, stats: list[str], period: int, start: datetime, end: datetime):
    """Return (rows, errors). rows: {timestamp: {stat: value}}. Raises on API errors (caller records them)."""
    queries = [{"Id": f"s{i}", "Label": stat, "ReturnData": True,
                "MetricStat": {"Metric": {"Namespace": s["namespace"], "MetricName": s["metric"],
                                          "Dimensions": s["dimensions"]},
                               "Period": period, "Stat": stat}}
               for i, stat in enumerate(stats)]
    by_id = {q["Id"]: q["Label"] for q in queries}
    rows: dict[datetime, dict] = {}
    errors = []
    for c_start, c_end in time_chunks(start, end, period, len(stats)):
        kw = {"MetricDataQueries": queries, "StartTime": c_start, "EndTime": c_end, "ScanBy": "TimestampAscending"}
        while True:
            resp = cw.get_metric_data(**kw)
            for r in resp["MetricDataResults"]:
                if r.get("StatusCode") not in ("Complete", "PartialData"):
                    errors.append(f"{by_id[r['Id']]}: {r.get('StatusCode')} {r.get('Messages')}")
                stat = by_id[r["Id"]]
                for ts, val in zip(r["Timestamps"], r["Values"]):
                    rows.setdefault(ts.astimezone(timezone.utc), {})[stat] = val
            for msg in resp.get("Messages", []):
                errors.append(f"{msg.get('Code')}: {msg.get('Value')}")
            if not resp.get("NextToken"):
                break
            kw["NextToken"] = resp["NextToken"]
    return rows, errors


# ---------------------------------------------------------------- performance insights

# Counter metrics are collected once a minute; GetResourceMetrics takes at most 15 metric queries.
# docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_PerfInsights_Counters.html
# docs: https://docs.aws.amazon.com/performance-insights/latest/APIReference/API_GetResourceMetrics.html
PI_PERIOD = 60
PI_MAX_QUERIES = 15
PI_STATS = ("avg", "max")
PI_EXTRA_METRICS = {"db.load": ("Sessions", "Average active sessions (DB load)")}


def pi_available_metrics(pi, resource_id: str) -> dict[str, tuple[str, str]]:
    """Return {metric_name: (unit, description)} for every os.* and db.* counter of the instance."""
    out: dict[str, tuple[str, str]] = dict(PI_EXTRA_METRICS)
    kw = {"ServiceType": "RDS", "Identifier": resource_id, "MetricTypes": ["os", "db"]}
    while True:
        resp = pi.list_available_resource_metrics(**kw)
        for m in resp.get("Metrics", []):
            out[m["Metric"]] = (m.get("Unit", ""), m.get("Description", ""))
        if not resp.get("NextToken"):
            return out
        kw["NextToken"] = resp["NextToken"]


def pi_fetch(pi, resource_id: str, metrics: list[str], start: datetime, end: datetime):
    """Yield (metric, timestamp, stat, value) at PI_PERIOD, in 1-day windows and batches of PI_MAX_QUERIES."""
    queries = [f"{m}.{st}" for m in metrics for st in PI_STATS]
    day = timedelta(days=1)
    for i in range(0, len(queries), PI_MAX_QUERIES):
        batch = [{"Metric": q} for q in queries[i:i + PI_MAX_QUERIES]]
        w_start = start
        while w_start < end:
            w_end = min(w_start + day, end)
            kw = {"ServiceType": "RDS", "Identifier": resource_id, "MetricQueries": batch,
                  "StartTime": w_start, "EndTime": w_end, "PeriodInSeconds": PI_PERIOD}
            while True:
                resp = pi.get_resource_metrics(**kw)
                for series in resp.get("MetricList", []):
                    name, _, stat = series["Key"]["Metric"].rpartition(".")
                    for dp in series.get("DataPoints", []):
                        if dp.get("Value") is not None:
                            yield name, dp["Timestamp"].astimezone(timezone.utc), stat, dp["Value"]
                if not resp.get("NextToken"):
                    break
                kw["NextToken"] = resp["NextToken"]
            w_start = w_end


def pi_top_keys(pi, resource_id: str, group: str, start: datetime, end: datetime, limit: int = 25) -> list[dict]:
    resp = pi.describe_dimension_keys(ServiceType="RDS", Identifier=resource_id, StartTime=start, EndTime=end,
                                      Metric="db.load.avg", GroupBy={"Group": group, "Limit": limit})
    return resp.get("Keys", [])


def collect_performance_insights(pi, instances: list[dict], out_dir: Path, end: datetime, include_sql_text: bool):
    """Collect PI counters (1-min) and top SQL / waits by DB load. Returns (summary_rows, report, errors)."""
    summary_rows, report, errors = [], {}, []
    cat_fh = open(out_dir / "pi_catalog.csv", "w", newline="")
    cat = csv.writer(cat_fh)
    cat.writerow(["instance", "role", "metric", "unit", "description", "points"])
    dp_fh = gzip.open(out_dir / f"pi_datapoints_{PI_PERIOD}s.csv.gz", "wt", newline="")
    dp = csv.writer(dp_fh)
    dp.writerow(["timestamp", "instance", "role", "metric", *PI_STATS])
    sql_fh = open(out_dir / "pi_top_sql.csv", "w", newline="")
    sql = csv.writer(sql_fh)
    sql.writerow(["instance", "role", "rank", "sql_id", "db_load_total", "statement_300"])
    wt_fh = open(out_dir / "pi_top_waits.csv", "w", newline="")
    wt = csv.writer(wt_fh)
    wt.writerow(["instance", "role", "rank", "wait_event_type", "wait_event", "db_load_total"])
    try:
        for inst in instances:
            iid = inst["DBInstanceIdentifier"]
            role = "WRITER" if inst["_IsClusterWriter"] else "READER"
            entry = {"enabled": bool(inst.get("PerformanceInsightsEnabled")),
                     "retention_days": inst.get("PerformanceInsightsRetentionPeriod")}
            report[iid] = entry
            if not entry["enabled"]:
                entry["skipped"] = "Performance Insights disabled on this instance"
                log(f"  {iid}: SKIPPED — Performance Insights disabled (enable it to collect row/commit counters)")
                continue
            days = min(int(entry["retention_days"] or 7), MAX_DAYS_BACK)
            start = end - timedelta(days=days)
            entry["window_days"] = days
            rid = inst["DbiResourceId"]
            try:
                available = pi_available_metrics(pi, rid)
                metrics = sorted(available)
                log(f"  {iid}: {len(metrics)} PI metrics, last {days} days at {PI_PERIOD}s ...")
                series: dict[str, dict[datetime, dict]] = {}
                for name, ts, stat, val in pi_fetch(pi, rid, metrics, start, end):
                    series.setdefault(name, {}).setdefault(ts, {})[stat] = val
                rows = 0
                for name in metrics:
                    pts = series.get(name, {})
                    cat.writerow([iid, role, name, *available[name], len(pts)])
                    for ts in sorted(pts):
                        dp.writerow([ts.isoformat(), iid, role, name, *[pts[ts].get(st, "") for st in PI_STATS]])
                    rows += len(pts)
                    for st, label in (("avg", "Average"), ("max", "Maximum")):
                        vals = [(ts, pts[ts][st]) for ts in sorted(pts) if st in pts[ts]]
                        if vals:
                            summary_rows.append({"namespace": "PerformanceInsights", "metric": name,
                                                 "scope": "instance", "dimensions": f"DBInstanceIdentifier={iid}",
                                                 "period_s": PI_PERIOD, "stat": label,
                                                 "unit_doc": available[name][0], **summarize(vals)})
                entry["metrics"] = len(metrics)
                entry["metrics_with_data"] = sum(1 for m in metrics if series.get(m))
                entry["rows"] = rows
                for rank, k in enumerate(pi_top_keys(pi, rid, "db.sql_tokenized", start, end), 1):
                    d = k.get("Dimensions", {})
                    text = d.get("db.sql_tokenized.statement", "") if include_sql_text else ""
                    sql.writerow([iid, role, rank, d.get("db.sql_tokenized.id", ""), k.get("Total"),
                                  " ".join(text.split())[:300]])
                for rank, k in enumerate(pi_top_keys(pi, rid, "db.wait_event", start, end), 1):
                    d = k.get("Dimensions", {})
                    wt.writerow([iid, role, rank, d.get("db.wait_event.type", ""), d.get("db.wait_event.name", ""),
                                 k.get("Total")])
                log(f"  {iid}: {entry['metrics_with_data']}/{len(metrics)} metrics with data, {rows:,} rows")
            except (BotoCoreError, ClientError) as exc:
                errors.append({"source": "performance_insights", "instance": iid, "error": str(exc)})
                entry["error"] = str(exc)
                log(f"  {iid}: ERROR collecting Performance Insights: {exc}")
    finally:
        for fh in (cat_fh, dp_fh, sql_fh, wt_fh):
            fh.close()
    return summary_rows, report, errors


# ---------------------------------------------------------------- enhanced monitoring

# Enhanced Monitoring writes one JSON event per interval to CloudWatch Logs (not CloudWatch metrics),
# in log group RDSOSMetrics, one log stream per instance named after its DbiResourceId.
# docs: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/USER_Monitoring-Available-OS-Metrics.html
EM_LOG_GROUP = "RDSOSMetrics"
EM_DEFAULT_DAYS = 2
# Groups whose JSON value is a list of dicts; the second item names the sub-key.
EM_LIST_GROUPS = {"diskIO": "device", "fileSys": "mountPoint", "network": "interface"}
EM_SCALAR_EXTRAS = ("numVCPUs", "uptime")
# A PostgreSQL backend's process name carries "<user> <db> <client-ip>(<port>) <command>".
# Drop the identifying prefix and PIDs: keeps what the process is doing, without user, database or client IP.
EM_PROC_CONN = re.compile(r"^(postgres:\s*)\S+\s+\S+\s+\S+\(\d+\)\s*")
EM_PROC_PID = re.compile(r"\b(PID|pid)\s+\d+")


def em_process_name(name: str, raw: bool) -> str:
    if raw:
        return name
    return EM_PROC_PID.sub(r"\1", EM_PROC_CONN.sub(r"\1", name or "")).strip()


def em_flatten(payload: dict):
    """Yield (metric_path, value) for every numeric field, excluding processList."""
    for key, val in payload.items():
        if key == "processList":
            continue
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if key in EM_SCALAR_EXTRAS:
                yield key, val
        elif isinstance(val, dict):
            for sub, v in val.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    yield f"{key}.{sub}", v
        elif isinstance(val, list) and key in EM_LIST_GROUPS:
            name_field = EM_LIST_GROUPS[key]
            for idx, item in enumerate(val):
                if not isinstance(item, dict):
                    continue
                # The Aurora cluster-volume diskIO entry has no `device`; name it explicitly.
                name = str(item.get(name_field) or ("cluster" if key == "diskIO" else idx)).strip("/") or "root"
                for sub, v in item.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        yield f"{key}.{name}.{sub}", v


def em_fetch_events(logs, resource_id: str, start: datetime, end: datetime):
    """Yield parsed Enhanced Monitoring payloads from the instance's RDSOSMetrics log stream."""
    kw = {"logGroupName": EM_LOG_GROUP, "logStreamNames": [resource_id],
          "startTime": int(start.timestamp() * 1000), "endTime": int(end.timestamp() * 1000)}
    while True:
        resp = logs.filter_log_events(**kw)
        for ev in resp.get("events", []):
            try:
                payload = json.loads(ev["message"])
            except (ValueError, KeyError):
                continue
            ts = payload.get("timestamp")
            if isinstance(ts, str):
                try:
                    stamp = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)
                except ValueError:
                    stamp = datetime.fromtimestamp(ev["timestamp"] / 1000, timezone.utc)
            else:
                stamp = datetime.fromtimestamp(ev["timestamp"] / 1000, timezone.utc)
            yield stamp, payload
        token = resp.get("nextToken")
        if not token:
            return
        kw["nextToken"] = token


def collect_enhanced_monitoring(logs, instances: list[dict], out_dir: Path, end: datetime,
                                days: int, raw_process_list: bool):
    """Collect Enhanced Monitoring OS metrics from CloudWatch Logs. Returns (summary_rows, report, errors)."""
    summary_rows, report, errors = [], {}, []
    dp_fh = gzip.open(out_dir / "em_datapoints.csv.gz", "wt", newline="")
    dp = csv.writer(dp_fh)
    dp.writerow(["timestamp", "instance", "role", "metric", "value"])
    pl_fh = gzip.open(out_dir / "em_process_list.csv.gz", "wt", newline="")
    pl = csv.writer(pl_fh)
    if raw_process_list:
        pl.writerow(["timestamp", "instance", "role", "name", "id", "parentID", "tgid",
                     "cpuUsedPc", "memoryUsedPc", "rss_kb", "vss_kb"])
    else:
        pl.writerow(["timestamp", "instance", "role", "name", "processes",
                     "cpuUsedPc_sum", "memoryUsedPc_sum", "rss_kb_sum"])
    try:
        start = end - timedelta(days=days)
        for inst in instances:
            iid = inst["DBInstanceIdentifier"]
            role = "WRITER" if inst["_IsClusterWriter"] else "READER"
            interval = inst.get("MonitoringInterval") or 0
            entry = {"enabled": interval > 0, "monitoring_interval_s": interval}
            report[iid] = entry
            if not interval:
                entry["skipped"] = "Enhanced Monitoring disabled on this instance (MonitoringInterval=0)"
                log(f"  {iid}: SKIPPED — Enhanced Monitoring disabled")
                continue
            entry["window_days"] = days
            try:
                log(f"  {iid}: reading {EM_LOG_GROUP} at {interval}s, last {days} days ...")
                series: dict[str, list[tuple[datetime, float]]] = {}
                events = rows = pl_rows = 0
                for stamp, payload in em_fetch_events(logs, inst["DbiResourceId"], start, end):
                    events += 1
                    for metric, value in em_flatten(payload):
                        dp.writerow([stamp.isoformat(), iid, role, metric, value])
                        series.setdefault(metric, []).append((stamp, float(value)))
                        rows += 1
                    procs = [p for p in payload.get("processList", []) or [] if isinstance(p, dict)]
                    if raw_process_list:
                        for p in procs:
                            pl.writerow([stamp.isoformat(), iid, role, p.get("name", ""), p.get("id", ""),
                                         p.get("parentID", ""), p.get("tgid", ""), p.get("cpuUsedPc", ""),
                                         p.get("memoryUsedPc", ""), p.get("rss", ""), p.get("vss", "")])
                            pl_rows += 1
                    else:
                        agg: dict[str, list[float]] = {}
                        for p in procs:
                            a = agg.setdefault(em_process_name(str(p.get("name", "")), False), [0.0, 0.0, 0.0, 0.0])
                            a[0] += 1
                            a[1] += float(p.get("cpuUsedPc") or 0)
                            a[2] += float(p.get("memoryUsedPc") or 0)
                            a[3] += float(p.get("rss") or 0)
                        for name, a in sorted(agg.items()):
                            pl.writerow([stamp.isoformat(), iid, role, name, int(a[0]),
                                         round(a[1], 2), round(a[2], 2), int(a[3])])
                            pl_rows += 1
                if not events:
                    entry["skipped"] = (f"no events in {EM_LOG_GROUP} for the last {days} days "
                                        "(check the log group retention)")
                    log(f"  {iid}: no Enhanced Monitoring events found in the window")
                    continue
                for metric, vals in series.items():
                    vals.sort(key=lambda x: x[0])
                    summary_rows.append({"namespace": "EnhancedMonitoring", "metric": metric, "scope": "instance",
                                         "dimensions": f"DBInstanceIdentifier={iid}", "period_s": interval,
                                         "stat": "Value", "unit_doc": "", **summarize(vals)})
                entry.update(events=events, metrics=len(series), rows=rows, process_rows=pl_rows)
                log(f"  {iid}: {events:,} events, {len(series)} metrics, {rows:,} rows, {pl_rows:,} process rows")
            except (BotoCoreError, ClientError) as exc:
                code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
                if code == "ResourceNotFoundException":
                    entry["skipped"] = f"log group {EM_LOG_GROUP} or stream not found"
                    log(f"  {iid}: SKIPPED — {EM_LOG_GROUP} log group or stream not found")
                    continue
                errors.append({"source": "enhanced_monitoring", "instance": iid, "error": str(exc)})
                entry["error"] = str(exc)
                log(f"  {iid}: ERROR collecting Enhanced Monitoring: {exc}")
    finally:
        for fh in (dp_fh, pl_fh):
            fh.close()
    return summary_rows, report, errors


def summarize(values: list[tuple[datetime, float]]) -> dict:
    if not values:
        return {"points": 0}
    vals = sorted(v for _, v in values)
    ts_max, v_max = max(values, key=lambda x: x[1])
    n = len(vals)
    return {"points": n, "avg": sum(vals) / n, "p50": vals[n // 2], "p95": vals[min(n - 1, int(n * 0.95))],
            "p99": vals[min(n - 1, int(n * 0.99))], "max": v_max, "max_at": ts_max.isoformat(),
            "first": values[0][0].isoformat(), "last": values[-1][0].isoformat()}


# ---------------------------------------------------------------- main

def parse_resolutions(spec: str) -> list[tuple[int, int]]:
    out = []
    for item in spec.split(","):
        period, days = (int(x) for x in item.split(":"))
        if not 1 <= days <= MAX_DAYS_BACK:
            raise SystemExit(f"--resolutions: days_back must be 1..{MAX_DAYS_BACK} (got {days} for {period}s)")
        out.append((period, days))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Collect every CloudWatch metric of an Aurora cluster (read-only).")
    ap.add_argument("--cluster-identifier", required=True)
    ap.add_argument("--region", required=True)
    ap.add_argument("--profile", default=None, help="AWS profile (default: environment/default chain)")
    ap.add_argument("--output-dir", default=".")
    ap.add_argument("--resolutions", default=",".join(f"{p}:{d}" for p, d in DEFAULT_RESOLUTIONS),
                    help=f"period_seconds:days_back list, days_back <= {MAX_DAYS_BACK} (default: 60:15,300:30,3600:30)")
    ap.add_argument("--percentiles", default=",".join(DEFAULT_PERCENTILES),
                    help="extended statistics to try; empty string disables (default: p50,p90,p99)")
    ap.add_argument("--no-usage", action="store_true", help="skip AWS/Usage account quota metrics")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--no-pi", action="store_true", help="skip Performance Insights counters, top SQL and waits")
    ap.add_argument("--no-sql-text", action="store_true", help="omit SQL text from pi_top_sql.csv (keeps SQL ids)")
    ap.add_argument("--enhanced-monitoring", action="store_true",
                    help="also collect Enhanced Monitoring OS metrics from the RDSOSMetrics CloudWatch Logs group "
                         "(sub-minute granularity and per-process CPU/memory); off by default")
    ap.add_argument("--em-days", type=int, default=EM_DEFAULT_DAYS,
                    help=f"days of Enhanced Monitoring to read, 1..{MAX_DAYS_BACK} (default: {EM_DEFAULT_DAYS}); "
                         "the volume grows with a smaller monitoring interval")
    ap.add_argument("--em-raw-process-list", action="store_true",
                    help="write one Enhanced Monitoring row per process ID, with the full process name. "
                         "PostgreSQL backend names include the database user, database and client IP; "
                         "the default aggregates by a sanitised name instead")
    args = ap.parse_args()
    resolutions = parse_resolutions(args.resolutions)
    if args.enhanced_monitoring and not 1 <= args.em_days <= MAX_DAYS_BACK:
        raise SystemExit(f"--em-days must be 1..{MAX_DAYS_BACK} (got {args.em_days})")

    started = datetime.now(timezone.utc)
    stamp = started.strftime("%Y%m%d_%H%M%S")
    run_name = f"aurora_cw_v2_{args.cluster_identifier}_{stamp}"
    out_dir = Path(args.output_dir) / run_name

    cfg = Config(retries={"max_attempts": 10, "mode": "adaptive"})
    try:
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
        rds = session.client("rds", config=cfg)
        cw = session.client("cloudwatch", config=cfg)
        pi = session.client("pi", config=cfg)
        logs = session.client("logs", config=cfg)
    except (BotoCoreError, ClientError) as exc:
        raise SystemExit(f"Could not create an AWS session: {exc}")

    log(f"Aurora CloudWatch collector v{VERSION} — cluster {args.cluster_identifier} ({args.region})")
    try:
        identity = session.client("sts").get_caller_identity()
        log(f"AWS identity: {identity['Arn']}")
    except (BotoCoreError, ClientError) as exc:
        raise SystemExit(f"AWS authentication failed: {exc}")

    log("Collecting inventory (RDS Describe*) ...")
    inventory = collect_inventory(rds, args.cluster_identifier)
    instances = inventory["instances"]
    # Create the output dir only after auth and the cluster lookup succeed (no empty dirs on failure).
    out_dir.mkdir(parents=True, exist_ok=False)
    (out_dir / "inventory.json").write_text(json.dumps(inventory, indent=2, default=to_jsonable))
    for i in instances:
        log(f"  {i['DBInstanceIdentifier']}: {i['DBInstanceClass']} "
            f"{'WRITER' if i['_IsClusterWriter'] else 'READER'} {i.get('AvailabilityZone')}")

    log("Building metric catalog (ListMetrics + documented metrics) ...")
    catalog = build_catalog(cw, args.cluster_identifier, instances, not args.no_usage)
    log(f"  {len(catalog)} series ({sum(1 for s in catalog if 'listmetrics' in s['source'])} with recent data)")

    writer = next((i for i in instances if i["_IsClusterWriter"]), instances[0])
    percentiles = [p for p in args.percentiles.split(",") if p]
    percentiles = probe_percentiles(cw, args.cluster_identifier, writer["DBInstanceIdentifier"], percentiles)
    stats = BASE_STATS + percentiles
    log(f"  statistics: {', '.join(stats)}")

    end = started.replace(second=0, microsecond=0)
    summary_rows, errors, series_with_data = [], [], {}
    total_points = 0
    api_metrics = 0

    for period, days in resolutions:
        start = end - timedelta(days=days)
        path = out_dir / f"datapoints_{period}s.csv.gz"
        log(f"Resolution {period}s, last {days} days ({start:%Y-%m-%d} → {end:%Y-%m-%d}) ...")
        n_rows = 0
        with gzip.open(path, "wt", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["timestamp", "namespace", "metric", "scope", "dimensions", "period_s", *stats])
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futs = {pool.submit(fetch_series, cw, s, stats, period, start, end): s for s in catalog}
                for done, fut in enumerate(as_completed(futs), 1):
                    s = futs[fut]
                    dk = dims_key(s["dimensions"])
                    try:
                        rows, errs = fut.result()
                    except (BotoCoreError, ClientError) as exc:
                        errors.append({"period": period, "metric": s["metric"], "dimensions": dk, "error": str(exc)})
                        continue
                    errors.extend({"period": period, "metric": s["metric"], "dimensions": dk, "error": e} for e in errs)
                    api_metrics += len(stats) * len(time_chunks(start, end, period, len(stats)))
                    if not rows:
                        continue
                    series_with_data.setdefault((s["namespace"], s["metric"], dk), set()).add(period)
                    for ts in sorted(rows):
                        w.writerow([ts.isoformat(), s["namespace"], s["metric"], dims_scope(s["dimensions"]), dk,
                                    period, *[rows[ts].get(st, "") for st in stats]])
                    n_rows += len(rows)
                    for st in ("Average", "Maximum"):
                        vals = [(ts, rows[ts][st]) for ts in sorted(rows) if st in rows[ts]]
                        summary_rows.append({"namespace": s["namespace"], "metric": s["metric"],
                                             "scope": dims_scope(s["dimensions"]), "dimensions": dk,
                                             "period_s": period, "stat": st, "unit_doc": s["unit_doc"],
                                             **summarize(vals)})
                    if done % 50 == 0:
                        log(f"  {done}/{len(catalog)} series")
        total_points += n_rows
        log(f"  {n_rows:,} timestamp rows written to {path.name}")

    pi_report: dict = {}
    if args.no_pi:
        log("Performance Insights: SKIPPED (--no-pi)")
    else:
        log("Performance Insights (1-min counters, top SQL and waits) ...")
        pi_summary, pi_report, pi_errors = collect_performance_insights(pi, instances, out_dir, end,
                                                                        include_sql_text=not args.no_sql_text)
        summary_rows.extend(pi_summary)
        errors.extend(pi_errors)

    em_report: dict = {}
    if args.enhanced_monitoring:
        log(f"Enhanced Monitoring ({EM_LOG_GROUP} log group, last {args.em_days} days) ...")
        em_summary, em_report, em_errors = collect_enhanced_monitoring(
            logs, instances, out_dir, end, args.em_days, args.em_raw_process_list)
        summary_rows.extend(em_summary)
        errors.extend(em_errors)

    with open(out_dir / "metric_catalog.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["namespace", "metric", "scope", "dimensions", "source", "unit_doc", "periods_with_data"])
        for s in catalog:
            dk = dims_key(s["dimensions"])
            periods = sorted(series_with_data.get((s["namespace"], s["metric"], dk), []))
            w.writerow([s["namespace"], s["metric"], dims_scope(s["dimensions"]), dk, s["source"], s["unit_doc"],
                        " ".join(map(str, periods))])

    cols = ["namespace", "metric", "scope", "dimensions", "period_s", "stat", "unit_doc", "points", "avg", "p50",
            "p95", "p99", "max", "max_at", "first", "last"]
    with open(out_dir / "summary.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in sorted(summary_rows, key=lambda r: (r["metric"], r["dimensions"], r["period_s"], r["stat"])):
            w.writerow(r)

    finished = datetime.now(timezone.utc)
    manifest = {
        "collector": "aurora_cloudwatch_collector_v2", "version": VERSION,
        "cluster_identifier": args.cluster_identifier, "region": args.region,
        "started_at": started.isoformat(), "finished_at": finished.isoformat(),
        "resolutions": [{"period_s": p, "days_back": d} for p, d in resolutions],
        "statistics": stats, "series_in_catalog": len(catalog), "series_with_data": len(series_with_data),
        "timestamp_rows": total_points, "getmetricdata_metrics_requested": api_metrics,
        "estimated_cloudwatch_cost_usd": round(api_metrics / 1000 * 0.01, 2),
        "performance_insights": pi_report if not args.no_pi else "skipped (--no-pi)",
        "enhanced_monitoring": em_report if args.enhanced_monitoring else "skipped (not requested)",
        "errors": errors,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))

    zip_path = out_dir.with_suffix(".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(out_dir.iterdir()):
            zf.write(f, f"{run_name}/{f.name}")
    shutil.rmtree(out_dir)

    log(f"Series with data: {len(series_with_data)} of {len(catalog)}; rows: {total_points:,}")
    log(f"GetMetricData metrics requested: {api_metrics:,} (~US$ {manifest['estimated_cloudwatch_cost_usd']})")
    log(f"Output: {zip_path} ({zip_path.stat().st_size / 1e6:.1f} MB) — send this file")
    if errors:
        log(f"FAILED: {len(errors)} errors recorded in manifest.json")
        return 2
    log("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
