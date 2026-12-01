# GitOps Self-Healing Cluster Assistant

**Autonomous Kubernetes Incident Triage, Multimodal Grafana Diagnosis, Policy-Guarded GitOps PR Remediation, and Post-Merge Rollback powered by the Gemini Interactions API.**

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-SSE_Streaming-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-Vite_Dashboard-61DAFB?logo=react&logoColor=black)
![Gemini](https://img.shields.io/badge/Google_GenAI-Interactions_API-4285F4?logo=google&logoColor=white)
![GitOps](https://img.shields.io/badge/GitOps-ArgoCD_%2B_GitHub_PRs-EF7B4D?logo=argo&logoColor=white)

---

## Overview

When a production Kubernetes workload hits `OOMKilled` (exit code `137`), `CrashLoopBackOff`, or sustained CPU/5xx saturation, on-call SREs spend critical minutes correlating Alertmanager alerts, Grafana graphs, pod logs, ArgoCD state, and recent Git commits—or risk configuration drift by hot-patching pods with `kubectl edit`.

**GitOps Self-Healing Cluster Assistant** closes the incident loop declaratively:
1. **Ingests & Deduplicates** Prometheus Alertmanager v4 webhooks (`/api/v1/webhooks/alertmanager`) or custom alerts (`/api/v1/alerts`), persisting incident history in SQLite and suppressing duplicate repeat alerts while an active PR is open.
2. **Diagnoses** root cause with **tiered Gemini models**—fast triage (`gemini-3.5-flash-lite`) followed by multimodal vision + parallel read-only K8s/Git/ArgoCD tool calls (`gemini-4-hydrogen`) with a 503 circuit-breaker fallback.
3. **Validates & Remediates** through a **Kubernetes Policy & Security Engine** (`agent/policy.py`), builds a unified YAML diff (`difflib`), opens a GitHub Pull Request (`gitops-fix/...`), verifies post-merge rollout health, and supports **one-click rollback PRs** (`gitops-rollback/...`) plus **Slack/Discord** notifications.

![GitOps Self-Healing Cluster Assistant Dashboard](docs/dashboard.png)

---

## System Architecture

```text
┌───────────────────────────┐     ┌───────────────────────────────────────────────────────────┐
│ Prometheus / Alertmanager │     │          FastAPI Orchestrator (agent/main.py)             │
│ Webhook (v4 / Custom)     ├────►│                                                           │
└───────────────────────────┘     │  0. SQLite Dedup & Auth (store.py, security.py)           │
                                  │  1. Triage (gemini-3.5-flash-lite) ──► Priority / Ignore  │
┌───────────────────────────┐     │  2. Vision (gemini-4-hydrogen)     ──► Scenario PNG       │
│ Grafana Telemetry Panel   ├────►│  3. Parallel Read-Only Tools (tools.py):                  │
│ (OOM / CrashLoop / 5xx)   │     │     • get_pod_logs()         • get_pod_events()           │
└───────────────────────────┘     │     • get_recent_git_commits • get_git_commit_diff()      │
                                  │     • get_deployment_manifest• get_argocd_status()        │
                                  │  4. Policy Guardrails (policy.py) ──► Block Unsafe YAML   │
                                  └─────────────────────────────┬─────────────────────────────┘
                                                                │ SSE + Slack/Discord
                    ┌───────────────────────────────────────────┴──────────────────────────────┐
                    ▼                                                                          ▼
┌──────────────────────────────────────────┐                         ┌─────────────────────────────────┐
│    React + Vite SRE Command Dashboard    │                         │        GitHub REST API          │
│  • Scenario Simulator & Incident History │   Approve / Rollback    │  • PR: gitops-fix/inc-...       │
│  • Policy Badges & Unified YAML Diff     ├────────────────────────►│  • Post-Merge Verify (healthy/  │
│  • Interactive Gemini SRE Follow-Up Chat │                         │    regressed) & Rollback PR     │
└──────────────────────────────────────────┘                         └─────────────────────────────────┘
```

---

## Key Capabilities

### Core Intelligence & Multi-Failure Handling
* **Multimodal Grafana Vision Diagnosis:** Evaluates live Grafana PNGs or scenario-specific synthetic charts (`OOMKilled` sawtooth, `CrashLoopBackOff` restart burst, `HighErrorRate5xx` CPU saturation) alongside logs and events.
* **Tiered Multi-Model Routing & 503 Circuit Breaker:** Routes triage to `gemini-3.5-flash-lite` and deep RCA + structured JSON remediation to `gemini-4-hydrogen`, with fail-fast HTTP retries (`attempts=1`) and a 5-minute sticky fallback cooldown.
* **Interactive SRE Follow-Up Chat:** Ask incident-scoped follow-up questions (`/api/v1/incidents/{id}/chat`) chained via `previous_interaction_id`.

### Security Guardrails & Reliability
* **Kubernetes Policy Guardrails (`agent/policy.py`):** Blocks path traversal / URL-encoded paths, YAML Billion-Laughs alias bombs (`> 10` aliases), multi-doc YAML smuggling, sensitive kinds (`Secret`, `ClusterRole`, `RoleBinding`, webhooks), `privileged: true`, `allowPrivilegeEscalation: true`, `runAsUser: 0`, dangerous capabilities (`SYS_ADMIN`, `ALL`, etc.), `hostNetwork`/`hostPID`/`hostIPC`, `hostPath` volumes, `replicas` outside `[1, 20]`, and `> 4x` / `> 2048Mi` memory jumps.
* **Tool & API Hardening:** Restricts `get_deployment_manifest` and `get_git_commit_diff` strictly to `k8s/` YAML files, blocks `kubectl`/`git` CLI flag injection, validates PNG magic bytes, prevents cross-repo PR merge SSRF, enforces optional `AGENT_API_KEY` and `ALERTMANAGER_WEBHOOK_SECRET`, and redacts secrets in logs, SSE, chat, and notifications.
* **SQLite Persistence & Post-Merge Lifecycle (`agent/store.py`):** Persists incidents with bounded retention (`MAX_STORED_INCIDENTS=1000`), deduplicates repeat alerts while a PR is open, verifies rollout health after merge, and enforces replay/duplicate-merge lockouts.
* **SSRF-Safe Slack & Discord Alerts (`agent/notifications.py`):** Enforces HTTPS + official Slack/Discord webhook domain/path allowlists and neutralizes `@everyone`/`@here`/`<!channel>` mention spam.

---

## API Reference

| Method & Path | Purpose | Auth (when configured) |
| :--- | :--- | :--- |
| `GET /health` | Service liveness check | Public |
| `GET /api/v1/stream` | Live Server-Sent Events (SSE) stream for dashboard | Public |
| `POST /api/v1/alerts` | Ingest custom `AlertPayload` & run 4-step pipeline | `AGENT_API_KEY` |
| `POST /api/v1/webhooks/alertmanager` | Ingest native Prometheus Alertmanager v4 webhooks | `ALERTMANAGER_WEBHOOK_SECRET` |
| `POST /api/v1/simulate?scenario=...` | Trigger synthetic `oom`, `crashloop`, or `high_5xx` crash | `AGENT_API_KEY` |
| `POST /api/v1/simulate-oom` | Legacy alias for `scenario=oom` | `AGENT_API_KEY` |
| `GET /api/v1/incidents` | List persisted incidents from SQLite | `AGENT_API_KEY` |
| `GET /api/v1/incidents/{id}` | Get single incident details | `AGENT_API_KEY` |
| `POST /api/v1/incidents/{id}/approve` | Merge GitOps PR & run post-merge verification | `AGENT_API_KEY` |
| `POST /api/v1/incidents/{id}/verify` | Re-run rollout verification on demand | `AGENT_API_KEY` |
| `POST /api/v1/incidents/{id}/rollback` | Open one-click rollback PR to `rollback_commit_sha` | `AGENT_API_KEY` |
| `POST /api/v1/incidents/{id}/chat` | Ask follow-up SRE question about an incident | `AGENT_API_KEY` |

---

## Repository Structure

```text
├── agent/
│   ├── main.py             # FastAPI server, webhooks, SSE bus & auth guards
│   ├── orchestrator.py     # Multi-model Gemini Interactions loop & follow-up Q&A
│   ├── policy.py           # K8s security context, blast-radius & YAML-bomb guardrails
│   ├── store.py            # Thread-safe SQLite incident persistence & deduplication
│   ├── tools.py            # Read-only K8s/ArgoCD/Git inspection & rollout verification
│   ├── vision.py           # Grafana snapshot fetcher & scenario PNG generator
│   ├── gitops.py           # GitHub PR creation, merge & one-click rollback client
│   ├── notifications.py    # SSRF-safe Slack & Discord webhook dispatcher
│   ├── security.py         # Shared secret/token redaction helpers
│   ├── schemas.py          # Pydantic v2 models & strict K8s identifier validators
│   ├── demo_client.py      # Deterministic zero-key local Gemini simulator
│   └── config.py           # Safe environment settings loader
├── apps/checkout-service/  # Sample FastAPI target service with /health, /metrics, /trigger-oom
├── dashboard/              # React + Vite dark-mode SRE command center
├── k8s/
│   ├── apps/checkout-service/  # Target Deployment & Service manifests
│   ├── argocd/                 # ArgoCD Application manifest (auto-sync + self-heal)
│   └── monitoring/             # PrometheusRule & Alertmanager webhook config
├── scripts/
│   ├── setup_local_k8s.sh  # macOS/Linux kind cluster bootstrap script
│   └── setup_local_k8s.ps1 # Windows PowerShell kind cluster bootstrap script
└── tests/                  # Automated pipeline & P0-P3 functional/security test suites
```

---

## Quickstart (Zero-Key Local Demo & Live Cluster)

### 1. Prerequisites
* **Python 3.11+**
* **Node.js 18+**
* *(Optional)* **Google AI Studio API Key** — if omitted, `DemoGenAIClient` automatically simulates realistic multi-turn Gemini triage, vision, tool calls, and chat locally.
* *(Optional)* **GitHub PAT** (`Contents` + `Pull requests` read/write) for live PR creation when `DRY_RUN=false`.
* *(Optional)* **Docker + `kind` + `kubectl`** for live local cluster testing (`K8S_MOCK_MODE=false`).

### 2. Clone & Configure
```bash
git clone https://github.com/Swastik-2007/GitOps.git
cd GitOps
cp .env.example .env
```

All defaults in `.env.example` work out of the box (`DRY_RUN=true`, `K8S_MOCK_MODE=true`). Add real keys in `.env` whenever you want live integrations:
```env
GEMINI_API_KEY=your_gemini_api_key_here
GITHUB_TOKEN=github_pat_your_token_here
GITHUB_REPO=Swastik-2007/GitOps
DRY_RUN=true
K8S_MOCK_MODE=true

# Optional security & team notifications
ALERTMANAGER_WEBHOOK_SECRET=
AGENT_API_KEY=
SLACK_WEBHOOK_URL=
DISCORD_WEBHOOK_URL=
```

### 3. Run Backend & Dashboard
**Terminal 1 — FastAPI Agent:**
```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn agent.main:app --reload --port 8000
```

**Terminal 2 — React SRE Dashboard:**
```bash
cd dashboard
npm install
npm run dev
```

Open **`http://localhost:5173`**, choose a scenario (`OOMKilled`, `CrashLoopBackOff`, or `5xx / CPU Spike`), and click **Simulate Crash**.

### 4. Bootstrap Local `kind` Cluster *(Optional)*
```bash
# macOS / Linux
./scripts/setup_local_k8s.sh

# Windows PowerShell
.\scripts\setup_local_k8s.ps1
```

### 5. Run Tests & Frontend Build
```bash
python -m pytest -v tests/
cd dashboard && npm run build
```
