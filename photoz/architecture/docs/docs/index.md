---
architecture: ../../photoz.calm.json
id: index
title: Welcome to CALM Documentation
sidebar_position: 1
slug: /
---

# Welcome to CALM Documentation

This documentation is generated from the **CALM Architecture-as-Code** model.

## High Level Architecture
```mermaid
---
config:
  theme: base
  themeVariables:
    fontFamily: -apple-system, BlinkMacSystemFont, 'Segoe WPC', 'Segoe UI', system-ui, 'Ubuntu', sans-serif
    darkMode: false
    fontSize: 14px
    edgeLabelBackground: '#d5d7e1'
    lineColor: '#000000'
---
%%{init: {"layout": "elk", "flowchart": {"htmlLabels": false}}}%%
flowchart TB
classDef boundary fill:#e1e4f0,stroke:#204485,stroke-dasharray: 5 4,stroke-width:1px,color:#000000;
classDef node fill:#eef1ff,stroke:#007dff,stroke-width:1px,color:#000000;
classDef iface fill:#f0f0f0,stroke:#b6b6b6,stroke-width:1px,font-size:10px,color:#000000;
classDef highlight fill:#fdf7ec,stroke:#f0c060,stroke-width:1px,color:#000000;


    s3["Amazon S3"]:::node
    nlb["AWS Network Load Balancer"]:::node
    cdn["CloudFront CDN"]:::node
    app-cdn["CloudFront HTTPS Proxy"]:::node
    consul-cluster["Consul Server Cluster"]:::node
    web-app["Django App Servers"]:::node
    kafka-cluster["Kafka Cluster #40;KRaft#41;"]:::node
    kafka-consumers["Kafka Consumer Daemons"]:::node
    load-balancer["Nginx Load Balancer"]:::node
    node_end-user["Photoz User"]:::node
    primary-db["Primary PostgreSQL Database"]:::node
    replica-db["Read Replica PostgreSQL Database"]:::node
    redis-feeds-primary["Redis Feeds Primary"]:::node
    redis-feeds-replica["Redis Feeds Read Replica"]:::node
    redis-primary["Redis Primary Cache"]:::node
    redis-replica["Redis Read Replicas"]:::node
    redis-sentinel["Redis Sentinel Cluster"]:::node

    app-cdn -->|Forwards dynamic HTTPS viewer requests to HTTP NLB origin| nlb
    nlb -->|Distributes Layer 4 TCP/80 traffic across Availability Zones #40;probes /healthz#41;| load-balancer
    load-balancer -->|Routes dynamic traffic to| web-app
    load-balancer -->|Watches healthy photoz-app backends via local Consul Agent and Consul Template| consul-cluster
    web-app -->|Registers photoz-app service and reports HTTP health checks via local Consul Agent| consul-cluster
    web-app -->|Reads from and writes to| primary-db
    web-app -->|Reads from| replica-db
    primary-db -->|Replicates data to| replica-db
    web-app -->|Discovers active master and topology from| redis-sentinel
    web-app -->|Writes cache keys, like counters, and locks to| redis-primary
    web-app -->|Reads cached photos, user metadata, and like counts from| redis-replica
    web-app -->|Writes and reads newsfeed timeline lists on| redis-feeds-primary
    web-app -->|Reads newsfeed timeline lists from| redis-feeds-replica
    web-app -->|Uploads photos| s3
    cdn -->|Fetches images from origin| s3
    node_end-user -->|Browses the site over HTTPS, manages profile, and uploads photos| app-cdn
    node_end-user -->|Downloads and views photos| cdn
    web-app -->|Publishes asynchronous events to| kafka-cluster
    kafka-consumers -->|Consumes event batches from| kafka-cluster
    kafka-consumers -->|Bulk writes and updates| primary-db
    redis-primary -->|Replicates in-memory data to| redis-replica
    redis-sentinel -->|Monitors health and triggers failover for| redis-primary
    redis-sentinel -->|Monitors and reconfigures| redis-replica
    kafka-consumers -->|Updates and invalidates cache keys in| redis-primary
    kafka-consumers -->|Discovers active master address from| redis-sentinel
    redis-feeds-primary -->|Replicates feed timeline data to| redis-feeds-replica
    redis-sentinel -->|Monitors health and triggers failover for feeds master on| redis-feeds-primary
    redis-sentinel -->|Monitors and reconfigures feeds replica on| redis-feeds-replica
    kafka-consumers -->|Fans out photo uploads and updates follower feeds on| redis-feeds-primary



```

