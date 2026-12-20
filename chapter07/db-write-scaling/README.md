# PostgreSQL Write Bottleneck Replication (Before Sharding)

End-to-end load test that drives `POST /photos/upload/` across CloudFront / HAProxy -> Nginx -> Gunicorn -> PgBouncer -> single PostgreSQL primary so write saturation triggers observable `HTTP 500` database errors and metrics before horizontal sharding is added.

---

## Why Each Layer Was Tuned

| Layer | Change | Reason |
|---|---|---|
| L4 Proxy (`nlb-sim`) | `maxconn 4096` | Avoids TCP connection drops above 1024 concurrent users locally |
| Nginx | `worker_connections 4096`, `keepalive 128`, HTTP/1.1 | Prevents worker connection exhaustion and ephemeral port churn to Gunicorn |
| Consul (`web.json`, `local/web.json`) | `timeout: 8s`, `failures_before_critical: 2` | Prevents Consul's 2s check from marking live app nodes critical (`502` meltdown) while Gunicorn threads queue behind DB writes |
| Gunicorn (`web`) | `gthread` `--workers 4 --threads 128` local (`4×32` per AWS node), `--keep-alive 65` | Keeps enough concurrent S3 + DB requests in flight per node without `gevent`/`psycopg2` C-blocking; aligns keepalive above Nginx 65s |
| S3 Client (`settings.py`) | `AWS_S3_CLIENT_CONFIG = Config(max_pool_connections=64)` | Prevents `botocore` default 10-connection pool bottleneck when `USE_S3=True` |
| AWS App ASG (`variables.tf`) | `app_instance_type = "t3.medium"` default (`t3.large` in `.tfvars`), `app_desired_capacity = 6`, `app_max_size = 8` | Avoids App OOM (`web` 1536M + `consumers` 1G > 2 GiB on `t3.small`) and gives 12 App vCPUs against single DB |
| PgBouncer | `default_pool_size = 16`, `reserve_pool_size = 2`, `query_wait_timeout = 1`, `query_timeout = 1` | Fails queued/slow DB queries cleanly in 1s (`HTTP 500`) instead of hanging into CloudFront (`30s`) or Nginx (`60s`) `504` timeouts, without timing out port `5432` admin tasks |
| PostgreSQL (`db`) | `log_min_duration_statement=500`, `0.10 CPU / 384M` local; uncapped `t3.small` (2 GiB RAM) on AWS | Logs slow writes; AWS runs unthrottled on `t3.small` so `5M` seeded rows (`~2.4 GB`) naturally spill 2 GiB RAM onto EBS disk |

---

## 1. Local Docker Test

### Rebuild and start updated containers

```bash
cd photoz
docker compose build web nginx-lb-1 nginx-lb-2
docker compose up -d --force-recreate db pgbouncer web consul-agent nginx-lb-1 nginx-lb-2 nlb-sim
```

Wait ~15 seconds after recreating `db` for PostgreSQL recovery to finish (`docker compose logs db | grep "ready to accept connections"`).

### Seed baseline rows into `photos_photo`

Bypass PgBouncer (`POSTGRES_HOST=db POSTGRES_PORT=5432`) so bulk inserts do not hit the 1s `query_timeout`:

```bash
docker compose exec -e POSTGRES_HOST=db -e POSTGRES_PORT=5432 web \
  python manage.py seed_write_scale_photos --users 100 --photos 500000 --batch-size 1000

docker compose exec db psql -U postgres -d bses \
  -c "SELECT count(*), pg_size_pretty(pg_total_relation_size('photos_photo')) FROM photos_photo;"
```

### Run the end-to-end bottleneck script

From the repository root:

```bash
source ./photoz/venv/bin/activate
python chapter07/db-write-scaling/benchmark_write_bottleneck.py --self-test
python chapter07/db-write-scaling/benchmark_write_bottleneck.py \
  --host http://localhost \
  --stages 50,150,300,450 \
  --duration 20
```

---

## 2. AWS Test (`USE_S3=True`, Uncapped `t3.small` DB + `6 × t3.large` App Nodes)

