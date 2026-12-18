# Infrastructure

## 1. Architecture

```
                 Browser (React SPA)
                        │  HTTPS, same origin
                        ▼
            ┌───────────────────────┐
            │  Reverse proxy (nginx)│  serves SPA static files
            │  /        → dist/     │
            │  /api/*   → backend   │
            └──────────┬────────────┘
                       │ HTTP :8000
                       ▼
            ┌───────────────────────┐        ┌──────────────────────┐
            │  FastAPI (Uvicorn)    │──SQL──▶│ PostgreSQL 16        │
            │  backend/app          │        │ (or MySQL/MariaDB)   │
            └──┬───────┬───────┬────┘        └──────────────────────┘
               │       │       │
     HTTP /api/chat    │       └── HTTPS ──▶ Razorpay API  ◀── webhook ── Razorpay
               ▼       │
   ┌────────────────┐  ├── SMTP :587 ──▶ Gmail (OTP emails)
   │ Ollama server  │  │
   │ llama3.2 :11434│  └── HTTPS ──▶ Google OAuth (sign-in)
   └────────────────┘
```

The frontend calls the API with the **relative** base URL `/api` (`frontend/src/api/client.js`). In development Vite proxies `/api` to the backend; in production a reverse proxy must serve the SPA and the API from the **same origin**. This is required, not optional — see [§4 Sessions & cookies](#4-sessions--cookies).

## 2. Components

| Component | Tech | Location | Notes |
|---|---|---|---|
| Web app | React 18, Vite 5, Tailwind, React Query, Zustand | `frontend/` | Static build (`dist/`), no server-side rendering |
| API | FastAPI 0.115, Uvicorn, SQLAlchemy 2 (async) | `backend/app/` | Stateless except the in-process rate limiter |
| Database | PostgreSQL 16 (`asyncpg`); MySQL/MariaDB via `asyncmy` | `DB_*` env vars | Selected by `DB_TYPE` |
| LLM | Ollama, model `llama3.2:latest` | Remote server (`OLLAMA_BASE_URL`) | Called over plain HTTP REST (`/api/chat`); no Ollama package in the app |
| Email | SMTP (Gmail App Password) | `EMAIL_*` | OTP verification / password reset |
| Auth provider | Google OAuth 2.0 (OpenID) | `GMAIL_*` | Callback: `/api/integrations/gmail/callback` |
| Payments | Razorpay Orders API + Checkout.js | `RAZORPAY_*` | Webhook: `/api/payments/webhook` |
| Interview AI | Google Gemini API (`generateContent`) | `GEMINI_API_KEY`, `GEMINI_MODEL` | Outbound HTTPS to `generativelanguage.googleapis.com`; used only for recruiting interviews; off unless both are set |
| Retention job | `python -m app.jobs.purge_recruiting` | `RECRUITING_RETENTION_DAYS` | Daily cron or timer; no-op while the setting is 0 |

## 3. Ports & endpoints

| Port | Service | Exposed publicly? |
|---|---|---|
| 443 / 80 | Reverse proxy | **Yes** (only this) |
| 8000 | Uvicorn API | No — proxy only |
| 5432 | PostgreSQL | No — private network |
| 11434 | Ollama | **No** — private network/VPN only (see [cloud.md](cloud.md#5-securing-the-ollama-server)) |
| 5173 | Vite dev server | Development only |

Useful endpoints:

| Path | Purpose |
|---|---|
| `GET /health` | Liveness check, returns `{"status":"healthy"}` (no DB check) |
| `/docs`, `/redoc`, `/openapi.json` | API docs — **disabled when `APP_ENV=production`** |
| `/api/integrations/gmail/callback` | Google OAuth redirect URI (must match Google Console exactly) |
| `/api/payments/webhook` | Razorpay webhook (must be publicly reachable over HTTPS) |

## 4. Sessions & cookies

- **Access token:** a short-lived JWT (`JWT_ACCESS_MINUTES`, default 15 min) held **in browser memory only**.
- **Refresh token:** a JWT in an `httpOnly`, `SameSite=Lax` cookie `ja_refresh`, scoped to path `/api/auth` and valid for `JWT_REFRESH_MINUTES`.
- **Revocation:** each user row has a `token_version`. Logout-all, password change/reset, role change and disabling an account bump it, which invalidates every outstanding token.

Infrastructure consequences:

1. **The SPA and the API must share an origin** (for example `https://app.example.com` and `https://app.example.com/api`). If they are split across sites, the refresh cookie is not sent and users get logged out on every reload.
2. **Set `COOKIE_SECURE=true`** behind HTTPS. This also enables the HSTS header.
3. **Set `FRONTEND_URL` to the public origin.** Google OAuth redirects the browser there after sign-in.

## 5. Data

### Database tables

| Table | Contents |
|---|---|
| `users` | accounts, role (`employee` / `admin` / `super_admin`), plan, lockout and token-version fields |
| `employees` | legacy career profile (skills, phone, LinkedIn) |
| `jobs`, `applications` | job board and application pipeline |
| `resumes` | resume JSON (`data`), country, category, template, ATS score |
| `resume_templates` | template catalog (seeded on startup; prices editable by super admin) |
| `template_purchases`, `payment_orders` | entitlements and Razorpay orders |
| `resume_downloads` | PDF download log |
| `otp_codes` | HMAC-hashed one-time codes |
| `ai_usage` | per-user daily AI call counter (free-tier quota) |
| `audit_logs` | security and admin events |
| `app_settings` | live settings (Pro price, AI limit, registration on/off, banner) |
| `organizations`, `organization_members`, `organization_invites` | company workspaces, roles (`owner` / `hr` / `manager`) and invitations |
| `job_assignments` | which hiring managers may see which organization job |
| `share_consents`, `candidacies` | candidates' per-job consent with a frozen resume snapshot, and the hiring pipeline |
| `match_assessments` | cached job-fit and ATS results per candidacy |
| `interview_sessions`, `interview_evaluations` | written L1 interviews and their AI feedback |

### Schema management

No migration tool is used. On every API start, `app/db/migrate.py`:

1. runs `create_all`, which creates any missing tables;
2. adds any **missing columns**, using each model's type and `server_default`;
3. never drops, renames or alters columns.

Startup also seeds the 24 resume templates (insert-only, by slug) and promotes a super admin if none exists (`SUPER_ADMIN_EMAIL`, otherwise the oldest `admin`).

> Renames, type changes and drops need a manual SQL script, or adopting Alembic (already in `requirements.txt`).

### Files and uploads

Uploaded resumes (PDF/DOCX/TXT, max 5 MB) are parsed **in memory** and never written to disk. Profile photos are stored as base64 data URLs inside `resumes.data` (resized to about 320 px in the browser). **No object storage is needed.**

## 6. State & scaling constraints

| Concern | Current behaviour | Impact on scaling |
|---|---|---|
| Rate limiting (`app/core/rate_limit.py`) | In-process memory | Each Uvicorn worker or replica keeps its own counters, so limits are per process. Use 1 worker, or move counters to Redis before scaling out. |
| AI calls | Synchronous HTTP to Ollama, 120 s timeout (`OLLAMA_TIMEOUT_SECONDS`) | Long requests hold a connection. Proxy read timeouts must be **≥ 130 s**. |
| Interview AI calls | Synchronous HTTP to Gemini, 60 s timeout (`GEMINI_TIMEOUT_SECONDS`); starting and submitting an interview each wait for one call | Covered by the same proxy timeout. Limited to 10 calls per 5 minutes per IP (in-process, like the other limits). |
| Sessions | Stateless JWT + DB `token_version` | Safe to run multiple replicas. |
| DB connection pool | `pool_size=10`, `max_overflow=20` per process | Total connections = processes × 30. Keep below the DB's `max_connections`. |

## 7. Security controls (summary)

- Passwords: bcrypt hashes; must be 8+ characters with uppercase, lowercase and a number. Accounts lock for 15 minutes after 5 failed logins.
- OTPs: 6 digits, 5-minute expiry, 5 attempts, 60 s resend cooldown. Forgot-password responses are identical whether or not the account exists.
- Rate limits on login, register, OTP and AI endpoints.
- Security headers on every response (`nosniff`, `X-Frame-Options: DENY`, referrer and permissions policies, HSTS when `COOKIE_SECURE=true`).
- Razorpay: HMAC signature verification on `/verify` and the webhook, plus row-locked, idempotent fulfilment.
- The public registration endpoint cannot set a role.
- Unhandled errors return a generic 500; details go to the server log only.
- Recruiting data is isolated per organization: every query is scoped to the caller's membership (and, for hiring managers, their assigned jobs). Outsiders, including platform admins, get 404.
- Candidates' interview answers go to Gemini only with names, contact details and links removed; resumes are never sent. The Gemini key travels in a request header and prompts are never logged.
