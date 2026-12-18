# Feature Specification: Multi-Tenant Recruiting and AI Screening

**Created:** 2026-12-18  
**Status:** Draft  
**Input:** User description of organization-based recruiting, resume parsing and matching, HR shortlisting, and Gemini-powered L1 interviews.

## Scope Baseline

- **Discovery method:** User description and answers to clarification questions, cross-checked against the current application models and architecture documentation.
- **Items discovered:** Five user journeys are in scope: organization setup, job management, candidate intake and consent, matching and shortlisting, and AI-assisted L1 interviewing.
- **Items in scope:** All five journeys.
- **Current baseline:** The application has global `employee`, `admin`, and `super_admin` roles. `employee` is the job-seeker/candidate role. Jobs, applications, and resumes exist, but the current model has no organization or tenant boundary. See [user.py](../app/models/user.py), [job.py](../app/models/job.py), [application.py](../app/models/application.py), and [resume.py](../app/models/resume.py).

## Scope

### In scope

- Separate company workspaces with HR and manager membership.
- HR-managed job postings and manager access limited to assigned jobs and candidates.
- Candidate resume parsing, structured profile and skill review, and persistent parsed resume data.
- Candidate opt-in to share their profile for a specific job, with the ability to withdraw consent.
- Explainable job-fit and ATS results to help HR review and shortlist candidates.
- HR-initiated invitations to a Gemini-powered, job-specific L1 AI interview.
- Human review of interview responses and AI feedback.
- Candidate workflow status and auditable actions.

### Out of scope

- Automated hiring, rejection, or final candidate ranking without human review.
- Later interview rounds, offer management, payroll, or employee onboarding.
- Calendar integrations and automated interview scheduling.
- Storing the original uploaded resume file by default; this specification covers storing parsed, structured resume information.

## User Scenarios & Testing

### User Story 1 — Create and manage a company workspace (Priority: P1)

A company representative creates a workspace and invites HR and managers so recruiting data and processes are separated from other companies.

**Why this priority:** Tenant boundaries and membership permissions are prerequisites for safely operating multiple organizations.

**Independent Test:** Create two company workspaces, invite users to each, and verify that each user sees only their own workspace and permitted functions.

**Acceptance Scenarios:**

1. **Given** a person creates a company workspace, **When** setup succeeds, **Then** that person becomes the initial workspace owner.
2. **Given** an owner or authorized HR member, **When** they invite a user as HR or manager, **Then** the invited user receives only the permissions for that workspace role.
3. **Given** a manager assigned to specific jobs, **When** they open recruiting information, **Then** they can access only those jobs and their candidates.
4. **Given** a user from another company, **When** they attempt to view or change workspace data, **Then** access is denied.

### User Story 2 — Upload and share a resume (Priority: P1)

A candidate uploads a resume, reviews the parsed profile and skills, and opts in to share that information for a particular job.

**Why this priority:** HR must have candidate-approved information before matching or reviewing candidates.

**Independent Test:** Upload a supported resume, correct parsed fields, opt in to one job, and verify that the employer can see the approved information only for that job.

**Acceptance Scenarios:**

1. **Given** a candidate uploads a supported resume, **When** parsing completes, **Then** the candidate can review and edit the extracted profile and skills before sharing.
2. **Given** a candidate has not opted in to a job, **When** HR searches candidates for that job, **Then** the candidate's profile is not exposed to that company for that job.
3. **Given** a candidate opts in to a specific job, **When** authorized HR or assigned managers review that job, **Then** they can see the candidate-approved profile and resume information.
4. **Given** a candidate withdraws sharing consent, **When** the withdrawal takes effect, **Then** the employer can no longer access the candidate's resume/profile through that sharing permission.

### User Story 3 — Create a job and review candidate matches (Priority: P1)

HR defines a job's role, responsibilities, skills, and experience requirements, then reviews candidates who chose to share their information.

**Why this priority:** Job-specific requirements make candidate matching useful and give HR a basis for a human shortlisting decision.

**Independent Test:** Create a job with required skills, share candidate profiles with it, and verify that HR can filter and review match explanations.

**Acceptance Scenarios:**

1. **Given** an authorized HR member, **When** they publish a job with its requirements, **Then** the job belongs to that company's workspace.
2. **Given** candidates have opted in to that job, **When** HR views candidates, **Then** ATS results and job-fit results are shown separately.
3. **Given** a candidate receives a job-fit result, **When** HR reviews it, **Then** the result includes a breakdown of matching and missing job requirements or skills.
4. **Given** a candidate does not match a selected filter, **When** HR applies that filter, **Then** the candidate is excluded from that filtered view without an automatic rejection.