1. **Provision stack & verify instance count (Local machine / AWS ASG)**: Ensure `db_instance_type = "t3.small"` (2 GiB RAM), `app_instance_type = "t3.large"` (8 GiB RAM to prevent OOM with `web` `1536M` + `consumers` `1G`), `app_desired_capacity = 6`, `app_min_size = 6` (prevents `cpu_low` from scaling back down to `2`), and `create_load_generator = true` in `iaac/aws/terraform/terraform.tfvars`.
2. **Verify active App instances registered in Consul (run on ANY App node `photoz-app-node`)**:
   ```bash
   # Confirms all 6 App nodes are up and passing health checks (not scaled down by cpu_low)
   curl -s http://127.0.0.1:8500/v1/health/service/photoz-app?passing | \
     python3 -c "import json,sys; d=json.load(sys.stdin); print('healthy_app_nodes:', len(d), [x['Node']['Address'] for x in d])"
   ```
3. **Seed `5,000,000` baseline rows into `photos_photo` (run on ONE App node inside `~/systemdesign-from-scratch/photoz`)**:
   - Note: `seed_write_scale_photos` inserts dummy path strings directly into Postgres (`bulk_create`) and makes **zero S3 API calls** (`$0` S3 cost). Bypass PgBouncer via `POSTGRES_PORT=5432` so batches do not hit the 1s `query_timeout`.
   ```bash
   docker exec -it -e POSTGRES_PORT=5432 photoz-web-1 \
     python manage.py seed_write_scale_photos --users 100 --photos 5000000 --batch-size 5000
   ```
4. **Verify row count, disable GIN `fastupdate`, and reset stats (run on DB node `photoz-db-node` inside `~/systemdesign-from-scratch/photoz`)**:
   ```bash
   # Confirm ~5M+ rows and table/GIN index size (> t3.small 2 GiB RAM) before benchmarking
   docker compose -f docker-compose-db.yml exec -T db psql -U postgres -d bses -c \
     "SELECT count(*), pg_size_pretty(pg_total_relation_size('photos_photo')) AS total, pg_size_pretty(pg_relation_size('idx_photo_caption_trgm')) AS gin_idx FROM photos_photo;"

   # Disable 4 MB pending list so inserts update the GIN tree immediately, then clear old stat counters
   docker compose -f docker-compose-db.yml exec -T db psql -U postgres -d bses -c \
     "ALTER INDEX idx_photo_caption_trgm SET (fastupdate = off); SELECT pg_stat_statements_reset();"
   ```
5. **Run the benchmark from the dedicated EC2 load generator (`photoz-load-gen`, `t3.medium` in `ap-south-1`)**:
   - `iaac/aws/terraform/load_generator.tf` pre-installs `python3`, `python3-requests`, `python3-pil`, raises `nofile=65535` / `ip_local_port_range="1024 65535"`, and clones the repo to `~/systemdesign-from-scratch`.
   - Find your current URL from local Terraform (`terraform -chdir=iaac/aws/terraform output -raw app_https_url`), SSH into `load_generator_public_ip`, and run 2 processes so Python's single-process GIL does not throttle 500 TLS threads:
   ```bash
   # Run on photoz-load-gen from ~/systemdesign-from-scratch
   python3 chapter07/db-write-scaling/benchmark_write_bottleneck.py --self-test

   # Single process (stages 50 -> 500)
   python3 chapter07/db-write-scaling/benchmark_write_bottleneck.py \
     --host https://<app-cloudfront-domain> \
     --stages 50,150,300,500 \
     --duration 30

   # Or 2 parallel processes (300 and 500 total concurrency without single-GIL throttling)
   python3 chapter07/db-write-scaling/benchmark_write_bottleneck.py \
     --host https://<app-cloudfront-domain> --stages 150,250 --duration 30 &
   python3 chapter07/db-write-scaling/benchmark_write_bottleneck.py \
     --host https://<app-cloudfront-domain> --stages 150,250 --duration 30 &
   wait
   ```
   *(Tear down the temporary load-gen EC2 afterward by setting `create_load_generator = false` in `.tfvars`. To preserve the seeded DB across overnight teardowns, see `destroy.sh --skip-db`.)*

