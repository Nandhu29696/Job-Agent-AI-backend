# Introduction

## Purpose and scope

This document describes the software architecture of **JobAgent AI**, an AI-assisted resume builder, ATS checker and job-search agent. It covers the system context, runtime containers, backend and frontend structure, data model, the main request flows, AI integration, security design and the key architectural decisions.

It is written for engineers who will extend, review or operate the system. For build and hosting details see the separate *Technical Documentation* (Infrastructure, Build, Deployment, Cloud). For end-user behaviour see the *User Manual*.

## Architectural goals

| Goal | How the architecture supports it |
|---|---|
| **Trustworthy results** | ATS scoring is deterministic Python; the LLM only adds suggestions the user must accept. |
| **Security by default** | Short-lived in-memory access tokens, httpOnly refresh cookie, server-side entitlement checks, revocable sessions, audit log. |
| **Low operating cost** | One stateless API process, one PostgreSQL database, a self-hosted LLM, no object storage. |
| **Simple to evolve** | Layered backend (routers → services → models); the LLM, payments and email each sit behind one service module. |
| **International by design** | Country rules and job-category rules are data (`resume_rules.py`) consumed by the editor, ATS checker and AI prompts. |

## Glossary

| Term | Meaning |
|---|---|
| ATS | Applicant Tracking System — software employers use to parse and rank resumes |
| Agent | The LLM-driven chat assistant that calls server-side tools on the user's data |
| Template | A resume visual design: a layout engine plus colours, font and heading style |
| Entitlement | The right to download a premium template (purchase, Pro plan or staff role) |
| Pro | Time-boxed paid plan: all premium templates and unlimited AI |
| AI credit | One AI call; free users get a daily quota |

# System Overview

## System context

```
                         +-------------------------------+
   Job seeker  --------> |                               | ----> Ollama LLM server (llama3.2)
   (browser)             |          JobAgent AI          |
                         |  React SPA  +  FastAPI API    | ----> Gmail SMTP (OTP email)
   Admin / Super admin ->|        +  PostgreSQL          |
   (browser)             |                               | <---> Google OAuth (sign-in)
                         +-------------------------------+
                                        ^  |
                                        |  +-------------> Razorpay Orders API
                                        +----------------- Razorpay webhooks
```

| Actor / system | Interaction |
|---|---|
| Job seeker | Builds resumes, checks ATS score, chats with the agent, tracks applications, buys templates or Pro |
| Admin | Manages job listings, views platform stats |
| Super admin | Everything: users, templates and prices, payments, audit logs, platform settings |
| Ollama | Generates text, structured JSON and tool calls (`POST /api/chat`) |
| Gmail SMTP | Delivers one-time codes for email verification and password reset |
| Google OAuth | Optional sign-in / sign-up with a Google account |
| Razorpay | Creates payment orders, runs checkout and sends payment webhooks |

## Runtime containers

```
 Browser
 +---------------------------------------------+
 | React SPA (Vite build, static files)        |
 |  - access token in memory (Zustand)         |
 |  - refresh token in httpOnly cookie         |
 +----------------------+----------------------+
                        | HTTPS  /api/*   (same origin)
                        v
 +---------------------------------------------+        +------------------+
 | FastAPI application (Uvicorn, 1 process)    |  SQL   |  PostgreSQL 16   |
 |  routers -> services -> SQLAlchemy models   |------->|  13 tables       |
 |  startup: schema sync, seed, bootstrap      |        +------------------+
 +----+-----------+-----------+-----------+----+
      | HTTP      | SMTP      | HTTPS     | HTTPS
      v           v           v           v
   Ollama       Gmail      Google      Razorpay
```

| Container | Technology | Responsibility | State |
|---|---|---|---|
| SPA | React 18, Vite, Tailwind, React Query, Zustand | UI, resume rendering and printing, client validation | Access token (memory), UI state |
| API | FastAPI, Uvicorn, SQLAlchemy 2 async, Pydantic 2 | Auth, business logic, AI orchestration, payments, admin | Stateless (rate limiter in memory) |
| Database | PostgreSQL 16 (MySQL supported) | Persistent data | All durable state |
| LLM | Ollama server | Text generation and tool calling | None (stateless per request) |

# Backend Architecture

## Layers

