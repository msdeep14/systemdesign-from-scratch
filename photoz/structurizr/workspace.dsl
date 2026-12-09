workspace "Photoz" "A photo-sharing social network" {

    model {
        user = person "User" "User of Photoz" "Person"

        photozSystem = softwareSystem "Photoz System" "Core Platform" {
            
            nlb = container "AWS Network Load Balancer" "Layer 4 TCP load balancer (restricted to CloudFront origin IPs) distributing connections across Multi-AZ Nginx instances" "AWS NLB"

            group "Load Balancer Auto Scaling Group" {
                loadBalancer = container "Nginx Load Balancer" "Multi-AZ horizontally scaled HTTP reverse proxies (each running local Consul Agent & Consul Template)" "Nginx + Consul Agent"
            }

            group "Dedicated Consul Cluster (Auto Scaling Group)" {
                consul = container "Consul Server Cluster" "Dedicated 3-node Raft cluster for service discovery and health monitoring (quorum 2)" "HashiCorp Consul"
            }
            
            group "App Node (Auto Scaling Group)" {
                webApp = container "App Servers" "Business Logic" "Python and Django" "WebApp" {
                    usersApp = component "Users App" "Accounts and Auth" "Django App"
                    photosApp = component "Photos App" "Photo Logic" "Django App"
                    communitiesApp = component "Communities App" "Community Logic" "Django App"
                    newsfeedApp = component "Newsfeed App" "Feed Logic" "Django App"
                    notificationsApp = component "Notifications App" "Notifications" "Django App"
                }
                kafkaConsumers = container "Kafka Consumers" "Event consumers" "Python Daemons" "Worker"
            }
            
            group "Kafka Cluster (KRaft)" {
                kafkaCluster = container "Kafka Cluster" "(KRaft)" "Apache Kafka" "Queue"
            }
            
            group "Database Node" {
                databasePrimary = container "Primary Database" "Core DB (Writes)" "PostgreSQL" "Database"
            }
            
            group "Database Replica Node" {
                databaseReplica = container "Read Replicas" "Core DB (Reads)" "PostgreSQL" "Database"
            }
            
            group "Redis Core Cluster" {
                redisPrimary = container "Redis Primary" "In-memory cache master (writes, counters, locks)" "Redis" "Cache"
                redisReplica = container "Redis Replicas" "In-memory cache replicas (reads, metadata queries)" "Redis" "Cache"
            }

            group "Dedicated Redis Sentinel Cluster" {
                redisSentinel = container "Redis Sentinels" "Dedicated 3-node distributed consensus monitoring and automated failover (quorum 2)" "Redis Sentinel" "Cache"
            }

            group "Redis Feeds Cluster" {
                redisFeedsPrimary = container "Redis Feeds Primary" "Dedicated in-memory cache master for newsfeed timeline lists" "Redis" "Cache"
                redisFeedsReplica = container "Redis Feeds Replica" "Dedicated in-memory cache replica for newsfeed timeline lists" "Redis" "Cache"
            }
        }

        appCdn = softwareSystem "CloudFront HTTPS Proxy" "Terminates TLS (HTTPS) and forwards uncached dynamic requests to the AWS NLB" "AWS CloudFront"
        cdn = softwareSystem "CloudFront CDN" "Global CDN" "AWS CloudFront"
        s3 = softwareSystem "Amazon S3" "Object Storage" "AWS S3"

        # External Relationships
        user -> appCdn "Visits site (HTTPS)"
        appCdn -> nlb "Forwards HTTP requests"
        user -> cdn "Gets images"
        cdn -> s3 "Gets origin"
        
        # Container Relationships
        nlb -> loadBalancer "Distributes TCP/80 across AZs (checks /healthz)"
        loadBalancer -> consul "Watches live photoz-app backends (via local Consul Agent & Consul Template)"
        webApp -> consul "Registers photoz-app & reports health checks (via local Consul Agent)"
        loadBalancer -> webApp "Routes traffic"
        webApp -> databasePrimary "Writes"
        webApp -> databaseReplica "Reads"
        databasePrimary -> databaseReplica "Replicates"
        webApp -> redisSentinel "Discovers active master & topology"
        webApp -> redisPrimary "Writes (counters, user likes, locks)"
        webApp -> redisReplica "Reads (cached photos, user metadata)"
        webApp -> redisFeedsPrimary "Writes (timelines)"
        webApp -> redisFeedsReplica "Reads (timelines)"
        redisFeedsPrimary -> redisFeedsReplica "Replicates data"
        redisSentinel -> redisFeedsPrimary "Monitors and triggers failover"
        redisSentinel -> redisFeedsReplica "Monitors and reconfigures"
        redisPrimary -> redisReplica "Replicates data"
        redisSentinel -> redisPrimary "Monitors and triggers failover"
        redisSentinel -> redisReplica "Monitors and reconfigures"
        webApp -> s3 "Uploads"
        
        webApp -> kafkaCluster "Publishes events (likes, follows, uploads, notifications, deletions)"
        kafkaConsumers -> kafkaCluster "Consumes event batches"
        kafkaConsumers -> databasePrimary "Bulk writes & updates"
        kafkaConsumers -> redisPrimary "Invalidates & updates caches"
        kafkaConsumers -> redisFeedsPrimary "Fans out uploads and updates follower feeds"
        kafkaConsumers -> redisSentinel "Discovers master address"

        # Component Relationships (High-Level Intent)
        usersApp -> databasePrimary "User Data"
        photosApp -> databasePrimary "Photo Data"
        photosApp -> redisPrimary "Counters & Likes"
        communitiesApp -> databasePrimary "Community Data"
        newsfeedApp -> redisFeedsPrimary "Timeline writes"
        newsfeedApp -> redisFeedsReplica "Timeline reads"
        notificationsApp -> databasePrimary "Notifications"

        loadBalancer -> usersApp "Routes"
        loadBalancer -> photosApp "Routes"
        loadBalancer -> communitiesApp "Routes"
        loadBalancer -> newsfeedApp "Routes"
        
        photosApp -> s3 "Uploads"
        photosApp -> kafkaCluster "Publishes like and upload events"
        usersApp -> kafkaCluster "Publishes follow events"
        notificationsApp -> kafkaCluster "Publishes notification events"
        newsfeedApp -> kafkaCluster "Publishes deletion events"
    }

    views {
        systemContext photozSystem "SystemContext" {
            include *
            include appCdn
            include cdn
            autoLayout
        }

        container photozSystem "Containers" {
            include *
            include appCdn
            include cdn
            autoLayout
        }

        component webApp "Components" {
            include *
            autoLayout
        }

        styles {
            element "Element" {
                fontSize 32
                background #ffffff
                color #000000
                stroke #000000
            }
            element "Software System" {
                background #ffffff
                color #000000
                stroke #000000
            }
            element "Container" {
                background #ffffff
                color #000000
                stroke #000000
            }
            element "WebApp" {
                background #ffffff
                color #000000
                stroke #000000
            }
            element "Worker" {
                background #ffffff
                color #000000
                stroke #000000
            }
            element "Queue" {
                shape Pipe
                background #ffffff
                color #000000
                stroke #000000
            }
            element "Database" {
                shape Cylinder
                background #ffffff
                color #000000
                stroke #000000
            }
            element "Cache" {
                shape Cylinder
                background #ffffff
                color #000000
                stroke #000000
            }
            element "Person" {
                shape Person
                background #ffffff
                color #000000
                stroke #000000
            }
            relationship "Relationship" {
                fontSize 40
                thickness 3
                color #000000
            }
        }
    }
}
