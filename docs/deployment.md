# Deployment

## 1. Pre-deployment checklist

- [ ] Domain with HTTPS (for example `app.example.com`); SPA and API served on the **same origin**
- [ ] PostgreSQL 16 provisioned, private network only, automated backups on
- [ ] Ollama server reachable from the API over a **private** network (see [cloud.md §5](cloud.md#5-securing-the-ollama-server))
- [ ] Production `backend/.env` filled in (next section) and stored in a secrets manager, never in git
- [ ] Google OAuth redirect URI registered: `https://app.example.com/api/integrations/gmail/callback`
- [ ] Razorpay **live** keys, plus a webhook at `https://app.example.com/api/payments/webhook` (events `payment.captured`, `order.paid`)
- [ ] Gmail App Password (or a transactional mail provider) for OTP email
- [ ] Demo accounts from `seed.py` **not** present (never run `seed.py` in production)

## 2. Production environment variables

Start from `backend/.env.example`. Values that **must** differ from development:

| Variable | Production value | Why |
|---|---|---|
| `APP_ENV` | `production` | Disables `/docs`; refuses to start with a weak `SECRET_KEY`; stops OTP codes being logged |
| `SECRET_KEY` | 64+ random chars (`python -c "import secrets;print(secrets.token_urlsafe(64))"`) | Signs JWTs and OTP hashes |
| `COOKIE_SECURE` | `true` | Secure refresh cookie + HSTS |
| `FRONTEND_URL` | `https://app.example.com` | OAuth post-login redirect |
| `CORS_ORIGINS` | `https://app.example.com` | Allowed browser origin |
| `GMAIL_REDIRECT_URI` | `https://app.example.com/api/integrations/gmail/callback` | Must match Google Console exactly |
| `DB_HOST` / `DB_PASSWORD` | private DB host, strong password | |
| `OLLAMA_BASE_URL` | private address of the LLM server | |
| `RAZORPAY_KEY_ID` / `_SECRET` / `_WEBHOOK_SECRET` | live keys | |
| `SUPER_ADMIN_EMAIL` | your admin account email | Promoted to super admin on first start |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | your Google Gemini API key and a model name | Enables L1 recruiting interviews. Interviews stay off unless **both** are set. Optional: `GEMINI_TIMEOUT_SECONDS` (default 60) |
| `RECRUITING_RETENTION_DAYS` | the agreed retention period, e.g. `365` | How long hidden recruiting data (withdrawn profiles, results and interviews) is kept before the purge job removes it. `0` (default) keeps it forever |

> Changing `SECRET_KEY` signs out every user and invalidates outstanding OTPs and organization invitations.

> **Before enabling Gemini:** candidates' interview answers (with names and contact details removed) are sent to Google. Have the candidate notice in `backend/app/services/interviews.py` (`DISCLOSURE_POINTS`) approved, and check that it matches the Gemini API terms you use. Any change to the wording needs a new `DISCLOSURE_VERSION`.

## 3. Option A — single server with Docker Compose (recommended start)

One VM runs nginx (TLS + SPA + proxy), the API, and optionally PostgreSQL. The Ollama server stays separate, on a GPU box.

1. Add `frontend/Dockerfile` and `frontend/nginx.conf` from [build.md §4](build.md#4-release-artifacts).
2. Create `docker-compose.prod.yml` in the repo root:

```yaml
services:
  db:
    image: postgres:16-alpine
    restart: always
    environment:
      POSTGRES_USER: postgres
      POSTGRES_PASSWORD: ${DB_PASSWORD}
      POSTGRES_DB: job_agent
    volumes: [postgres_data:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres"]
      interval: 10s
      retries: 5
    # no "ports:" — not reachable from outside the host

  backend:
    build: ./backend
    restart: always
    env_file: ./backend/.env
    environment:
      DB_HOST: db
      DB_PASSWORD: ${DB_PASSWORD}
    depends_on:
      db: { condition: service_healthy }
    command: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000",
              "--proxy-headers", "--forwarded-allow-ips", "*", "--workers", "1"]

  web:
    build: ./frontend
    restart: always
    ports: ["80:80"]          # put TLS in front (Caddy/Certbot/Cloudflare) or terminate here
    depends_on: [backend]

volumes:
  postgres_data:
```

3. Deploy:

```bash
git pull
export DB_PASSWORD=...            # or put it in a root .env file read by compose
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml logs -f backend   # watch the startup schema sync
curl -fsS https://app.example.com/health
```

**TLS:** the simplest options are Cloudflare in front (orange-cloud + "Full (strict)") or a Caddy container instead of the nginx port mapping. With Certbot on the host, terminate TLS in host nginx and proxy to `web:80`.

**Keep `--workers 1`.** The rate limiter is in memory (see [infrastructure.md §6](infrastructure.md#6-state--scaling-constraints)). To get more throughput, move the limiter to Redis first, then raise workers.

## 4. Option B — VM without Docker (systemd)

```bash
# API
sudo useradd -r -m jobagent
sudo -u jobagent git clone <repo> /opt/jobagent
cd /opt/jobagent/backend
sudo -u jobagent python3.12 -m venv .venv
sudo -u jobagent .venv/bin/pip install -r requirements.txt
sudo -u jobagent cp .env.example .env && sudo chmod 600 .env   # then edit

# Frontend
cd ../frontend && npm ci && npm run build
sudo cp -r dist/* /var/www/jobagent/
```

`/etc/systemd/system/jobagent-api.service`:

```ini
[Unit]
Description=JobAgent AI API
After=network.target

[Service]
User=jobagent
WorkingDirectory=/opt/jobagent/backend
ExecStart=/opt/jobagent/backend/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --workers 1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now jobagent-api
```

Host nginx: use the server block from [build.md §4](build.md#4-release-artifacts) with `root /var/www/jobagent;`, `proxy_pass http://127.0.0.1:8000;`, and TLS via `certbot --nginx -d app.example.com`.

## 5. Release procedure

1. Back up the database: `pg_dump -Fc job_agent > backup-$(date +%F).dump`
2. Pull or tag the new version and build the images (or `npm run build` + `pip install`).
3. Restart the API. On startup it adds any new columns automatically — check the log for `Schema sync:` lines.
4. Deploy the new `dist/`. Hashed asset names make cache-busting automatic; `index.html` is served `no-cache`.
5. Smoke test: `/health`, login, page reload while logged in, one AI call, one PDF download.

### Rollback

- **Code:** redeploy the previous image tag or git tag.
- **Database:** schema sync only *adds* columns, so older code keeps working against a newer schema. Restore from `pg_dump` only if data itself was damaged:

  ```bash
  pg_restore -c -d job_agent backup-YYYY-MM-DD.dump
  ```

## 6. Operations

### Health & monitoring

- **Liveness:** `GET /health` (does not check the DB or Ollama).
- **Watch these in logs:**
  - `Ollama server unreachable` / `Ollama error` → LLM down; users see "AI service unavailable"
  - `Failed to send email` → SMTP problem; users won't receive OTPs
  - `Razorpay order error` → payment gateway or keys problem
  - `Gemini unreachable` / `Gemini temporarily failed` / `Gemini request rejected` → interview AI down or the key/model is wrong; candidates can retry, and HR sees "AI feedback isn't available" with a retry button. `Gemini returned no usable JSON` repeatedly → try another model
  - `retention.purged` in `audit_logs` → the daily purge ran (counts in `detail`)
  - `Unhandled error on …` → application bug (stack trace follows)
- **Uptime check:** an external monitor (UptimeRobot, Better Stack, cloud monitor) on `https://app.example.com/health` every minute.

### Logs

The API logs to stdout (`docker compose logs backend`, `journalctl -u jobagent-api`). Ship them to your platform's log service; keep 30 days at minimum. The `audit_logs` table holds sign-ins, lockouts, password changes, admin actions and payments; the super admin can view it under **Admin → Audit Logs**.

### Backups

| What | How | Frequency |
|---|---|---|
| PostgreSQL | managed snapshots + daily `pg_dump` to off-site storage | daily, keep 14–30 days |
| `backend/.env` | secrets manager | on change |

Restore-test a backup at least once a quarter.

Backups contain recruiting data (shared profiles, interview answers) and are **not** touched by the retention purge. Keep backup retention no longer than `RECRUITING_RETENTION_DAYS` allows, or purged data lives on in old backups.

### Routine admin tasks (no deploy needed)

These are done in the app as super admin under **Admin → Settings / Templates / Users**:

- change the Pro price or duration, the free daily AI limit, or the registration toggle;
- show an announcement banner (for example before maintenance);
- set template prices and visibility;
- grant templates, extend Pro, disable users or force a logout;
- deactivate or reactivate an organization (**Admin → Organizations**).

### Recruiting data retention

When `RECRUITING_RETENTION_DAYS` is greater than 0, run the purge once a day from the backend directory, with the same `.env` as the API:

```bash
# Docker Compose
docker compose exec -T backend python -m app.jobs.purge_recruiting
# VM (crontab of the service user), every day at 03:15
15 3 * * * cd /opt/jobagent/backend && .venv/bin/python -m app.jobs.purge_recruiting >> /var/log/jobagent-purge.log 2>&1
```

Use `--dry-run` to see the counts first, or `--days N` to override the setting for one run. The job only removes data hiring teams can no longer see: snapshots of ended consents, and the results and interview content of candidates who stopped sharing more than N days ago. The consent and pipeline rows remain as the record, with `purged_at` set. Start the API once after each upgrade before running it, so the schema sync has added any new columns.

### Secret rotation

| Secret | Effect of rotating |
|---|---|
| `SECRET_KEY` | all users signed out; pending OTPs invalid |
| `RAZORPAY_KEY_SECRET` | update `.env` and restart; in-flight checkouts may fail verification |
| `RAZORPAY_WEBHOOK_SECRET` | update in the Razorpay Dashboard and `.env` together |
| `GMAIL_CLIENT_SECRET` | update and restart; no user impact |
| `EMAIL_HOST_PASSWORD` | update and restart |
| `DB_PASSWORD` | change in DB, update `.env`, restart API |
| `GEMINI_API_KEY` | update and restart; an interview step in progress may fail once and can be retried |

Restart the API after any `.env` change; settings are read once at startup.
