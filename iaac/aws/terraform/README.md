# Photoz Infrastructure as Code (Terraform)

This directory contains the automated Terraform setup to provision the 3-tier decoupled architecture for the Photoz application, as described in `chapter03/decoupled_architecture/aws-deployment-guide.md`. 

Instead of manually creating instances, configuring `.env` variables, and starting Docker Compose on each server, this Terraform module orchestrates everything seamlessly.

## Architecture & Security Setup

The Terraform setup provisions exactly what is documented in the deployment guide. Here is a breakdown of all the files in this directory and what they accomplish:

| File | Description & Accomplishments |
| :--- | :--- |
| **`variables.tf`** | Declares all dynamic inputs (passwords, SSH keys, AWS credentials) and feature flags (`create_vpc`, `create_iam_role`). Allows you to cleanly override configurations via `.tfvars` without touching source code. |
| **`provider.tf`** | Configures the Terraform `aws` and `http` providers, specifying the region to deploy resources into. |
| **`network.tf`** | Provisions a dedicated VPC (`10.0.0.0/16`), an Internet Gateway, Route Tables, and Public Subnets to host your EC2 instances. Can conditionally skip creation to map to your existing VPC. |
| **`security.tf`** | Creates strict, decoupled Security Groups. Automatically fetches your local machine's IP to lock down port 22 (SSH). Restricts NLB Port 80 to CloudFront origin-facing IPs (`photoz-nlb-sg`), LB Port 80 strictly to `photoz-nlb-sg`, Port 8000 strictly from LB to App nodes, and Port 5432 strictly from App to DB node. |
| **`iam.tf`** | Creates an AWS IAM Role with `CloudWatchLogsFullAccess` and an Instance Profile, automatically attaching it to all EC2 instances to enable native distributed logging. |
| **`main.tf`** | The core orchestration file. Provisions the Database nodes, App nodes, Redis Sentinel nodes, and Kafka cluster using Ubuntu 26.04. Automatically injects `user_data` shell scripts on boot to install Docker, generate `.env` files with dynamic private IPs, and launch services. |
| **`nlb.tf`** | Provisions the internet-facing AWS Network Load Balancer (`aws_lb.photoz_nlb`), TCP/80 listener, `/healthz` target group, Launch Template, and Multi-AZ Nginx Auto Scaling Group (`aws_autoscaling_group.lb_nodes`). |
| **`cloudfront.tf`** | Provisions the S3 media CloudFront CDN (`photoz_cdn`) and the HTTPS CloudFront distribution (`photoz_app_cdn`) in front of `aws_lb.photoz_nlb`. |
| **`consul.tf`** | Provisions a dedicated 3-node Consul Server Auto Scaling Group across subnets/AZs using AWS EC2 tag auto-join (`provider=aws`) for Raft consensus and self-healing replacement. |
| **`outputs.tf`** | Exposes the HTTPS CloudFront URL (`app_https_url`), NLB DNS name (`nlb_dns_name`), Load Balancer ASG name and public IPs, App/DB IPs, and Consul UI endpoints after `terraform apply` finishes. |
| **`destroy.sh`** | A custom bash wrapper around `terraform destroy` that accepts flags (e.g., `--skip-vpc`) to safely untrack base infrastructure from the state file, allowing for targeted teardowns to save costs without destroying persistent foundations. |
| **`terraform.tfvars`** | A local (git-ignored) configuration file where you define your secure passwords, existing SSH key names, and S3 credentials. |

### Automated Bootstrapping (`user_data`) & Service Discovery
This happens via EC2 `user_data` scripts and Consul Service Discovery. Terraform automatically:
1. Installs Docker using `configure_dependencies.sh` (or direct Docker CE setup on Consul/Kafka nodes).
2. Provisions the dedicated **Consul Server Cluster** (Auto Scaling Group, default 3 nodes across 3 AZs) using AWS tag auto-join (`Role = photoz-consul-server`).
3. Provisions an **AWS Network Load Balancer** and a Multi-AZ **Nginx Load Balancer Auto Scaling Group** (`lb_nodes`). Each Nginx instance runs `nginx-router` (with `/healthz`) and a local `consul-agent` sidecar (`127.0.0.1:8500`) that joins the Consul cluster via AWS tags.
4. Provisions the **App Nodes** (Auto Scaling Group), passing `CONSUL_RETRY_JOIN` and `NODE_IP` into `.env`.
5. Starts the respective `docker-compose-*.yml` files.
6. As App Nodes boot, their local **Consul Agents** join the Consul Server cluster via AWS tags and register `photoz-app`. The Load Balancer's local **Consul Agent** shares cluster state via Serf gossip, and **Consul Template** rewrites the Nginx upstream configuration automatically.

## Prerequisites

### 1. AWS IAM Permissions
The AWS IAM User whose Access Key and Secret Key you provide in the `.tfvars` file **must** have permissions to create the required infrastructure. 