---

## 3. Logs & Metrics to Watch

### Expected Failure Signature
- Low concurrency stage (`50`): near 0 errors, healthy throughput.
- High concurrency stages (`300`–`450`+): `OK/s` plateaus and drops, `p95`/`p99` climbs past `3000–5000ms`, and `Breakdown` shows rising `http_500` errors (database pool/query timeouts) rather than `http_502` proxy/health-check failures.

### Inspection Commands (Per Instance Role)

**1. Load Generator EC2 (`photoz-load-gen`) — verify client CPU / GIL headroom:**
- **Where to run**: Temporary load-generator EC2 (`photoz-load-gen`) while load is active:
```bash
# If one python3 process is near 100%+ CPU and idle % drops low, split across 2 processes
top -bn1 | head -n 15
```

**2. App EC2 Nodes (`photoz-app-node`) — healthy count, CPU split (`web` vs `consumers`), latency, and 500s:**
- **Where to run**: Your machine (Local) or **any App EC2 node (`photoz-app-node`)** inside `photoz/`:
```bash
# Confirm expected count of healthy App nodes in Consul (should be 6)
curl -s http://127.0.0.1:8500/v1/health/service/photoz-app?passing | \
  python3 -c "import json,sys; d=json.load(sys.stdin); print('healthy_app_nodes:', len(d), [x['Node']['Address'] for x in d])"

# Check if web + consumers containers are hitting 200% CPU (2 vCPUs on t3.large)
docker stats --no-stream

# Inspect Django RequestLatency vs DatabaseLatency and HTTP 500 DB errors (Local)
docker compose logs -f web | grep -E '"StatusCode": 500|OperationalError|query timeout|query wait timeout'

# Inspect upload latencies & DB errors on AWS (run on an App node; use CloudWatch Insights below for all nodes)
docker compose -f docker-compose-app.yml logs --tail=30 web | grep '"Endpoint": "upload_photo"'
docker compose -f docker-compose-app.yml logs -f web | grep -E '"StatusCode": 500|OperationalError|query timeout|query wait timeout'
```

**3. Nginx LB EC2 Nodes (`photoz-lb-node`) — verify `t3.micro` proxy CPU & cause of any `502`s:**
- **Where to run**: **LB EC2 node (`photoz-lb-node`)** inside `photoz/`:
```bash
docker stats --no-stream
docker compose -f docker-compose-lb.yml logs --tail=50 nginx-router | grep -E "error|502|timed out|refused"
```

**4. Primary DB EC2 Node (`photoz-db-node`) — PgBouncer pool queueing (`cl_waiting`, `sv_active`):**
- **Where to run**: Your machine (Local) or the **Primary DB EC2 node (`photoz-db-node`)** inside `photoz/` (`pgbouncer` admin DB authenticates against `pgbouncer/userlist.txt`):
```bash
# Local
PGPASSWORD="$(awk -F'"' '/^"pgbouncer"/{print $4}' pgbouncer/userlist.txt)" \
  docker compose exec -T -e PGPASSWORD pgbouncer psql -h 127.0.0.1 -U pgbouncer -p 6432 pgbouncer -c "SHOW POOLS;"
docker compose logs --tail=50 pgbouncer | grep -E "query timeout|query_wait_timeout|stats:"

# AWS (run on db_node: cl_active tracks connected app threads, cl_waiting/maxwait tracks queue pressure)
PGPASSWORD="$(awk -F'"' '/^"pgbouncer"/{print $4}' pgbouncer/userlist.txt)" \
  docker compose -f docker-compose-db.yml exec -T -e PGPASSWORD pgbouncer psql -h 127.0.0.1 -U pgbouncer -p 6432 pgbouncer -c "SHOW POOLS;"
docker compose -f docker-compose-db.yml logs --tail=50 pgbouncer | grep -E "query timeout|query_wait_timeout|stats:"
```

