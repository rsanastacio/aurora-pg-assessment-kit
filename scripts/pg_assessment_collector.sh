#!/usr/bin/env bash
# ==============================================================================
# PostgreSQL Pre-Migration Data Collector  v2.0
# Runs against the source PostgreSQL database (read-only)
# ==============================================================================
# PURPOSE
#   Collect PostgreSQL metadata needed to assess migration readiness.
#   This script only READS system catalog data —
#   it never modifies your database and never copies row-level data.
#
# SCOPE
#   Most PostgreSQL system catalogs (pg_class, pg_proc, pg_extension,
#   information_schema, ...) are PER-DATABASE: a single connection can only
#   see the objects of the database it is connected to.  This script therefore
#   enumerates every database on the instance and connects to each one in turn.
#
# BUNDLE LAYOUT
#   <bundle>/                     cluster-wide data (roles, settings, sizes...)
#   <bundle>/databases/<dbname>/  per-database data (tables, extensions...)
#
# WHAT TO DO AFTER RUNNING
#   1. A ZIP file is created in the current directory.
#   2. Share it with the team running the assessment.
#
# REQUIREMENTS
#   - psql client (see --help for install instructions)
#   - Read access on pg_catalog and information_schema
#
# SOURCES
#   Query structure adapted from:
#     https://github.com/neondatabase/pg-prechecks (MIT License)
#   PostgreSQL system catalog reference:
#     https://www.postgresql.org/docs/current/catalogs.html
# ==============================================================================

set -euo pipefail

SCRIPT_VERSION="2.0"
BUNDLE_PREFIX="pg_assessment"
OUTPUT_DIR="${BUNDLE_PREFIX}_$(date +%Y%m%d_%H%M%S)"
ZIP_FILE="${OUTPUT_DIR}.zip"
ERROR_LOG=""

# ── Connection ────────────────────────────────────────────────────────────────
PGHOST=""
PGPORT="5432"
PGUSER=""
PGDATABASE="postgres"
PGSSLMODE="require"
DB_TYPE="generic"   # used as a hint in metadata; does not change what is collected

# ── Database selection ────────────────────────────────────────────────────────
INCLUDE_DATABASES=""   # comma-separated allow-list; empty means "all"
EXCLUDE_DATABASES=""   # comma-separated deny-list
DB_LIST=()             # databases actually collected
DB_DIRS=()             # matching output sub-directory for each entry of DB_LIST
DB_SKIPPED=""          # space-separated names we could not connect to
                       # (a string, not an array: bash 3.2 cannot expand an
                       #  empty array under `set -u`)

# Managed-service internal databases that are never part of a migration.
SYSTEM_DATABASES="rdsadmin,azure_maintenance,azure_sys,cloudsqladmin,alloydbadmin,alloydbmetadata"

# Query target — both are reassigned while looping over databases.
TARGET_DB=""
TARGET_DIR=""

# ── Colors ────────────────────────────────────────────────────────────────────
BOLD='\033[1m'; CYAN='\033[0;36m'; GREEN='\033[0;32m'
YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'

# ── Helpers ───────────────────────────────────────────────────────────────────
log()   { echo -e "${BOLD}▸${NC} $*"; }
ok()    { echo -e "  ${GREEN}✓${NC} $*"; }
skip()  { echo -e "  ${YELLOW}–${NC} $* (skipped — insufficient privileges)"; }
fail()  { echo -e "  ${RED}✗${NC} $*"; }

# Queries run against ${TARGET_DB} and write into ${TARGET_DIR}.  Both are set
# once for cluster-wide data, then reassigned for each database in the loop.
# On failure, write an error stub so the SA tool knows the query was attempted
# but could not run.
save_query() {
    local label="$1"   # human-readable name for log
    local file="$2"    # destination filename inside TARGET_DIR
    local query="$3"

    if PGPASSWORD="${PGPASSWORD:-}" PGSSLMODE="${PGSSLMODE}" \
       psql -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${TARGET_DB}" \
            --csv -c "${query}" > "${TARGET_DIR}/${file}" 2>>"${ERROR_LOG}"; then
        ok "${label}"
    else
        echo "ERROR: query failed — check error.log" > "${TARGET_DIR}/${file}"
        skip "${label}"
    fi
}

save_query_plain() {
    local label="$1"
    local file="$2"
    local query="$3"

    if PGPASSWORD="${PGPASSWORD:-}" PGSSLMODE="${PGSSLMODE}" \
       psql -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${TARGET_DB}" \
            -t -A -c "${query}" > "${TARGET_DIR}/${file}" 2>>"${ERROR_LOG}"; then
        ok "${label}"
    else
        echo "ERROR" > "${TARGET_DIR}/${file}"
        skip "${label}"
    fi
}

# Read a single scalar value without writing a file (used for discovery).
query_value() {
    local db="$1"
    local query="$2"

    PGPASSWORD="${PGPASSWORD:-}" PGSSLMODE="${PGSSLMODE}" \
      psql -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${db}" \
           -t -A -c "${query}" 2>>"${ERROR_LOG}" || true
}