For security, avoid using an Administrator account. Instead, log into the AWS IAM Console, select your user, and attach the following specific managed policies:
*   **`AmazonEC2FullAccess`** (To provision Instances, Launch Templates, Auto Scaling Groups, Security Groups, and fetch AMIs)
*   **`ElasticLoadBalancingFullAccess`** (Included in EC2 full access or attached separately to create the Network Load Balancer, Target Group, and Listener)
*   **`AmazonVPCFullAccess`** (To provision the VPC, Subnets, and Route Tables)
*   **`IAMFullAccess`** (To create the CloudWatch logging roles and Instance Profiles)
*   **`AmazonS3FullAccess`** (For S3 access and management)
*   **`CloudWatchLogsFullAccess`** (To create and manage log groups)
*   **`CloudFrontFullAccess`** (To provision the CDN Distribution and Origin Access Controls)

### 2. Install Terraform
Before you can spin up the infrastructure, you must have Terraform installed on your machine. Terraform is a standalone binary (not a Python package), so you cannot install it via `pip`.

**To install Terraform on Mac (using Homebrew):**
```bash
brew tap hashicorp/tap
brew install hashicorp/tap/terraform
```

You can verify the installation by running:
```bash
terraform -v
```

## How to Spin Up Resources

1. Initialize Terraform to download the AWS and HTTP providers:
   ```bash
   terraform init
   ```
2. Create a `terraform.tfvars` file to store your configuration and secrets (this file is ignored by Git):
   ```hcl
   # SSH Keys
   app_key_name          = "photoz-app-key"
   db_key_name           = "photoz-db-key"
   lb_key_name           = "photoz-lb-key"
   kafka_key_name        = "photoz-kafka-key"

   # Secrets and Storage
   db_password           = "your_secure_postgres_password"
   s3_bucket_name        = "your-existing-s3-bucket-name"
   aws_access_key_id     = "AKI..."
   aws_secret_access_key = "..."
   github_token          = "ghp_..." # OPTIONAL
   django_secret_key     = "your-django-secret-key"

   # Compute & Capacity Overrides
   lb_instance_type      = "t3.micro"
   lb_desired_capacity   = 2
   lb_min_size           = 2
   lb_max_size           = 4
   app_instance_type     = "t3.large"
   app_desired_capacity  = 2
   app_min_size          = 2
   app_max_size          = 6
   db_instance_type      = "t3.large"
   db_replica_count      = 1
   db_volume_size        = 30
   seed_database         = true


   # Kafka Cluster Configuration
   create_kafka_cluster           = true
   kafka_controller_instance_type = "t3.medium"
   kafka_broker_instance_type     = "t3.medium"
   kafka_ebs_volume_size          = 10

   # Redis Sentinel Cluster Configuration
   create_redis_node           = true
   redis_instance_type         = "t3.micro"
   redis_replica_count         = 3
   redis_replica_instance_type = "t3.micro"
   redis_master_name           = "mymaster"

   # Consul Cluster Configuration
   create_consul_cluster = true
   consul_instance_type  = "t3.micro"
   consul_server_count   = 3

   # --- Optional Existing Database Override ---
   # If you used ./destroy.sh --skip-db to preserve a database node:
   # create_db_node         = false
   # existing_db_private_ip = "10.0.X.Y"
   ```
   > [!NOTE]
   > **How to Generate a Django Secret Key (`django_secret_key`)**
   > This key must be identical across all App Nodes. You can quickly generate a secure, 50-character cryptographic key directly in your terminal using Python 3:
   > ```bash
   > python3 -c "import secrets; print(''.join(secrets.choice('abcdefghijklmnopqrstuvwxyz0123456789!@#$%^&*(-_=+)') for i in range(50)))"
   > ```
   > Copy the output and paste it into your `terraform.tfvars` file.

   > [!NOTE]
   > **How to Generate a GitHub Token (`github_token`)**
   > If this repository is private, Terraform needs a Personal Access Token to clone the code on the EC2 instances. 
   > 1. Log in to GitHub and go to **Settings**.
   > 2. Scroll down to the bottom left and click **Developer settings**.
   > 3. Click **Personal access tokens** -> **Fine-grained tokens**.
   > 4. Click **Generate new token**.
   > 5. Give it a name (e.g., "Terraform EC2 Clone") and set an expiration.
   > 6. Under **Repository access**, choose **Only select repositories** and select this repository.
   > 7. Under **Permissions** -> **Repository permissions**, locate **Contents** and set it to **Read-only**.
   > 8. Click **Generate token** at the bottom.
   > 9. Copy the token (it starts with `github_pat_`) and paste it into your `terraform.tfvars` file.
   > 
   > *If the repository is later made public, you can leave this variable empty (`github_token = ""`) or omit it entirely.*

3. Preview the infrastructure plan:
   ```bash
   terraform plan
   ```
4. Deploy the infrastructure:
   ```bash
   terraform apply
   ```
   *(Optional)* If you want Terraform to automatically populate the database with realistic test data (~100k photos, users, etc.) during launch, run this command instead:
   ```bash
   terraform apply -var="seed_database=true"
   ```

5. Once complete, Terraform will output **`app_https_url`** (`https://<app_cloudfront_domain>`) and **`nlb_dns_name`** (plus `test_user_credentials` if seeding is enabled). Wait about 2-3 minutes for the `user_data` scripts to finish installing Docker and booting the containers, then visit `app_https_url` in your browser for HTTPS access.

