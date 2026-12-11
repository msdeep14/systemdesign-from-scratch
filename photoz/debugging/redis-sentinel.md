# Redis Sentinel Debugging Guide

Short command reference for finding and fixing Redis Sentinel issues in AWS and local Docker Compose.

---

## 1. Check Application Logs (CloudWatch)

Search recent logs (last 60 minutes) across `web` and `consumers` streams. Replace `photoz-app-logs` with `photoz-app-logs-<env>` for non-default Terraform workspaces.

```bash
START_MS=$(( $(date -v-60M +%s) * 1000 ))   # macOS; on Linux use: $(date -d '60 minutes ago' +%s)000

aws logs filter-log-events \
  --log-group-name photoz-app-logs \
  --start-time "$START_MS" \
  --filter-pattern "MasterNotFoundError"

aws logs filter-log-events \
  --log-group-name photoz-app-logs \
  --start-time "$START_MS" \
  --filter-pattern "Redis"
```

What the error means:
- `Error 111 ... Connection refused` on port `26379`: Security Groups allow traffic, but Sentinel is not running on the Sentinel EC2 nodes.
- `timed out`: Security Group (`photoz-redis-sg`), routing, or instance state problem.

---

## 2. Verify Sentinel Endpoints From an App Node

SSH into an App node (`ubuntu` user, `app_key_name`):

```bash
# Check configured Sentinel IPs and master names
grep -E "REDIS_SENTINELS|REDIS_MASTER_NAME|REDIS_FEEDS" /home/ubuntu/systemdesign-from-scratch/photoz/.env

# Test TCP connectivity to each Sentinel IP on port 26379
nc -zv <SENTINEL_IP> 26379

# Test live master discovery from inside the Django web container
cd /home/ubuntu/systemdesign-from-scratch/photoz
docker compose -f docker-compose-app.yml exec web python -c "
import os
from redis.sentinel import Sentinel
sentinels = [(h.split(':')[0], int(h.split(':')[1])) for h in os.environ['REDIS_SENTINELS'].split(',')]
s = Sentinel(sentinels, socket_timeout=1.0)
print('core:', s.discover_master(os.environ['REDIS_MASTER_NAME']))
print('feeds:', s.discover_master(os.environ['REDIS_FEEDS_MASTER_NAME']))
"
```

If `.env` still has old Sentinel IPs after `terraform apply`, roll the App ASG:

```bash
aws autoscaling start-instance-refresh --auto-scaling-group-name "$(terraform -chdir=iaac/aws/terraform output -raw app_server_asg_name)"
```

---

## 3. Inspect Sentinel EC2 Nodes (AWS AL2023)

Find Sentinel node IPs locally:

```bash
aws ec2 describe-instances \
  --filters "Name=tag:Name,Values=photoz-redis-sentinel-*" "Name=instance-state-name,Values=running" \
  --query "Reservations[].Instances[].[Tags[?Key=='Name']|[0].Value,InstanceId,PrivateIpAddress,PublicIpAddress]" \
  --output table
```

SSH in as `ec2-user` using `db_key_name`:

```bash
ssh -i /path/to/<db_key_name>.pem ec2-user@<SENTINEL_PUBLIC_IP>
```

Run on the Sentinel node:

```bash
# 1. Check service state and crash reason
sudo systemctl status redis6-sentinel --no-pager
sudo journalctl -u redis6-sentinel -n 50 --no-pager

# 2. Check bootstrap (user_data) failures
sudo tail -n 80 /var/log/cloud-init-output.log

# 3. Confirm port 26379 is listening
sudo ss -tulpn | grep 26379

# 4. Verify config, permissions (redis6), and --sentinel systemd override
sudo ls -la /etc/redis6 /var/lib/redis6
sudo cat /etc/redis6/sentinel.conf
sudo cat /etc/systemd/system/redis6-sentinel.service.d/override.conf
```

---

## 4. Check Quorum, Masters, and Replicas

Run on any Sentinel node (use `redis6-cli` on AL2023 or `redis-cli` on Ubuntu):

```bash
CLI=$(command -v redis6-cli || command -v redis-cli)

$CLI -p 26379 ping
$CLI -p 26379 sentinel ckquorum mymaster
$CLI -p 26379 sentinel ckquorum feeds-master

$CLI -p 26379 sentinel master mymaster
$CLI -p 26379 sentinel master feeds-master

$CLI -p 26379 sentinel replicas mymaster
$CLI -p 26379 sentinel sentinels mymaster
```

Expected healthy state:
- `ckquorum` returns `OK 3 usable Sentinels. Quorum calculated is 2.`
- `flags` on `sentinel master` is `master` (not `s_down` or `o_down`).
- `num-other-sentinels` is `2`.

If `flags` shows `s_down` or `o_down`, SSH to `redis_node` / `redis_feeds_node` (`ubuntu` user) and check Redis on port `6379`:

```bash
sudo systemctl status redis-server --no-pager
sudo ss -tulpn | grep 6379
redis-cli info replication
```

---

## 5. Common Failures and Fixes

| Symptom | Cause | Fix |
|---|---|---|
| `sentinel directive while not in sentinel mode` | AL2023 `redis6-sentinel` unit omits `--sentinel` | Apply drop-in `override.conf` passing `--sentinel`, `systemctl daemon-reload`, restart `redis6-sentinel` |
| `chown: invalid user: redis:redis` in `cloud-init-output.log` | AL2023 `redis6` package uses user `redis6` and `/etc/redis6` | Recreate Sentinel nodes via `terraform apply` (fixed in `iaac/aws/terraform/main.tf`) |
| `MasterNotFoundError` after `terraform apply` | App nodes still have old Sentinel IPs in `.env` | Run `aws autoscaling start-instance-refresh` on `app_server_asg_name` |
| Connection timeout on `:26379` | Security group `photoz-redis-sg` missing App SG rule | Verify ingress TCP `26379` from `photoz-app-sg` and `10.0.0.0/16` in `iaac/aws/terraform/security.tf` |
| `ckquorum` reports fewer than 3 Sentinels | One or more Sentinel instances stopped or failed boot | Check stopped instances and `cloud-init-output.log` on the missing node |

---

## 6. Local Docker Compose Check

```bash
cd photoz
docker compose ps sentinel-1 sentinel-2 sentinel-3
docker compose logs --tail=50 sentinel-1 sentinel-2 sentinel-3
docker exec photoz-sentinel-1 redis-cli -p 26379 sentinel ckquorum mymaster
docker exec photoz-sentinel-1 redis-cli -p 26379 sentinel ckquorum feeds-master
```