**5. Primary DB EC2 Node (`photoz-db-node`) — row count, index size, active waits, and `pg_stat_statements`:**
- **Where to run**: Your machine (Local) or the **Primary DB EC2 node (`photoz-db-node`)** inside `photoz/`:
```bash
# Verify seeded row count and table + GIN index size (target 5M+ rows > 2 GiB DB RAM)
docker compose -f docker-compose-db.yml exec -T db psql -U postgres -d bses -c \
  "SELECT count(*), pg_size_pretty(pg_total_relation_size('photos_photo')) AS total, pg_size_pretty(pg_relation_size('idx_photo_caption_trgm')) AS gin_idx FROM photos_photo;"

# Check active writes and lock/IO wait events (replace '-f docker-compose-db.yml' on Local)
docker compose -f docker-compose-db.yml exec -T db psql -U postgres -d bses -c \
  "SELECT pid, state, wait_event_type, wait_event, now() - query_start AS duration, left(query, 80) FROM pg_stat_activity WHERE state <> 'idle';"

# Check per-query INSERT latency (run SELECT pg_stat_statements_reset(); before a test for clean averages)
docker compose -f docker-compose-db.yml exec -T db psql -U postgres -d bses -c \
  "SELECT calls, round(mean_exec_time::numeric, 2) AS mean_ms, round(max_exec_time::numeric, 2) AS max_ms, left(query, 80) FROM pg_stat_statements WHERE query LIKE '%photos_photo%' ORDER BY total_exec_time DESC LIMIT 5;"

# Check slow query logs (>500ms) and DB container CPU/RAM
docker compose -f docker-compose-db.yml logs --tail=50 db | grep "duration:"
docker stats --no-stream
```

### AWS CloudWatch Logs Insights (`photoz-app-logs`)

Filter EMF metrics for failing uploads and `DatabaseLatency` spikes:
```sql
fields @timestamp, Endpoint, StatusCode, RequestLatency, DatabaseLatency, QueryCount
| filter Endpoint = "upload_photo"
| sort @timestamp desc
| limit 50
```

Filter Django DB timeout tracebacks:
```sql
fields @timestamp, @logStream, @message
| filter @message like /OperationalError|query timeout|query wait timeout|server closed the connection/
| sort @timestamp desc
| limit 50
```

---

## 4. Empirical Learnings & Analysis

### Summary of Observed Runs

