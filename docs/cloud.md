# Cloud

## 1. What has to be hosted

| Workload | Characteristics | Needs |
|---|---|---|
| Web (SPA) | Static files | CDN or nginx |
| API | Stateless Python; long AI requests (≤ 120 s) | 1–2 vCPU, 1–2 GB RAM to start; proxy timeout ≥ 130 s |
| Database | PostgreSQL 16, small dataset (resume JSON, photos ~30 KB each) | Managed DB with backups; 1–2 vCPU, 10–20 GB storage to start |
| LLM | Ollama + `llama3.2` (3B, ~2 GB) | GPU strongly recommended; CPU-only works but is slow (5–30 s per call) |

External SaaS (already used, nothing to host): Razorpay, Google OAuth, Gmail SMTP.

> **Data residency:** payments are in INR via Razorpay. Hosting in India (`ap-south-1` Mumbai, GCP `asia-south1`, Azure Central India) gives users lower latency and simplifies Indian data-protection (DPDP Act) compliance.

## 2. Hosting options

### Option 1 — Single VPS (cheapest, fine for launch)

One VM (DigitalOcean, Hetzner, AWS Lightsail, Hostinger, E2E Networks) runs Docker Compose: nginx + API + PostgreSQL. The Ollama server stays on its own GPU/VPS box, connected over a private network or WireGuard.

