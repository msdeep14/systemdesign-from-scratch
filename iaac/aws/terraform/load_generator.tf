# Temporary EC2 load generator for Chapter 07 benchmarks (toggle via create_load_generator in .tfvars).

locals {
  load_generator_key_name = var.load_generator_key_name != "" ? var.load_generator_key_name : var.app_key_name
}

resource "aws_security_group" "load_generator" {
  count       = var.create_load_generator ? 1 : 0
  name        = "photoz-load-gen-sg${local.env_suffix}"
  description = "Allow SSH from deployer IP for temporary load generator"
  vpc_id      = local.vpc_id

  ingress {
    description = "SSH from my IP"
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = [local.my_ip_cidr]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_instance" "load_generator" {
  count                       = var.create_load_generator ? 1 : 0
  ami                         = data.aws_ami.ubuntu.id
  instance_type               = var.load_generator_instance_type
  subnet_id                   = local.subnet_ids[0]
  associate_public_ip_address = true
  key_name                    = local.load_generator_key_name
  vpc_security_group_ids      = [aws_security_group.load_generator[0].id]
  iam_instance_profile        = local.iam_instance_profile

  root_block_device {
    volume_size           = 20
    volume_type           = "gp3"
    delete_on_termination = true
  }

  lifecycle {
    ignore_changes = [key_name]
  }
  user_data_replace_on_change = true

  user_data = <<-EOF
#!/bin/bash
set -euo pipefail

export DEBIAN_FRONTEND=noninteractive
apt-get update
# Use distro packages to avoid Ubuntu PEP 668 global pip restrictions.
apt-get install -y git awscli python3 python3-requests python3-pil

# Raise open-file and ephemeral port limits for 500+ concurrent HTTPS sessions.
cat <<'LIMITS' > /etc/security/limits.d/99-loadgen.conf
ubuntu soft nofile 65535
ubuntu hard nofile 65535
LIMITS
sysctl -w net.ipv4.ip_local_port_range="1024 65535"

aws s3 cp s3://photoz-secrets-${var.aws_region}${local.env_suffix}/secrets.env /tmp/secrets.env || true
if [ -f /tmp/secrets.env ]; then
  set -a
  source /tmp/secrets.env
  set +a
fi

if [ -n "$${GITHUB_TOKEN:-}" ] && [ "$${GITHUB_TOKEN:-}" != "None" ]; then
  git clone "https://$${GITHUB_TOKEN}@github.com/msdeep14/systemdesign-from-scratch.git" /home/ubuntu/systemdesign-from-scratch
else
  git clone "${local.repo_url}" /home/ubuntu/systemdesign-from-scratch
fi
rm -f /tmp/secrets.env
chown -R ubuntu:ubuntu /home/ubuntu/systemdesign-from-scratch

sudo -u ubuntu python3 /home/ubuntu/systemdesign-from-scratch/chapter07/db-write-scaling/benchmark_write_bottleneck.py --self-test
EOF

  tags = {
    Name = "photoz-load-gen${local.env_suffix}"
  }
}

output "load_generator_public_ip" {
  value       = try(aws_instance.load_generator[0].public_ip, "N/A")
  description = "Public IP address of the temporary Chapter 07 load generator EC2 instance."
}

output "load_generator_ssh_command" {
  value       = var.create_load_generator ? "ssh -i <key.pem> ubuntu@${aws_instance.load_generator[0].public_ip}" : "N/A"
  description = "SSH command to connect to the temporary Chapter 07 load generator EC2 instance."
}
