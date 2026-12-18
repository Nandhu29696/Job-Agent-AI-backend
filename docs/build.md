# Build

## 1. Prerequisites

| Tool | Version | Used for |
|---|---|---|
| Python | 3.12 | backend |
| Node.js | 20 LTS or 22 | frontend |
| PostgreSQL | 16 (or Docker) | database |
| Docker + Compose v2 | optional | containerised dev/prod |
| Access to an Ollama server | — | AI features (`OLLAMA_BASE_URL`) |

## 2. Backend

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate            # Windows
# source .venv/bin/activate       # macOS / Linux
pip install -r requirements.txt

copy .env.example .env            # cp on macOS/Linux — then fill in values
uvicorn app.main:app --reload --port 8000
```

On first start the API creates its tables, adds any missing columns, seeds the templates and promotes the super admin. Optional demo data:

```bash
python seed.py            # demo users, jobs, applications
python seed.py --clear    # wipe demo data first
```

Demo logins: `admin@example.com / admin123` (super admin), `alice@example.com / password123`, `bob@example.com / password123`.

> **Use one environment.** Run the server, `pip install` and `seed.py` from the **same** virtualenv. Mixing the system Python with a venv leads to "module not found" errors in features such as resume import (`pypdf`, `python-docx`).

### Things that require a restart

`.env` is read **once at startup**. `--reload` reacts only to `.py` changes, so restart Uvicorn after editing `.env`. For example, newly added Razorpay keys show "payments not configured" until you restart.

### Development without SMTP

If `EMAIL_HOST` is empty and `APP_ENV` is not `production`, OTP codes are printed to the server log (`[DEV] OTP for …`) instead of being emailed.

## 3. Frontend

```bash
cd frontend
npm ci                       # or npm install
npm run dev                  # http://localhost:5173
```

The Vite dev server proxies `/api` to the backend. The target is resolved in this order (`frontend/vite.config.js`):

1. the `VITE_PROXY_TARGET` environment variable
2. `VITE_PROXY_TARGET` in `frontend/.env`
3. `http://localhost:8000`

Example: an API on another port:

```bash
VITE_PROXY_TARGET=http://localhost:8002 npm run dev      # bash
$env:VITE_PROXY_TARGET="http://localhost:8002"; npm run dev   # PowerShell
```

`VITE_PORT` changes the dev server port.

## 4. Release artifacts

### Frontend → static files

```bash
cd frontend
npm ci
npm run build          # outputs frontend/dist/
```

`dist/` is plain static files (HTML, hashed JS/CSS). Serve them from any web server or CDN with **SPA fallback** (unknown paths → `index.html`) and route `/api/*` to the backend on the same origin. `vite.config.js` proxy settings do **not** apply to the build.

### Backend → Docker image

```bash
docker build -t jobagent-api:$(git rev-parse --short HEAD) ./backend
```

The `backend/Dockerfile`:

- uses `python:3.12-slim` and installs `requirements.txt`;
- runs as a non-root user (`appuser`);
- starts `uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers`;
- contains **no secrets**. Pass `.env` at runtime with `--env-file` or `env_file:`.

### Frontend → Docker image (for container platforms)

Not in the repo yet. Add `frontend/Dockerfile`:

```dockerfile
FROM node:20-alpine AS build
WORKDIR /app
COPY package*.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM nginx:1.27-alpine
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
```

and `frontend/nginx.conf`:

```nginx
server {
  listen 80;
  root /usr/share/nginx/html;
  client_max_body_size 6m;            # resume uploads are capped at 5 MB

  location /api/ {
    proxy_pass http://backend:8000;   # API service name / host
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 180s;          # AI calls can take up to 120 s
  }
  location /health { proxy_pass http://backend:8000; }

  location /assets/ { expires 1y; add_header Cache-Control "public, immutable"; }
  location / { try_files $uri /index.html; add_header Cache-Control "no-cache"; }
}
```

## 5. Checks before release

```bash
# backend: everything imports and compiles
cd backend && python -m compileall -q app && python -c "import app.main"

# frontend: production build succeeds
cd frontend && npm run build
```

The automated backend tests cover access rules and schema sync only. Also smoke-test these flows after a build: register + OTP, login, refresh (reload the page while logged in), create a resume, run an ATS scan, download a PDF, and an admin page.

### Backend tests

The suite in `backend/tests/` runs the API in-process against a disposable PostgreSQL container. It never uses your development database or backend `.env` database settings. External integrations (SMTP, Razorpay, Google, Gemini, Ollama) are switched off during the run.

```bash
cd backend
pip install -r requirements-dev.txt
docker compose -f docker-compose.test.yml up -d    # PostgreSQL on 127.0.0.1:55432, data in memory
python -m pytest
docker compose -f docker-compose.test.yml down
```

To use another PostgreSQL server, set `TEST_DB_HOST`, `TEST_DB_PORT`, `TEST_DB_USER`, `TEST_DB_PASSWORD` and `TEST_DB_NAME`. The name must end in `_test`, because the suite drops and recreates its schema on every run.

### Recommended CI pipeline

1. `pip install -r requirements-dev.txt` → `python -m compileall app` → `python -c "import app.main"` → start the test database → `python -m pytest`
2. `npm ci` → `npm run lint` → `npm run build`
3. Build and push the image(s), tagged with the git SHA.
4. Deploy (see [deployment.md](deployment.md)).
