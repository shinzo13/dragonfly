#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
mkdir -p secrets plugins
chmod 700 secrets
chmod 755 plugins

generate() {
	[ -s "secrets/$1" ] && return
	head -c "$2" /dev/urandom | base64 | tr -d '\n/+=' | head -c "$3" > "secrets/$1"
	echo "generated secrets/$1"
}

generate app_key 48 32
generate cron_token 48 32
generate db_password 48 40
touch secrets/tunnel_token secrets/firefly_token
chmod 444 secrets/*
[ -f .env ] || { cp .env.example .env; echo "created .env, edit DOMAIN and SITE_OWNER"; }