| Environment | Topology & Data | Peak OK/s | Errors | DB & Infrastructure Telemetry |
|---|---|---|---|---|
| **Local Docker** (`USE_S3=True` WAN) | `1` `web` (`4×128`), `db` (`0.10 CPU / 384M`), `pgbouncer` (`1s` timeout), `500,232` rows (`242 MB`) | `96.8` (`150` conc) -> drops to `57.8` (`300` conc) | **`33.8%` `http_500`** (`300` conc), **`40.6%` `http_500`** (`450` conc), `0` `502`/`504` | `web` EMF `DatabaseLatency` `~3080ms`; `pgbouncer` `query timeout` (`wait = 668ms/715ms`); `INSERT` max `11.8s` |
| **Local Docker (4 Shards)** (`USE_S3=True` WAN) | `1` `web` (`4×128`), `4 × db-shard` (`0.10 CPU / 384M` each), `4 × pgbouncer` (`1s` timeout), `500,000` rows (`256 MB` total / `52–71 MB` per shard) | **`422.0`** (`300` conc) -> `345.5` (`450` conc) | **`0.03%` `http_500`** (`10 / 31,273`), `0` `502`/`504` | Per-shard `INSERT` `0.96–2.01ms` avg (`1.9–2.5s` max); `shard_0=8,313`, `shard_1=7,558`, `shard_2=8,906`, `shard_3=6,496` |
| **AWS Run 1** (2 App nodes, laptop client) | `2 × t3.large` App (`cpu_low` scaled down to `min=2`), `1 × t3.small` DB (`5M` rows) | `142.4` (flat `150->500`) | `0` | `sv_active = 0–1/16`, `cl_waiting = 0`, `INSERT` `0.16ms` avg; `web-1` `RequestLatency` `67–668ms` vs laptop `p50=3073ms` |
| **AWS Run 2** (6 App nodes, laptop client) | `6 × t3.large` App (`cl_active=767`), `1 × t3.small` DB (`5,069,609` rows / `2,375 MB` total / `598 MB` GIN) | `458.2` (`150` conc) -> flat `~436/s` (`300–500`) | `0` | `sv_active` peaked `6/16` (`sv_idle=10`), `cl_waiting = 0`, `INSERT` `0.17ms` avg (`201.72ms` max) |
| **AWS Run 3** (Single `t3.medium` load-gen, `~5` App nodes, unseeded DB) | `~5` App nodes (`cl_active=639`), `1 × t3.small` DB (unseeded, `fastupdate=on`) | `394.9` (`50` conc) -> drops to `195.9` (`500` conc, `p50=2034ms`) | `8` `http_502` (`50` conc), `0` DB errors | `INSERT` `0.19ms` avg, `cl_waiting = 0`, `sv_active = 0–1/16` |
| **AWS Run 4** (6 App nodes fixed, single load-gen process) | `6 × t3.large` App (`cl_active=765`), `1 × t3.small` DB (unseeded, `fastupdate=on`) | `411.3` (`50` conc) -> `285.9` (`300`, ~73s) -> `392.8` (`500`) | `0` | App node `web-1` (`137.69%`) + `consumers-1` (`62.33%`) = **`200%` CPU** (2/2 vCPUs maxed); load-gen `python3` hit `110%` CPU; `INSERT` `0.19ms` avg |
| **AWS Run 5** (2 load-gen processes, pre-seed `296,795`-row DB) | `6 × t3.large` App (`cl_active=754`), `1 × t3.small` DB (`296,795` rows / `144 MB` / `40 MB` GIN) | `457.5` (`150+150`) -> `442.6` (`250+250`) | `0` | Cumulative `INSERT` `0.41ms` avg across `196,795` calls; `sv_active = 0`, `cl_waiting = 0` |
| **AWS Run 6** (2 load-gen processes, **`5.23M` rows + `fastupdate=off` + reset stats**) | `6 × t3.large` App (`cl_active=752`), `1 × t3.small` DB (`5,229,468` rows / **`2,466 MB`** / **`630 MB` GIN**) | **`457.5`** (`150+150`) -> **`495.1`** (`250+250`) | `0` | Load-gen `python3` at `54.5% + 54.5%` (`31.8%` idle); `32,326` inserts averaged **`1.52 ms`** (`71.49ms` max); `sv_active = 0`, `cl_waiting = 0` |

### Root-Cause Analysis (Current Stop Point)
1. **ASG `app_min_size` scales down while idle**: `cpu_low` (`CPU < 30%`) scales `app_nodes` down to `app_min_size` (`2`) between runs. Always check `healthy_app_nodes: 6` in Consul before benchmarking.
2. **Consul health checks must tolerate slow requests**: Keeping `timeout: "8s"` and `failures_before_critical: 2` prevents false `502` proxy cascades when workers slow down.
3. **Splitting load client into 2 Python processes removed client GIL limits**: Single-process `python3` hit `110%` CPU on `t3.medium` at `300–500` threads; running `2 × 150` / `2 × 250` stabilized client CPU (`54.5%` each) and raised peak throughput to **`495.1 OK/s`**.
4. **Why Postgres (`t3.small`) did not saturate even at `5.23M` rows + `fastupdate = off` (`495 OK/s`):**
   - **App CPU ceiling:** `t3.large` only has **2 vCPUs** (`t3.medium -> t3.large` doubled RAM to `8 GiB`, not CPU). Pillow JPEG processing + S3 HTTPS `PutObject` (`web`: `~138%` CPU) plus Kafka `uploads` fanout consumers (`consumers`: `~62%` CPU) max out **all `200%` CPU (`12` total vCPUs across 6 nodes)** at **`~460–495 OK/s`**.
   - **Postgres headroom on `gp3` SSD:** Disabling `fastupdate` at **`5,229,468` rows (`2,466 MB` total, `630 MB` GIN)** raised `INSERT` latency ~8× (`0.19 ms` -> `1.52 ms`, `71.49 ms` max), yet `gp3` writeback + OS page cache absorbed `495/s`. By Little's Law (`495 × 0.00152s`), inserts only kept **`~0.75` Postgres backends active** out of `16` pool slots (`cl_waiting = 0`).