# Turn a database name into a filesystem-safe directory name.
sanitize_name() {
    printf '%s' "$1" | tr -c 'A-Za-z0-9._-' '_'
}

# Case-insensitive membership test against a comma-separated list.
in_csv_list() {
    local needle
    local list
    needle="$(printf '%s' "$1" | tr 'A-Z' 'a-z')"
    list="$(printf '%s' "$2" | tr 'A-Z' 'a-z')"
    [[ -z "${list}" ]] && return 1

    local item
    IFS=',' read -ra _items <<< "${list}"
    for item in "${_items[@]}"; do
        # trim surrounding whitespace
        item="${item#"${item%%[![:space:]]*}"}"
        item="${item%"${item##*[![:space:]]}"}"
        [[ "${item}" == "${needle}" ]] && return 0
    done
    return 1
}

# ── Parse connection string ───────────────────────────────────────────────────
parse_connection_string() {
    local connstr="$1"

    # Remove the scheme (postgresql:// or postgres://)
    local rest="${connstr#*://}"

    # Split on @ to get userinfo and hostinfo
    local userinfo="${rest%%@*}"
    local hostinfo="${rest#*@}"

    # Parse user:password
    if [[ "${userinfo}" == *:* ]]; then
        PGUSER="${userinfo%%:*}"
        export PGPASSWORD="${userinfo#*:}"
    else
        PGUSER="${userinfo}"
    fi

    # Split hostinfo into host:port/dbname?params
    local hostport_db="${hostinfo%%\?*}"
    local params="${hostinfo#*\?}"
    [[ "${params}" == "${hostinfo}" ]] && params=""

    # Split host:port from /dbname
    local hostport="${hostport_db%%/*}"
    local dbname="${hostport_db#*/}"
    [[ "${dbname}" == "${hostport_db}" ]] && dbname=""

    # Parse host and port
    if [[ "${hostport}" == *:* ]]; then
        PGHOST="${hostport%%:*}"
        PGPORT="${hostport#*:}"
    else
        PGHOST="${hostport}"
    fi

    # Database name
    [[ -n "${dbname}" ]] && PGDATABASE="${dbname}"

    # Parse query parameters (sslmode, channel_binding, etc.)
    if [[ -n "${params}" ]]; then
        IFS='&' read -ra pairs <<< "${params}"
        for pair in "${pairs[@]}"; do
            local key="${pair%%=*}"
            local val="${pair#*=}"
            case "${key}" in
                sslmode) PGSSLMODE="${val}" ;;
            esac
        done
    fi
}

