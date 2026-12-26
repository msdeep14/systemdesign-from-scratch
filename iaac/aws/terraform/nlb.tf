resource "aws_lb" "photoz_nlb" {
  name                             = "photoz-nlb${local.env_suffix}"
  internal                         = false
  load_balancer_type               = "network"
  subnets                          = local.subnet_ids
  security_groups                  = local.nlb_sg_id != "" ? [local.nlb_sg_id] : null
  enable_cross_zone_load_balancing = true

  tags = {
    Name = "photoz-nlb${local.env_suffix}"
  }
}

resource "aws_lb_target_group" "nginx_tg" {
  name                 = "photoz-nginx-tg${local.env_suffix}"
  port                 = 80
  protocol             = "TCP"
  vpc_id               = local.vpc_id
  target_type          = "instance"
  deregistration_delay = 30

  health_check {
    enabled             = true
    protocol            = "HTTP"
    port                = "80"
    path                = "/healthz"
    interval            = 10
    healthy_threshold   = 2
    unhealthy_threshold = 2
  }

  tags = {
    Name = "photoz-nginx-tg${local.env_suffix}"
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.photoz_nlb.arn
  port              = 80
  protocol          = "TCP"

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.nginx_tg.arn
  }
}

resource "aws_launch_template" "lb_node" {
  name_prefix   = "photoz-lb-node${local.env_suffix}-"
  image_id      = data.aws_ami.ubuntu.id
  instance_type = var.lb_instance_type
  key_name      = var.lb_key_name

  network_interfaces {
    security_groups             = [local.lb_sg_id]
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
cat <<ENV > .env
AWS_REGION=${var.aws_region}
NODE_IP=$LOCAL_IP
ENV_SUFFIX=${local.env_suffix}
CONSUL_RETRY_JOIN=${local.consul_auto_join}
ENV

docker compose -f docker-compose-lb.yml up -d
EOF
  )

  tag_specifications {
    resource_type = "instance"
    tags = {
      Name = "photoz-lb-node${local.env_suffix}"
    }
  }
}

resource "aws_autoscaling_group" "lb_nodes" {
  name                      = "photoz-lb-asg${local.env_suffix}"
  vpc_zone_identifier       = local.subnet_ids
  desired_capacity          = var.lb_desired_capacity
  max_size                  = var.lb_max_size
  min_size                  = var.lb_min_size
  target_group_arns         = [aws_lb_target_group.nginx_tg.arn]
  health_check_type         = "ELB"
  health_check_grace_period = 180

  depends_on = [aws_cloudwatch_log_group.lb_logs, aws_autoscaling_group.consul_servers]

  launch_template {
    id      = aws_launch_template.lb_node.id
    version = "$Latest"
  }

  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = 50
      instance_warmup        = 90
    }
  }

  tag {
    key                 = "Name"
    value               = "photoz-lb-node${local.env_suffix}"
    propagate_at_launch = true
  }
}
