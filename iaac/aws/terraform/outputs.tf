output "nlb_dns_name" {
  value       = aws_lb.photoz_nlb.dns_name
  description = "Origin DNS name of the AWS Network Load Balancer (restricted to CloudFront via photoz-nlb-sg)."
}

output "app_cloudfront_domain" {
  value       = aws_cloudfront_distribution.photoz_app_cdn.domain_name
  description = "CloudFront domain name for the Photoz app (NLB origin)."
}

output "app_https_url" {
  value       = "https://${aws_cloudfront_distribution.photoz_app_cdn.domain_name}"
  description = "Public HTTPS URL to access the Photoz app via CloudFront."
}

output "lb_asg_name" {
  value       = aws_autoscaling_group.lb_nodes.name
  description = "Name of the Auto Scaling Group managing the Nginx Load Balancer nodes."
}

data "aws_instances" "lb_nodes" {
  filter {
    name   = "tag:aws:autoscaling:groupName"
    values = [aws_autoscaling_group.lb_nodes.name]
  }

  filter {
    name   = "instance-state-name"
    values = ["running", "pending"]
  }

  depends_on = [aws_autoscaling_group.lb_nodes]
}

output "lb_server_public_ips" {
  value       = data.aws_instances.lb_nodes.public_ips
  description = "Public IP addresses of the Nginx Load Balancer nodes behind the NLB."
}

output "redis_public_ip" {
  value       = try(aws_instance.redis_node[0].public_ip, "N/A")
  description = "The public IP address of the Redis Primary Node."
}

output "redis_replica_public_ips" {
  value       = aws_instance.redis_replica[*].public_ip
  description = "The public IP addresses of the Redis Replica Nodes."
}

output "redis_replica_private_ips" {
  value       = aws_instance.redis_replica[*].private_ip
  description = "The private IP addresses of the Redis Replica Nodes."
}

output "redis_sentinel_endpoints" {
  value       = local.redis_sentinels
  description = "Redis Sentinel endpoints configured for App nodes."
}


output "app_server_asg_name" {
  value       = aws_autoscaling_group.app_nodes.name
  description = "The name of the Auto Scaling Group managing the App Servers."
}

output "database_public_ip" {
  value       = try(aws_instance.db_node[0].public_ip, "N/A")
  description = "The public IP address of the Primary Database Node."
}

output "database_replica_public_ips" {
  value       = aws_instance.db_replica[*].public_ip
  description = "The public IP addresses of the Database Replicas."
}

output "db_shard_public_ips" {
  value       = var.db_shard_count > 0 ? aws_instance.db_shard[*].public_ip : []
  description = "Public IP addresses of the horizontal PostgreSQL shard primary nodes."
}

output "db_shard_private_ips" {
  value       = local.db_shard_private_ips
  description = "Private IP addresses of the horizontal PostgreSQL shard primary nodes."
}

output "db_shard_hosts" {
  value       = local.db_shard_hosts != "" ? local.db_shard_hosts : "N/A"
  description = "Comma-separated DB_SHARD_HOSTS connection string (PgBouncer port 6432) injected into App nodes."
}

output "db_shard_replica_public_ips" {
  value       = var.db_shard_count > 0 && var.db_shard_replica_count > 0 ? aws_instance.db_shard_replica[*].public_ip : []
  description = "Public IP addresses of the horizontal PostgreSQL shard read replica nodes."
}

output "db_shard_replica_hosts" {
  value       = local.db_shard_replica_hosts != "" ? local.db_shard_replica_hosts : "N/A"
  description = "Comma-separated shard_idx=ip:6432 DB_SHARD_REPLICA_HOSTS injected into App nodes."
}

data "aws_instances" "app_nodes" {
  filter {
    name   = "tag:aws:autoscaling:groupName"
    values = [aws_autoscaling_group.app_nodes.name]
  }

  # Ensure we query after the ASG is created
  depends_on = [aws_autoscaling_group.app_nodes]
}

output "app_server_public_ips" {
  value       = data.aws_instances.app_nodes.public_ips
  description = "The public IP addresses of the App Servers currently in the ASG (may take a minute to populate)."
}

output "test_user_credentials" {
  value       = var.seed_database ? "Username: test_user | Password: password123" : "Database not seeded"
  description = "Login credentials for the test user if seed_database is true"
}

output "cloudfront_domain" {
  value       = aws_cloudfront_distribution.photoz_cdn.domain_name
  description = "The CloudFront distribution domain name. Set this as AWS_S3_CUSTOM_DOMAIN in the app .env"
}

output "cloudfront_distribution_id" {
  value       = aws_cloudfront_distribution.photoz_cdn.id
  description = "The CloudFront distribution ID. Needed for cache invalidation on photo delete."
}

output "kafka_controller_private_ips" {
  value       = var.create_kafka_cluster ? aws_instance.kafka_controller[*].private_ip : []
  description = "The private IP addresses of the 3 Kafka KRaft Controllers."
}

output "kafka_broker_private_ips" {
  value       = var.create_kafka_cluster ? aws_instance.kafka_broker[*].private_ip : []
  description = "The private IP addresses of the 3 Kafka Brokers."
}

output "kafka_bootstrap_servers" {
  value       = var.create_kafka_cluster ? local.kafka_bootstrap_servers : "N/A"
  description = "Kafka Bootstrap Servers connection string for producers and consumers."
}

output "redis_feeds_primary_ip" {
  value       = try(aws_instance.redis_feeds_node[0].private_ip, "N/A")
  description = "The private IP address of the dedicated Redis Feeds Primary Node."
}

output "redis_feeds_replica_private_ips" {
  value       = var.create_redis_feeds_node ? aws_instance.redis_feeds_replica[*].private_ip : []
  description = "The private IP addresses of the Redis Feeds Replica Nodes."
}

output "redis_sentinel_private_ips" {
  value       = var.create_redis_sentinel_node ? aws_instance.redis_sentinel_node[*].private_ip : []
  description = "The private IP addresses of the dedicated Redis Sentinel Nodes."
}

data "aws_instances" "consul_servers" {
  count = var.create_consul_cluster ? 1 : 0

  filter {
    name   = "tag:aws:autoscaling:groupName"
    values = [aws_autoscaling_group.consul_servers[0].name]
  }

  filter {
    name   = "instance-state-name"
    values = ["running", "pending"]
  }

  depends_on = [aws_autoscaling_group.consul_servers]
}

output "consul_asg_name" {
  value       = var.create_consul_cluster ? aws_autoscaling_group.consul_servers[0].name : "N/A"
  description = "Name of the Auto Scaling Group managing the Consul Server cluster."
}

output "consul_server_public_ips" {
  value       = var.create_consul_cluster ? data.aws_instances.consul_servers[0].public_ips : []
  description = "Public IP addresses of the Consul Server nodes (UI at http://<ip>:8500/ui)."
}

output "consul_server_private_ips" {
  value       = var.create_consul_cluster ? data.aws_instances.consul_servers[0].private_ips : []
  description = "Private IP addresses of the Consul Server nodes."
}


