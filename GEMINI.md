# Project Rules: GitOps Self-Healing Cluster Assistant

## Hard Technical Constraints
1. **Gemini SDK:** ALWAYS use the official `google-genai` Python SDK (`google-genai>=2.3.0`) and the **Interactions API** (`client.interactions.create(...)`). NEVER use the legacy `google-generativeai` package or `client.models.generate_content()` for new code.
2. **Models:**
   - Alert triage / fast filtering: `gemini-3.5-flash-lite`
   - Deep root-cause analysis, multimodal Grafana vision, and structured remediation: `gemini-4-hydrogen`
3. **Structured Outputs:** Use `response_format={'type': 'text', 'mime_type': 'application/json', 'schema': Model.model_json_schema()}` and validate with Pydantic v2 (`Model.model_validate_json(interaction.output_text)`).
4. **Thinking:** Enable `generation_config={'thinking_level': 'high', 'thinking_summaries': 'auto'}` on `gemini-4-hydrogen` investigation calls and extract thought summaries from `interaction.steps` (`step.type == 'thought'`).
5. **GitOps Safety:** The AI agent MUST NEVER execute direct `kubectl apply` or `kubectl patch` commands against the cluster. All cluster reads happen via read-only tools/MCP, and all fixes happen by generating a validated YAML patch and opening a GitHub Pull Request for ArgoCD to reconcile.
6. **Secrets:** Never hardcode API keys or tokens. Load `GEMINI_API_KEY`, `GITHUB_TOKEN`, and `GRAFANA_URL` from `.env` (and keep `.env` in `.gitignore`).
