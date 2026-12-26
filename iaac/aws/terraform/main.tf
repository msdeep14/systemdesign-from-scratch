locals {
  repo_url       = "https://github.com/msdeep14/systemdesign-from-scratch.git"
  env_suffix     = terraform.workspace == "default" ? "" : "-${terraform.workspace}"
  s3_bucket_name = "${var.s3_bucket_name}${local.env_suffix}"
  runner_label   = terraform.workspace == "default" ? "prod" : terraform.workspace
}

data "aws_ami" "ubuntu" {
  most_recent = true

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-*-26.04-amd64-server-*"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }

  owners = ["099720109477"] # Canonical -- This ensures ubuntu image being downloaded from official ubuntu upstream
}

data "aws_ami" "al2023_minimal" {
  most_recent = true
  owners      = ["137112412989"] # Amazon

  filter {
    name   = "name"
    values = ["al2023-ami-minimal-2023.*-x86_64"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }

  filter {
    name   = "architecture"
    values = ["x86_64"]
  }
}


resource "aws_instance" "db_node" {
  count                  = var.create_db_node ? 1 : 0
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.db_instance_type
  subnet_id              = local.subnet_ids[0]
  key_name               = var.db_key_name
  vpc_security_group_ids = [local.db_sg_id]
  iam_instance_profile   = local.iam_instance_profile

  root_block_device {
    volume_size           = var.db_volume_size
    volume_type           = "gp3"
    delete_on_termination = true
  }

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
# force recreate to fix boot sequence
sudo apt-get update && sudo apt-get install -y git awscli
aws s3 cp s3://photoz-secrets-${var.aws_region}${local.env_suffix}/secrets.env /tmp/secrets.env || true
if [ -f /tmp/secrets.env ]; then
  source /tmp/secrets.env
  rm -f /tmp/secrets.env
fi

if [ -n "$GITHUB_TOKEN" ] && [ "$GITHUB_TOKEN" != "None" ]; then
  git clone https://$${GITHUB_TOKEN}@github.com/msdeep14/systemdesign-from-scratch.git /home/ubuntu/systemdesign-from-scratch
else
  git clone ${local.repo_url} /home/ubuntu/systemdesign-from-scratch
fi
chown -R ubuntu:ubuntu /home/ubuntu/systemdesign-from-scratch
cd /home/ubuntu/systemdesign-from-scratch/photoz

chmod +x configure_dependencies.sh
sudo ./configure_dependencies.sh

LOCAL_IP=$(hostname -I | awk '{print $1}')
cat <<-ENV > .env
POSTGRES_DB=bses
POSTGRES_USER=postgres
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
USE_S3=True
AWS_STORAGE_BUCKET_NAME=${local.s3_bucket_name}
AWS_S3_REGION_NAME=${var.aws_region}
SECRET_KEY=$SECRET_KEY
POSTGRES_HOST=127.0.0.1
NODE_IP=$LOCAL_IP
ENV

docker compose -f docker-compose-db.yml up -d

# Wait for DB to be fully ready before setting up replication
sudo apt-get install -y postgresql-client
until pg_isready -h 127.0.0.1 -U postgres; do
  echo "Waiting for postgres to start..."
  sleep 2
done

# Automate Replication Setup for Clean Deployments
docker exec -i photoz-db-1 bash < ./postgres-init/02-setup-replication.sh
docker compose -f docker-compose-db.yml restart db

# Wait for the DB to come back up after restart
until pg_isready -h 127.0.0.1 -U postgres; do
  echo "Waiting for postgres to restart..."
  sleep 2
done

# Restart PgBouncer to clear cached server login errors
docker compose -f docker-compose-db.yml restart pgbouncer

# Run schema migrations once against local default DB (bypassing PgBouncer)
docker build -t photoz-migrator .
docker run --rm --network host --env-file .env \
  -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_PORT=5432 \
  -e DB_SHARD_HOSTS="" -e SHARDING_WRITE_PRIMARY=default -e SHARDING_READ_SOURCE=default \
  photoz-migrator python manage.py migrate --database=default

# Create one physical replication slot per replica.
# See postgres-init/03-create-replication-slots.sh for manual usage.
REPLICA_COUNT=${var.db_replica_count} bash ./postgres-init/03-create-replication-slots.sh

# Setup automated S3 backups
cat <<'CRON' > /etc/cron.daily/db_backup
#!/bin/bash
set -euo pipefail
docker exec photoz-db-1 pg_dump -U postgres bses > /tmp/bses_backup.sql
aws s3 cp /tmp/bses_backup.sql s3://${local.s3_bucket_name}/db_backups/bses_backup_$(date +%F).sql
CRON
chmod +x /etc/cron.daily/db_backup

if [ "${var.seed_database}" = "true" ]; then
  if [ "${var.db_shard_count}" -gt 0 ]; then
    echo "WARNING: seed_database runs only against default DB (unsharded); sharded nodes are not seeded."
  fi
  echo "Seeding database..."
  sudo apt-get install -y python3-venv libpq-dev postgresql-client
  python3 -m venv venv
  source venv/bin/activate
  pip install -r requirements.txt
  
  # Wait for DB to be fully ready to accept connections
  until pg_isready -h 127.0.0.1 -U postgres; do
    echo "Waiting for postgres to start..."
    sleep 2
  done
  
  python ../chapter04/query_optimization/seed_data.py --reset
  
  # Seed celebrity users
  python manage.py seed_celebrity_users
  
  # Backfill follower counts since bulk_create bypasses signals
  python manage.py backfill_follower_counts
fi
EOF

  tags = { Name = "photoz-db-node${local.env_suffix}" }
}

resource "aws_instance" "db_shard" {
  count                  = var.db_shard_count
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.db_shard_instance_type
  subnet_id              = local.subnet_ids[count.index % length(local.subnet_ids)]
  key_name               = var.db_key_name
  vpc_security_group_ids = [local.db_sg_id]
  iam_instance_profile   = local.iam_instance_profile

  root_block_device {
    volume_size           = var.db_shard_volume_size
    volume_type           = "gp3"
    delete_on_termination = true
  }

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
sudo apt-get update && sudo apt-get install -y git awscli postgresql-client
aws s3 cp s3://photoz-secrets-${var.aws_region}${local.env_suffix}/secrets.env /tmp/secrets.env || true
if [ -f /tmp/secrets.env ]; then
  source /tmp/secrets.env
  rm -f /tmp/secrets.env
fi

if [ -n "$GITHUB_TOKEN" ] && [ "$GITHUB_TOKEN" != "None" ]; then
  git clone https://$${GITHUB_TOKEN}@github.com/msdeep14/systemdesign-from-scratch.git /home/ubuntu/systemdesign-from-scratch
else
  git clone ${local.repo_url} /home/ubuntu/systemdesign-from-scratch
fi
chown -R ubuntu:ubuntu /home/ubuntu/systemdesign-from-scratch
cd /home/ubuntu/systemdesign-from-scratch/photoz

chmod +x configure_dependencies.sh
sudo ./configure_dependencies.sh

LOCAL_IP=$(hostname -I | awk '{print $1}')
cat <<-ENV > .env
POSTGRES_DB=bses
POSTGRES_USER=postgres
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
USE_S3=True
AWS_STORAGE_BUCKET_NAME=${local.s3_bucket_name}
AWS_S3_REGION_NAME=${var.aws_region}
SECRET_KEY=$SECRET_KEY
POSTGRES_HOST=127.0.0.1
NODE_IP=$LOCAL_IP
SHARD_INDEX=${count.index}
ENV

docker compose -f docker-compose-db.yml up -d

until pg_isready -h 127.0.0.1 -U postgres; do
  echo "Waiting for shard_${count.index} postgres to start..."
  sleep 2
done

# Ensure pg_stat_statements is enabled on shard DBs and clear cached PgBouncer auth state
docker compose -f docker-compose-db.yml exec -T db psql -U postgres -d bses -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;" || true

if [ "${var.db_shard_replica_count}" -gt 0 ]; then
  docker exec -i photoz-db-1 bash < ./postgres-init/02-setup-replication.sh
  docker compose -f docker-compose-db.yml restart db
  until pg_isready -h 127.0.0.1 -U postgres; do
    echo "Waiting for shard_${count.index} postgres to restart..."
    sleep 2
  done
  REPLICA_COUNT=${var.db_shard_replica_count} bash ./postgres-init/03-create-replication-slots.sh
fi

docker compose -f docker-compose-db.yml restart pgbouncer

# Run schema migrations once against this shard's local DB (bypassing PgBouncer)
docker build -t photoz-migrator .
docker run --rm --network host --env-file .env \
  -e POSTGRES_HOST=127.0.0.1 -e POSTGRES_PORT=5432 \
  -e DB_SHARD_HOSTS="${count.index}=127.0.0.1:5432" \
  -e SHARDING_WRITE_PRIMARY=shards -e SHARDING_READ_SOURCE=shards \
  photoz-migrator python manage.py migrate --database="shard_${count.index}"
EOF

  tags = { Name = "photoz-db-shard-${count.index}${local.env_suffix}" }
}

resource "aws_instance" "db_shard_replica" {
  count                  = var.db_shard_count * var.db_shard_replica_count
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.db_shard_replica_instance_type
  subnet_id              = local.subnet_ids[count.index % length(local.subnet_ids)]
  key_name               = var.db_key_name
  vpc_security_group_ids = [aws_security_group.db_replica[0].id]
  iam_instance_profile   = local.iam_instance_profile

  root_block_device {
    volume_size           = var.db_shard_volume_size
    volume_type           = "gp3"
    delete_on_termination = true
  }

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
sudo apt-get update && sudo apt-get install -y git awscli
aws s3 cp s3://photoz-secrets-${var.aws_region}${local.env_suffix}/secrets.env /tmp/secrets.env || true
if [ -f /tmp/secrets.env ]; then
  source /tmp/secrets.env
  rm -f /tmp/secrets.env
fi

if [ -n "$GITHUB_TOKEN" ] && [ "$GITHUB_TOKEN" != "None" ]; then
  git clone https://$${GITHUB_TOKEN}@github.com/msdeep14/systemdesign-from-scratch.git /home/ubuntu/systemdesign-from-scratch
else
  git clone ${local.repo_url} /home/ubuntu/systemdesign-from-scratch
fi
chown -R ubuntu:ubuntu /home/ubuntu/systemdesign-from-scratch
cd /home/ubuntu/systemdesign-from-scratch/photoz

chmod +x configure_dependencies.sh
sudo ./configure_dependencies.sh

LOCAL_IP=$(hostname -I | awk '{print $1}')
cat <<-ENV > .env
POSTGRES_DB=bses
POSTGRES_USER=postgres
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
USE_S3=True
AWS_STORAGE_BUCKET_NAME=${local.s3_bucket_name}
AWS_S3_REGION_NAME=${var.aws_region}
AWS_REGION=${var.aws_region}
DEBUG_MODE=False
SECRET_KEY=$SECRET_KEY
PRIMARY_DB_HOST=${aws_instance.db_shard[floor(count.index / var.db_shard_replica_count)].private_ip}
REPLICA_SLOT_NAME=replica_${(count.index % var.db_shard_replica_count) + 1}
NODE_IP=$LOCAL_IP
ENV

docker compose -f docker-compose-replica.yml up -d
EOF

  tags = { Name = "photoz-db-shard-${floor(count.index / var.db_shard_replica_count)}-replica-${(count.index % var.db_shard_replica_count) + 1}${local.env_suffix}" }
}

resource "aws_instance" "db_replica" {
  count                  = var.db_replica_count
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.db_replica_instance_type
  subnet_id              = local.subnet_ids[count.index % length(local.subnet_ids)]
  key_name               = var.db_key_name
  vpc_security_group_ids = [aws_security_group.db_replica[0].id]
  iam_instance_profile   = local.iam_instance_profile

  root_block_device {
    volume_size           = var.db_volume_size
    volume_type           = "gp3"
    delete_on_termination = true
  }

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
# force recreate to fix boot sequence
sudo apt-get update && sudo apt-get install -y git awscli
aws s3 cp s3://photoz-secrets-${var.aws_region}${local.env_suffix}/secrets.env /tmp/secrets.env || true
if [ -f /tmp/secrets.env ]; then
  source /tmp/secrets.env
  rm -f /tmp/secrets.env
fi

if [ -n "$GITHUB_TOKEN" ] && [ "$GITHUB_TOKEN" != "None" ]; then
  git clone https://$${GITHUB_TOKEN}@github.com/msdeep14/systemdesign-from-scratch.git /home/ubuntu/systemdesign-from-scratch
else
  git clone ${local.repo_url} /home/ubuntu/systemdesign-from-scratch
fi
chown -R ubuntu:ubuntu /home/ubuntu/systemdesign-from-scratch
cd /home/ubuntu/systemdesign-from-scratch/photoz

chmod +x configure_dependencies.sh
sudo ./configure_dependencies.sh

LOCAL_IP=$(hostname -I | awk '{print $1}')
cat <<-ENV > .env
POSTGRES_DB=bses
POSTGRES_USER=postgres
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
USE_S3=True
AWS_STORAGE_BUCKET_NAME=${local.s3_bucket_name}
AWS_S3_REGION_NAME=${var.aws_region}
AWS_REGION=${var.aws_region}
DEBUG_MODE=False
SECRET_KEY=$SECRET_KEY
PRIMARY_DB_HOST=${var.create_db_node ? aws_instance.db_node[0].private_ip : var.existing_db_private_ip}
REPLICA_SLOT_NAME=replica_${count.index + 1}
NODE_IP=$LOCAL_IP
ENV

docker compose -f docker-compose-replica.yml up -d
EOF

  tags = { Name = "photoz-db-replica-${count.index + 1}${local.env_suffix}" }
}

resource "aws_instance" "redis_node" {
  count                  = var.create_redis_node ? 1 : 0
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.redis_instance_type
  subnet_id              = local.subnet_ids[0]
  key_name               = var.db_key_name
  vpc_security_group_ids = [local.redis_sg_id]
  iam_instance_profile   = local.iam_instance_profile

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
sudo apt-get update && sudo apt-get install -y redis-server

# Configure redis-server as Primary
sudo sed -i 's/^bind 127.0.0.1 -::1/bind 0.0.0.0/' /etc/redis/redis.conf
sudo sed -i 's/^protected-mode yes/protected-mode no/' /etc/redis/redis.conf
sudo chown redis:redis /etc/redis/redis.conf
sudo systemctl restart redis-server
sudo systemctl enable redis-server
EOF

  tags = { Name = "photoz-redis-node${local.env_suffix}" }
}

resource "aws_instance" "redis_replica" {
  count                  = var.create_redis_node ? var.redis_replica_count : 0
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.redis_replica_instance_type
  subnet_id              = local.subnet_ids[(count.index + 1) % length(local.subnet_ids)]
  key_name               = var.db_key_name
  vpc_security_group_ids = [local.redis_sg_id]
  iam_instance_profile   = local.iam_instance_profile

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
sudo apt-get update && sudo apt-get install -y redis-server

PRIMARY_IP="${aws_instance.redis_node[0].private_ip}"

# Configure redis-server as Replica
sudo sed -i 's/^bind 127.0.0.1 -::1/bind 0.0.0.0/' /etc/redis/redis.conf
sudo sed -i 's/^protected-mode yes/protected-mode no/' /etc/redis/redis.conf
echo "replicaof $PRIMARY_IP 6379" | sudo tee -a /etc/redis/redis.conf
sudo chown redis:redis /etc/redis/redis.conf
sudo systemctl restart redis-server
sudo systemctl enable redis-server
EOF

  tags = { Name = "photoz-redis-replica-${count.index + 1}${local.env_suffix}" }
}

resource "aws_instance" "redis_feeds_node" {
  count                  = var.create_redis_feeds_node ? 1 : 0
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.redis_feeds_instance_type
  subnet_id              = local.subnet_ids[0]
  key_name               = var.db_key_name
  vpc_security_group_ids = [local.redis_sg_id]
  iam_instance_profile   = local.iam_instance_profile

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
sudo apt-get update && sudo apt-get install -y redis-server

# Configure redis-server as Feeds Primary
sudo sed -i 's/^bind 127.0.0.1 -::1/bind 0.0.0.0/' /etc/redis/redis.conf
sudo sed -i 's/^protected-mode yes/protected-mode no/' /etc/redis/redis.conf
sudo chown redis:redis /etc/redis/redis.conf
sudo systemctl restart redis-server
sudo systemctl enable redis-server
EOF

  tags = { Name = "photoz-redis-feeds-node${local.env_suffix}" }
}

resource "aws_instance" "redis_feeds_replica" {
  count                  = var.create_redis_feeds_node ? var.redis_feeds_replica_count : 0
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.redis_feeds_replica_instance_type
  subnet_id              = local.subnet_ids[(count.index + 1) % length(local.subnet_ids)]
  key_name               = var.db_key_name
  vpc_security_group_ids = [local.redis_sg_id]
  iam_instance_profile   = local.iam_instance_profile

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e
sudo apt-get update && sudo apt-get install -y redis-server

FEEDS_PRIMARY_IP="${try(aws_instance.redis_feeds_node[0].private_ip, "")}"

# Configure redis-server as Feeds Replica
sudo sed -i 's/^bind 127.0.0.1 -::1/bind 0.0.0.0/' /etc/redis/redis.conf
sudo sed -i 's/^protected-mode yes/protected-mode no/' /etc/redis/redis.conf
echo "replicaof $FEEDS_PRIMARY_IP 6379" | sudo tee -a /etc/redis/redis.conf
sudo chown redis:redis /etc/redis/redis.conf
sudo systemctl restart redis-server
sudo systemctl enable redis-server
EOF

  tags = { Name = "photoz-redis-feeds-replica-${count.index + 1}${local.env_suffix}" }
}

resource "aws_instance" "redis_sentinel_node" {
  count                  = var.create_redis_sentinel_node ? var.redis_sentinel_count : 0
  ami                    = data.aws_ami.al2023_minimal.id
  instance_type          = var.redis_sentinel_instance_type
  subnet_id              = local.subnet_ids[count.index % length(local.subnet_ids)]
  key_name               = var.db_key_name
  vpc_security_group_ids = [local.redis_sg_id]
  iam_instance_profile   = local.iam_instance_profile

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -e

# Setup 512MB swap for safe bursts on nano instance
if [ ! -f /swapfile ]; then
    dd if=/dev/zero of=/swapfile bs=1M count=512
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# Install redis (AL2023 provides redis6)
dnf install -y redis6 || dnf install -y redis

if systemctl list-unit-files | grep -q '^redis6-sentinel\.service'; then
    REDIS_USER="redis6"
    CONF_DIR="/etc/redis6"
    DATA_DIR="/var/lib/redis6"
    SERVICE_NAME="redis6-sentinel"
elif systemctl list-unit-files | grep -q '^redis-sentinel\.service'; then
    REDIS_USER="redis"
    CONF_DIR="/etc/redis"
    DATA_DIR="/var/lib/redis"
    SERVICE_NAME="redis-sentinel"
else
    REDIS_USER="$(id -u redis6 >/dev/null 2>&1 && echo redis6 || echo redis)"
    CONF_DIR="/etc/redis"
    DATA_DIR="/var/lib/redis"
    SERVICE_NAME=""
fi

mkdir -p "$CONF_DIR" "$DATA_DIR"
chown "$REDIS_USER:root" "$CONF_DIR"
chown "$REDIS_USER:$REDIS_USER" "$DATA_DIR"
chmod 750 "$CONF_DIR" "$DATA_DIR"

cat <<SENTINEL > "$CONF_DIR/sentinel.conf"
port 26379
bind 0.0.0.0
protected-mode no
dir $DATA_DIR

%{if var.create_redis_node~}
sentinel monitor ${var.redis_master_name} ${try(aws_instance.redis_node[0].private_ip, "")} 6379 2
sentinel down-after-milliseconds ${var.redis_master_name} 3000
sentinel failover-timeout ${var.redis_master_name} 5000
sentinel parallel-syncs ${var.redis_master_name} 1
%{endif~}

%{if var.create_redis_feeds_node~}
sentinel monitor ${var.redis_feeds_master_name} ${try(aws_instance.redis_feeds_node[0].private_ip, "")} 6379 2
sentinel down-after-milliseconds ${var.redis_feeds_master_name} 3000
sentinel failover-timeout ${var.redis_feeds_master_name} 5000
sentinel parallel-syncs ${var.redis_feeds_master_name} 1
%{endif~}
SENTINEL

chown "$REDIS_USER:root" "$CONF_DIR/sentinel.conf"
chmod 640 "$CONF_DIR/sentinel.conf"
command -v restorecon >/dev/null 2>&1 && restorecon -R "$CONF_DIR" "$DATA_DIR" || true

if [ -n "$SERVICE_NAME" ]; then
    if [ "$SERVICE_NAME" = "redis6-sentinel" ]; then
        mkdir -p /etc/systemd/system/redis6-sentinel.service.d
        cat <<DROPIN > /etc/systemd/system/redis6-sentinel.service.d/override.conf
[Service]
ExecStart=
ExecStart=/usr/bin/redis6-sentinel $CONF_DIR/sentinel.conf --sentinel --daemonize no --supervised systemd
DROPIN
        systemctl daemon-reload
    fi
    systemctl enable "$SERVICE_NAME"
    systemctl restart "$SERVICE_NAME"
else
    REDIS_BIN="$(command -v redis6-server || command -v redis-server)"
    nohup "$REDIS_BIN" "$CONF_DIR/sentinel.conf" --sentinel > /var/log/redis-sentinel.log 2>&1 &
fi
EOF

  tags = { Name = "photoz-redis-sentinel-${count.index + 1}${local.env_suffix}" }
}

locals {
  redis_primary_ip        = try(aws_instance.redis_node[0].private_ip, "")
  redis_replica_ips       = var.create_redis_node ? aws_instance.redis_replica[*].private_ip : []
  redis_feeds_primary_ip  = try(aws_instance.redis_feeds_node[0].private_ip, "")
  redis_feeds_replica_ips = var.create_redis_feeds_node ? aws_instance.redis_feeds_replica[*].private_ip : []
  redis_sentinel_ips      = var.create_redis_sentinel_node ? aws_instance.redis_sentinel_node[*].private_ip : []
  redis_sentinels         = join(",", [for ip in local.redis_sentinel_ips : "${ip}:26379"])
  db_shard_private_ips    = var.db_shard_count > 0 ? aws_instance.db_shard[*].private_ip : []
  db_shard_hosts          = join(",", [for ip in local.db_shard_private_ips : "${ip}:6432"])
  db_shard_replica_hosts = var.db_shard_count > 0 && var.db_shard_replica_count > 0 ? join(",", [
    for idx, inst in aws_instance.db_shard_replica :
    "${floor(idx / var.db_shard_replica_count)}=${inst.private_ip}:6432"
  ]) : ""
}

resource "aws_launch_template" "app_node" {
  name_prefix   = "photoz-app-node${local.env_suffix}-"
  image_id      = data.aws_ami.ubuntu.id
  instance_type = var.app_instance_type
  key_name      = var.app_key_name

  network_interfaces {
    security_groups             = [local.app_sg_id]
    associate_public_ip_address = true
  }

  iam_instance_profile {
    name = local.iam_instance_profile
  }

  user_data = base64encode(<<EOF
#!/bin/bash
set -e
# force recreate to fix boot sequence
sudo apt-get update && sudo apt-get install -y git awscli
aws s3 cp s3://photoz-secrets-${var.aws_region}${local.env_suffix}/secrets.env /tmp/secrets.env || true
if [ -f /tmp/secrets.env ]; then
  source /tmp/secrets.env
  rm -f /tmp/secrets.env
fi

if [ -n "$GITHUB_TOKEN" ] && [ "$GITHUB_TOKEN" != "None" ]; then
  git clone https://$${GITHUB_TOKEN}@github.com/msdeep14/systemdesign-from-scratch.git /home/ubuntu/systemdesign-from-scratch
else
  git clone ${local.repo_url} /home/ubuntu/systemdesign-from-scratch
fi
chown -R ubuntu:ubuntu /home/ubuntu/systemdesign-from-scratch
cd /home/ubuntu/systemdesign-from-scratch/photoz

chmod +x configure_dependencies.sh
sudo ./configure_dependencies.sh

LOCAL_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
LOCAL_IP=$${LOCAL_IP:-$(hostname -I | awk '{print $1}')}
cat <<-ENV > .env
POSTGRES_DB=bses
POSTGRES_USER=postgres
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
USE_S3=True
AWS_STORAGE_BUCKET_NAME=${local.s3_bucket_name}
AWS_S3_REGION_NAME=${var.aws_region}
AWS_REGION=${var.aws_region}
DEBUG_MODE=False
SECRET_KEY=$SECRET_KEY
POSTGRES_HOST=${var.create_db_node ? aws_instance.db_node[0].private_ip : var.existing_db_private_ip}
REPLICA_DB_HOSTS=${var.db_replica_count > 0 ? join(",", aws_instance.db_replica[*].private_ip) : ""}
REPLICA_DB_PORT=6432
DB_SHARD_HOSTS=${local.db_shard_hosts}
DB_SHARD_REPLICA_HOSTS=${local.db_shard_replica_hosts}
SHARDING_WRITE_PRIMARY=${var.db_shard_count > 0 ? "shards" : "default"}
SHARDING_READ_SOURCE=${var.db_shard_count > 0 ? "shards" : "default"}
ENV_SUFFIX=${local.env_suffix}
CONSUL_RETRY_JOIN=${local.consul_auto_join}
NODE_IP=$LOCAL_IP
REDIS_SENTINELS=${local.redis_sentinels}
REDIS_MASTER_NAME=${var.redis_master_name}
REDIS_URL=${var.create_redis_node ? "redis://${aws_instance.redis_node[0].private_ip}:6379/1" : ""}
REDIS_FEEDS_MASTER_NAME=${var.redis_feeds_master_name}
REDIS_FEEDS_URL=${var.create_redis_feeds_node ? "redis://${try(aws_instance.redis_feeds_node[0].private_ip, "")}:6379/0" : ""}
KAFKA_BOOTSTRAP_SERVERS=${var.create_kafka_cluster ? local.kafka_bootstrap_servers : ""}
KAFKA_REPLICATION_FACTOR=${var.create_kafka_cluster ? "3" : "1"}
AWS_S3_CUSTOM_DOMAIN=${aws_cloudfront_distribution.photoz_cdn.domain_name}
CLOUDFRONT_DISTRIBUTION_ID=${aws_cloudfront_distribution.photoz_cdn.id}
ALLOWED_HOSTS=${aws_cloudfront_distribution.photoz_app_cdn.domain_name},localhost,127.0.0.1
CSRF_TRUSTED_ORIGINS=https://${aws_cloudfront_distribution.photoz_app_cdn.domain_name}
ENV

docker compose -f docker-compose-app.yml up -d
EOF
  )

  tag_specifications {
    resource_type = "instance"
    tags = {
      Name = "photoz-app-node${local.env_suffix}"
    }
  }
}

resource "aws_autoscaling_group" "app_nodes" {
  name                = "photoz-app-asg${local.env_suffix}"
  vpc_zone_identifier = local.subnet_ids
  desired_capacity    = var.app_desired_capacity
  max_size            = var.app_max_size
  min_size            = var.app_min_size

  depends_on = [aws_cloudwatch_log_group.app_logs, aws_autoscaling_group.consul_servers]

  launch_template {
    id      = aws_launch_template.app_node.id
    version = "$Latest"
  }

  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 50
    }
  }

  tag {
    key                 = "Name"
    value               = "photoz-app-node${local.env_suffix}"
    propagate_at_launch = true
  }
}