# ── Usage ─────────────────────────────────────────────────────────────────────
usage() {
cat <<'HELP'
PostgreSQL Pre-Migration Data Collector — Usage & Connection Guide
================================================================

USAGE
  ./pg_assessment_collector.sh --connection-string=URI [OPTIONS]
  ./pg_assessment_collector.sh --host=HOST --user=USER [OPTIONS]

CONNECTION STRING (simplest)
  --connection-string=URI
      Standard PostgreSQL connection URI. Example:
      postgresql://$PGUSER:$PGPASSWORD@$PGHOST:5432/dbname?sslmode=require

REQUIRED (if not using --connection-string)
  --host=HOST       Database server hostname or IP
  --user=USER       Database user

OPTIONAL
  --port=PORT       Port (default: 5432)
  --dbname=DB       Database used for the initial connection (default: postgres)
  --password=PASS   Password (prefer PGPASSWORD env var — see below)
  --db-type=TYPE    Source platform:
                    aws-rds | aws-aurora | azure-flexible | azure-single |
                    gcp-cloudsql | supabase | generic  (default: generic)
  --ssl-mode=MODE   disable | prefer | require | verify-full  (default: require)
  --help            Show this message

DATABASE SELECTION
  By default EVERY database on the instance is inspected, because PostgreSQL
  catalogs are per-database — connecting to a single database would only
  report that database's tables, extensions and functions.

  --databases=a,b,c          Only inspect these databases
  --exclude-databases=x,y    Inspect everything except these

  Databases you cannot connect to are reported at the end and listed in
  metadata.json under "databases_skipped".

PASSWORD OPTIONS
  --password=PASS   Pass inline (shown in examples below)

  Or use PGPASSWORD env var:
    export PGPASSWORD="your_password"
    ./pg_assessment_collector.sh --host=... --user=...

  Or use ~/.pgpass (no password on command line):
    echo "hostname:5432:dbname:user:password" >> ~/.pgpass
    chmod 600 ~/.pgpass

INSTALL PSQL (if not already installed)
  macOS:   brew install libpq
           export PATH="$(brew --prefix libpq)/bin:$PATH"
  Ubuntu:  sudo apt-get install -y postgresql-client
  RHEL:    sudo yum install -y postgresql
  Windows: Install from https://www.postgresql.org/download/
           or use WSL with the Ubuntu instructions above

MINIMUM REQUIRED GRANTS (ask your DBA if you can't use the admin user)
  GRANT pg_monitor TO <your_user>;
  GRANT SELECT ON ALL TABLES IN SCHEMA information_schema TO <your_user>;
  GRANT SELECT ON ALL TABLES IN SCHEMA pg_catalog TO <your_user>;

================================================================
 CONNECTION EXAMPLES
================================================================

USING A CONNECTION STRING (simplest)
  ./pg_assessment_collector.sh \
    --connection-string="postgresql://$PGUSER:$PGPASSWORD@$PGHOST:5432/mydb?sslmode=require"

  You can combine it with --db-type:
  ./pg_assessment_collector.sh \
    --connection-string="postgresql://$PGUSER:$PGPASSWORD@$PGHOST/neondb?sslmode=require" \
    --db-type=supabase

================================================================
 CONNECTION EXAMPLES BY DATABASE TYPE (individual parameters)
================================================================

1. AMAZON RDS FOR POSTGRESQL
   ./pg_assessment_collector.sh \
     --host=mydb.cxxx123.us-east-1.rds.amazonaws.com \
     --user=postgres \
     --password=your_password \
     --dbname=myappdb \
     --db-type=aws-rds

   Note: your IP must be allowed in the RDS Security Group (TCP 5432)

2. AMAZON AURORA POSTGRESQL
   Use the CLUSTER writer endpoint, not an instance endpoint.
   ./pg_assessment_collector.sh \
     --host=mycluster.cluster-cxxx123.us-east-1.rds.amazonaws.com \
     --user=postgres \
     --password=your_password \
     --dbname=myappdb \
     --db-type=aws-aurora

3. AZURE DATABASE FOR POSTGRESQL — FLEXIBLE SERVER
   ./pg_assessment_collector.sh \
     --host=myserver.postgres.database.azure.com \
     --user=adminuser \
     --password=your_password \
     --dbname=myappdb \
     --db-type=azure-flexible

   Note: add your IP under Networking → Firewall rules in the Azure Portal

4. AZURE DATABASE FOR POSTGRESQL — SINGLE SERVER (deprecated)
   Username must include @servername suffix.
   ./pg_assessment_collector.sh \
     --host=myserver.postgres.database.windows.net \
     --user=adminuser@myserver \
     --password=your_password \
     --dbname=myappdb \
     --db-type=azure-single

5. GOOGLE CLOUD SQL — via Cloud SQL Auth Proxy (recommended)
   # Terminal 1: start proxy
   ./cloud-sql-proxy --port=5433 project:region:instance
   # Terminal 2: run assessment
   ./pg_assessment_collector.sh \
     --host=127.0.0.1 \
     --port=5433 \
     --user=postgres \
     --password=your_password \
     --dbname=myappdb \
     --db-type=gcp-cloudsql \
     --ssl-mode=disable

6. SUPABASE
   Use the "Direct connection" string from your Supabase dashboard
   (not the pooler connection).
   ./pg_assessment_collector.sh \
     --host=db.abcdefghijklm.supabase.co \
     --user=postgres \
     --password=your_password \
     --dbname=postgres \
     --db-type=supabase

7. SELF-MANAGED / ON-PREMISE
   ./pg_assessment_collector.sh \
     --host=192.168.1.100 \
     --user=postgres \
     --password=your_password \
     --dbname=myappdb \
     --db-type=generic \
     --ssl-mode=prefer
HELP
    exit 0
}

# ── Arg parsing ───────────────────────────────────────────────────────────────
[[ $# -eq 0 ]] && usage

while [[ $# -gt 0 ]]; do
    case "$1" in
        --connection-string=*) parse_connection_string "${1#*=}" ;;
        --host=*)     PGHOST="${1#*=}" ;;
        --port=*)     PGPORT="${1#*=}" ;;
        --user=*)     PGUSER="${1#*=}" ;;
        --dbname=*)   PGDATABASE="${1#*=}" ;;
        --password=*) export PGPASSWORD="${1#*=}" ;;
        --db-type=*)  DB_TYPE="${1#*=}" ;;
        --ssl-mode=*) PGSSLMODE="${1#*=}" ;;
        --databases=*)         INCLUDE_DATABASES="${1#*=}" ;;
        --exclude-databases=*) EXCLUDE_DATABASES="${1#*=}" ;;
        --help|-h)    usage ;;
        *) echo -e "${RED}Unknown argument: $1${NC}  (run --help for usage)" >&2; exit 1 ;;
    esac
    shift
done

if [[ -z "${PGHOST}" || -z "${PGUSER}" ]]; then
    echo -e "${RED}Error: --host and --user are required (or use --connection-string).${NC}  Run --help for usage." >&2
    exit 1
fi

# ── Pre-flight ────────────────────────────────────────────────────────────────
if ! command -v psql &>/dev/null; then
    echo -e "${RED}Error: psql not found.${NC}  Run --help for install instructions." >&2
    exit 1
fi

echo ""
echo -e "${BOLD}PostgreSQL Pre-Migration Data Collector  v${SCRIPT_VERSION}${NC}"
echo ""
log "Connecting to ${PGHOST}:${PGPORT}/${PGDATABASE} as ${PGUSER} ..."