---

## 5. Further Extension Directions

To push single-primary PostgreSQL past its saturation tipping point cleanly before comparing the 4-shard architecture:

1. **Lift the App & LB CPU ceiling to push `1,500–3,000+ req/s` (`USE_S3=True`):**
   - **Isolate `web` from `consumers`:** Stop `consumers` on web nodes during write benchmarks (or move Kafka consumers to dedicated worker nodes) so `web` reclaims the `~62%` CPU currently spent on background feed fanout.
   - **Add App compute cores:** Switch `app_instance_type` to **`c6i.xlarge`** (`4` dedicated vCPUs, `8 GiB` RAM, no `t3` burst-credit limits) or **`c6i.2xlarge`** and remove `cpus: '2.0'` in `photoz/docker-compose-app.yml`. Monitor Nginx `lb_nodes` (`t3.micro` -> `t3.medium` / `c6i.large` if LB CPU saturates), and split load-gen across `3–4` Python processes.
2. **Test under sustained dirty-page eviction / standard CPU credits on `t3.small` DB:**
   - Run longer stages (e.g., `180–300s` instead of `30s`) so OS page cache dirty writeback flushes continuously during the run and `t3.small` `Unlimited` burst credits are tested under steady load (or switch `db_node` to `credit_specification { cpu_credits = "standard" }`).
3. **Also benchmark a DB-bound write path (without Pillow/S3 CPU overhead):**
   - `POST /photos/upload/` (`USE_S3=True`) spends ~10× more CPU/latency in Pillow + S3 `PutObject` than in Postgres (`1.52 ms`). Benchmarking `POST /photos/<id>/comment/` (or comparing `USE_S3=False`) removes S3/JPEG bottlenecks so existing App nodes can drive `2,000+` pure DB writes/s directly into one Postgres node.
4. **Preserve seeded DB state across teardowns:**
   - Because `db_node` sets `delete_on_termination = true`, overnight teardowns wipe Postgres. Use `iaac/aws/terraform/destroy.sh --skip-db` (with `create_db_node = false` and `existing_db_private_ip` on rebuild) or snapshot the EBS volume to avoid re-seeding `5M+` rows (note: `seed_write_scale_photos` itself incurs `$0` S3 cost).
5. **Proceed to Phase 2 (4-Shard PostgreSQL Scaling):**
   - Once the failing single-primary baseline (`OK/s`, `p95`, `% http_500`, `DatabaseLatency`, `cl_waiting`) is recorded, implement horizontal sharding (`docs/superpowers/plans/2026-12-12-postgres-horizontal-sharding.md`) across `4 × t3.small` shards (`~1.25M` rows / `~590 MB` per shard) and measure before/after write scaling under identical load.

---

## 6. Local 4-Shard Cluster Setup (Containers & Migrations)

### New Containers Added (`photoz/docker-compose-sharded.yml`)

Layered on top of `photoz/docker-compose.yml` (`docker compose -f docker-compose.yml -f docker-compose-sharded.yml up -d`):

| Container | Image / Role | Limits & Pooling | Host Port |
|---|---|---|---|
| `db-shard-0` .. `db-shard-3` | `postgres:15` (standalone primaries, `01-pgbouncer-auth.sql` only) | `0.10 CPU / 384M`, `max_connections=20`, `pg_stat_statements`, `log_min_duration_statement=500` | `5440`–`5443` |
| `pgbouncer-shard-0` .. `pgbouncer-shard-3` | `edoburu/pgbouncer:latest` (uses `entrypoint:` to rewrite `host=db ` → `host=db-shard-{i} `) | `max_client_conn=1000`, `default_pool_size=16`, `query_wait_timeout=1`, `query_timeout=1` | `6440`–`6443` |
| `web` *(override)* | Migrates `default` + `shard_0..3` on port `5432`, then runs Gunicorn (`4×128`) | `DB_SHARD_HOSTS=pgbouncer-shard-0:6432,...`, `SHARDING_WRITE_PRIMARY=shards`, `SHARDING_READ_SOURCE=shards` | via `nlb-sim` (`80`) |

