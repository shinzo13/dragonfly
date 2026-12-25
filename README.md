# Dragonfly

![Dragonfly](docs/banner.png)

[![Firefly III](https://img.shields.io/badge/Firefly_III-6.7.9-3B5BFD)](https://github.com/firefly-iii/firefly-iii) [![Svelte](https://img.shields.io/badge/Svelte-5-FF3E00?logo=svelte&logoColor=white)](https://svelte.dev) [![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)](https://www.python.org) [![AI Slop Inside](https://sladge.net/badge.svg)](https://sladge.net)

A minimal shell over [Firefly III](https://github.com/firefly-iii/firefly-iii) with a plugin system for bank sync.

This is not a full Firefly client. It covers only the parts of Firefly I need: overview, transactions, accounts, debts, budgets, subscriptions, piggy banks and stats. Everything else stays in the stock Firefly UI, one click away.

Development was based on the [Firefly client by haikesan](https://git.kotikot.com/apps/firefly-ui).

## Install

You need a running Firefly III, Docker, [uv](https://docs.astral.sh/uv/) and a reverse proxy.

```sh
cd ui
make env
make rebuild
```

```sh
cd sync
FIREFLY_URL=http://firefly:8080 FIREFLY_TOKEN_FILE=token FFSYNC_PLUGINS=plugins uv run ffsync
```

`token` is a file with a Firefly access token. On your proxy, put the UI on Firefly's domain and route `/sync/*` to the core (`127.0.0.1:38091`, or set `FFSYNC_UPSTREAM` for Caddy). [Caddy example](ui/caddy/fireflyiii.site.caddy). Running everything in Docker behind a Cloudflare Tunnel: [deploy/](deploy/README.md).

The core checks every `/sync` request against Firefly itself: the caller's Firefly sign-in (cookies plus `X-XSRF-TOKEN`, or `Authorization: Bearer <token>`) must belong to an allowed user and still be a live web session. By default only the owner of `token` is allowed; set `FFSYNC_ALLOWED_USERS` to a comma-separated list of Firefly user ids or emails to change that. If Firefly can't be reached, requests fail with 503. A logout takes effect within 30 seconds. Behind Cloudflare Access, also set `FFSYNC_ACCESS_TEAM` and `FFSYNC_ACCESS_AUD`: then every request must carry a valid Access token (`FFSYNC_REQUIRE_ACCESS=1` makes that mandatory).

## Plugins

A plugin is a folder with `manifest.toml` and `plugin.py` that fetches transactions from a bank or processes them. Drop it into `FFSYNC_PLUGINS` and it shows up in the Sync tab. See [docs/plugins.md](docs/plugins.md).