```
   HTTP request
        |
        v
 +--------------+   Pydantic schemas validate input/output
 |   routers/   |   auth & role dependencies, rate limiters
 +------+-------+
        |
        v
 +--------------+   business rules: ATS, AI, OTP, payments,
 |  services/   |   entitlements, email, audit, usage quota
 +------+-------+
        |
        v
 +--------------+   SQLAlchemy ORM models (async session per request)
 |   models/    |
 +------+-------+
        v
    PostgreSQL
```

Cross-cutting modules: `core/security.py` (hashing, JWT, OTP hashing), `core/rate_limit.py` (sliding-window limiter), `db/migrate.py` (schema sync), `dependencies.py` (current user, role guards), `config.py` (settings from `.env`).

Each request gets one database session from `get_db()`. It commits when the handler returns and rolls back on any exception, so a failed AI call does not consume an AI credit.

## Routers (API surface)

| Prefix | Module | Responsibility | Access |
|---|---|---|---|
| `/api/auth` | `routers/auth.py` | register, verify-email, resend-otp, login, refresh, logout, logout-all, forgot/reset/change password, Google login, public config | public / user |
| `/api/integrations/gmail` | `routers/auth.py` | Google OAuth callback | public |
| `/api/users` | `routers/users.py` | profile, AI usage, dashboard summary | user |
| `/api/resumes` | `routers/resumes.py` | resume CRUD, duplicate, ATS scan, country adaptation, download authorisation, import | owner |
| `/api/resume-ai` | `routers/resume_ai.py` | summary, bullets, skills, tailor, standalone ATS check, cover letter | user (AI quota) |
| `/api/agent` | `routers/agent.py` | agent chat, job cover letter, match score | user (AI quota) |
| `/api/templates`, `/api/meta` | `routers/templates.py` | template catalog with ownership flag; countries; job categories | public |
| `/api/jobs` | `routers/jobs.py` | job board (search, filters, skill match); create/edit/delete | public / admin |
| `/api/applications` | `routers/applications.py` | application pipeline | owner |
| `/api/employees` | `routers/employees.py` | legacy career profile | user / admin |
| `/api/payments` | `routers/payments.py` | plans, orders, verify, webhook, history | user / Razorpay |
| `/api/admin` | `routers/admin.py` | stats, users, templates, payments, audit logs, settings | admin / super admin |

## Services

| Service | Responsibility |
|---|---|
| `auth.py` | create users (role chosen by server code only), issue tokens and set the refresh cookie |
| `otp.py` | issue and verify one-time codes (HMAC hashes, expiry, attempts, cooldown) |
| `email.py` | SMTP delivery in a worker thread; logs codes in development when SMTP is unset |
| `google_oauth.py` | authorization-code exchange and verified user info |
| `llm.py` | HTTP client for the Ollama server: chat, plain completion, JSON-schema completion with retry |
| `ai_agent.py` | tool-calling agent loop and the tool implementations |
| `resume_ai.py` | summary, bullet and skill generation, tailoring, country adaptation, resume import parser |
| `ats.py` | deterministic ATS scoring and keyword extraction |
| `resume_rules.py` | country conventions and job-category section layouts (data) |
| `template_catalog.py` | built-in templates, seeded insert-only on startup |
| `entitlements.py` | owned templates, `can_use_template()` |
| `razorpay.py` | order creation, payment and webhook signature verification |
| `usage.py` | daily AI quota for free users |
| `app_settings.py` | runtime-editable settings with `.env` defaults |
| `audit.py` | append-only audit events |
| `file_text.py` | in-memory PDF / DOCX / TXT text extraction |

## Application startup

On start, `main.py` runs these steps in order:

1. **Schema sync** (`db/migrate.py`): `create_all` creates missing tables, then any missing columns are added from model definitions. Nothing is dropped or altered.
2. **Template seeding**: the 24 catalog templates are inserted if their slug is missing. Admin edits are never overwritten.
3. **Super admin bootstrap**: if no super admin exists, `SUPER_ADMIN_EMAIL` (or else the oldest admin) is promoted.

# Frontend Architecture

## Structure