### User Story 4 — Shortlist and invite a candidate to an L1 interview (Priority: P1)

HR reviews candidate evidence, makes the shortlisting decision, and chooses when to invite a shortlisted candidate to an L1 AI interview.

**Why this priority:** Shortlisting and invitations must remain explicit HR decisions rather than automated outcomes.

**Independent Test:** Have HR shortlist one candidate, invite them to an interview, and verify the candidate receives the invitation and the action is recorded.

**Acceptance Scenarios:**

1. **Given** HR is reviewing a candidate, **When** HR shortlists the candidate, **Then** the candidate's status changes and the action is attributed to the HR user.
2. **Given** a candidate is shortlisted, **When** HR sends an interview invitation, **Then** the candidate is invited to the L1 interview for that specific job.
3. **Given** a candidate is not shortlisted, **When** no HR invitation has been sent, **Then** the system does not automatically start an interview.

### User Story 5 — Complete and review an AI L1 interview (Priority: P2)

A candidate completes an interview based on the job role and requirements. HR and authorized managers review the responses and AI feedback before deciding next steps.

**Why this priority:** The interview adds structured evidence after HR has reviewed and shortlisted candidates.

**Independent Test:** Complete an invited candidate's interview and verify that authorized reviewers can inspect the job-related questions, responses, and evaluation.

**Acceptance Scenarios:**

1. **Given** an invited candidate opens the interview, **When** the interview begins, **Then** the questions relate to the job role, its requirements, and relevant skills.
2. **Given** an interview is complete, **When** authorized HR or assigned managers review it, **Then** they can see the candidate's responses and AI feedback with supporting explanations.
3. **Given** AI feedback is available, **When** HR reviews the candidate, **Then** the AI has not made or applied a final hiring or rejection decision.
4. **Given** a reviewer is not authorized for the job's company or assignment, **When** they attempt to view interview information, **Then** access is denied.

### Edge Cases

- Resume parsing fails, returns incomplete fields, or extracts incorrect skills; the candidate can correct data and does not have to share it.
- A candidate withdraws consent after applying or after an interview invitation; new access through the sharing permission is blocked, and existing records follow the approved retention policy.
- A job closes or its requirements change after candidates have opted in; HR can distinguish current from outdated match results.
- A manager's job assignment is removed; access to that job's candidates and interviews is revoked.
- An invited candidate does not start or complete the interview; the status remains visible to HR without creating an AI evaluation.
- The Gemini service is unavailable or returns an unusable response; the candidate is not marked as failed and HR can retry or follow up manually.
- A candidate has multiple resumes or shares with multiple companies; consent and access remain scoped to the selected job and organization.
- Candidate data contains personal or protected characteristics unrelated to job requirements; those characteristics are not used in matching or interview evaluation.

## Requirements

### Functional Requirements

