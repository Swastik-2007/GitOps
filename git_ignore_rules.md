# ==========================================
# Secrets & Environment Variables (CRITICAL)
# ==========================================
.env
.env.*
!.env.example
*.pem
*.key
*.crt
*secret*.yaml
*secret*.yml
kubeconfig
*.kubeconfig
service-account*.json

# ==========================================
# Python (AI Agent & FastAPI Backend)
# ==========================================
__pycache__/
*.py[cod]
*$py.class
.venv/
venv/
ENV/
.pytest_cache/
.mypy_cache/
.ruff_cache/
*.egg-info/
dist/
build/
.coverage
htmlcov/

# ==========================================
# Frontend / Dashboard (React / Node)
# ==========================================
node_modules/
dashboard/dist/
dashboard/build/
.next/
npm-debug.log*
yarn-debug.log*
pnpm-debug.log*

# ==========================================
# Kubernetes, Helm & Infrastructure
# ==========================================
*.tgz
.terraform/
*.tfstate
*.tfstate.*
.kube/

# ==========================================
# Local Data, Vector DB & Telemetry Volumes
# ==========================================
qdrant_storage/
prometheus_data/
grafana_data/
loki_data/
*.db
*.sqlite3
*.log
snapshots/*.png

# ==========================================
# OS & IDE Files
# ==========================================
.DS_Store
._*
Thumbs.db
.vscode/*
!.vscode/extensions.json
.idea/
*.swp
*.swo