| Folder | Contents |
|---|---|
| `src/App.jsx` | Routes, lazy-loaded pages, route guards (`RequireAuth`, `GuestOnly`, `RequireRole`), session bootstrap |
| `src/api/client.js` | Axios instance, token attachment, silent refresh on 401, success notifications, typed API groups |
| `src/store/` | `authStore` (token in memory, user, status), `toastStore` (notifications with de-duplication) |
| `src/lib/` | utilities, notification rules, Razorpay checkout, safe Markdown renderer, error notifier |
| `src/components/` | UI kit, app layout (sidebar, top bar, error boundary), auth layout, purchase modal, job card |
| `src/components/resume/` | resume renderer, scaled preview, print portal, ATS report, editor building blocks, sample data |
| `src/pages/` | user pages, `auth/`, `resumes/` (list, editor, panels), `admin/` |

## State and data flow

- **Server state** uses React Query, keyed by resource (`['resumes']`, `['applications']`, `['templates']`). Mutations invalidate the related keys.
- **Session state** uses Zustand. On load, `App` calls `POST /api/auth/refresh`; the httpOnly cookie restores the session without storing tokens in `localStorage`.
- **Token refresh**: a 401 from any call triggers one shared refresh request, then the original request is retried. If the refresh fails, the user is sent to `/login?next=…`. A 403 never logs the user out.
- **Notifications**: the Axios response interceptor maps every successful POST/PATCH/PUT/DELETE to a message (`lib/notifications.js`). Pages do not show their own success toasts, so nothing is duplicated.
- **Theme**: Tailwind `dark` class, persisted in `localStorage`, applied before first paint.

## Resume rendering engine

One component, `ResumeDocument`, renders every template. A template is data:

```
{ layout: "sidebar", primary: "#0f766e", accent: "#14b8a6", font: "sans", photo: false, heading: "caps" }
```

- **10 layout engines:** classic, minimal, band, sidebar, split, executive, compact, timeline, academic, creative.
- **Section order** comes from the resume's `section_order` (set from country and category rules), minus `hidden_sections`. Empty sections are skipped.
- **Paper size** comes from the country rule (US Letter 816 px or A4 794 px wide). `ScaledResume` scales the fixed-width document to fit its container.
- **PDF output:** `PrintPortal` mounts an unscaled copy directly under `<body>` with an `@page` rule, and print CSS hides everything else. The browser's print-to-PDF produces real, selectable text that ATS parsers can read. Heading letter-spacing is kept small so text extracts cleanly.
- **Premium preview:** locked templates render with a watermark overlay; downloading requires server authorisation.

# Data Architecture

## Entity relationships

```
 users 1---1 employees              (legacy career profile)
   |
   +--1---* resumes *---0..1 resume_templates
   |                              |
   +--1---* template_purchases *--+
   |              |
   |              +---0..1 payment_orders *---1 users
   +--1---* applications *---1 jobs
   +--1---* resume_downloads
   +--1---* ai_usage            (one row per user per day)
   +--1---* audit_logs          (user_id nullable)

 otp_codes      (keyed by email, no FK)
 app_settings   (key/value)
```

## Tables

| Table | Key columns | Notes |
|---|---|---|
| `users` | email (unique), hashed_password, role, is_active, is_verified, auth_provider, google_id, token_version, failed_login_attempts, locked_until, plan, plan_expires_at | Google-only users get an unusable `!`-prefixed password hash |
| `resumes` | user_id, title, template_id, country, job_category, target_job_title, target_job_description, data (JSON), ats_score, is_primary | Max 25 per user |
| `resume_templates` | slug (unique), category, style, layout (JSON), is_premium, price_paise, is_active, sort_order | Seeded catalog |
| `template_purchases` | user_id, template_id (unique pair), order_id, granted_by_admin | Entitlements |
| `payment_orders` | razorpay_order_id (unique), razorpay_payment_id, amount_paise, status, item_type, item_id, meta | Row-locked during fulfilment |
| `jobs` / `applications` | job details / user_id, job_id, status, cover_letter, notes, match_score | Duplicate applications are rejected |
| `otp_codes` | email, purpose, code_hash, attempts, consumed, expires_at | HMAC-SHA256 of email + code |
| `ai_usage` | user_id, day (unique pair), count | Free-tier quota |
| `audit_logs` | user_id, action, target_type, target_id, detail (JSON), ip | Append-only |
| `app_settings` | key, value | Pro price and days, AI limit, registration toggle, banner |