if ! PGPASSWORD="${PGPASSWORD:-}" PGSSLMODE="${PGSSLMODE}" \
     psql -h "${PGHOST}" -p "${PGPORT}" -U "${PGUSER}" -d "${PGDATABASE}" \
          -c "SELECT 1;" &>/dev/null; then
    echo ""
    echo -e "${RED}Connection failed.${NC}  Troubleshooting steps:"
    echo "  1. Verify host, user, and password"
    echo "  2. Check firewall / security group rules allow TCP ${PGPORT} from your IP"
    echo "  3. Try --ssl-mode=prefer if SSL handshake is failing"
    echo "  4. Test manually:"
    echo "     PGPASSWORD='...' psql -h ${PGHOST} -p ${PGPORT} -U ${PGUSER} -d ${PGDATABASE}"
    exit 1
fi
ok "Connected"

# ── Collect data ──────────────────────────────────────────────────────────────
mkdir -p "${OUTPUT_DIR}"
ERROR_LOG="${OUTPUT_DIR}/error.log"
touch "${ERROR_LOG}"

# Cluster-wide queries run against the database we connected to.
TARGET_DB="${PGDATABASE}"
TARGET_DIR="${OUTPUT_DIR}"

# ── Discover databases ────────────────────────────────────────────────────────
# pg_database is a shared catalog, so this single connection sees every
# database on the instance even though it can only read the objects of its own.
log "Discovering databases on the instance ..."