## Nodes
- [Photoz User](nodes/end-user)
- [CloudFront HTTPS Proxy](nodes/app-cdn)
- [AWS Network Load Balancer](nodes/nlb)
- [Nginx Load Balancer](nodes/load-balancer)
- [Consul Server Cluster](nodes/consul-cluster)
- [Django App Servers](nodes/web-app)
- [Primary PostgreSQL Database](nodes/primary-db)
- [Read Replica PostgreSQL Database](nodes/replica-db)
- [Redis Primary Cache](nodes/redis-primary)
- [Redis Read Replicas](nodes/redis-replica)
- [Redis Sentinel Cluster](nodes/redis-sentinel)
- [Redis Feeds Primary](nodes/redis-feeds-primary)
- [Redis Feeds Read Replica](nodes/redis-feeds-replica)
- [CloudFront CDN](nodes/cdn)
- [Amazon S3](nodes/s3)
- [Kafka Cluster (KRaft)](nodes/kafka-cluster)
- [Kafka Consumer Daemons](nodes/kafka-consumers)

## Relationships
- [App Cdn To Nlb](relationships/app-cdn-to-nlb)
- [Nlb To Lb](relationships/nlb-to-lb)
- [Lb To Webapp](relationships/lb-to-webapp)
- [Lb To Consul](relationships/lb-to-consul)
- [Webapp To Consul](relationships/webapp-to-consul)
- [Webapp To Primarydb](relationships/webapp-to-primarydb)
- [Webapp To Replicadb](relationships/webapp-to-replicadb)
- [Primarydb To Replicadb](relationships/primarydb-to-replicadb)
- [Webapp To Redis Sentinel](relationships/webapp-to-redis-sentinel)
- [Webapp To Redis Primary](relationships/webapp-to-redis-primary)
- [Webapp To Redis Replica](relationships/webapp-to-redis-replica)
- [Webapp To Redis Feeds Primary](relationships/webapp-to-redis-feeds-primary)
- [Webapp To Redis Feeds Replica](relationships/webapp-to-redis-feeds-replica)
- [Webapp To S3](relationships/webapp-to-s3)
- [Cdn To S3](relationships/cdn-to-s3)
- [User To App Cdn](relationships/user-to-app-cdn)
- [User To Cdn](relationships/user-to-cdn)
- [Webapp To Kafka](relationships/webapp-to-kafka)
- [Consumers To Kafka](relationships/consumers-to-kafka)
- [Consumers To Primarydb](relationships/consumers-to-primarydb)
- [Primary To Replica Redis](relationships/primary-to-replica-redis)
- [Sentinel To Redis Primary](relationships/sentinel-to-redis-primary)
- [Sentinel To Redis Replica](relationships/sentinel-to-redis-replica)
- [Consumers To Redis Primary](relationships/consumers-to-redis-primary)
- [Consumers To Redis Sentinel](relationships/consumers-to-redis-sentinel)
- [Primary To Replica Redis Feeds](relationships/primary-to-replica-redis-feeds)
- [Sentinel To Redis Feeds Primary](relationships/sentinel-to-redis-feeds-primary)
- [Sentinel To Redis Feeds Replica](relationships/sentinel-to-redis-feeds-replica)
- [Consumers To Redis Feeds](relationships/consumers-to-redis-feeds)

## Flows
_No flows defined._

## Metadata
<p class="empty-message">No metadata defined.</p>

## ADRs
_No ADRs defined._
