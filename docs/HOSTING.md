# Hosting the server

`airouter serve` is one Python process with a disk. It runs on your PC, a VPS, Docker, Fly.io, Render and similar hosts.
Whatever you choose, remember:

- Run **one** server process per database if you can. Several processes on one SQLite file work (tested: no lock errors, no lost counters), but the per-minute rate limit is per process, see [EMBEDDED_USAGE.md](EMBEDDED_USAGE.md#several-processes-on-one-sqlite-file).
- Keep the database on a **persistent disk** (`AIROUTER_DB`).
- Set `AIROUTER_SECRET` (encrypts stored provider keys) and **back it up separately** from the DB. If you lose it, stored provider keys cannot be decrypted.
- Set `AIROUTER_ADMIN_TOKEN` to a long random value, or leave it unset to disable the admin API.
- Put the server behind **HTTPS**. Tenant keys travel in headers.
- If a website calls it from the browser, set `-cors https://myapp.example.com` (or `AIROUTER_CORS`).

Generate secrets:

```bash
openssl rand -hex 32     # use one value for AIROUTER_SECRET
openssl rand -hex 24     # another for AIROUTER_ADMIN_TOKEN
```

## A. Your own machine

```bash
pip install "airouter-py[server]"
export AIROUTER_ADMIN_TOKEN=change-me AIROUTER_SECRET=$(openssl rand -hex 32)
airouter bootstrap
airouter tenant add me
airouter serve -addr :8080
```

## B. Docker

```bash
docker build -t airouter .
docker run -d --name airouter --restart unless-stopped -p 8080:8080 \
  -v $(pwd)/data:/data \
  -e AIROUTER_SECRET=$(openssl rand -hex 32) \
  -e AIROUTER_ADMIN_TOKEN=change-me \
  -e AIROUTER_CORS=https://myapp.example.com \
  -e GROQ_API_KEY=gsk_... -e GEMINI_API_KEY=... \
  airouter

# one-time setup inside the container
docker exec airouter airouter bootstrap -store-keys
docker exec airouter airouter tenant add acme -limit 2000
```

Use the **same** `AIROUTER_SECRET` every time you start the container with the same `data/` folder.

## C. A VPS (Ubuntu) with systemd and HTTPS (Caddy)

1. Install into its own virtualenv: `sudo python3 -m venv /opt/airouter && sudo /opt/airouter/bin/pip install "airouter-py[server]"` (add `sudo apt install ffmpeg` if you want mp3/opus conversion).
2. Create `/etc/airouter.env`:
   ```
   AIROUTER_DB=/var/lib/airouter/airouter.db
   AIROUTER_SECRET=...
   AIROUTER_ADMIN_TOKEN=...
   AIROUTER_CORS=https://myapp.example.com
   GROQ_API_KEY=...
   ```
   Then `chmod 600 /etc/airouter.env`.
3. Create `/etc/systemd/system/airouter.service`:
   ```ini
   [Unit]
   Description=airouter
   After=network.target

   [Service]
   EnvironmentFile=/etc/airouter.env
   StateDirectory=airouter
   ExecStart=/opt/airouter/bin/airouter serve -addr 127.0.0.1:8080
   Restart=always
   DynamicUser=yes

   [Install]
   WantedBy=multi-user.target
   ```
4. `sudo systemctl enable --now airouter`
5. Caddy (`/etc/caddy/Caddyfile`) gives automatic HTTPS:
   ```
   api.example.com {
     reverse_proxy 127.0.0.1:8080
   }
   ```
   A request (including every failover) can take up to 2 minutes (the router's default `request_timeout`), so keep the proxy timeout at least that long.

## D. Fly.io / Render / Railway (Docker based)

These build the repo's `Dockerfile`. Set the same environment variables as above and attach a **persistent volume mounted at `/data`** (without one, the database and tenants are wiped on every deploy). Run a single instance.

Fly.io example:

```bash
fly launch --no-deploy
fly volumes create data --size 1
# in fly.toml add:  [mounts] source = "data"  destination = "/data"
fly secrets set AIROUTER_SECRET=$(openssl rand -hex 32) AIROUTER_ADMIN_TOKEN=... AIROUTER_CORS=https://myapp.example.com GROQ_API_KEY=...
fly deploy
```

Free tiers and their limits change. Check each provider's current pricing page.

## After the server is up

Use its URL in three places:

1. **OpenAI SDKs:** `base_url = https://api.example.com/v1`, `api_key = air_...`
2. **The docs site:** type the URL in the "Server URL" box on `index.html` (curl examples update) and in the API server box on `swagger.html`.
3. **The CLI from any machine:** `export AIROUTER_URL=https://api.example.com AIROUTER_KEY=air_...` then `airouter me list`.