## Resume document (JSON)

`resumes.data` holds a structured document validated by Pydantic (`schemas/resume.py`). Every field has a length limit, and photos must be PNG, JPEG or WebP data URLs.

```
personal:        full_name, headline, email, phone, location, website, linkedin, github,
                 photo, date_of_birth, nationality, marital_status, gender, visa_status
summary:         string
experience[]:    title, company, location, start, end, current, bullets[]
education[]:     degree, institution, location, start, end, grade, details
skills[]:        name, items[]
projects[]:      name, role, link, description, bullets[]
certifications[], licenses[], publications[], awards[], volunteer[]:  name, issuer, date, detail, link
languages[]:     name, level
interests[], references[], declaration, custom_sections[]
section_order[], hidden_sections[]
```

Keeping the resume as one JSON document means templates, country adaptation, ATS scoring and AI tailoring all work on the same shape with no joins.

# Key Flows

## Registration and email verification

```
 Browser                      API                                    DB / SMTP
   | POST /auth/register       |                                        |
   |-------------------------->| check password policy                  |
   |                           | INSERT user (unverified, employee) --->| DB
   |                           | INSERT otp_codes (HMAC, 5 min) ------->| DB
   |                           | send 6-digit code -------------------->| SMTP
   |<-- 201 "code sent" -------|                                        |
   | POST /auth/verify-email   |                                        |
   |-------------------------->| check hash, expiry, attempts (max 5)   |
   |                           | mark verified, consume code ---------->| DB
   |<-- access token + cookie -|                                        |
```

Login with an unverified account returns `403 EMAIL_NOT_VERIFIED` and sends a new code (subject to the 60 s cooldown). The frontend then routes the user to the verification page.

## Login, refresh and revocation

```
 login      -> verify bcrypt hash (lockout after 5 failures for 15 min)
            -> access JWT {sub, role, ver, type:"access"}  (15 min, kept in memory)
            -> refresh JWT {sub, ver, jti, type:"refresh"} (httpOnly cookie, path /api/auth)
 any call   -> Authorization: Bearer <access>; server checks user active and ver == token_version
 401        -> SPA calls /auth/refresh once (cookie) -> new access + rotated refresh -> retry
 revoke     -> token_version += 1  (logout-all, password change/reset, role change, disable)
```

## Google sign-in

```
 Browser -> GET /api/auth/google/login
            server sets nonce cookie, redirects to Google with signed state (JWT, 10 min)
 Google  -> GET /api/integrations/gmail/callback?code&state
            verify state JWT + nonce cookie (CSRF protection)
            exchange code -> userinfo (email must be verified by Google)
            find by google_id, else link existing email, else create (verified)
            set refresh cookie, redirect to FRONTEND_URL/auth/callback
 SPA     -> POST /api/auth/refresh -> session established
```

## AI agent tool loop

```
 user message + last 10 turns
        |
        v
  consume AI credit (free tier)          tools (current user's data only):
        |                                  search_jobs, get_job_details,
        v                                  get_my_resumes, check_ats_score,
  LLM chat with tool schemas  <--------+   get_my_applications, save_job,
        |                              |   update_application_status,
   tool_calls?  -- yes --> run tools --+   recommend_templates,
        |                 (max 4 per       get_country_resume_guidelines
        no                 round, 5 rounds)
        v
  reply + steps (tool, args, summary) + action links  -->  SPA
```

The agent cannot reach admin functions or other users' data. Tools take the authenticated `User` from the request, never from model output, and every tool argument is type-coerced and validated.

## Resume editing, ATS scan and tailoring

- **Autosave:** the editor debounces changes for 1.2 s, then sends `PATCH /api/resumes/{id}` with the whole draft. A "Saved / Saving / Unsaved" indicator and an unload warning protect against data loss.
- **ATS scan:** `POST /api/resumes/{id}/ats` flushes pending edits, runs `ats.analyze()` on the stored resume against the job description and stores `ats_score`. AI tips are optional and use one credit.
- **Tailor:** `POST /api/resume-ai/tailor` returns a *preview*: a new summary, rewritten bullets for the two latest roles, suggested skills, and ATS before/after. Nothing changes until the user clicks Apply.
- **Country adaptation:** `POST /api/resumes/{id}/adapt-country` is deterministic. It removes personal fields the country forbids, reorders sections, and adds or removes the India declaration. It also returns a preview.

