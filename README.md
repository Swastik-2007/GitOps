# GitOps Self-Healing Cluster Assistant

**Autonomous Kubernetes `OOMKilled` Incident Triage, Multimodal Grafana Diagnosis, and Declarative GitOps Remediation powered by the Gemini Interactions API.**

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-SSE_Streaming-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-Vite_Dashboard-61DAFB?logo=react&logoColor=black)
![Gemini](https://img.shields.io/badge/Google_GenAI-Interactions_API-4285F4?logo=google&logoColor=white)
![GitOps](https://img.shields.io/badge/GitOps-ArgoCD_%2B_GitHub_PRs-EF7B4D?logo=argo&logoColor=white)

---

## Overview

When a production Kubernetes pod hits an `OOMKilled` (exit code `137`) crash loop, on-call SREs waste critical minutes correlating Alertmanager pages, Grafana memory graphs, pod logs, and deployment manifests—or worse, hot-patching live pods with `kubectl edit` and introducing configuration drift.

**GitOps Self-Healing Cluster Assistant** closes the loop declaratively:
1. **Ingests** Prometheus/Alertmanager webhooks and captures Grafana pod memory snapshots.
2. **Diagnoses** root cause using **tiered Gemini models**—combining fast P1 triage with multimodal vision analysis of memory sawtooth patterns and parallel Kubernetes/Git tool calls.
3. **Remediates** by generating a unified YAML diff (`difflib`), opening a real **GitHub Pull Request** against the deployment manifest, and waiting for **one-click human approval** before merging to `main` for ArgoCD reconciliation.

![GitOps Self-Healing Cluster Assistant Dashboard](docs/dashboard.png)

---

## System Architecture

```text
┌─────────────────────────┐       ┌──────────────────────────────────────────────────────┐
│  Prometheus / Alert     │       │         FastAPI Orchestrator (agent/main.py)         │
│  Webhook (PodOOMKilled) ├──────►│                                                      │
└─────────────────────────┘       │  1. Triage (gemini-3.5-flash-lite) ──► P1 Severity   │
                                  │  2. Vision (gemini-4-hydrogen)     ──► Sawtooth PNG  │
┌─────────────────────────┐       │  3. Parallel Tool Batching:                          │
│  Grafana Memory Panel   ├──────►│     • get_pod_events()                               │
│  (PNG / Sawtooth Mock)  │       │     • get_pod_logs()                                 │
└─────────────────────────┘       │     • get_deployment_manifest()                      │
                                  │     • get_recent_git_commits()                       │
                                  └─────────────────────────┬────────────────────────────┘
                                                            │ SSE Live Stream
                    ┌───────────────────────────────────────┴────────────────────────────┐
                    ▼                                                                    ▼
┌───────────────────────────────────────┐                        ┌───────────────────────────────┐
│   React + Vite SRE Command Dashboard  │                        │      GitHub REST API        │
│  • Live Agent Thought & Tool Stream   │   Approve & Merge PR   │  • Branch: gitops-fix/inc-... │
│  • Unified YAML Diff (+128Mi/+256Mi)  ├───────────────────────►│  • Patch deployment.yaml      │
│  • Risk & Confidence Scoring          │                        │  • Merge to main ──► ArgoCD   │
└───────────────────────────────────────┘                        └───────────────────────────────┘
```

---

## Key Engineering Highlights

* **Multimodal Grafana Vision Diagnosis:** Evaluates actual Grafana memory time-series PNGs alongside container logs to distinguish runaway memory leaks from tight cgroup ceilings (`128Mi` sawtooth OOM pattern).
* **Tiered Multi-Model Routing & Fail-Fast Circuit Breaker:** Routes high-speed severity triage to `gemini-3.5-flash-lite` and deep multimodal reasoning to `gemini-4-hydrogen`. Configured with zero-retry fail-fast HTTP options (`HttpRetryOptions(attempts=1)`) and a 5-minute sticky fallback cooldown so upstream `503` demand spikes fail over seamlessly without stalling incident response.
* **Parallel Diagnostic Tool Batching:** Instructs the model to batch read-only Kubernetes and Git inspection calls in a single turn, cutting end-to-end remediation round-trips.
* **Declarative GitOps Guardrails:** Never mutates live cluster state directly. Generates a clean unified YAML diff, validates syntax, opens a branch (`gitops-fix/inc-oom-...`) and Pull Request on GitHub, and enforces human-in-the-loop approval before merging for ArgoCD sync.

---

## Repository Structure

```text
├── agent/
│   ├── main.py             # FastAPI server, REST endpoints & SSE event bus
│   ├── orchestrator.py     # Multi-model Gemini Interactions loop & 503 circuit breaker
│   ├── tools.py            # K8s pod/log/manifest inspection & Git history tools
│   ├── vision.py           # Grafana snapshot fetcher & sawtooth PNG generator
│   ├── github_pr.py        # GitHub branch creation, YAML patching & PR merge client
│   └── config.py           # Environment & model routing settings
├── dashboard/              # React + Vite dark-mode SRE command center
├── k8s/
│   ├── apps/checkout-service/  # Target Kubernetes Deployment (128Mi OOM baseline)
│   ├── argocd/                 # ArgoCD Application manifest (auto-sync + self-heal)
│   └── monitoring/             # PrometheusRule & Alertmanager webhook config
└── tests/
    └── test_pipeline.py    # Automated resilience, unified diff & tool-batching tests
```

---

## Quickstart

### 1. Prerequisites
* Python **3.11+**
* Node.js **18+**
* A [Google AI Studio API Key](https://aistudio.google.com/)
* *(Optional)* A fine-grained GitHub Personal Access Token with **Contents** and **Pull requests** (`Read and write`) permissions for live PR creation

### 2. Configure Environment
```bash
git clone [https://github.com/Swastik-2007/GitOps.git](https://github.com/Swastik-2007/GitOps.git)
cd GitOps
cp .env.example .env
```

Edit `.env` with your credentials:
```env
GEMINI_API_KEY=your_gemini_api_key_here
TRIAGE_MODEL=gemini-3.5-flash-lite
REASONING_MODEL=gemini-4-hydrogen
FALLBACK_MODEL=gemini-3.5-flash-lite

# GitOps PR Integration (set DRY_RUN=false for live GitHub PRs)
GITHUB_TOKEN=github_pat_your_token_here
GITHUB_REPO=Swastik-2007/GitOps
GITHUB_BASE_BRANCH=main
DRY_RUN=false

# Local Cluster Mode (true = built-in telemetry simulator, false = live kind/kubectl)
K8S_MOCK_MODE=true
```

### 3. Start the Backend & Dashboard
**Terminal 1 — FastAPI Agent:**
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate | macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn agent.main:app --reload --port 8000
```

**Terminal 2 — React SRE Dashboard:**
```bash
cd dashboard
npm install
npm run dev
```

Open **`http://localhost:5173`** and click **Simulate OOM Crash**.

### 4. Run Automated Tests
```bash
pytest -v tests/test_pipeline.py
```
