# Implementation Plan: Multi-Tenant Recruiting and AI Screening

**Spec:** [multi-tenant-recruiting-spec.md](multi-tenant-recruiting-spec.md)
**Created:** 2026-12-18
**Status:** Approved 2026-12-18 with the recommended decisions (section 9). All phases (0–6) complete (2026-12-18). Two decisions remain before go-live: the retention period (decision 1; purging is off until it is set) and approval of the candidate notice (decision 5).

## 1. Summary

The spec adds an employer side to a product that today serves only job seekers. The core of the work is a new **tenant boundary** (organizations and their members), a **candidate consent** layer that is the only path through which an employer sees candidate data, and a **recruiting pipeline** that HR controls. The Gemini L1 interview builds on top of these.

The plan delivers this in six phases. Each phase can ship on its own and is gated on authorization tests passing, because SC-001, SC-002 and SC-007 require a 100% denial rate for unauthorized access.

## 2. What exists today and what changes

| Area | Today (verified in code) | Change |
|---|---|---|
| Roles | Global `users.role`: `employee`, `admin`, `super_admin` ([user.py](../app/models/user.py)). `require_admin` admits both staff roles ([dependencies.py](../app/dependencies.py)). | Recruiting permissions come only from a new organization membership. Global roles grant no recruiting access (REQ-021). |
| Jobs | One global table. `company` is a free-text string. Only staff can create, edit or delete ([jobs.py](../app/routers/jobs.py)). | Jobs gain an optional organization link and structured requirements. Jobs without an organization stay as the existing job board. |
| Applications | The candidate's personal tracker: the candidate sets `status` freely and can delete the row ([applications.py](../app/routers/applications.py)). | **Left unchanged.** HR-controlled pipeline status goes in a new table, so a candidate can never edit or delete HR's records. |
| Resume parsing | Exists: PDF/DOCX/TXT parsed in memory (5 MB, 15 pages), then `parse_resume_text` (Ollama) builds structured `ResumeData`, which the candidate edits in the Resume Builder ([resumes.py](../app/routers/resumes.py), [file_text.py](../app/services/file_text.py)). The original file is not stored. | Reused as-is for REQ-006 and REQ-007. The only addition is "share this resume for this job". |
| ATS | Deterministic: `ats.analyze(data, text, job_description)` ([ats.py](../app/services/ats.py)). | Reused for the ATS result (REQ-010). |
| Job fit | `analyze_job_match` is an Ollama LLM call returning a score ([resume_ai.py](../app/services/resume_ai.py)). | **Not reused for HR.** It is non-deterministic and its reasoning can't be audited. A new deterministic job-fit service gives the requirement-by-requirement breakdown (REQ-010, REQ-020). |
| LLM | Ollama only ([llm.py](../app/services/llm.py)). No Gemini client. | A new Gemini client is used only for interviews. Ollama stays for the existing features. |
| Audit | `audit_logs` has no organization column ([system.py](../app/models/system.py)). | Add a nullable `organization_id` so each organization can see its own audit trail. |
| Email | `send_email(to, subject, text, html)` exists ([email.py](../app/services/email.py)). | Reused for member invitations and interview invitations. |
| Tests | No test suite in either repo. | A backend authorization test suite becomes a hard requirement (see Phase 0). |

### Schema migration caveat

Startup schema sync ([migrate.py](../app/db/migrate.py)) creates **new tables** in full, including their foreign keys and indexes. For **new columns on existing tables** it emits only the bare column; verified output: `ADD COLUMN organization_id INTEGER`, with no foreign key and no index.

This feature adds two columns to existing tables: `jobs.organization_id` and `audit_logs.organization_id`. Phase 0 therefore extends the sync to also create missing foreign keys and indexes for added columns. It stays additive and idempotent, consistent with how the sync works today. Everything else in this plan lives in new tables.

## 3. Key design decisions (recommended)