DISCOVERED=$(query_value "${PGDATABASE}" \
    "SELECT datname FROM pg_database
     WHERE datallowconn
       AND NOT datistemplate
       AND has_database_privilege(current_user, datname, 'CONNECT')
     ORDER BY datname;")

while IFS= read -r db; do
    [[ -z "${db}" ]] && continue
    in_csv_list "${db}" "${SYSTEM_DATABASES}" && continue
    if [[ -n "${INCLUDE_DATABASES}" ]] && ! in_csv_list "${db}" "${INCLUDE_DATABASES}"; then
        continue
    fi
    if in_csv_list "${db}" "${EXCLUDE_DATABASES}"; then
        continue
    fi

    dir="$(sanitize_name "${db}")"
    # Guard against two names collapsing to the same sanitized directory.
    suffix=1
    while [[ -d "${OUTPUT_DIR}/databases/${dir}" ]]; do
        dir="$(sanitize_name "${db}")_${suffix}"
        suffix=$((suffix + 1))
    done
    mkdir -p "${OUTPUT_DIR}/databases/${dir}"

    DB_LIST+=("${db}")
    DB_DIRS+=("${dir}")
done <<< "${DISCOVERED}"

# If discovery failed (restricted role, catalog not readable) still collect the
# database we were pointed at, otherwise the bundle would contain no objects.
if [[ ${#DB_LIST[@]} -eq 0 ]]; then
    if [[ -n "${INCLUDE_DATABASES}" || -n "${EXCLUDE_DATABASES}" ]]; then
        echo -e "${RED}Error: no database matched the selection filters.${NC}" >&2
        exit 1
    fi
    fail "Could not enumerate databases — falling back to '${PGDATABASE}' only"
    echo "WARNING: database discovery returned no rows" >> "${ERROR_LOG}"
    dir="$(sanitize_name "${PGDATABASE}")"
    mkdir -p "${OUTPUT_DIR}/databases/${dir}"
    DB_LIST+=("${PGDATABASE}")
    DB_DIRS+=("${dir}")
else
    ok "Found ${#DB_LIST[@]} database(s): ${DB_LIST[*]}"
fi

echo ""
log "Collecting instance-wide metadata (read-only, no row data copied) ..."
echo ""

# Server version
save_query_plain "Server version" \
    "version.txt" \
    "SELECT version();"

# Version number (machine-readable)
save_query_plain "Version number" \
    "version_num.txt" \
    "SELECT current_setting('server_version_num')::int / 10000;"

# Databases inventory
save_query "Databases" \
    "databases.csv" \
    "SELECT datname, pg_size_pretty(pg_database_size(datname)) AS size,
            pg_encoding_to_char(encoding) AS encoding,
            datcollate AS collation, datctype AS ctype
     FROM pg_database WHERE datistemplate = false ORDER BY pg_database_size(datname) DESC;"

# Roles (no password hashes)
save_query "Roles" \
    "roles.csv" \
    "SELECT rolname, rolsuper, rolcreaterole, rolcreatedb,
            rolreplication, rolcanlogin, rolconnlimit
     FROM pg_roles WHERE rolname NOT LIKE 'pg_%'
     ORDER BY rolname;"

# Tablespaces
save_query "Tablespaces" \
    "tablespaces.csv" \
    "SELECT spcname, pg_tablespace_location(oid) AS location
     FROM pg_tablespace ORDER BY spcname;"

# Key server settings
save_query "Server settings" \
    "settings.csv" \
    "SELECT name, setting, unit, context
     FROM pg_settings
     WHERE name IN (
         'max_connections','shared_buffers','work_mem',
         'maintenance_work_mem','effective_cache_size','temp_buffers',
         'wal_level','max_wal_senders','max_replication_slots',
         'max_prepared_transactions','track_commit_timestamp',
         'max_locks_per_transaction','statement_timeout','lock_timeout',
         'idle_in_transaction_session_timeout','log_min_duration_statement',
         'default_statistics_target','random_page_cost','effective_io_concurrency',
         'max_parallel_workers_per_gather','max_parallel_workers',
         'synchronous_commit',
         'autovacuum','autovacuum_max_workers','default_toast_compression'
     )
     ORDER BY name;"

# Replication status
save_query "WAL / replication" \
    "replication_slots.csv" \
    "SELECT slot_name, plugin, slot_type, active, restart_lsn
     FROM pg_replication_slots ORDER BY slot_name;"

# Active streaming replicas (TCO input: read_replica_count)
save_query "Streaming replicas" \
    "streaming_replicas.csv" \
    "SELECT application_name, client_addr, state, sync_state,
            pg_wal_lsn_diff(sent_lsn, replay_lsn) AS replay_lag_bytes
     FROM pg_stat_replication ORDER BY application_name;"

# Database total size (TCO input: db_size_gb)
save_query "Database size" \
    "database_size.csv" \
    "SELECT pg_database.datname,
            pg_database_size(pg_database.datname) AS size_bytes,
            pg_size_pretty(pg_database_size(pg_database.datname)) AS size_pretty
     FROM pg_database
     WHERE datistemplate = false
     ORDER BY pg_database_size(pg_database.datname) DESC;"

# Connection activity summary
save_query "Connection summary" \
    "connections.csv" \
    "SELECT state, count(*) AS connections,
            max(extract(epoch FROM now() - state_change))::int AS longest_seconds
     FROM pg_stat_activity WHERE pid != pg_backend_pid()
     GROUP BY state ORDER BY count(*) DESC;"

# Prepared transactions
save_query "Prepared transactions" \
    "prepared_transactions.csv" \
    "SELECT gid, prepared, owner, database
     FROM pg_prepared_xacts ORDER BY prepared;"

# ── Workload signal ────────────────────────────────────────────────────────────
log "Collecting workload signal…"

save_query "Per-database activity (pg_stat_database)" \
    "database_activity.csv" \
    "SELECT datname, xact_commit, xact_rollback, blks_hit, blks_read,
            CASE WHEN (blks_hit + blks_read) > 0
              THEN ROUND(100.0 * blks_hit / (blks_hit + blks_read), 2)
              ELSE NULL END AS cache_hit_pct,
            tup_returned, tup_fetched,
            tup_inserted, tup_updated, tup_deleted,
            temp_files, temp_bytes, deadlocks, stats_reset
     FROM pg_stat_database
     WHERE datname IS NOT NULL
       AND datname NOT IN ('template0','template1');"

save_query "Workload signal (read/write ratio)" \
    "workload_signal.csv" \
    "SELECT
       SUM(tup_returned + tup_fetched)              AS reads,
       SUM(tup_inserted + tup_updated + tup_deleted) AS writes,
       CASE WHEN SUM(tup_inserted + tup_updated + tup_deleted) > 0
         THEN ROUND(SUM(tup_returned + tup_fetched)::numeric
                  / SUM(tup_inserted + tup_updated + tup_deleted), 2)
         ELSE NULL END                               AS read_write_ratio,
       SUM(xact_commit + xact_rollback)              AS total_transactions
     FROM pg_stat_database
     WHERE datname NOT IN ('template0','template1');"

save_query "Server uptime" \
    "uptime.csv" \
    "SELECT pg_postmaster_start_time() AS started_at,
            NOW()                       AS now,
            EXTRACT(EPOCH FROM (NOW() - pg_postmaster_start_time()))::bigint
              AS uptime_seconds;"

save_query "HA / replication hint" \
    "ha_hint.csv" \
    "SELECT current_setting('synchronous_commit',         true) AS synchronous_commit,
            current_setting('synchronous_standby_names',  true) AS synchronous_standby_names,
            current_setting('wal_level',                  true) AS wal_level,
            (SELECT COUNT(*) FROM pg_stat_replication)         AS streaming_replicas,
            (SELECT COUNT(*) FROM pg_stat_replication
              WHERE sync_state IN ('sync','quorum'))           AS sync_replicas;"

save_query "Query stats (pg_stat_statements, optional)" \
    "query_stats.csv" \
    "SELECT COUNT(*)                          AS distinct_queries,
            SUM(calls)                        AS total_calls,
            ROUND(SUM(total_exec_time)/1000.0) AS total_exec_seconds,
            SUM(rows)                         AS total_rows
     FROM pg_stat_statements;"

# ── Per-database collection ───────────────────────────────────────────────────
# Everything below reads a PER-DATABASE catalog, so it must be re-run inside
# each database.  A single connection to 'postgres' would report zero tables,
# extensions and functions for every other database on the instance.
collect_database_objects() {
    save_query "Extensions" \
        "extensions.csv" \
        "SELECT e.extname, e.extversion, n.nspname AS schema
         FROM pg_extension e JOIN pg_namespace n ON e.extnamespace = n.oid
         ORDER BY extname;"

    save_query "Extension object dependencies" \
        "extension_usage.csv" \
        "SELECT e.extname AS extension,
                count(DISTINCT d.objid) AS dependent_objects,
                count(DISTINCT CASE WHEN c.relkind = 'r' THEN d.objid END) AS tables,
                count(DISTINCT CASE WHEN c.relkind = 'i' THEN d.objid END) AS indexes,
                count(DISTINCT CASE WHEN c.relkind IS NULL THEN d.objid END) AS other_objects
         FROM pg_extension e
         JOIN pg_depend d ON d.refobjid = e.oid AND d.deptype = 'e'
         LEFT JOIN pg_class c ON c.oid = d.objid
         WHERE e.extname != 'plpgsql'
         GROUP BY e.extname
         ORDER BY dependent_objects DESC;"

    # Columns using extension-provided types (PostGIS geometry, hstore, vector, etc.)
    save_query "Extension type usage in columns" \
        "extension_type_columns.csv" \
        "SELECT e.extname AS extension,
                t.typname AS type_name,
                count(*) AS column_count,
                count(DISTINCT c.relname) AS table_count
         FROM pg_attribute a
         JOIN pg_class c ON a.attrelid = c.oid
         JOIN pg_namespace n ON c.relnamespace = n.oid
         JOIN pg_type t ON a.atttypid = t.oid
         JOIN pg_depend d ON d.objid = t.oid AND d.deptype = 'e'
         JOIN pg_extension e ON d.refobjid = e.oid
         WHERE n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
           AND a.attnum > 0
           AND NOT a.attisdropped
         GROUP BY e.extname, t.typname
         ORDER BY column_count DESC;"

    # Indexes using extension-provided operator classes
    save_query "Extension index usage" \
        "extension_indexes.csv" \
        "SELECT e.extname AS extension,
                am.amname AS index_method,
                count(*) AS index_count,
                pg_size_pretty(sum(pg_relation_size(i.indexrelid))) AS total_index_size
         FROM pg_index i
         JOIN pg_class ic ON ic.oid = i.indexrelid
         JOIN pg_namespace n ON ic.relnamespace = n.oid
         JOIN pg_opclass oc ON oc.oid = ANY(i.indclass)
         JOIN pg_am am ON am.oid = ic.relam
         JOIN pg_depend d ON d.objid = oc.oid AND d.deptype = 'e'
         JOIN pg_extension e ON d.refobjid = e.oid
         WHERE n.nspname NOT IN ('pg_catalog','information_schema')
         GROUP BY e.extname, am.amname
         ORDER BY index_count DESC;"

    save_query "Tables without primary keys" \
        "tables_without_pk.csv" \
        "SELECT n.nspname AS schema, c.relname AS table_name,
                pg_size_pretty(pg_total_relation_size(c.oid)) AS size
         FROM pg_class c
         JOIN pg_namespace n ON c.relnamespace = n.oid
         WHERE c.relkind = 'r'
           AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
           AND NOT EXISTS (
               SELECT 1 FROM pg_constraint k
               WHERE k.conrelid = c.oid AND k.contype = 'p'
           )
         ORDER BY pg_total_relation_size(c.oid) DESC;"

    save_query "Unlogged tables" \
        "unlogged_tables.csv" \
        "SELECT n.nspname AS schema, c.relname AS table_name,
                pg_size_pretty(pg_total_relation_size(c.oid)) AS size
         FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid
         WHERE c.relpersistence = 'u'
           AND c.relkind = 'r'
           AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
         ORDER BY pg_total_relation_size(c.oid) DESC;"

    save_query "Foreign Data Wrappers" \
        "fdw.csv" \
        "SELECT fdwname, fdwhandler::regproc AS handler,
                fdwvalidator::regproc AS validator
         FROM pg_foreign_data_wrapper ORDER BY fdwname;"

    save_query "Procedural languages" \
        "languages.csv" \
        "SELECT lanname, lanpltrusted AS trusted
         FROM pg_language ORDER BY lanname;"

    save_query "Partitioned tables" \
        "partitions.csv" \
        "SELECT n.nspname AS schema, c.relname AS parent_table,
                count(i.inhrelid) AS partition_count
         FROM pg_class c
         JOIN pg_namespace n ON c.relnamespace = n.oid
         LEFT JOIN pg_inherits i ON i.inhparent = c.oid
         WHERE c.relkind = 'p'
           AND n.nspname NOT IN ('pg_catalog','information_schema')
         GROUP BY n.nspname, c.relname;"

    save_query "Generated columns" \
        "generated_columns.csv" \
        "SELECT table_schema, table_name, column_name, data_type, generation_expression
         FROM information_schema.columns
         WHERE is_generated = 'ALWAYS'
         ORDER BY table_schema, table_name, column_name;"

    save_query "Event triggers" \
        "event_triggers.csv" \
        "SELECT evtname, evtevent, evtowner::regrole AS owner,
                evtfoid::regproc AS function, evtenabled
         FROM pg_event_trigger ORDER BY evtname;"

    # User-defined functions (name + language only — no source code)
    save_query "User-defined functions" \
        "functions.csv" \
        "SELECT n.nspname AS schema, p.proname AS name,
                l.lanname AS language,
                pg_get_function_result(p.oid) AS return_type,
                CASE WHEN p.prosecdef THEN 'SECURITY DEFINER' ELSE 'INVOKER' END AS security,
                CASE p.provolatile WHEN 'i' THEN 'IMMUTABLE'
                                   WHEN 's' THEN 'STABLE'
                                   ELSE 'VOLATILE' END AS volatility
         FROM pg_proc p
         JOIN pg_namespace n ON p.pronamespace = n.oid
         JOIN pg_language l ON p.prolang = l.oid
         WHERE n.nspname NOT IN ('pg_catalog','information_schema')
         ORDER BY n.nspname, p.proname;"

    save_query "Publications" \
        "publications.csv" \
        "SELECT pubname, puballtables, pubinsert, pubupdate, pubdelete
         FROM pg_publication ORDER BY pubname;"

    save_query "Table sizes" \
        "table_sizes.csv" \
        "SELECT
            current_database() AS database_name,
            ts.spcname AS tablespace_name,
            pg_tablespace_location(ts.oid) AS tablespace_location,
            ns.nspname AS schema_name,
            c.relname AS table_name,
            pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
            pg_total_relation_size(c.oid) AS total_size_bytes,
            CASE
                WHEN c.reltablespace = 0 THEN 'database default'
                ELSE 'explicit table tablespace'
            END AS tablespace_source
         FROM pg_class AS c
         JOIN pg_namespace AS ns
             ON ns.oid = c.relnamespace
         JOIN pg_database AS db
             ON db.datname = current_database()
         JOIN pg_tablespace AS ts
             ON ts.oid = COALESCE(NULLIF(c.reltablespace, 0), db.dattablespace)
         WHERE c.relkind IN ('r', 'p')
           AND ns.nspname NOT IN ('pg_catalog', 'information_schema')
           AND ns.nspname NOT LIKE 'pg_toast%'
         ORDER BY
             ts.spcname,
             pg_total_relation_size(c.oid) DESC,
             ns.nspname,
             c.relname;"

    save_query "Object counts" \
        "object_counts.csv" \
        "SELECT
            (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
             WHERE c.relkind='r' AND n.nspname NOT IN ('pg_catalog','information_schema')) AS tables,
            (SELECT count(*) FROM pg_indexes
             WHERE schemaname NOT IN ('pg_catalog','information_schema'))                  AS indexes,
            (SELECT count(*) FROM pg_views
             WHERE schemaname NOT IN ('pg_catalog','information_schema'))                  AS views,
            (SELECT count(*) FROM pg_matviews
             WHERE schemaname NOT IN ('pg_catalog','information_schema'))                  AS matviews,
            (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON p.pronamespace=n.oid
             WHERE n.nspname NOT IN ('pg_catalog','information_schema'))                   AS functions,
            (SELECT count(*) FROM pg_trigger t
             JOIN pg_class c ON t.tgrelid=c.oid
             JOIN pg_namespace n ON c.relnamespace=n.oid
             WHERE n.nspname NOT IN ('pg_catalog','information_schema')
               AND NOT t.tgisinternal)                                                     AS triggers,
            (SELECT count(*) FROM information_schema.sequences
             WHERE sequence_schema NOT IN ('pg_catalog','information_schema'))             AS sequences;"

    # User-defined collations only. System collations imported by
    # pg_import_system_collations (the entire glibc locale catalog) live in
    # pg_catalog and exist in every Postgres install, so
    # excluding pg_catalog leaves only collations created via CREATE COLLATION.
    save_query "Custom collations" \
        "collations.csv" \
        "SELECT n.nspname AS collnamespace, c.collname, c.collprovider, c.collencoding, c.collcollate
         FROM pg_collation c
         JOIN pg_namespace n ON n.oid = c.collnamespace
         WHERE n.nspname NOT IN ('pg_catalog','information_schema')
         LIMIT 30;"

    save_query_plain "Large object count" \
        "large_objects.txt" \
        "SELECT count(*) FROM pg_largeobject_metadata;"

    # pg_stat_statements is cluster-wide but only readable where the extension
    # is installed; scope it to this database so per-database files don't overlap.
    save_query "Query stats (pg_stat_statements, optional)" \
        "query_stats.csv" \
        "SELECT COUNT(*)                          AS distinct_queries,
                SUM(calls)                        AS total_calls,
                ROUND(SUM(total_exec_time)/1000.0) AS total_exec_seconds,
                SUM(rows)                         AS total_rows
         FROM pg_stat_statements
         WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database());"
}

echo ""
log "Collecting per-database metadata for ${#DB_LIST[@]} database(s) ..."

DB_COLLECTED=0
i=0
while [[ ${i} -lt ${#DB_LIST[@]} ]]; do
    db="${DB_LIST[$i]}"
    dir="${DB_DIRS[$i]}"
    i=$((i + 1))

    echo ""
    log "Database: ${CYAN}${db}${NC}"
    echo "--- database: ${db} ---" >> "${ERROR_LOG}"

    if [[ "$(query_value "${db}" 'SELECT 1;')" != "1" ]]; then
        fail "Cannot connect to '${db}' — skipped"
        DB_SKIPPED="${DB_SKIPPED}${DB_SKIPPED:+ }${db}"
        rmdir "${OUTPUT_DIR}/databases/${dir}" 2>/dev/null || true
        continue
    fi

    TARGET_DB="${db}"
    TARGET_DIR="${OUTPUT_DIR}/databases/${dir}"
    # Directory names are sanitized, so record the real name for the SA tool.
    printf '%s\n' "${db}" > "${TARGET_DIR}/dbname.txt"

    collect_database_objects
    DB_COLLECTED=$((DB_COLLECTED + 1))
done

# Restore the cluster-wide target for anything that follows.
TARGET_DB="${PGDATABASE}"
TARGET_DIR="${OUTPUT_DIR}"

if [[ ${DB_COLLECTED} -eq 0 ]]; then
    echo ""
    echo -e "${RED}Error: could not collect metadata from any database.${NC}" >&2
    echo "See ${ERROR_LOG} for details." >&2
    exit 1
fi

# ── Write metadata ─────────────────────────────────────────────────────────────
PG_VERSION_MAJOR=$(cat "${OUTPUT_DIR}/version_num.txt" 2>/dev/null | tr -d '[:space:]' || echo "unknown")
PG_VERSION_FULL=$(cat "${OUTPUT_DIR}/version.txt"     2>/dev/null | tr -d '\n'         || echo "unknown")

# Build the JSON arrays describing what was collected.
DATABASES_JSON=""
i=0
while [[ ${i} -lt ${#DB_LIST[@]} ]]; do
    _db="${DB_LIST[$i]}"
    _dir="${DB_DIRS[$i]}"
    i=$((i + 1))
    [[ -f "${OUTPUT_DIR}/databases/${_dir}/dbname.txt" ]] || continue
    # Escape backslashes and double quotes for JSON.
    _db_json=$(printf '%s' "${_db}" | sed 's/\\/\\\\/g; s/"/\\"/g')
    _dir_json=$(printf '%s' "${_dir}" | sed 's/\\/\\\\/g; s/"/\\"/g')
    DATABASES_JSON="${DATABASES_JSON}${DATABASES_JSON:+,}
    { \"name\": \"${_db_json}\", \"path\": \"databases/${_dir_json}\" }"
done

SKIPPED_JSON=""
for _db in ${DB_SKIPPED}; do
    _db_json=$(printf '%s' "${_db}" | sed 's/\\/\\\\/g; s/"/\\"/g')
    SKIPPED_JSON="${SKIPPED_JSON}${SKIPPED_JSON:+, }\"${_db_json}\""
done

cat > "${OUTPUT_DIR}/metadata.json" <<EOF
{
  "assessment_date": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "script_version": "${SCRIPT_VERSION}",
  "bundle_layout": "multi-database",
  "db_type": "${DB_TYPE}",
  "pg_version_major": "${PG_VERSION_MAJOR}",
  "pg_version_full": "${PG_VERSION_FULL}",
  "port": ${PGPORT:-5432},
  "database": "${PGDATABASE}",
  "connection_database": "${PGDATABASE}",
  "database_count": ${DB_COLLECTED},
  "databases": [${DATABASES_JSON}
  ],
  "databases_skipped": [${SKIPPED_JSON}]
}
EOF

ok "Metadata file"

# ── Package bundle ────────────────────────────────────────────────────────────
echo ""
log "Creating bundle ..."

if command -v zip &>/dev/null; then
    zip -r "${ZIP_FILE}" "${OUTPUT_DIR}/" -x "*.DS_Store" >/dev/null
    BUNDLE="${ZIP_FILE}"
else
    tar -czf "${OUTPUT_DIR}.tar.gz" "${OUTPUT_DIR}/"
    BUNDLE="${OUTPUT_DIR}.tar.gz"
fi
ok "Bundle created: ${BOLD}${BUNDLE}${NC}"

# ── Done ──────────────────────────────────────────────────────────────────────
echo ""
echo -e "${BOLD}═══════════════════════════════════════════════════════════${NC}"
echo -e "${BOLD}  Assessment data collected successfully${NC}"
echo -e "${BOLD}═══════════════════════════════════════════════════════════${NC}"
echo ""
echo -e "  ${CYAN}Share this file with the team running the assessment:${NC}"
echo -e "  ${BOLD}  ${BUNDLE}${NC}"
echo ""
echo -e "  PostgreSQL version : ${CYAN}${PG_VERSION_MAJOR}${NC}"
echo -e "  Source type        : ${CYAN}${DB_TYPE}${NC}"
echo -e "  Databases profiled : ${CYAN}${DB_COLLECTED}${NC}"
echo -e "  Output directory   : ${CYAN}${OUTPUT_DIR}/${NC}"
if [[ -n "${DB_SKIPPED}" ]]; then
    echo ""
    echo -e "  ${YELLOW}Skipped (could not connect): ${DB_SKIPPED}${NC}"
    echo -e "  ${YELLOW}Grant CONNECT on those databases for a complete assessment.${NC}"
fi
if [[ -s "${ERROR_LOG}" ]]; then
    echo ""
    echo -e "  ${YELLOW}Some queries were skipped — see ${OUTPUT_DIR}/error.log${NC}"
    echo -e "  ${YELLOW}(This is usually a permissions issue, not critical.)${NC}"
fi
echo ""
echo -e "${BOLD}═══════════════════════════════════════════════════════════${NC}"
