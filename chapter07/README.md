# Chapter 07: Scaling Write Traffic

## Phase 3A — Consul Cluster (Independent Service Discovery)

Extracts Consul from the co-located Nginx container into a dedicated 3-node Raft cluster. All infrastructure services (app servers, PostgreSQL, Redis, PgBouncer, Kafka) register health checks with this cluster. Nginx uses consul-template to dynamically build its upstream block from live Consul data.

### What Changed from Baseline

| Component | Before | After |
|---|---|---|
| Consul | Sidecar inside Nginx container | 3-node dedicated cluster (`consul-1`, `consul-2`, `consul-3`) |
| nginx.conf | Static file (`nginx.conf.local`) mounted at startup | Generated at runtime by consul-template from `nginx.conf.ctmpl` |
| Health checks | Only app server (`photoz-app`) | App + PostgreSQL primary/replica + Redis core + Redis feeds + PgBouncer + Kafka |
| Consul-template target | `127.0.0.1:8500` (local sidecar) | `consul-1:8500` (external cluster, auto-discovers peers) |

### New Files

```
photoz/consul/
  web.json          # photoz-app: HTTP check on http://web:8000/
  db.json           # postgres-primary: TCP check on db:5432
  db-replica.json   # postgres-replica: TCP check on db-replica:5432
  redis.json        # redis-primary: TCP check on redis-primary:6379
  redis-feeds.json  # redis-feeds-primary: TCP check on redis-feeds-primary:6379
  pgbouncer.json    # pgbouncer: TCP check on pgbouncer:6432
  kafka.json        # kafka: TCP check on kafka:9092
```

### Deployment Steps

After pulling the code changes, run these commands in order. Each step must complete before the next.

**Step 1 — Rebuild the Nginx image**

The Nginx image embeds `start.sh` and `nginx.conf.ctmpl`. Both changed. `docker compose up` does not rebuild images automatically — you must trigger this explicitly.

```bash
cd photoz
docker compose build nginx
```

Expected output: `✔ photoz-nginx  Built`

**Step 2 — Start the Consul cluster**

Start all 3 Consul server containers. They need to discover each other and elect a Raft leader before any service registrations happen.

```bash
docker compose up -d consul-1 consul-2 consul-3
```

**Step 3 — Wait for leader election (~8 seconds)**

Confirm a leader was elected before proceeding:

```bash
sleep 8
curl http://localhost:8500/v1/status/leader
```

Expected: a non-empty JSON string like `"172.18.0.20:8300"`. If empty, wait a few more seconds and retry.

**Step 4 — Start the Consul client agent**

This container joins the cluster and loads all JSON files from `consul/`. It runs the health checks and reports results back to the cluster.

```bash
docker compose up -d consul-agent
```

Confirm all services synced:

```bash
docker compose logs consul-agent | grep "Synced"
```

Expected output includes one `Synced service` and one `Synced check` line per JSON file in `consul/`.

**Step 5 — Recreate Nginx with the rebuilt image**

The running Nginx container is still using the old image. `--force-recreate` replaces it.

```bash
docker compose up -d --force-recreate nginx
```

**Step 6 — Verify**

```bash
# App is accessible (302 = redirect to login, correct)
curl -s -o /dev/null -w "%{http_code}" http://localhost/

# Consul API responds
curl -s -o /dev/null -w "%{http_code}" http://localhost:8500/v1/health/service/photoz-app

# consul-template wrote the nginx upstream dynamically (should show "server web:8000")
docker compose exec nginx cat /etc/nginx/conf.d/nginx.conf

# All services registered in catalog
curl -s http://localhost:8500/v1/catalog/services
```

Expected service catalog:
```
consul, kafka, pgbouncer, photoz-app,
postgres-primary, postgres-replica,
redis-feeds-primary, redis-primary
```

Open the Consul UI: **http://localhost:8500/ui**

---

### Failure Demo

**Kill one Consul server — verify cluster continues:**

This demo requires killing the current **leader** to trigger a re-election. If you kill a follower, the leader stays alive and no election happens.

```bash
# Step 1: find out who the leader is
curl -s http://localhost:8500/v1/status/leader
# Returns an IP:port like "172.18.0.20:8300" — that is consul-3's address

# Step 2: kill the leader (adjust the container name to match who is actually leader)
docker kill photoz-consul-3
```

**What to watch on a surviving follower** (consul-1 or consul-2):

```bash
docker compose logs consul-2 --follow
```

You will see this exact sequence of log lines:

```
# 1. Follower detects heartbeat timeout — leader stopped sending heartbeats
[WARN]  agent.server.raft: heartbeat timeout reached, starting election:
        last-leader-addr=172.18.0.20:8300 last-leader-id=...

# 2. Node transitions from Follower → Candidate and increments term
[INFO]  agent.server.raft: entering candidate state:
        node="Node at 172.18.0.18:8300 [Candidate]" term=3

# 3. Candidate broadcasts RequestVote RPCs to peers
#    If the dead leader is still in the Raft config it will log vote failures:
[ERROR] agent.server.raft: failed to make requestVote RPC:
        target="{Voter ... 172.18.0.20:8300}" error="dial tcp: i/o timeout"

# 4. Once a candidate gets votes from a quorum (1 other peer = 2 total),
#    it becomes leader and broadcasts the result
[INFO]  agent.server: New leader elected: payload=consul-2

# 5. Other surviving nodes log the same elected leader confirmation
[INFO]  agent.server: New leader elected: payload=consul-2
```

**Check the new leader via API:**

```bash
curl http://localhost:8500/v1/status/leader
# Returns the new leader's address e.g. "172.18.0.18:8300" (consul-2)
```

**Verify the app still works during re-election:**

```bash
curl -s -o /dev/null -w "%{http_code}" http://localhost/
# Should still return 302 — consul-template holds a cached service list during the gap
```

**Bring the dead leader back:**

```bash
docker compose up -d consul-3
# It rejoins as a follower; consul-1 logs: [INFO] New leader elected: payload=consul-2
```

---

**Important: killing 2 of 3 nodes breaks the cluster (no quorum)**

If you kill 2 nodes simultaneously, the surviving node cannot reach quorum (needs 2 votes, only has 1). It loops in candidate state indefinitely:

```
[INFO]  agent.server.raft: entering candidate state: ... term=5
[ERROR] agent.server.raft: failed to make requestVote RPC ...
[WARN]  agent.server.raft: Election timeout reached, restarting election
[INFO]  agent.server.raft: entering candidate state: ... term=6
...
[ERROR] agent: Coordinate update error: error="No cluster leader"
```

The cluster recovers the moment a second node comes back up. This is expected behavior — it is the safety guarantee of Raft: **no split-brain, but no progress without quorum**.

**Kill consul-agent — verify nginx falls back gracefully:**

```bash
docker kill photoz-consul-agent

# Services go "critical" in Consul. consul-template removes web:8000 from upstream.
# Nginx serves 502 (not crash — the fallback dummy server keeps syntax valid).
curl -s -o /dev/null -w "%{http_code}" http://localhost/
# Expected: 502

# Restart agent to restore
docker compose up -d consul-agent
# Within 10s, consul-template re-adds web:8000 and nginx reloads automatically.
curl -s -o /dev/null -w "%{http_code}" http://localhost/
# Expected: 302
```

---