## Template entitlement and payment

```
 Download PDF -> POST /resumes/{id}/download
                   free template / Pro / staff / purchased ?  -> 200 -> browser print-to-PDF
                   otherwise -> 402 TEMPLATE_LOCKED -> purchase modal
 Buy          -> POST /payments/orders   (amount from DB, never from client)
              -> Razorpay Checkout (browser)
              -> POST /payments/verify   HMAC(order_id|payment_id, key_secret) == signature
                                         SELECT ... FOR UPDATE on the order row
                                         grant template purchase / extend Pro (idempotent)
 Backup       -> Razorpay webhook -> verify HMAC(body, webhook_secret) -> same fulfilment
```

# AI Architecture

## LLM integration

All model calls go through `services/llm.py`, an HTTP client for the Ollama `/api/chat` endpoint at `OLLAMA_BASE_URL`, using `OLLAMA_MODEL`. It provides three call styles:

| Function | Used for |
|---|---|
| `chat(messages, tools=…)` | the agent's tool-calling loop |
| `complete(system, prompt)` | free text: cover letters, bullet rewrites |
| `complete_json(system, prompt, schema)` | structured output with a JSON schema; retries once and extracts JSON from noisy replies |

If the server is unreachable or returns an error, users get a 503 "AI service unavailable" message instead of a crash. Changing provider (for example to a hosted API) only means changing this one module.

## Hardening for small local models

The default model is small (3B parameters). The design keeps it on tasks it does reliably:

| Task | Approach |
|---|---|
| ATS score | Fully deterministic; the LLM never produces the number |
| Bullet rewriting | Plain-text, one bullet per line (JSON arrays degraded quality); lines under 6 words are filtered out |
| Resume import | Section headings, contact details, skills and lists are parsed with rules; the LLM structures one section at a time; degrees misfiled as jobs are moved back |
| Country adaptation | Rule-based, no LLM |
| Hallucination risk | Prompts forbid inventing employers or numbers and ask for `[X]` placeholders; every AI result is a preview the user accepts or discards |

## Quota and abuse control

- Free users get `free_daily_ai_limit` AI calls per day (default 15, editable live). Pro users and staff are unlimited. Over the limit, the API returns `402` and the SPA shows an *Upgrade* prompt.
- An AI rate limiter allows 30 calls per minute per IP.
- Inputs have length limits (job descriptions 15 000 chars, chat messages 4 000, history 20 turns) to bound prompt size.

# Multi-tenant Recruiting

Companies run their own hiring in **organizations**. Candidates opt in per job to share a frozen copy of one resume; hiring teams review deterministic match results, shortlist, and invite to a written L1 interview with AI feedback. The requirements and design history are in [multi-tenant-recruiting-spec.md](multi-tenant-recruiting-spec.md) and [multi-tenant-recruiting-plan.md](multi-tenant-recruiting-plan.md).

## Access model

```
 global role (users.role)          organization role (organization_members.role)
 employee / admin / super_admin    owner / hr / manager      <- the ONLY source of recruiting access
          |                                  |
          | never grants recruiting access   | manager: only jobs in job_assignments
          v                                  v
 legacy job board (jobs with           organization jobs, candidates, interviews
 organization_id IS NULL)
```

- Every recruiting endpoint resolves the caller's membership through `services/org_access.py`. A non-member gets **404**, so the organization's existence isn't revealed. A member with the wrong role, or of a deactivated organization, gets **403**.
- Scoping happens inside the SQL query, never by trusting a path ID: `org_jobs_query` limits managers to assigned jobs, and `visible_candidacies_query` returns a candidate only while their consent for **that job and organization** has not ended and the candidacy isn't withdrawn.
- `super_admin` can list and deactivate organizations but cannot read anything inside them. `admin` keeps the legacy job board only.
- Every job lookup outside the organization area (job board, job page, saving, agent tools, cover letters, tailoring, counts) goes through `services/job_visibility.py`. Drafts, closed jobs and jobs of deactivated organizations never leak.

## Candidate pipeline

