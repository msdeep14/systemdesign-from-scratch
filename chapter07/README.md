# Chapter 07: Scaling Write Traffic

## Phase 3A — Consul Cluster (Independent Service Discovery)

Extracts Consul from the co-located Nginx container into a dedicated 3-node Raft cluster. App servers register `photoz-app` health checks with this cluster (matching AWS deployment). Nginx uses consul-template to dynamically build its upstream block from live Consul data.

### What Changed from Baseline

| Component | Before | After |
|---|---|---|
| Consul | Sidecar inside Nginx container | 3-node dedicated cluster (`consul-1`, `consul-2`, `consul-3`) |
| nginx.conf | Static file (`nginx.conf.local`) mounted at startup | Generated at runtime by consul-template from `nginx.conf.ctmpl` |
| Health checks | App server (`photoz-app`) on sidecar Consul | App server (`photoz-app`) on dedicated 3-node Consul cluster |
| Consul-template target | `127.0.0.1:8500` (local sidecar) | `consul-agent:8500` (local client agent joined to cluster) |

### Service Definition Files

```
photoz/consul/
  web.json          # AWS host-mode: photoz-app HTTP check on http://localhost:8000/
  local/web.json    # Local bridge-mode: photoz-app with address=web, HTTP check on http://web:8000/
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

This container joins the cluster and loads `consul/local/web.json`. It runs the `photoz-app` health check and reports results back to the cluster.

```bash
docker compose up -d consul-agent
```

Confirm the service synced:

```bash
docker compose logs consul-agent | grep "Synced"
```

Expected output includes `Synced service: service=photoz-app` and `Synced check: check=web-ping`.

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
consul, photoz-app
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

## Phase 3A (AWS) — Dedicated Consul Cluster in Terraform

Separates the Consul server from the Load Balancer EC2 instance (`lb_node`) into a dedicated Auto Scaling Group (`consul.tf`). Both `lb_node` and `app_nodes` run a local `consul-agent` sidecar in `network_mode: host` and join the Consul cluster using AWS EC2 tags (`provider=aws`).

### What Changed for AWS

- **`iaac/aws/terraform/consul.tf`**: Launch Template + Auto Scaling Group (`min = max = desired = var.consul_server_count`) spread across all 3 AZ subnets. Each server runs `hashicorp/consul:1.17` in `-server` mode with `-bootstrap-expect=${var.consul_server_count}` and `-retry-join="provider=aws ..."`.
- **`iaac/aws/terraform/variables.tf` & `*.tfvars`**: Added `create_consul_cluster`, `consul_instance_type` (`t3.micro`), and `consul_server_count` (`3`).
- **`iaac/aws/terraform/security.tf`**: Added `photoz-consul-sg` allowing RPC (`8300`), Serf gossip (`8301-8302` TCP/UDP), HTTP API (`8500` from VPC and deployer IP), DNS (`8600`), and SSH (`22`).
- **`photoz/docker-compose-lb.yml`**: Replaced embedded `consul-server` with `consul-agent` connecting to the Consul cluster via `CONSUL_RETRY_JOIN`. `nginx-router` reads Consul locally at `127.0.0.1:8500` via `CONSUL_ADDR` and mounts `./static:/app/staticfiles:ro`.
- **`photoz/docker-compose-app.yml`**: Updated `consul-agent` to `hashicorp/consul:1.17`, `restart: always`, `-retry-join=${CONSUL_RETRY_JOIN}`, and `-bind=${NODE_IP}`.
- **`photoz/consul/web.json` vs `photoz/consul/local/web.json`**: `consul/web.json` omits `"address"` and checks `http://localhost:8000/` so AWS App EC2 nodes register their EC2 private IP. Local Docker Compose mounts `consul/local/web.json` (which uses `"address": "web"` on the bridge network).

### Deploy on AWS

```bash
cd iaac/aws/terraform
terraform apply
```

Wait 2-3 minutes for instances to install Docker and form Raft quorum, then inspect Consul server IPs and open the UI:

```bash
terraform refresh
terraform output consul_server_public_ips
# Open http://<any-consul-public-ip>:8500/ui (port 8500 is open to your public IP)
```

