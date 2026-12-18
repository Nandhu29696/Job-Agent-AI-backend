# JobAgent AI — Engineering Docs

| Doc | Read it when you need to… |
|---|---|
| [Infrastructure](infrastructure.md) | understand the components, how they talk to each other, ports, data stores and external services |
| [Build](build.md) | set up a dev machine, run the app locally, and produce release artifacts |
| [Deployment](deployment.md) | ship to a server: environment config, Docker/VM setup, reverse proxy, release & rollback, operations |
| [Cloud](cloud.md) | choose a hosting option (VPS, AWS, GCP, Azure), size it, secure the LLM server, estimate cost |
| [Architecture](architecture.md) | understand the design, data model, key flows, AI use and security controls |
| [Recruiting spec](multi-tenant-recruiting-spec.md) / [plan](multi-tenant-recruiting-plan.md) | see why the multi-tenant recruiting features work the way they do, and the decisions behind them |

Word documents (for sharing and printing; kept outside this repository and not yet regenerated for the recruiting features):

| Document | Audience |
|---|---|
| `JobAgent-AI-Technical-Documentation.docx` | Infra, Build, Deployment and Cloud combined — engineers & DevOps |
| `JobAgent-AI-Architecture.docx` (source: [architecture.md](architecture.md)) | Engineers designing, reviewing or extending the system |
| `JobAgent-AI-User-Manual.docx` (source: [user-manual.md](user-manual.md), screenshots in `images/manual/`) | Job seekers, admins and super admins |

Quick facts:

- **Stack:** React 18 + Vite (SPA) · FastAPI on Uvicorn (Python 3.12) · PostgreSQL 16 (MySQL supported) · remote Ollama (`llama3.2`)
- **External services:** Gmail SMTP (OTP email), Google OAuth (sign-in), Razorpay (payments), Google Gemini (recruiting interviews, optional)
- **Default ports:** frontend dev `5173`, API `8000`, PostgreSQL `5432`, Ollama `11434`
- **Config:** everything comes from `backend/.env` — see [`backend/.env.example`](../.env.example)