```
 shared --(HR shortlists)--> shortlisted --(HR invites)--> interview_invited
   ^  |                         |  ^                           |   (HR cancels -> shortlisted)
   |  +--(HR undoes)------------+  |                           v (candidate starts)
   |                               |                    interview_in_progress
   |                               |                           v (candidate submits)
   |                               |                    interview_completed
   |                               |                           v (AI feedback ready, or HR marks reviewed)
   |                               |                    decision_pending
   |
 withdrawn <-- (candidate stops sharing, from any state; sharing again restarts at "shared")
```

People make every decision. The only change that follows an AI call is `interview_completed → decision_pending`, meaning feedback is ready for people to review. A static test enforces this. There is deliberately no AI-reachable rejection or hire state.

## Routers

| Prefix | Module | Responsibility | Access |
|---|---|---|---|
| `/api/orgs` | `routers/organizations.py` | create, list, rename; members; invitations (token in the request body); organization activity log | member / owner, HR |
| `/api/orgs/{id}/jobs` | `routers/org_jobs.py` | draft, edit, publish, close, reopen; manager assignment | member (managers: assigned jobs) / owner, HR |
| `/api/orgs/{id}/jobs/{job}/candidates` | `routers/recruiting.py` | candidate list with filters, detail, refresh results, shortlist and undo | member / owner, HR |
| `/api/orgs/{id}/jobs/{job}/candidates/{c}/interview` | `routers/org_interviews.py` | view; invite and cancel; retry AI feedback; mark reviewed | member / owner, HR |
| `/api/sharing` | `routers/sharing.py` | preview, share or re-share, list, withdraw | candidate (own records) |
| `/api/interviews` | `routers/interviews.py` | invitations, start (accepting the notice), answer, submit | candidate (own records) |
| `/api/admin/organizations` | `routers/admin.py` | list, deactivate, reactivate | super admin |

## Services

| Service | Responsibility |
|---|---|
| `org_access.py` | membership and role checks; scoped job and candidate queries |
| `organizations.py` | slugs, invitation tokens (HMAC-hashed at rest), invitation email |
| `job_visibility.py` | the single rule for which jobs are public or viewable |
| `sharing.py` | builds the shared snapshot, listing what is excluded |
| `job_fit.py` | deterministic job fit with per-requirement evidence and experience years |
| `matching.py` | employer-facing ATS and job-fit results, cached per candidacy with the job's requirements revision |
| `pipeline.py` | row-locked candidacy access and attributed status changes |
| `gemini.py` | HTTP client for Google Gemini `generateContent` (structured JSON output) |
| `interviews.py` | candidate notice, prompts, answer redaction, evaluation parsing, withdrawal hook |
| `retention.py` | purges recruiting data that is past the retention period |

## Data

```
 organizations 1---* organization_members *---1 users
       |       1---* organization_invites
       +--1---* jobs (organization_id; legacy jobs have none) 1---* job_assignments *---1 users (managers)
                  |
 users 1---* share_consents *---1 jobs      (one row per grant; snapshot JSON; ended_at + end_reason)
 users 1---* candidacies *---1 jobs         (one per user and job; active_consent_id -> share_consents)
                  candidacies 1---0..1 match_assessments
                  candidacies 1---0..1 interview_sessions 1---0..1 interview_evaluations
 audit_logs.organization_id                 (organization activity log)
```

| Table | Key columns | Notes |
|---|---|---|
| `organizations` | name, slug (unique), is_active | Owners are memberships, not a column |
| `organization_members` | organization_id, user_id (unique pair), role, is_active | At least one active owner must remain |
| `organization_invites` | email, role, token_hash, expires_at, accepted_at, revoked_at | Single use, 7 days; only the invited email can accept |
| `jobs` (added columns) | organization_id, status, required_skills, preferred_skills, min_experience_years, requirements_revision, created_by | Revision increases only when matching criteria change |
| `job_assignments` | job_id, user_id (unique pair) | Removing a row revokes a manager's access immediately |
| `share_consents` | user_id, job_id, organization_id, resume_id, snapshot, granted_at, ended_at, end_reason | `withdrawn` or `replaced` |
| `candidacies` | user_id, job_id (unique pair), organization_id, active_consent_id, status, status_changed_by/at, shortlisted_by/at | HR-controlled pipeline, separate from the candidate's own `applications` |
| `match_assessments` | candidacy_id (unique), consent_id, requirements_revision, ats_score/result, fit_score/result | Recomputed for a new snapshot; flagged out of date when the revision changes |
| `interview_sessions` | candidacy_id (unique), status, invited_by/at, disclosure_version/accepted_at, questions, answers, reviewed_by/at | Status `withdrawn` hides it after the candidate stops sharing |
| `interview_evaluations` | session_id (unique), status (`pending`/`ok`/`failed`), summary, findings, error, attempts | Findings cite question ids; no score or recommendation |