1. **Membership is the only source of recruiting permissions.** A new `organization_members` table holds the role (`owner`, `hr`, `manager`) and an active flag. HR staff and managers are ordinary user accounts; their global role stays `employee`. Existing `admin` accounts receive nothing automatically (spec assumption).
2. **A single authorization module.** A new `services/org_access.py` holds every recruiting access check: is the user a member of this organization, can they access this job, can they view this candidate. Every recruiting endpoint goes through it, and every query is filtered by the caller's organization (and, for managers, their assigned jobs) inside the query itself. A path parameter such as an organization ID is never trusted on its own. Records outside the caller's scope return 404, not 403, so their existence is not revealed.
3. **Consent stores a snapshot.** When a candidate shares a resume for a job, the system stores a frozen copy of that resume. HR sees exactly what the candidate approved, and later edits to the resume don't leak. To update what HR sees, the candidate shares again, which creates a new consent record. Withdrawing sets `withdrawn_at`, and from then on every HR read path refuses access.
4. **The recruiting pipeline is separate from the personal tracker.** A new `candidacies` table holds one row per (candidate, job), with an HR-controlled status. Sharing a resume creates the candidacy. The candidate's own `applications` row may still exist, but HR never reads or writes it.
5. **Job fit is deterministic and tied to a revision.** Jobs get structured requirements: required skills, preferred skills, minimum years of experience and free-text responsibilities. Job fit compares these against the snapshot's skills and experience and stores matched and missing items per requirement. Each result records the job's `requirements_revision`, so HR can tell when a result is out of date (spec edge case). Contact details, photo, date of birth, nationality and other personal fields are never inputs (REQ-020).
6. **AI never changes status.** Only HR actions move a candidacy through `shortlisted`, `interview_invited` and later HR decisions. Interview completion moves the status only to `interview_completed` and then `decision_pending`. No code path lets AI output set a rejection, shortlist or hire (REQ-017, SC-006). A test enforces this.
7. **Interviews are text-only, with questions generated up front.** At session start Gemini receives only the job title, requirements and responsibilities, and returns 5–8 questions. These are stored, then the candidate answers them one at a time. On completion Gemini evaluates the answers against the job criteria; each finding cites the question it is based on. Gemini never receives the candidate's name, contact details or resume (REQ-014 data minimization). Interview AI calls do **not** count against the candidate's daily free AI quota.
8. **When Gemini fails, nobody is marked as failed.** If question generation fails, the session stays `invited`. If evaluation fails, the session is `completed` with evaluation status `failed`, and HR can retry. Matching the current Ollama client's behavior, a failure returns 503 or 502 and never a partial result.

## 4. Data model (all new tables unless marked)

| Table | Key columns | Notes |
|---|---|---|
| `organizations` | id, name, slug (unique), created_by, is_active, created_at | Owner is a membership row, not a column. A super admin can deactivate an organization. |
| `organization_members` | org_id, user_id, role, is_active, invited_by, created_at | Unique on (org_id, user_id). |
| `organization_invites` | org_id, email, role, token_hash, expires_at, accepted_at, invited_by | Hashed token, like OTPs. Accepting requires being logged in with the invited email address. |
| `job_assignments` | job_id, user_id, assigned_by, created_at | Manager ↔ job. Removing a row revokes access immediately (edge case). |
| `jobs` *(existing)* | **+** organization_id (nullable, FK, index), required_skills (JSON), preferred_skills (JSON), min_experience_years, requirements_revision (int), status (`draft`, `published`, `closed`) | Rows with a null organization are the legacy job board and behave as today. The status column is added with a server default so existing rows stay valid. |
| `share_consents` | user_id, job_id, org_id, resume_id (SET NULL), snapshot (JSON), granted_at, withdrawn_at | One row per grant, so the history is preserved. At most one active row per (user, job). |
| `candidacies` | user_id, job_id, org_id, active_consent_id, status, status_changed_by, status_changed_at | Status values: `shared`, `shortlisted`, `interview_invited`, `interview_in_progress`, `interview_completed`, `decision_pending`, `withdrawn` (REQ-018). |
| `match_assessments` | candidacy_id, consent_id, requirements_revision, ats_result (JSON), fit_result (JSON), created_at | ATS and job fit are stored separately (REQ-010). |
| `interview_sessions` | candidacy_id, invited_by, invited_at, started_at, completed_at, status, questions (JSON), answers (JSON), model | One L1 session per candidacy. |
| `interview_evaluations` | session_id, status (`pending`, `ok`, `failed`), findings (JSON), summary, model, created_at, reviewed_by, reviewed_at | Reviewing is an explicit HR action and is audited (REQ-019). |
| `audit_logs` *(existing)* | **+** organization_id (nullable, FK, index) | New audit actions: `org.*`, `member.*`, `job.*`, `consent.granted` / `consent.withdrawn`, `candidacy.shortlisted`, `interview.invited`, `interview.reviewed`. |

