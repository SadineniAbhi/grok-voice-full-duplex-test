#!/bin/sh
set -e

: "${BACKEND_URL:=http://localhost:8000}"
: "${PORT:=80}"

envsubst '${BACKEND_URL}' < /usr/share/nginx/html/config.js.template > /usr/share/nginx/html/config.js
envsubst '${PORT}' < /etc/nginx/templates-src/nginx.conf.template > /etc/nginx/conf.d/default.conf

exec nginx -g 'daemon off;'