resource "aws_autoscaling_policy" "scale_up" {
  name                   = "photoz-scale-up${local.env_suffix}"
  scaling_adjustment     = 1
  adjustment_type        = "ChangeInCapacity"
  cooldown               = 300
  autoscaling_group_name = aws_autoscaling_group.app_nodes.name
}

resource "aws_cloudwatch_metric_alarm" "cpu_high" {
  alarm_name          = "photoz-cpu-high${local.env_suffix}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "CPUUtilization"
  namespace           = "AWS/EC2"
  period              = 60
  statistic           = "Average"
  threshold           = 70

  dimensions = {
    AutoScalingGroupName = aws_autoscaling_group.app_nodes.name
  }

  alarm_description = "This metric monitors ec2 cpu utilization"
  alarm_actions     = [aws_autoscaling_policy.scale_up.arn]
}

resource "aws_autoscaling_policy" "scale_down" {
  name                   = "photoz-scale-down${local.env_suffix}"
  scaling_adjustment     = -1
  adjustment_type        = "ChangeInCapacity"
  cooldown               = 300
  autoscaling_group_name = aws_autoscaling_group.app_nodes.name
}

resource "aws_cloudwatch_metric_alarm" "cpu_low" {
  alarm_name          = "photoz-cpu-low${local.env_suffix}"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 2
  metric_name         = "CPUUtilization"
  namespace           = "AWS/EC2"
  period              = 60
  statistic           = "Average"
  threshold           = 30

  dimensions = {
    AutoScalingGroupName = aws_autoscaling_group.app_nodes.name
  }

  alarm_description = "This metric monitors ec2 cpu utilization"
  alarm_actions     = [aws_autoscaling_policy.scale_down.arn]
}

resource "aws_ssm_parameter" "auto_schedule_enabled" {
  name  = "/photoz/${terraform.workspace}/auto_schedule_enabled"
  type  = "String"
  value = var.enable_auto_schedule ? "true" : "false"
}