- **REQ-001:** The system MUST allow a company representative to create a company workspace and establish an initial workspace owner.
- **REQ-002:** The system MUST allow an authorized workspace owner or HR member to invite, assign, and remove HR and manager members within that workspace.
- **REQ-003:** The system MUST restrict managers to jobs and candidate/interview records explicitly assigned to them.
- **REQ-004:** The system MUST isolate each company's jobs, memberships, candidate activity, and interview information from other companies unless candidate consent explicitly grants access for a specific job.
- **REQ-005:** The system MUST allow authorized HR members to create, edit, publish, close, and define requirements for jobs in their workspace.
- **REQ-006:** The system MUST allow candidates to upload a resume and persist its parsed, structured profile and skill information for later review and use.
- **REQ-007:** The system MUST allow candidates to review and edit parsed resume information before sharing it with an employer.
- **REQ-008:** The system MUST record candidate consent for sharing resume/profile information with a specific job and MUST allow the candidate to withdraw that consent.
- **REQ-009:** The system MUST prevent a company from viewing a candidate's shared resume/profile for a job before the candidate opts in, and MUST stop access through that consent after it is withdrawn.
- **REQ-010:** The system MUST provide an ATS result and a job-fit result as distinct outputs and MUST show HR the relevant reasons and job criteria behind a job-fit result.
- **REQ-011:** The system MUST allow HR to filter and review opted-in candidates using job-related skills and requirements without automatically rejecting candidates.
- **REQ-012:** The system MUST require an HR member to make the shortlisting decision and MUST record who made that decision and when.
- **REQ-013:** The system MUST allow HR to invite a shortlisted candidate to an L1 interview for the relevant job.
- **REQ-014:** The system MUST use the configured Gemini AI service to conduct the L1 interview using job-role and job-requirement context, while limiting the information sent to what is needed for the interview.
- **REQ-015:** The system MUST provide job-related interview questions and an evaluation that explains its findings using the candidate's interview responses and the job's criteria.
- **REQ-016:** The system MUST allow authorized HR and assigned managers to review interview questions, candidate responses, and AI feedback.
- **REQ-017:** The system MUST NOT let AI output automatically shortlist, reject, or make a final hiring decision about a candidate.
- **REQ-018:** The system MUST track candidate progress through job-related statuses, including shared, shortlisted, interview invited, interview in progress, interview completed, and decision pending.
- **REQ-019:** The system MUST record auditable events for membership changes, candidate consent and withdrawal, job changes, shortlisting, interview invitations, and interview reviews.
- **REQ-020:** The system MUST NOT use protected or irrelevant personal characteristics as job-match criteria or as a basis for interview evaluation.
- **REQ-021:** The system MUST preserve the existing platform-level super-admin function while ensuring that a global admin role alone does not grant access to every company's recruiting data.

### Key Entities

- **Organization:** A company's isolated workspace and recruiting boundary.
- **Membership:** A user's relationship to an organization, including role and active status.
- **Candidate:** A job-seeker account and its candidate-controlled profile.
- **Resume:** Parsed, structured resume content and candidate-approved skills.
- **Job:** An organization's role posting and its requirements.
- **Sharing Consent:** A candidate's permission to share specified profile/resume information for a specific job, including consent and withdrawal timestamps.
- **Application:** A candidate's participation in a particular job and its workflow status.
- **Match Assessment:** Distinct ATS and job-fit results, with criteria and explanations.
- **Interview Invitation:** HR-initiated invitation for a shortlisted candidate to complete the L1 interview.
- **Interview Session:** Interview questions and candidate responses for a specific job.
- **Interview Evaluation:** AI-generated, job-related feedback available for human review.
- **Audit Event:** A record of a significant user, access, or workflow action.

## Success Criteria

Targets below are proposed acceptance goals and should be confirmed before implementation.

### Measurable Outcomes

- **SC-001:** 100% of tested attempts by unauthorized users to access another organization's recruiting data are denied.
- **SC-002:** 100% of tested employer access to a candidate's job-specific profile occurs only after that candidate has opted in.
- **SC-003:** In usability testing, at least 90% of candidates can upload, review, and share a parsed resume for a selected job without assistance.
- **SC-004:** In usability testing, at least 90% of HR users can identify a candidate's ATS result, job-fit result, and the reasons for the job-fit result without assistance.
- **SC-005:** 100% of tested L1 interviews are initiated only after an HR invitation and contain job-related questions, candidate responses, and reviewable AI feedback.
- **SC-006:** 100% of tested shortlist and final hiring decisions remain under human control; AI output alone never changes a candidate to a rejected or hired state.
- **SC-007:** 100% of tested manager views are limited to jobs and candidate/interview records assigned to that manager.

## Assumptions

- Company self-service setup is in scope; the initial company representative becomes the workspace owner.
- HR can invite both HR and manager members. Managers are limited to assigned jobs and candidates.
- Candidate sharing is opt-in per job, not blanket access to a shared resume pool.
- The candidate's existing `employee` account remains the candidate/job-seeker identity.
- Existing `super_admin` remains a platform-level role. Existing `admin` accounts require explicit mapping to an organization role and must not automatically gain tenant-wide access.
- Parsed structured resume data is stored; the original uploaded file is not retained by default.
- HR reviews and decides whom to shortlist and invite. Gemini provides L1 interview questions and feedback, not final hiring decisions.
- The first interview experience is text-based, consistent with the existing AI-agent interaction model.

## Decisions Needed

- **[NEEDS CLARIFICATION: What retention and deletion period should apply to parsed resumes, candidate-sharing records, interview responses, and AI evaluations?]**
- **[NEEDS CLARIFICATION: Should L1 interviews be text-only for the first release, or must voice/video interviewing be supported?]**

