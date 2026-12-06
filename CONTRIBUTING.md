# Contributing to GitOps Self-Healing Cluster Assistant

Thanks for contributing! Please follow these guidelines to keep the agent safe, deterministic, and easy to run locally.

## Local Development Setup
1. **Backend:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env
   uvicorn agent.main:app --reload --port 8000
   ```
   No `GEMINI_API_KEY` is needed for local development—the server automatically falls back to `DemoGenAIClient`.

2. **Dashboard:**
   ```bash
   cd dashboard
   npm install
   npm run dev
   ```

## Security & GitOps Guardrail Rules
- **Never execute cluster mutations directly:** Read-only inspection tools in `agent/tools.py` must never run `kubectl apply` or `kubectl patch`. All fixes go through validated Pull Requests in `agent/gitops.py`.
- **Keep `k8s/` Policy Guardrails intact:** All generated or rollback YAML patches must pass `evaluate_k8s_policy` in `agent/policy.py`.
- **Validate all Kubernetes identifiers & Git SHAs:** Use `validate_k8s_identifier` (`agent/schemas.py`) and strict hex SHA regexes before passing arguments to `kubectl`, `git`, or URLs.
- **Never leak secrets:** Never hardcode keys in source or tests, and pass untrusted errors/outputs through `redact_secrets` (`agent/security.py`).
- **Use parameterized SQLite queries:** All queries in `agent/store.py` must use `?` placeholders.

## Pre-PR Verification Checklist
Before opening a Pull Request to `main`, verify both suites pass locally:
```bash
python -m pytest -v tests/
bash -n scripts/setup_local_k8s.sh
cd dashboard && npm run build
```
