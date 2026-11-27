#!/bin/sh

# Start nginx in the background
nginx -g "daemon off;" &

# Start consul-template in the foreground.
# Uses CONSUL_ADDR from environment (127.0.0.1:8500 on AWS LB with local consul-agent,
# or consul-agent:8500 in local docker-compose).
echo "Starting consul-template..."
exec consul-template \
  -consul-addr="${CONSUL_ADDR:-consul-agent:8500}" \
  -template="/etc/nginx/conf.d/nginx.conf.ctmpl:/etc/nginx/conf.d/nginx.conf:nginx -s reload"