## 5. API surface (new routers)

- `routers/orgs.py` → `/api/orgs`: create an organization (the caller becomes owner); list my organizations; members (invite, change role, deactivate); accept an invite; organization audit log (owner and HR).
- `routers/org_jobs.py` → `/api/orgs/{org_id}/jobs`: create, edit, publish, close; assign and unassign managers. Editing requirements increments `requirements_revision`.
- `routers/recruiting.py` → `/api/orgs/{org_id}/jobs/{job_id}/candidates`: list candidates who shared, with filters (does not reject, REQ-011); candidate detail (snapshot, ATS, job fit); recompute assessment; shortlist; invite to interview; view interview and evaluation; retry evaluation; mark evaluation reviewed.
- `routers/sharing.py` → `/api/sharing`: candidate side. Share a resume for a job, list my shares, withdraw.
- `routers/interviews.py` → `/api/interviews`: candidate side. My invitations, start, answer, finish. The candidate sees questions and their own answers, never the evaluation.
- `services/gemini.py`: an httpx client like `llm.py`, configured with `GEMINI_API_KEY`, `GEMINI_MODEL` and `GEMINI_TIMEOUT_SECONDS`. If no key is set, the interview feature reports itself as disabled, the same pattern as `razorpay_enabled` and `smtp_enabled`.
- `/api/users/me` gains a `memberships` list, so the frontend can show employer navigation.
- The existing staff job CRUD in `jobs.py` is restricted to jobs with no organization. The public job list shows published organization jobs alongside legacy jobs.

## 6. Frontend