### What Happens If a Consul EC2 Instance Dies on AWS

1. **Container or process crash**: Docker `--restart always` restarts `consul-server` on the same EC2 instance using `/var/lib/consul` on disk.
2. **EC2 termination or hardware failure**:
   - **No downtime**: The surviving 2 of 3 servers maintain Raft quorum (`quorum = 2`). If the dead node was leader, the remaining 2 elect a new leader in 1-3 seconds.
   - **LB and App stay connected**: `nginx-router` and App service registration talk to their local `consul-agent` (`127.0.0.1:8500`), which already knows all healthy Consul servers via gossip and routes around the dead server.
   - **Auto-replacement**: Consul Autopilot removes the dead peer from Raft after ~10-15 seconds. Because Consul runs in an AWS Auto Scaling Group (`min = desired = max = 3`), AWS launches a replacement EC2 instance automatically. On boot, `provider=aws` tag auto-join discovers the 2 surviving servers, pulls the Raft snapshot, and Autopilot promotes the replacement back to a Raft voter after 10 seconds.

---

## Phase 3B — Network Load Balancer & Multi-AZ Nginx Cluster

Adds a Layer 4 AWS Network Load Balancer (NLB) in front of a Multi-AZ Auto Scaling Group of Nginx reverse proxies. Locally, HAProxy (`nlb-sim`) mimics AWS NLB in front of two Nginx containers (`nginx-lb-1`, `nginx-lb-2`).

### What Changed from Phase 3A

| Component | Phase 3A | Phase 3B |
|---|---|---|
| AWS Entry Point | Single `aws_instance.lb_node` | `aws_lb.photoz_nlb` (Multi-AZ L4 NLB) |
| AWS Nginx Tier | 1 static EC2 instance | `aws_autoscaling_group.lb_nodes` (default 2 across AZs, min 2, max 4) |
| NLB Health Check | None | HTTP `GET /healthz` on Nginx port 80 (`200 ok`) |
| CloudWatch Log Stream | Shared `nginx-proxy` stream | Per-instance `nginx-proxy-${NODE_IP}` stream |
| Local Simulation | Single `nginx` container on `:80` | `nlb-sim` (HAProxy TCP on `:80`) -> `nginx-lb-1`, `nginx-lb-2` |

### Local Setup and Failover Verification

Build and start the updated stack (removes the old single `photoz-nginx-1` container):

```bash
cd photoz
docker compose build nginx-lb-1 nginx-lb-2
docker compose up -d --remove-orphans
```

Verify health checks and round-robin distribution across both Nginx containers:

```bash
curl -i http://localhost/healthz
# Expected: HTTP/1.1 200 OK -> ok

for i in 1 2 3 4; do curl -s -o /dev/null -w "%{http_code}\n" http://localhost/; done
# Expected: 302 for each request

docker compose logs --tail=5 nginx-lb-1
docker compose logs --tail=5 nginx-lb-2
# Both containers show incoming GET / requests
```

Test live Nginx failover (`nlb-sim` probes `/healthz` every 2 seconds with `fall 2`):

```bash
docker kill photoz-nginx-lb-1
# Wait ~4-5 seconds for 2 failed health checks, then test traffic:
curl -s -o /dev/null -w "%{http_code}\n" http://localhost/
# Expected: 302 (all traffic served cleanly by nginx-lb-2)

# Restore nginx-lb-1
docker compose up -d nginx-lb-1
```

### AWS Deployment with NLB

```bash
cd iaac/aws/terraform
terraform apply
```

Wait 2-3 minutes for all instances to boot and pass `/healthz`, then inspect outputs:

```bash
terraform output -raw app_https_url
terraform output -raw nlb_dns_name
terraform output lb_asg_name
terraform output lb_server_public_ips
```

Open the `app_https_url` (`https://<app_cloudfront_domain>`) in your browser for HTTPS access (CloudFront forwards requests to `nlb_dns_name` over HTTP, passing `CloudFront-Forwarded-Proto` through Nginx to Django; direct `http://<nlb_dns_name>` access is blocked by `photoz-nlb-sg`). Ensure all code changes are committed and pushed to GitHub before running `terraform apply`, because EC2 `user_data` clones this repository on boot.


