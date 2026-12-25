# Deploy: Firefly III + Dragonfly behind a Cloudflare Tunnel

```
browser ─► Cloudflare Access ─► tunnel ─► cloudflared ─► router (Caddy :8080) ─┬─► frontend   UI pages (GET)
                                                                               ├─► sync       /sync/*, checks Firefly sign-in
                                                                               └─► firefly ─► db (Postgres)
cron ─► firefly (daily)                                     sync ─► internet (banks)
```

No container publishes a port. `firefly`, `db`, `frontend` and `cron` sit on an internal network
with no internet. Only `cloudflared` and `sync` can reach out. The tunnel can't route by HTTP method,
which Dragonfly needs (UI on GET, Firefly on POST for the same paths), hence the router.

## Host (any Linux with Docker, e.g. Alpine)

`cloudflared` runs as a container here, so nothing Cloudflare-specific is installed on the host.
Ignore the per-OS install instructions in the Cloudflare dashboard; you only need the token. On Alpine
(enable the `community` repository in `/etc/apk/repositories` if `apk` can't find the packages):

```sh
apk add docker docker-cli-compose git
rc-update add docker default
service docker start
```

`init.sh` is plain POSIX `sh`, so it runs under Alpine's default shell without bash.

Already running `cloudflared` for other services? You can reuse that tunnel instead: leave `tunnel` out of
`COMPOSE_PROFILES`, attach your container to the network with
`docker network connect dragonfly_edge <your-cloudflared>`, and add the route from step 3.

### The UI image is built elsewhere

Building the UI needs Bun, and Bun crashes with "illegal instruction" (exit code 132) on CPUs without
AVX2. The UI itself is served by Caddy, which runs on any x86-64 CPU. So the server never builds it:
build it on any x86-64 machine with AVX2 (your PC) and copy it over. From the repository root:

```sh
docker build -t dragonfly/frontend ui
docker save dragonfly/frontend | gzip | ssh <server> 'gunzip | docker load'
```

On an ARM machine (e.g. Apple Silicon) add `--platform linux/amd64` to the build. Redo both commands
after every UI update, then `docker compose up -d` on the server. Compose never pulls `dragonfly/frontend`
from Docker Hub (`pull_policy: never`); if the image is missing it stops with an error instead.

## First setup (in this order)

1. `./init.sh`: generates `secrets/` and `.env`. Set `DOMAIN` and `SITE_OWNER` in `.env`.
2. **Cloudflare Access first** (see below). A fresh Firefly gives admin to whoever registers first,
   so the hostname must be locked to your email before the tunnel goes live.
3. Create the tunnel: Cloudflare One → **Networks → Connectors → Cloudflare Tunnels → Create a tunnel**
   (Cloudflared); the main dashboard has the same under **Networking → Tunnels**. On the install page
   pick **Docker** and copy only the token (`... run --token <this>`) into `secrets/tunnel_token`:
   ```sh
   chmod 600 secrets/tunnel_token && printf '%s' '<token>' > secrets/tunnel_token && chmod 444 secrets/tunnel_token
   ```
   Then in the tunnel: **Routes → Add route → Published application**: your hostname →
   service URL `http://dragonfly-router:8080`.
4. Copy the UI image to the server (see above), run `docker compose up -d --build`, then open `https://<DOMAIN>` and register (this is the admin).
5. Fresh Firefly can't create tokens until a Passport client exists (it answers 500), so once:
   ```sh
   docker compose exec firefly php artisan passport:client --personal --name="Personal Access Client" --provider=users -n
   ```
6. Firefly → user menu (top right) → **Remote access and tokens** (`/profile/oauth`) → Personal Access
   Tokens → Create new token. Not the profile's "Command line token": that one doesn't work for the API. Put it into `secrets/firefly_token`
   (same `chmod` dance as in step 3), put plugins into `plugins/`.
7. In `.env` set `FFSYNC_ACCESS_TEAM` (your Zero Trust team name, the `<team>` in
   `<team>.cloudflareaccess.com`) and `FFSYNC_ACCESS_AUD` (your Access application → its overview / basic
   information → **Application Audience (AUD) Tag**). Set `COMPOSE_PROFILES=tunnel,sync` and run
   `docker compose up -d` again. `docker compose logs sync` should say
   `sync API requires Cloudflare Access from https://<team>.cloudflareaccess.com`.

## Cloudflare Access (free plan, up to 50 users)

Dashboard → **Zero Trust**. The first time, pick the Free plan; Cloudflare asks for payment details
even for Free, but doesn't charge. This is browser-only (clientless): nothing is installed on the server
or your devices, so skip any WARP / Cloudflare One Client or device enrollment steps.

1. **Integrations → Identity providers → Add → One-time PIN** (new accounts don't always have it).
2. **Access controls → Applications → Add an application → Self-hosted**. Name it, add your public
   hostname (whole domain, no path).
3. Policy: action **Allow**, include **Emails** = your address. Not "Everyone" and not "Login method:
   One-time PIN": that lets in anyone with an inbox.
4. Save, open the site in a private window: you should get Cloudflare's email-code page first.

Firefly mobile apps can't pass the email-code page. Use a service token or a Bypass policy on `/api/*`
if you need them, but keep in mind Bypass makes the API reachable by anyone again (still behind Firefly login).

## The Access check in sync

Cloudflare adds a signed token (`Cf-Access-Jwt-Assertion`) to every request that passed Access. Sync
verifies it against your team's public keys (fetched from `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`,
cached for an hour), and checks issuer, audience and expiry. So even a route that skips Access by mistake
(a second hostname, a deleted policy) can't reach `/sync`. Requests are rejected with 401 if the token is
missing or wrong, and 503 if the keys can't be fetched. After Cloudflare rotates its signing key,
the new key is picked up within about 30 seconds.

This guards `/sync` only. Firefly and the UI still rely on Access at the edge, plus Firefly's own login.

## Where secrets live

| What | Where | Notes |
|---|---|---|
| Firefly `APP_KEY`, DB password, cron token | `secrets/` (generated) | Folder `0700`; files `0444` so non-root containers can read them. **Keep `app_key` forever**: it signs sessions and decrypts Firefly's stored OAuth keys. |
| Tunnel token | `secrets/tunnel_token` | Anyone with it can attach to your tunnel. Rotate in the dashboard if leaked. |
| Firefly token for sync | `secrets/firefly_token` | Full API access to your Firefly. Revoke in Firefly profile if leaked. |
| Bank credentials you enter in the Sync tab | `sync_data` volume, `/data/secrets/<plugin>/<key>` | Plaintext, `0600`, uid 10001. The API never returns them, only `"set": true`. |
| Firefly data | `db_data`, `firefly_upload` volumes | |

All of this survives restarts, rebuilds and image upgrades. It does **not** survive
`docker compose down -v`: `-v` deletes the volumes (all data and bank credentials).

Nothing is encrypted at rest: root on the host can read everything. That's the trust boundary,
so keep the host patched, SSH key-only, and encrypt backups.

## Backups

```sh
docker compose exec -T db pg_dump -U firefly firefly | gzip > firefly.sql.gz
docker run --rm -v dragonfly_sync_data:/d:ro -v "$PWD":/b alpine tar czf /b/sync.tgz -C /d .
docker run --rm -v dragonfly_firefly_upload:/d:ro -v "$PWD":/b alpine tar czf /b/upload.tgz -C /d .
tar czf secrets.tgz secrets
```

`sync.tgz` and `secrets.tgz` contain credentials in plaintext. Encrypt them (e.g. `age`, `gpg`)
before they leave the server.

## Trade-offs to know

- Firefly has no internet, so no email (password reset), no automatic exchange rates, no update
  check. To allow it, add `egress` to `firefly`'s `networks`.
- Login throttling sees the real client IP: the router uses `Cf-Connecting-Ip` and overwrites any
  `X-Forwarded-For` the client sent.
