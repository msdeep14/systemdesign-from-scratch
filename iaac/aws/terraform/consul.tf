locals {
  consul_key_name  = var.consul_key_name != "" ? var.consul_key_name : var.lb_key_name
  consul_role_tag  = "photoz-consul-server${local.env_suffix}"
  consul_auto_join = "provider=aws region=${var.aws_region} tag_key=Role tag_value=${local.consul_role_tag}"
}

resource "aws_launch_template" "consul_server" {
  count         = var.create_consul_cluster ? 1 : 0
  name_prefix   = "photoz-consul-server${local.env_suffix}-"
  image_id      = data.aws_ami.ubuntu.id
  instance_type = var.consul_instance_type
  key_name      = local.consul_key_name

  network_interfaces {
    security_groups             = [local.consul_sg_id]
    associate_public_ip_address = true
  }

  iam_instance_profile {
    name = local.iam_instance_profile
  }

  lifecycle {
    ignore_changes = [key_name]
  }

  user_data = base64encode(<<EOF
#!/bin/bash
set -e

# Add 512MB swap so smaller instances such as t3.micro/t3.nano handle bursts safely
if [ ! -f /swapfile ]; then
  dd if=/dev/zero of=/swapfile bs=1M count=512
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

apt-get update
apt-get install -y ca-certificates curl

install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io

mkdir -p /var/lib/consul
chmod 777 /var/lib/consul

LOCAL_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')
LOCAL_IP=$${LOCAL_IP:-$(hostname -I | awk '{print $1}')}

docker run -d --name consul-server \
  --restart always \
  --net=host \
  -v /var/lib/consul:/consul/data \
  hashicorp/consul:1.17 agent \
  -server \
  -bind="$LOCAL_IP" \
  -client=0.0.0.0 \
  -bootstrap-expect=${var.consul_server_count} \
  -retry-join="${local.consul_auto_join}" \
  -ui
EOF
  )

  tag_specifications {
    resource_type = "instance"
    tags = {
      Name = "photoz-consul-server${local.env_suffix}"
      Role = local.consul_role_tag
    }
  }
}

resource "aws_autoscaling_group" "consul_servers" {
  count                     = var.create_consul_cluster ? 1 : 0
  name                      = "photoz-consul-asg${local.env_suffix}"
  vpc_zone_identifier       = local.subnet_ids
  desired_capacity          = var.consul_server_count
  min_size                  = var.consul_server_count
  max_size                  = var.consul_server_count
  health_check_type         = "EC2"
  health_check_grace_period = 120

  launch_template {
    id      = aws_launch_template.consul_server[0].id
    version = "$Latest"
  }

  # Keep at least 2 of 3 servers up during rolling updates to preserve Raft quorum
  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 66
      instance_warmup        = 90
    }
  }

  tag {
    key                 = "Name"
    value               = "photoz-consul-server${local.env_suffix}"
    propagate_at_launch = true
  }

  tag {
    key                 = "Role"
    value               = local.consul_role_tag
    propagate_at_launch = true
  }
}
