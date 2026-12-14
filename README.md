# vtuber-status-api

Lightweight, zero-dependency multi-channel YouTube live stream status poller and static JSON API configuration.

Built to power [`imisszuri.com`](https://github.com/kylemsguy/imisszuri) (Zuri Fuyuki) and scale cleanly to additional VTuber status sites (e.g., `imissisa`, `imissrina`) on a single Linux server and a single YouTube Data API v3 free-tier quota.

See [`implementation_plan.md`](implementation_plan.md) for the backend architecture, quota budget, and deployment details. For the static GitHub Pages frontend, see [`kylemsguy/imisszuri`](https://github.com/kylemsguy/imisszuri).

## Repository Layout

```text
vtuber-status-api/
├── poller.py                       # Multi-channel YouTube poller (Python 3 stdlib only)
├── channels.json                   # Channel registry (UULV playlist IDs + schedule regex)
├── systemd/
│   ├── vtuber-poller.service
│   ├── vtuber-poller.timer
│   └── vtuber-poller.env.example
├── nginx/
│   └── api.imisszuri.com.conf
├── tests/
│   └── test_poller.py              # Stdlib unittest suite
└── implementation_plan.md          # Server architecture & deployment plan
```

## Running Tests Locally

```bash
python3 -m unittest discover -s tests -v
```

(On Windows with the Python launcher: `py -m unittest discover -s tests -v`.)

## Server Deployment (Linux)

1. Copy `poller.py` and `channels.json` to `/srv/vtuber-api/`.
2. Create `/etc/vtuber-poller.env` from `systemd/vtuber-poller.env.example` with `YT_API_KEY=<key>`, owned by `www-data:www-data` (`chmod 0600`).
3. Install `systemd/vtuber-poller.service` and `systemd/vtuber-poller.timer` into `/etc/systemd/system/`, then run:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now vtuber-poller.timer
   sudo systemctl start vtuber-poller.service
   ```
4. Install `nginx/api.imisszuri.com.conf` into `/etc/nginx/sites-available/api.imisszuri.com`, symlink into `/etc/nginx/sites-enabled/`, place your Cloudflare Origin Cert at `/etc/ssl/cf-origin.pem` and `/etc/ssl/cf-origin.key`, and run `sudo nginx -t && sudo systemctl reload nginx`.
5. Point `api.imisszuri.com` in Cloudflare DNS (proxied `A` record) to your Linux server with SSL/TLS mode set to **Full (strict)**.
