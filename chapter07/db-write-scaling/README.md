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

1. Ensure `db_instance_type = "t3.small"` (2 GiB RAM), `app_instance_type = "t3.large"` (or `"t3.medium"` — 4–8 GiB RAM to prevent OOM with `web` `1536M` + `consumers` `1G`), `app_desired_capacity = 6`, and `app_max_size = 8` in `iaac/aws/terraform/terraform.tfvars` (and `variables.tf`), commit and push changes, then run `terraform apply`.
2. On the DB node (`docker-compose-db.yml` runs uncapped), restart `db` and `pgbouncer` if reusing an existing node so `log_min_duration_statement=500` and `pgbouncer.ini` apply.
3. On one App node, seed `5,000,000` rows (`~2.4 GB` > `t3.small` 2 GiB RAM) directly against `db_node` port `5432` so `photos_photo` and `idx_photo_caption_trgm` spill RAM onto EBS disk:
   ```bash
   POSTGRES_PORT=5432 python manage.py seed_write_scale_photos --users 100 --photos 5000000 --batch-size 5000
   ```
4. Run the benchmark targeting your CloudFront HTTPS endpoint (from an EC2 node or your machine):
   ```bash
   python chapter07/db-write-scaling/benchmark_write_bottleneck.py \
     --host https://<app-cloudfront-domain> \
     --stages 50,150,300,500 \
     --duration 30
   ```

---

## 3. Logs & Metrics to Watch

### Expected Failure Signature
- Low concurrency stage (`50`): near 0 errors, healthy throughput.
- High concurrency stages (`300`–`450`+): `OK/s` plateaus and drops, `p95`/`p99` climbs past `3000–5000ms`, and `Breakdown` shows rising `http_500` errors (database pool/query timeouts) rather than `http_502` proxy/health-check failures.

### Local Inspection Commands

**1. Django `OperationalError` tracebacks and EMF `DatabaseLatency` / `StatusCode: 500`:**
```bash
cd photoz
docker compose logs -f web | grep -E '"StatusCode": 500|OperationalError|query timeout|query wait timeout'
```

**2. PgBouncer connection queue saturation (`wait`, `query timeout`, `SHOW POOLS`):**
```bash
cd photoz
docker compose exec pgbouncer psql -h 127.0.0.1 -U pgbouncer -p 6432 pgbouncer -c "SHOW POOLS;"
docker compose logs --tail=50 pgbouncer | grep -E "query timeout|query_wait_timeout|stats:"
```

**3. PostgreSQL active writes, wait events, and `pg_stat_statements`:**
```bash
cd photoz
docker compose exec -T db psql -U postgres -d bses -c \
  "SELECT pid, state, wait_event_type, wait_event, now() - query_start AS duration, left(query, 80) FROM pg_stat_activity WHERE state <> 'idle';"

docker compose exec -T db psql -U postgres -d bses -c \
  "SELECT calls, round(mean_exec_time::numeric, 2) AS mean_ms, round(max_exec_time::numeric, 2) AS max_ms, left(query, 80) FROM pg_stat_statements WHERE query LIKE '%photos_photo%' ORDER BY total_exec_time DESC LIMIT 5;"

docker compose logs --tail=50 db | grep "duration:"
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