- **Employer area** under `/org/:orgId/...`, with a new guard `RequireMembership(roles)` modelled on `RequireRole` in [App.jsx](https://github.com/Nandhu29696/Job-Agent-AI-Frontend/blob/master/src/App.jsx):
  - organization setup
  - members and invitations
  - job list and editor (including structured requirements and manager assignment)
  - candidate pipeline per job (filters; ATS and job fit in **separate panels**, SC-004)
  - candidate detail
  - interview review
- **Candidate side:**
  - A "Share my profile" button on [JobDetailPage.jsx](https://github.com/Nandhu29696/Job-Agent-AI-Frontend/blob/master/src/pages/JobDetailPage.jsx) for organization jobs: choose a resume, preview what will be shared, then confirm.
  - A "My shares" page with a withdraw action.
  - An "Interviews" page for taking the text interview.
- Endpoint groups are added to [client.js](https://github.com/Nandhu29696/Job-Agent-AI-Frontend/blob/master/src/api/client.js), following the existing pattern.
- Frontend guards are for usability only. Every rule is enforced by the backend.

## 7. Phases

Each phase ends with `python -m compileall -q app`, `python -c "import app.main"`, the backend tests, `npm run lint` and `npm run build`.

**Phase 0 — Groundwork**
- Add a backend test harness: pytest, httpx `AsyncClient`, and a disposable PostgreSQL database (docker-compose already provides Postgres 16). Fixtures create users, organizations and memberships, and issue tokens.
- Extend `migrate.py` to create missing foreign keys and indexes for added columns. Test it against a copy of an existing schema.
- Add the Gemini settings and an `enabled` flag (the client is not called yet).
- *Exit:* the harness runs, and the migration test shows that `jobs.organization_id` is added with its foreign key and index.

**Phase 1 — Organizations and membership (US1, REQ-001–004, REQ-021)**
- Organizations, members and invites; `org_access.py`; organization audit; `memberships` on `/me`; frontend organization setup and members pages.
- *Exit tests:* the spec's two-organization isolation test. A user from organization B gets 404 on every endpoint of organization A. A global `admin` with no membership is denied. A deactivated member is denied.
- *Implemented (2026-12-18), with two changes from the design above:*
  - The frontend gets memberships from `GET /api/orgs` rather than a `memberships` field on `/api/users/me`. That keeps the user payload, which login and refresh also return, unchanged.
  - Membership checks happen inside the organization pages (on a 404 or 403 they show an explanation) rather than in a route-level `RequireMembership` guard. Membership is per organization, so a route guard couldn't decide without loading the organization anyway.
  - Other details: invitation tokens are sent in request bodies, never in API URLs. A member can't change their own membership. An organization always keeps at least one active owner. Invitations are rate-limited (20 per 5 minutes per IP).

**Phase 2 — Organization jobs (REQ-005)**
- Job columns, the organization job router, manager assignment, staff CRUD restricted to legacy jobs, published organization jobs on the public board.
- *Exit tests:* a manager sees only assigned jobs (SC-007), unassigning revokes access, closing a job hides it from the board, staff cannot edit organization jobs.
- *Implemented (2026-12-18):*
  - Every job lookup outside the organization goes through `services/job_visibility.py`: the public board, job detail, saving to applications, the agent tools, cover letter, match score, tailoring, and the dashboard and admin counts. A job is public only if it is listed, published, and either a legacy job or owned by an active organization.
  - A candidate can still open a job they already saved after it closes.
  - **Behavior change:** an unlisted legacy job used to be readable by anyone who had its ID. It is now readable only by staff and by people who saved it.
  - Publishing requires a description and at least one required skill. A published job can't have all its required skills removed.
  - `requirements_revision` increases only when required skills, preferred skills, minimum experience or other requirements actually change.
  - Renaming an organization updates the company name on its jobs.
  - Organization jobs can't be deleted, only closed, so candidate history is kept.

**Phase 3 — Sharing consent (US2, REQ-006–009)**
- Share flow with snapshot, withdraw, candidacy creation, candidate pages.
- *Exit tests:* before consent HR gets 404; after consent HR sees the snapshot; after withdrawal every HR read path gets 404 (SC-002); sharing to organization A exposes nothing to organization B; resume edits after sharing don't change the snapshot.
- *Implemented (2026-12-18):*
  - Consent is stored in `share_consents` with `ended_at` and `end_reason` (`withdrawn` or `replaced`) instead of a single `withdrawn_at`, so sharing again keeps a history of every consent. `candidacies.active_consent_id` points to the current one.
  - The snapshot leaves out the photo, date of birth, nationality, marital status, gender, references, the declaration, layout settings and any section the candidate hid. The share preview lists what is left out, and HR sees exactly the previewed snapshot.
  - Only published jobs of active organizations accept shares; legacy job-board listings do not. A resume with almost no content can't be shared.
  - Sharing again replaces the snapshot but keeps the same candidacy, so its pipeline status survives. Sharing after withdrawing restarts at `shared`.
  - Sharing also adds the job to the candidate's Applications board if it isn't there yet.
  - HR reads go through one filter, `visible_candidacies_query` in `services/org_access.py`: the consent must be active, for the same job and organization, and the candidacy not withdrawn. A test sets inconsistent records directly in the database to prove the filter does not rely on the write paths.
  - Closing a job keeps its existing candidates reviewable.
  - Consent events appear in the organization's activity log as "A candidate", without the candidate's email.

**Phase 4 — Matching and shortlisting (US3, US4 shortlisting, REQ-010–012, REQ-020)**
- Deterministic job-fit service; assessments stored with their revision; filters; shortlist action attributed to the HR user and audited; out-of-date-result indicator.
- *Exit tests:* the fit breakdown lists matched and missing items; a requirements edit marks old results out of date; filters never change status; a manager cannot shortlist (spec: HR decides); fit is unchanged when only personal fields differ.
- *Implemented (2026-12-18):*
  - **Job fit** (`services/job_fit.py`) reads only skills, experience, projects, certifications and licenses, education and the summary. Each required and preferred skill is listed as matched or missing, with the resume sections that show it. A small alias table covers common spellings such as k8s and Kubernetes. One- and two-letter skills such as Go, R and C match only the skills list, never free text.
  - **Experience** is calculated from free-text role dates, counting overlapping roles once. Roles whose dates can't be read are reported rather than guessed, and unknown experience never counts as meeting a minimum.
  - **Score:** required skills 60, preferred skills 20, experience 20. Criteria the job doesn't define are left out and the rest rescaled. A job with no criteria has no fit score.
  - **ATS for employers** (`services/matching.py`) reuses the candidate ATS checker with the personal block emptied, and drops its contact-information and country-convention checks. Those checks reward personal details, and would penalise candidates for the photo the snapshot deliberately removes. A test shows two candidates who differ only in personal details, including protected ones, get identical ATS and fit results.
  - **Storage:** one `match_assessments` row per candidacy. It is computed on first view and again automatically when the candidate shares a new snapshot. When the job's requirements change, the old result is kept and flagged as out of date until someone chooses "Update results" (`POST .../assessments/refresh`).
  - **Filters** (skills that must be shown, minimum fit, meets minimum experience, stage) and sorting narrow the list only. The response reports the unfiltered total, and a test confirms no status changes.
  - **Shortlisting** is owner/HR only (managers get 403). New `candidacies.shortlisted_by` and `shortlisted_at` columns keep the decision after the status moves on. The audit entry records the fit and ATS scores the reviewer saw and whether that result was out of date. A shortlist can be undone until an interview invitation is sent.

**Phase 5 — L1 interviews (US4 invite, US5, REQ-013–017)**
- Gemini client; invite (only when the candidacy is `shortlisted`); candidate session flow; evaluation; HR review; retry evaluation.
- *Exit tests:* no session can be started without an invite; the Gemini prompt contains no candidate name, email or phone (assert on the outgoing payload with a mocked client); a Gemini failure leaves status unchanged and can be retried; no AI-driven code path writes a status other than `interview_completed` or `decision_pending` (SC-006); an unassigned manager gets 404 on interview data.
- *Implemented (2026-12-18):*
  - **Gemini client** (`services/gemini.py`): a structured-output `generateContent` call. The API key goes in the `x-goog-api-key` header, never the URL. Prompts and replies are never logged. Any network error, 429/5xx or unusable reply raises 503 or 502 and never returns a partial result.
  - **Questions:** six questions, generated when the candidate starts, from the job's title, description, requirements, skills and minimum experience only. Fewer than four usable questions counts as a failure. A failure leaves the invitation open; the candidate can retry and is not marked as failed.
  - **Evaluation:** runs when the candidate submits. Gemini receives the job context, the questions and the answers. Before sending, the candidate's name, email, phone and profile links are removed from the answers, along with any other email address, URL or phone-like number. Single name parts are removed only when capitalised as in the name, so "I will" survives.
  - **Findings** must cite real question ids and use a fixed rating (strong, adequate, limited, no_evidence). Anything else the model returns, such as a "recommendation", is dropped. There is no overall score or recommendation.
  - **Status changes:** only HR invites, and only for a shortlisted candidate. Only the candidate starts and submits. After an AI call, the only status change is interview_completed → decision_pending, when feedback is ready. A static test enforces this. HR can also move a candidate to decision_pending by marking the interview reviewed, which works even when AI feedback failed.
  - **Failed evaluations** are recorded with a reason and can be retried by owners and HR. An evaluation stuck in pending can be retried after twice the Gemini timeout.
  - **Who sees what:** candidates never see the evaluation or the criterion behind each question. Assigned managers can read interviews but cannot invite, cancel, retry or mark reviewed.
  - **Withdrawal** hides the interview (status `withdrawn`). A later re-share starts with no interview, and a new invitation reuses the row with nothing kept from before.
  - **Audit:** `interview.invited`, `.cancelled`, `.started`, `.completed`, `.evaluation_retried` and `.reviewed`. Candidate actions are masked in the organization log.
  - **Limits:** interview AI calls are rate-limited to 10 per 5 minutes per IP and don't count against the candidate's daily AI quota. Interviews can't be sent until `GEMINI_API_KEY` and `GEMINI_MODEL` are set.

**Phase 6 — Retention and documentation**
- Implement the retention policy once it is decided (a scheduled purge of snapshots, answers and evaluations); update `docs/architecture.md`, `infrastructure.md` and `user-manual.md`.
- *Implemented (2026-12-18):*
  - **Purge job.** Since the period itself is still open, it is built ahead of the decision as a setting, `RECRUITING_RETENTION_DAYS`. The default of 0 purges nothing. `python -m app.jobs.purge_recruiting` (with `--dry-run` and `--days`) is meant to run daily, and `services/retention.py` does the work.
  - **What it purges**, once older than the period:
    - the snapshots of consents that ended (withdrawn or replaced), emptied with `share_consents.purged_at` set;
    - the match results of candidacies withdrawn before the cutoff;
    - the questions, answers and AI feedback of interviews hidden by a withdrawal before the cutoff, cleared to SQL NULL with `interview_sessions.purged_at` set.
  - Nothing a hiring team can still see is touched. Consent and pipeline rows stay as the record. Each run writes a `retention.purged` audit event, and repeated runs purge nothing new. A purged candidate can share again, and a re-invitation clears the purge marker.
  - **MySQL fix from Phase 4.** The result cache's upsert was PostgreSQL-only, although `DB_TYPE` allows MySQL and MariaDB. It is now built per dialect (`ON CONFLICT` or `ON DUPLICATE KEY UPDATE`), and a test compiles both. The test suite itself still runs only on PostgreSQL.
  - **Docs:** `architecture.md` has a Multi-tenant Recruiting chapter; `infrastructure.md`, `deployment.md` (settings, purge job, backups, Gemini notice) and `README.md` are updated; `user-manual.md` has sections on sharing a profile, interviews, a Hiring Team Guide and Admin → Organizations. The `.docx` versions were not regenerated.

## 8. Risks and constraints

- **Rate limiting is in-process** ([rate_limit.py](../app/core/rate_limit.py)). Interview endpoints need their own limiter, and the single-worker constraint still applies.
- **Gemini latency.** Evaluating a full interview may take longer than a typical proxy timeout. Keep `GEMINI_TIMEOUT_SECONDS` below the proxy timeout, or run evaluation as a background task and have the client poll the evaluation status. Generating questions at session start keeps calls during the interview itself to a minimum.
- **Cross-tenant leaks through existing endpoints.** `GET /api/jobs/{id}` and the agent tool `get_job_details` ([ai_agent.py](../app/services/ai_agent.py)) return any job by ID, including inactive ones; `search_jobs` already filters to active jobs. All three must be limited to published jobs so that drafts and closed organization jobs don't leak. Phase 2 tests cover this.
- **Personal data sent to a third party.** Interview answers are sent to Google. This needs the organization's (and the platform's) approval and a disclosure the candidate sees before starting.
- **Wrong person accepting an invitation.** Bind the invite token to the invited email address, require a verified login, make tokens single-use, and expire them after 7 days.

## 9. Decisions (accepted 2026-12-18)

1. **Withdrawal and retention.** Withdrawing consent hides everything derived from the candidate (snapshot, assessments, interview answers, evaluations) from HR immediately. Records are kept, hidden, for the retention period and then purged. *Still open:* the retention period itself, which Phase 6 needs. Until it is set, nothing is purged.
2. **Interviews are text-only** in the first release.
3. **Super admins have no implicit access to recruiting data.** They manage organizations (list, deactivate) but cannot read candidate data.
4. **Existing `admin` accounts** keep managing the legacy job board (jobs with no organization). They get organization access only when invited.
5. **Gemini processing.** Candidate interview answers may be sent to Gemini, under the data-minimization rule in section 3. Candidates see a disclosure and must accept it before starting an interview. **Draft wording (2026-12-18, version `2026-12-18`, awaiting approval)**, shown before the candidate starts. The candidate must tick "I have read this notice and agree that my answers are processed as described."
   - This is a written interview for {job} at {company}. You will answer {n} questions about the role, one at a time. You can edit your answers until you submit.
   - The questions are written by Google Gemini, an AI service, using only the job's description and requirements. Nothing about you is sent to create them.
   - When you submit, your answers are sent to Google Gemini, which writes feedback on how they relate to the job's requirements. Your resume is not sent, and we remove your name, email address, phone number and profile links from your answers first. Please don't include other personal details, such as your age, health, family, religion or nationality.
   - Google processes your answers to provide this service.
   - The hiring team at {company} can see the questions, your answers and the AI feedback. You will not see the feedback.
   - The AI does not make decisions. It cannot shortlist, reject or hire you; people on the hiring team decide what happens next.
   - If the AI service has a problem, you are not marked as failed. You can try again, or the hiring team will follow up.
   - You can stop sharing your profile at any time from Shared profiles. The hiring team then loses access to your answers and the feedback.

   The text lives in `DISCLOSURE_POINTS` in `backend/app/services/interviews.py`. Any change must also change `DISCLOSURE_VERSION`, because candidates accept a specific version. *Still open:* review by whoever owns privacy and legal. In particular, the statement about Google's processing should match the Gemini API terms you sign up under, and may need a link to your privacy policy.
6. **Organization creation is self-service** for any verified user, per the spec's assumption. A super admin can deactivate an organization.
