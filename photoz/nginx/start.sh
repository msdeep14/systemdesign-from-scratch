#!/bin/sh

# Start nginx in the background
nginx -g "daemon off;" &

# Start consul-template in the foreground.
# Connects to the external Consul cluster. The Consul client library
# auto-discovers all cluster members after the initial connection,
# so pointing to consul-1 is sufficient for HA.
echo "Starting consul-template..."
exec consul-template \
  -consul-addr=consul-1:8500 \
  -template="/etc/nginx/conf.d/nginx.conf.ctmpl:/etc/nginx/conf.d/nginx.conf:nginx -s reload"