**The snapshot** is a copy of the resume JSON taken at share time, minus `photo`, `date_of_birth`, `nationality`, `marital_status`, `gender`, `references`, `declaration`, layout keys and hidden sections. HR only ever reads the snapshot, never the live resume.

## Matching

- **Job fit** (`job_fit.py`) reads only skills, experience, projects, certifications and licenses, education and summary — never the personal block. Each required and preferred skill is matched by whole-term search with a small alias table (k8s → Kubernetes). One- and two-letter skills (Go, R, C) match only the skills list. Experience years come from free-text role dates, counting overlapping roles once; unreadable dates are reported, not guessed. Score: required 60, preferred 20, experience 20, rescaled when the job doesn't define a criterion.
- **Employer ATS** (`matching.py`) runs the candidate ATS checker with the personal block emptied, and drops its contact-information and country-convention checks so personal details (and the stripped photo) can't move the score.
- Results are cached in `match_assessments`. A new snapshot is recomputed automatically; a requirements change leaves the old result flagged **out of date** until someone refreshes it.

## Interviews and Gemini

| Step | Sent to Gemini | Never sent |
|---|---|---|
| Questions (when the candidate starts) | job title, description, other requirements, skills, minimum experience | anything about the candidate |
| Feedback (when the candidate submits) | the same job context, the questions with their criteria, and the answers with the candidate's name, email, phone and profile links removed, plus any other email address, URL or phone-like number | the resume, the snapshot, the candidate's identity |

- `gemini.py` sends the API key in the `x-goog-api-key` header, never logs prompts or replies, and turns any network error, 429/5xx or unusable reply into 503/502 — never a partial result.
- Replies are validated: fewer than four usable questions is a failure. Findings must cite real question ids and use a fixed rating, and any other field (such as a "recommendation") is dropped.
- A failed question generation leaves the invitation open for the candidate to retry. A failed evaluation is stored as `failed` with a reason; owners and HR can retry it, or review the answers and mark the interview reviewed without AI feedback.
- Candidates must accept a versioned notice (`DISCLOSURE_VERSION` in `interviews.py`) before starting. They never see the evaluation or the criterion behind each question.
- Interview AI calls are rate-limited (10 per 5 minutes per IP) and don't count against the candidate's daily AI quota.

## Retention of recruiting data

Withdrawal hides everything immediately: the HR read filter requires an active consent, and the candidate's interview is marked `withdrawn`. The hidden content is then removed by `python -m app.jobs.purge_recruiting` (`services/retention.py`) once it is older than `RECRUITING_RETENTION_DAYS`:

- snapshots of consents that ended (withdrawn or replaced) — the row stays with an empty snapshot and `purged_at`;
- match results of candidacies withdrawn before the cutoff;
- questions, answers and AI feedback of interviews hidden by a withdrawal before the cutoff.

The default of `0` disables purging until the retention period is agreed. Each run writes a `retention.purged` audit event with counts. Database backups are outside its reach (see [deployment.md](deployment.md)).

# Security Architecture