New named volumes: `postgres_shard_0_data` .. `postgres_shard_3_data`.

> **Notes:**
> - `"contenttypes"` is included in `SHARDED_APPS` (`bses/settings.py` & `bses/routers.py`) because `auth.0001_initial` has a foreign key to `django_content_type`.
> - If `photoz-db-1` is recreated while `pgbouncer` is already running, restart `pgbouncer` (`docker compose restart pgbouncer`) so it clears cached auth state.

### Sharding Migrations Added in Chapter 07

| App | Migration | Purpose |
|---|---|---|
| `photos` | `0007_backfill_likes_comments_count.py` *(updated)* | Routes backfill queries and `transaction.atomic()` via `schema_editor.connection.alias` so fresh shard migrations pass `ShardedRouter` |
| `photos` | `0009_alter_comment_user_alter_like_user_and_more.py` | Decouples cross-DB FKs (`db_constraint=False`, `DO_NOTHING`), converts `Photo.id` to Snowflake `BigIntegerField` |
| `stories` | `0003_alter_story_id_alter_story_user.py` | Decouples `Story.user`, converts `Story.id` to Snowflake `BigIntegerField` |
| `stories` | `0004_partition_stories_by_day.py` | Converts `stories_story` to PostgreSQL daily `PARTITION BY RANGE (created_at)` |
| `notifications` | `0004_alter_notification_membership_and_more.py` | Decouples cross-DB FKs (`recipient`, `sender`, `photo`, `story`, `membership`) |
| `users` | `0004_usernamelookup_alter_follow_follower_and_more.py` | Adds `UsernameLookup` and `FollowByFollowing`, decouples `Follow` FKs, widens `auth_user.id` and referencing `user_id`/follow/notification/community columns from `integer` to `bigint` |
| `communities` | `0002_alter_community_creator_alter_community_id_and_more.py` | Decouples `Community.creator` / `CommunityMembership.user`, converts `Community.id` to Snowflake `BigIntegerField` |
| `communities` | `0003_communityphotofeed_usercommunitymembership.py` | Adds `UserCommunityMembership` (keyed by `user_id`) and `CommunityPhotoFeed` (keyed by `community_id`) |

### Generate, Migrate, Seed & Benchmark

```bash
# 1. Regenerate migrations if you change models (run from photoz/)
source ./venv/bin/activate
python manage.py makemigrations photos stories notifications users communities

# 2. Bring up default + 4 shards (web auto-runs migrate on default and shard_0..3)
docker compose -f docker-compose.yml -f docker-compose-sharded.yml up -d

# 3. Or run migrations manually against each shard (bypassing PgBouncer)
for db in default shard_0 shard_1 shard_2 shard_3; do
  docker compose -f docker-compose.yml -f docker-compose-sharded.yml exec -T \
    -e POSTGRES_HOST=db -e POSTGRES_PORT=5432 \
    -e DB_SHARD_HOSTS=db-shard-0:5432,db-shard-1:5432,db-shard-2:5432,db-shard-3:5432 \
    web python manage.py migrate --database="$db"
done

# 4. Seed 500k Snowflake-ID photos across shard_0..3
docker compose -f docker-compose.yml -f docker-compose-sharded.yml exec -T \
  -e DB_SHARD_HOSTS=db-shard-0:5432,db-shard-1:5432,db-shard-2:5432,db-shard-3:5432 \
  web python manage.py seed_write_scale_photos --users 100 --photos 500000 --batch-size 2000

# 5. Verify row counts per shard and run benchmark (from repo root)
for i in 0 1 2 3; do
  docker compose -f photoz/docker-compose.yml -f photoz/docker-compose-sharded.yml exec -T db-shard-$i \
    psql -U postgres -d bses -c "SELECT count(*), pg_size_pretty(pg_total_relation_size('photos_photo')) FROM photos_photo;"
done
python chapter07/db-write-scaling/benchmark_write_bottleneck.py \
  --host http://localhost --stages 50,150,300,450 --duration 20
```
