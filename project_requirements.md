# System & Project Requirements — GitOps Self-Healing Cluster Assistant

## 1. Project Overview
The **GitOps Self-Healing Cluster Assistant** is an autonomous Kubernetes SRE platform powered by the **Gemini API** and **ArgoCD**. It continuously monitors containerized workloads, diagnoses pod failures (`OOMKilled`, `CrashLoopBackOff`, degraded health) using multimodal telemetry, and opens policy-validated GitHub Pull Requests so ArgoCD can safely reconcile and heal the cluster.

---

## 2. Local Environment & Tooling Prerequisites
- **OS:** macOS, Linux, or Windows (WSL2)
- **Container Runtime:** Docker Desktop / OrbStack / Colima
- **Local Kubernetes:** `kind` or `K3s` (v1.29+)
- **CLI Tools:** `kubectl`, `helm` (v3+), `git`, `argocd` CLI
- **Backend Runtime:** Python 3.11+
- **Frontend Runtime (Optional for React UI):** Node.js 20+ (or Python/Streamlit)

---

## 3. External Services & API Keys
All sensitive credentials must be stored in a local `.env` file (never committed to Git):
- `GEMINI_API_KEY`: Google AI Studio / Gemini API key
- `GITHUB_TOKEN`: Personal Access Token (PAT) with `repo` and `pull_requests` write permissions
- `GITHUB_REPO`: Target GitOps repository (`owner/repo`)
- `GRAFANA_API_KEY` & `GRAFANA_URL`: For capturing live dashboard panel snapshots

---

## 4. Gemini API Integration Requirements
- **Alert Triage (`gemini-3.5-flash-lite`):** Low-latency filtering of incoming Prometheus/Alertmanager webhooks to suppress transient noise.
- **Root-Cause & Remediation (`gemini-4-hydrogen`):**
  - Uses the `google-genai` **Interactions API** with controllable thinking levels (`high`) and streamed thought summaries.
  - **Function Calling** connected to read-only Kubernetes and ArgoCD MCP servers.
  - **Multimodal Vision** to inspect rendered Grafana CPU/memory panel PNGs alongside container logs.
  - **Implicit Context Caching** for static cluster topology, Helm charts, and SRE runbooks.
  - **Google Search Grounding** for resolving unfamiliar dependency errors or CVEs.
  - **Strict Structured Outputs** (Pydantic JSON schema) for generating validated YAML diffs.
- **Incident Memory (`gemini-embedding-2`):** Multimodal vector embeddings stored in Qdrant for retrieving past post-mortems and similar failure patterns.
- **Voice Incident Commander (`gemini-3.8-live`):** Optional real-time voice interface for incident Q&A and human-in-the-loop PR approval.

---

## 5. Functional Requirements
1. **Fault Detection:** Ingest real-time alerts from Prometheus/Alertmanager for `OOMKilled`, `CrashLoopBackOff`, and elevated 5xx error rates.
2. **Evidence Collection:** Automatically fetch previous container logs, `kubectl describe` events, recent Git commits, and Grafana metric snapshots.
3. **Guarded Remediation:** Generate a schema-locked remediation plan (`root_cause_summary`, `target_file_path`, `yaml_patch`, `risk_level`, `rollback_commit_sha`).
4. **GitOps Execution:** Open an automated GitHub Pull Request with the YAML diff, root-cause summary, and Grafana snapshot.
5. **Reconciliation & Verification:** Allow ArgoCD to sync the merged PR and verify pod recovery via Prometheus for 60 seconds post-deployment.
6. **Live Visualization:** Display real-time cluster health (Grafana) alongside the AI agent's live reasoning steps, tool calls, and Gemini API telemetry.

---

## 6. Non-Functional & Security Requirements
- **Zero Direct Cluster Mutations:** Kubernetes and ArgoCD MCP servers must run strictly in read-only mode (`MCP_READ_ONLY=true`).
- **Policy Validation:** All AI-generated YAML patches must pass Kyverno/OPA checks (blocking privileged containers, wildcard RBAC, or unsafe resource spikes) before merge.
- **Auditability:** Every remediation must be traceable to a Git commit and PR for single-click rollback.
- **Target Recovery Time:** End-to-end diagnosis and PR creation under 30 seconds for standard pod failures.

---

## 7. Core Python Dependencies (for `requirements.txt`)
- `google-genai` (Official Gemini SDK)
- `langgraph` (Stateful multi-agent orchestration)
- `pydantic` (Strict structured output schemas)
- `fastapi` & `uvicorn` (Webhook receiver & API server)
- `kubernetes` (Kubernetes Python client)
- `PyGithub` (Automated branch & Pull Request creation)
- `qdrant-client` (Incident memory vector database)
- `python-dotenv` (Environment variable management)
- `httpx` (Async Grafana & webhook requests)