| Threat | Control |
|---|---|
| Privilege escalation at sign-up | The registration schema has no `role` field; roles are set only by server code or a super admin |
| Credential stuffing / brute force | Per-IP rate limits on login, register and OTP; account lockout after 5 failures; bcrypt hashes |
| Weak passwords | Policy enforced on the server: 8+ characters, upper, lower and a digit, ≤ 72 bytes |
| Token theft via XSS | Access token in memory only; refresh token httpOnly + SameSite=Lax, path-scoped |
| Session persistence after compromise | `token_version` revocation on logout-all, password change or reset, role change, disable |
| Account enumeration | Identical responses from forgot-password and resend-OTP |
| OTP guessing | 6 digits, 5 attempts per code, 5-minute expiry, HMAC-hashed at rest, single use |
| OAuth CSRF / login injection | Signed state JWT plus a nonce cookie; only Google-verified emails accepted |
| Payment tampering | Amount set on the server; HMAC signature verification; webhook signature; idempotent, row-locked fulfilment |
| Accessing others' data | Every resume, application and payment query is filtered by the authenticated user ID |
| Cross-company access | Recruiting queries are scoped to the caller's organization membership (and a manager's assigned jobs) inside SQL; outsiders get 404; global admin roles grant nothing; tested for every recruiting endpoint |
| Access after consent is withdrawn | The HR read filter requires an active consent for the same job and organization; tested even when the records disagree |
| Personal data reaching the interview AI | Only job context, questions and redacted answers are sent; tested on the outgoing request |
| Automated hiring decisions | AI output can only move a candidate to *decision pending*; shortlisting, invitations and reviews are attributed human actions in the audit log |
| Bias from personal characteristics | Job fit and employer ATS never read the personal block; tested with candidates differing only in protected details |
| Agent misuse | Tools bound to the current user; no admin tools; argument validation |
| Unsafe uploads | 5 MB limit, type sniffing, page limit, in-memory parsing, nothing stored |
| Clickjacking / sniffing | `X-Frame-Options: DENY`, `nosniff`, referrer and permissions policies, HSTS on HTTPS |
| Information leakage | Generic 500 responses; API docs disabled in production |
| Insider actions | Audit log of admin actions, sign-ins, lockouts, password events and payments |

# Architectural Decisions

| # | Decision | Rationale | Trade-off |
|---|---|---|---|
| 1 | Deterministic ATS scoring | Consistent, explainable scores; works with a small LLM | Less nuanced than a human recruiter |
| 2 | Resume stored as one JSON document | One shape for templates, AI and ATS; easy versioning | No relational queries inside resume content |
| 3 | Client-side PDF via browser print | Pixel-exact match with the preview; selectable text; no server PDF engine | Premium gating is "soft" (a watermarked preview can be screenshotted) |
| 4 | Templates as data + 10 layout engines | 24 templates from little code; admins can recolour and reprice | New layouts need frontend code |
| 5 | Access token in memory + refresh cookie | Strong XSS posture with seamless reloads | Requires SPA and API on the same origin |
| 6 | Schema sync instead of migrations | Zero-step upgrades for additive changes | Renames and drops need manual SQL or Alembic |
| 7 | Self-hosted Ollama over HTTP | Data stays in your infrastructure; no per-token cost | Quality limited by model size; GPU cost; server must be private |
| 8 | In-process rate limiter | No extra infrastructure | Limits are per process; needs Redis to scale out |
| 9 | One-time Pro pass instead of subscriptions | Simple Razorpay Orders flow; no mandates | Manual renewal |
| 10 | Central success notifications in the API client | Consistent feedback for every write | Wording lives in one rule table that must be kept in sync |
| 11 | Organization membership as the only source of recruiting access | Clean tenant isolation; platform admins can't browse candidates | Admins need an invitation to help an organization |
| 12 | Consent stores a frozen snapshot | HR sees exactly what the candidate approved; later edits never leak | Candidates must re-share to update |
| 13 | Deterministic job fit, separate from ATS, with no AI ranking | Explainable, repeatable, no personal inputs | Literal skill matching misses synonyms outside the alias table |
| 14 | Gemini for interviews only, behind a versioned notice | Strong question and feedback quality without sending resumes | Answers leave your infrastructure; needs a key and legal sign-off |

## Known limitations and roadmap

- Move the rate limiter to Redis before scaling beyond one API process.
- Adopt Alembic for non-additive schema changes.
- Optional server-side PDF rendering to harden premium gating.
- A larger LLM (8B+) or hosted model for better tailoring and import accuracy.
- Razorpay Subscriptions for auto-renewing Pro.
- UI smoke tests in CI (the backend has a pytest suite against a disposable PostgreSQL; see [build.md](build.md)).
- Email notifications for interview invitations (today candidates see them in the app).
- Agree the recruiting retention period and the candidate notice wording (plan decisions 1 and 5).