- **Size:** 2 vCPU / 4 GB RAM / 80 GB SSD
- **Pros:** simple, cheap, matches [deployment.md Option A](deployment.md#3-option-a--single-server-with-docker-compose-recommended-start)
- **Cons:** single point of failure; you own backups and OS patching
- **Move on when:** you need high availability or more than one API instance

### Option 2 — AWS

| Component | Service |
|---|---|
| SPA | S3 + CloudFront (route `/api/*` to the ALB as a second origin, so everything stays same-origin) |
| API | ECS Fargate (1 task, 0.5–1 vCPU / 1–2 GB) behind an Application Load Balancer, **idle timeout 180 s** |
| Database | RDS PostgreSQL 16 (`db.t4g.micro`/`small`, Multi-AZ when revenue justifies it), automated backups |
| LLM | EC2 `g4dn.xlarge` (T4 GPU) in a private subnet running Ollama; or CPU `c7i.xlarge` if latency is acceptable |
| Secrets | Secrets Manager / SSM Parameter Store → injected as task env vars |
| TLS / DNS | ACM certificates, Route 53 |
| Logs / alerts | CloudWatch Logs, CloudWatch alarm on ALB 5xx and the `/health` target |

### Option 3 — Google Cloud

| Component | Service |
|---|---|
| SPA + API | Cloud Run for the API (min instances = 1, request timeout 300 s, max instances = 1 until the rate limiter moves to Redis) behind an HTTPS Load Balancer with a Cloud Storage/CDN backend for `dist/` |
| Database | Cloud SQL for PostgreSQL 16, private IP |
| LLM | Compute Engine VM with an L4/T4 GPU running Ollama, same VPC |
| Secrets | Secret Manager |

### Option 4 — Azure

| Component | Service |
|---|---|
| SPA | Static Web Apps or Storage + Front Door |
| API | Container Apps (min replicas 1) |
| Database | Azure Database for PostgreSQL – Flexible Server |
| LLM | NC-series GPU VM in the same VNet |
| Secrets | Key Vault |

### Choosing

| If you… | Choose |
|---|---|
| are launching and want the lowest cost and effort | **Option 1** |
| need managed DB, HA and autoscaling later | **AWS** (most common; Mumbai region) |
| want the least container ops | **GCP Cloud Run** |
| are already on Microsoft tooling | **Azure** |

## 3. Network layout

```
Internet ──HTTPS──▶ CDN / Load balancer ──▶ API (private subnet)
                                               │
                         ┌─────────────────────┼─────────────────────┐
                         ▼                     ▼                     ▼
                 PostgreSQL (private)   Ollama GPU VM (private)   NAT egress ──▶ Razorpay / Google / SMTP
```

- Only the CDN/load balancer is public.
- The DB and Ollama accept traffic **only from the API's security group or subnet**.
- The API needs outbound internet for Razorpay, Google OAuth and SMTP.
- Razorpay webhooks arrive at the public `/api/payments/webhook` path through the load balancer.

## 4. Scaling path

1. **Today:** 1 API instance, 1 worker. That is enough for hundreds of concurrent users, because AI latency, not the API, is the bottleneck.
2. **More AI throughput:** a bigger GPU, `OLLAMA_NUM_PARALLEL` on the Ollama server, or several Ollama servers behind an internal load balancer. A larger model (for example `llama3.1:8b`) noticeably improves resume tailoring and import quality.
3. **More API instances:** first move `app/core/rate_limit.py` storage to Redis (ElastiCache / Memorystore / Azure Cache). Then scale replicas or workers freely; sessions are already stateless.
4. **Database:** vertical scaling first; add a read replica for admin stats only if needed.

## 5. Securing the Ollama server

> ⚠️ **Current state:** `OLLAMA_BASE_URL` points to a **public IP over plain HTTP** (`http://<public-ip>:11434`). Ollama has **no authentication**, so anyone who finds the port can use your GPU or model, and prompts containing users' resume data cross the internet unencrypted. Fix this before launch.

Pick one, in order of preference:

1. **Private network:** put the Ollama VM in the same VPC/VNet as the API. Firewall port 11434 to the API's security group only, and set `OLLAMA_BASE_URL=http://10.x.x.x:11434`.
2. **WireGuard / Tailscale tunnel:** when the Ollama box lives elsewhere (another provider or on-prem). Bind Ollama to the tunnel interface and point `OLLAMA_BASE_URL` at the tunnel IP.
3. **Authenticated reverse proxy:** nginx/Caddy in front of Ollama with TLS and an allow-list of the API's egress IP, plus a firewall rule closing raw port 11434.

In all cases: set `OLLAMA_HOST=0.0.0.0` **only** together with a firewall, and keep the Ollama version patched.

## 6. Cost guide (indicative, monthly, USD)

| Setup | Components | Approx. cost |
|---|---|---|
| Launch (Option 1) | 2 vCPU VPS + small GPU or CPU box for Ollama | $25–60 + LLM host ($30–150 CPU/GPU VPS) |
| AWS starter | Fargate 1 task, ALB, RDS t4g.micro, CloudFront/S3, `g4dn.xlarge` on-demand | ~$60–90 + GPU ~$380 (on-demand) or less with Savings Plans or scheduled stop/start |
| AWS HA | 2 Fargate tasks, RDS Multi-AZ small, Redis, GPU | ~$250–350 + GPU |

**The GPU dominates cost.** Ways to reduce it:

- run Ollama on a cheaper GPU VPS provider and connect it via WireGuard;
- use CPU inference and accept slower AI responses;
- schedule the GPU off overnight;
- use a hosted LLM API instead. That change is isolated to `backend/app/services/llm.py`: implement the same `chat()` contract against the provider.

Razorpay charges a per-transaction fee (about 2% domestic); budget for it in template and Pro pricing.

## 7. Production readiness checklist

- [ ] HTTPS everywhere; SPA and API on one origin; `COOKIE_SECURE=true`
- [ ] `APP_ENV=production`, strong `SECRET_KEY`, secrets in a secrets manager
- [ ] DB private, encrypted at rest, automated backups + one tested restore
- [ ] Ollama private (section 5)
- [ ] Load balancer / proxy timeout ≥ 130 s; upload size ≥ 6 MB
- [ ] Single API worker until the rate limiter uses Redis
- [ ] Uptime monitor on `/health`; alerts on 5xx and on the log lines in [deployment.md §6](deployment.md#6-operations)
- [ ] Razorpay webhook configured and tested with a test-mode payment before switching to live keys
- [ ] Google OAuth consent screen published (not in "Testing" mode, which limits sign-in to test users)
- [ ] Demo seed accounts absent