## How to Deploy Code Updates to Running Instances

Because Terraform's `user_data` script (which runs `git clone`) only executes on the *very first boot* of an EC2 instance, running a standard `terraform apply` will not pull your latest GitHub commits onto existing servers. 

To deploy new code without destroying your database or base networking, recreate the fixed compute instances and roll the Nginx ASG:

```bash
terraform apply -replace="aws_instance.app_node[0]" -replace="aws_instance.app_node[1]" -auto-approve
aws autoscaling start-instance-refresh --auto-scaling-group-name "$(terraform output -raw lb_asg_name)"
```
Wait ~2-3 minutes for the new instances to boot, pass `/healthz`, and register cleanly, and your application will be updated.

## How to Clean Up Resources

Terraform allows you to destroy all resources it created to prevent runaway AWS costs.

### Option 1: Full Destruction
To destroy everything (VPC, Security Groups, EC2 instances, IAM roles):
```bash
terraform destroy
```

### Option 2: Targeted Destruction (Keep VPC/IAM)
If you only want to spin down the EC2 instances to save costs, but want to keep the VPC, Security Groups, and IAM roles intact so your next `terraform apply` is faster, use the included wrapper script:

```bash
chmod +x destroy.sh
./destroy.sh --skip-vpc --skip-sg --skip-iam
```
This script safely untracks the base infrastructure from Terraform's state before executing `terraform destroy`.

## Redis Sentinel High Availability Cluster

The Terraform module provisions high-availability Redis Sentinel:
- **Redis Primary Node**: 1 dedicated EC2 instance in Subnet 1 (AZ 1). Runs `redis-server` (port 6379) and Sentinel 1 (port 26379).
- **Redis Replica Nodes**: Configurable via `redis_replica_count` (default 3) and `redis_replica_instance_type` (default `t3.micro`), distributed across Availability Zones.
- **Sentinel Quorum**: Exactly 3 Sentinels run across 3 Availability Zones (Primary, Replica 1, Replica 2) with quorum 2. Additional replicas (Replica 3+) serve read traffic without running redundant Sentinel processes.
- **Service Discovery**: App nodes receive `REDIS_SENTINELS` via `.env`, discovering the current master for writes and replicas for reads directly without proxy overhead.

## Consul Cluster High Availability

The Terraform module extracts Consul from the Load Balancer into a dedicated cluster:
- **Consul Server ASG**: Managed by `aws_autoscaling_group.consul_servers` with `min_size = max_size = desired_capacity = var.consul_server_count` across Availability Zones.
- **AWS Cloud Auto-Join**: Servers and client agents discover each other using `provider=aws` EC2 instance tags (`Role = photoz-consul-server`), enabled by `ec2:DescribeInstances` in the IAM instance profile.
- **Instance Failure Recovery**: If a Consul container crashes, Docker `--restart always` restarts it on the host. If an EC2 instance dies or is terminated, the remaining 2 servers hold Raft quorum while the Auto Scaling Group launches a replacement EC2 instance that auto-joins and receives the Raft snapshot from the leader. Local `consul-agent` sidecars on both the Load Balancer and App Nodes track all healthy servers via gossip and continue routing without interruption.

## Network Load Balancer & Nginx High Availability

The Terraform module puts an AWS Network Load Balancer in front of multiple Nginx instances (`nlb.tf`):
- **Network Load Balancer (`aws_lb.photoz_nlb`)**: Layer 4 load balancer spanning public subnets across Availability Zones with cross-zone routing enabled. Protected by `photoz-nlb-sg` (allows port `80` only from `com.amazonaws.global.cloudfront.origin-facing`), while `photoz-lb-sg` allows port `80` only from `photoz-nlb-sg` (covering both client traffic and `/healthz` probes). Note: attaching a security group to an existing NLB that had none requires recreating the NLB.
- **Nginx Target Group (`aws_lb_target_group.nginx_tg`)**: Probes HTTP `GET /healthz` on port 80 so Nginx health is decoupled from backend Django restarts (`deregistration_delay = 30`).
- **Load Balancer ASG (`aws_autoscaling_group.lb_nodes`)**: Runs `var.lb_desired_capacity` (default `2`, min `2`, max `4`) Nginx instances across AZs using `health_check_type = "ELB"` (`health_check_grace_period = 180`). Each node runs its own `consul-agent` sidecar and writes logs to its own CloudWatch stream (`nginx-proxy-${NODE_IP}`).
- **CloudFront HTTPS Entrypoint (`aws_cloudfront_distribution.photoz_app_cdn`)**: Terminates HTTPS with the default `*.cloudfront.net` certificate (`redirect-to-https`) and forwards uncached dynamic requests over HTTP (`CachingDisabled`, `AllViewerAndCloudFrontHeaders-2022-06`) to `aws_lb.photoz_nlb.dns_name`. Nginx maps `CloudFront-Forwarded-Proto` to `X-Forwarded-Proto`, and Django includes the CloudFront domain in `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS`.

