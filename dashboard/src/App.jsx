import React, { useEffect, useMemo, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Brain,
  CheckCircle2,
  Cpu,
  Flame,
  GitPullRequest,
  RotateCcw,
  Terminal,
} from 'lucide-react'

const API_BASE = 'http://localhost:8000'

function parseUnifiedDiff(unifiedDiffText, fallbackBefore, fallbackAfter) {
  if (unifiedDiffText && unifiedDiffText.trim() !== '') {
    return unifiedDiffText.split('\n').map((line) => {
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@')) {
        return { kind: 'hdr', text: line }
      }
      if (line.startsWith('+')) {
        return { kind: 'add', text: line }
      }
      if (line.startsWith('-')) {
        return { kind: 'del', text: line }
      }
      return { kind: 'ctx', text: line }
    })
  }
  if (!fallbackAfter) return []
  return fallbackAfter.split('\n').map((line) => ({ kind: 'ctx', text: `  ${line}` }))
}

export default function App() {
  const [sseConnected, setSseConnected] = useState(false)
  const [podStatus, setPodStatus] = useState('Running')
  const [activeModel, setActiveModel] = useState('idle')
  const [latencyMs, setLatencyMs] = useState(0)
  const [toolCount, setToolCount] = useState(0)
  const [incidentId, setIncidentId] = useState(null)
  const [grafanaImg, setGrafanaImg] = useState(null)
  const [feed, setFeed] = useState([])
  const [remediation, setRemediation] = useState(null)
  const [diffYaml, setDiffYaml] = useState({ before: '', after: '', unified: '' })
  const [prInfo, setPrInfo] = useState(null)
  const [verificationStatus, setVerificationStatus] = useState(null)
  const [rollbackInfo, setRollbackInfo] = useState(null)
  const [errorMessage, setErrorMessage] = useState(null)
  const [isSimulating, setIsSimulating] = useState(false)
  const [isApproving, setIsApproving] = useState(false)
  const [isRollingBack, setIsRollingBack] = useState(false)

  useEffect(() => {
    const es = new EventSource(`${API_BASE}/api/v1/stream`)
    es.onopen = () => setSseConnected(true)
    es.onerror = () => setSseConnected(false)

    es.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data)
        if (msg.type === 'connected') {
          setSseConnected(true)
          return
        }

        if (msg.incident_id) {
          setIncidentId(msg.incident_id)
        }

        switch (msg.type) {
          case 'alert_received':
            setPodStatus('OOMKilled')
            setActiveModel('gemini-3.5-flash-lite')
            setToolCount(0)
            setLatencyMs(0)
            setRemediation(null)
            setPrInfo(null)
            setVerificationStatus(null)
            setRollbackInfo(null)
            setErrorMessage(null)
            setFeed([
              {
                id: `${Date.now()}-alert`,
                kind: 'triage',
                label: `Alert Received • ${msg.data.alert_name}`,
                text: `${msg.data.namespace}/${msg.data.pod_name} (${msg.data.severity})`,
              },
            ])
            break

          case 'triage_complete':
            setActiveModel(msg.data.model)
            setLatencyMs((prev) => Math.round(prev + (msg.data.latency_ms || 0)))
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-triage`,
                kind: 'triage',
                label: `Triage (${msg.data.model}) • ${msg.data.verdict.priority}`,
                text: msg.data.verdict.reason,
              },
            ])
            break

          case 'grafana_vision_loaded':
            setActiveModel(msg.data.model)
            setGrafanaImg(`data:image/png;base64,${msg.data.image_b64}`)
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-vision`,
                kind: 'thought',
                label: `Multimodal Vision (${msg.data.model})`,
                text: `Loaded Grafana PNG snapshot (${msg.data.source}) for visual sawtooth diagnosis.`,
              },
            ])
            break

          case 'tool_call':
            setActiveModel(msg.data.model)
            setToolCount((c) => c + 1)
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-${msg.data.tool_name}`,
                kind: 'tool',
                label: `Tool Call • ${msg.data.tool_name}`,
                text: JSON.stringify(msg.data.arguments),
              },
            ])
            break

          case 'thought_summary':
            setActiveModel(msg.data.model)
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-thought`,
                kind: 'thought',
                label: `Gemini Thought Summary (${msg.data.step})`,
                text: msg.data.summary,
              },
            ])
            break

          case 'remediation_ready':
            if (msg.data.model) setActiveModel(msg.data.model)
            setRemediation(msg.data.plan)
            setDiffYaml({
              before: msg.data.before_yaml || '',
              after: msg.data.after_yaml || '',
              unified: msg.data.unified_diff || '',
            })
            break

          case 'pipeline_error':
            setIsSimulating(false)
            setIsApproving(false)
            setErrorMessage(msg.data.error || 'Pipeline execution failed.')
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-error`,
                kind: 'tool',
                label: 'Pipeline Error',
                text: msg.data.error || 'Unexpected error during Gemini orchestration',
              },
            ])
            break

          case 'pr_created':
            setLatencyMs(Math.round(msg.data.total_latency_ms || 0))
            setPrInfo(msg.data)
            setIsSimulating(false)
            break

          case 'pr_approved':
            setPodStatus('Verifying')
            setVerificationStatus('verifying')
            setIsApproving(false)
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-approved`,
                kind: 'triage',
                label: 'GitOps PR Approved & Merged',
                text: msg.data.message || 'ArgoCD reconciliation triggered.',
              },
            ])
            break

          case 'verification_started':
            setVerificationStatus('verifying')
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-verify-start`,
                kind: 'tool',
                label: 'Post-Merge Verification Started',
                text: `Polling rollout health for ${msg.data.namespace}/${msg.data.deployment}...`,
              },
            ])
            break

          case 'verification_complete':
            setVerificationStatus(msg.data.status || (msg.data.healthy ? 'healthy' : 'regressed'))
            setPodStatus(msg.data.healthy ? 'Healed' : 'Regressed')
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-verify-done`,
                kind: msg.data.healthy ? 'triage' : 'tool',
                label: `Post-Merge Verification • ${msg.data.healthy ? 'Healthy' : 'Regressed'}`,
                text: msg.data.message || 'Verification finished.',
              },
            ])
            break

          case 'rollback_pr_created':
            setIsRollingBack(false)
            setRollbackInfo(msg.data)
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-rollback`,
                kind: 'triage',
                label: `Rollback PR Created (${msg.data.target_sha})`,
                text: msg.data.message || 'Rollback PR opened.',
              },
            ])
            break

          case 'alert_deduplicated':
            setIsSimulating(false)
            setFeed((prev) => [
              ...prev,
              {
                id: `${Date.now()}-dedup`,
                kind: 'tool',
                label: 'Alert Deduplicated',
                text: `Suppressed duplicate alert; active PR already open from ${msg.data.original_incident_id}.`,
              },
            ])
            break

          default:
            break
        }
      } catch (err) {
        console.error('Failed to parse SSE event:', err)
      }
    }

    return () => es.close()
  }, [])

  const diffLines = useMemo(
    () => parseUnifiedDiff(diffYaml.unified, diffYaml.before, diffYaml.after),
    [diffYaml.unified, diffYaml.before, diffYaml.after]
  )

  async function handleSimulateOom() {
    setErrorMessage(null)
    setIsSimulating(true)
    try {
      await fetch(`${API_BASE}/api/v1/simulate-oom`, { method: 'POST' })
    } catch (err) {
      console.error('Simulate OOM failed:', err)
      setIsSimulating(false)
    }
  }

  async function handleApprovePr() {
    if (!incidentId) return
    setIsApproving(true)
    try {
      await fetch(`${API_BASE}/api/v1/incidents/${incidentId}/approve`, {
        method: 'POST',
      })
    } catch (err) {
      console.error('Approve PR failed:', err)
      setIsApproving(false)
    }
  }

  async function handleRollbackPr() {
    if (!incidentId) return
    setIsRollingBack(true)
    try {
      const resp = await fetch(`${API_BASE}/api/v1/incidents/${incidentId}/rollback`, {
        method: 'POST',
      })
      if (!resp.ok) {
        setIsRollingBack(false)
      }
    } catch (err) {
      console.error('Rollback PR failed:', err)
      setIsRollingBack(false)
    }
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <Cpu size={24} color="#38bdf8" />
          <div>
            <h1>GitOps Self-Healing Cluster Assistant</h1>
            <div className="brand-sub">
              Gemini Interactions API • Multimodal SRE Orchestrator
            </div>
          </div>
        </div>
        <div className="sse-pill">
          <span className={`dot ${sseConnected ? 'live' : 'offline'}`} />
          {sseConnected ? 'SSE Stream Connected' : 'SSE Disconnected'}
        </div>
      </header>

      <main className="split-grid">
        {errorMessage && (
          <div className="error-banner" style={{ gridColumn: '1 / -1' }}>
            <AlertTriangle size={18} color="#f87171" />
            <span>
              <strong>Pipeline Error:</strong> {errorMessage}
            </span>
          </div>
        )}
        {/* Left Panel: Cluster & Telemetry */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <Activity size={18} color="#38bdf8" />
              Cluster &amp; Telemetry
            </div>
            <span className={`status-badge status-${podStatus}`}>{podStatus}</span>
          </div>

          <div className="pod-card">
            <div className="pod-meta">
              <div className="pod-name">production / checkout-service</div>
              <div className="pod-sub">
                {incidentId ? `Active Incident: ${incidentId}` : 'Memory Limit: 128Mi (ArgoCD Synced)'}
              </div>
            </div>
            <button
              className="btn btn-danger"
              onClick={handleSimulateOom}
              disabled={isSimulating}
            >
              <Flame size={16} />
              {isSimulating ? 'Simulating...' : 'Simulate OOM Crash'}
            </button>
          </div>

          <div className="grafana-box">
            <div className="panel-title" style={{ fontSize: '0.85rem' }}>
              Grafana Snapshot Analyzed by Gemini Vision
            </div>
            {grafanaImg ? (
              <img src={grafanaImg} alt="Grafana Memory Sawtooth Snapshot" />
            ) : (
              <div className="placeholder-box">
                Trigger an OOM crash to capture &amp; analyze the Grafana memory PNG
              </div>
            )}
          </div>
        </section>

        {/* Right Panel: Gemini Agent Brain */}
        <section className="panel">
          <div className="panel-header">
            <div className="panel-title">
              <Brain size={18} color="#a78bfa" />
              Gemini Agent Brain
            </div>
          </div>

          <div className="telemetry-bar">
            <div className="metric-chip">
              <div className="metric-label">Active Model</div>
              <div className="metric-val">{activeModel}</div>
            </div>
            <div className="metric-chip">
              <div className="metric-label">Total Latency</div>
              <div className="metric-val">{latencyMs} ms</div>
            </div>
            <div className="metric-chip">
              <div className="metric-label">Tool Calls</div>
              <div className="metric-val">{toolCount}</div>
            </div>
          </div>

          <div className="stream-feed">
            {feed.length === 0 ? (
              <div className="pod-sub" style={{ padding: '12px', textAlign: 'center' }}>
                Waiting for Alertmanager webhook or OOM simulation...
              </div>
            ) : (
              feed.map((item) => (
                <div key={item.id} className={`feed-item ${item.kind}`}>
                  <div className="feed-tag">{item.label}</div>
                  <div>{item.text}</div>
                </div>
              ))
            )}
          </div>

          {remediation && (
            <div className="diff-box">
              <div className="diff-meta">
                <span>
                  <Terminal size={14} style={{ verticalAlign: 'middle', marginRight: 6 }} />
                  <strong>{remediation.target_file}</strong>
                </span>
                <span>
                  Confidence: <strong>{Math.round(remediation.confidence_score * 100)}%</strong> • Risk:{' '}
                  <strong>{remediation.risk_level}</strong>
                </span>
              </div>
              <pre className="diff-pre">
                {diffLines.map((line, idx) => (
                  <span key={idx} className={`diff-line-${line.kind}`}>
                    {line.text}
                  </span>
                ))}
              </pre>
            </div>
          )}

          {prInfo && (
            <div className="pr-banner">
              <div>
                <GitPullRequest size={16} style={{ verticalAlign: 'middle', marginRight: 6 }} />
                Branch <code>{prInfo.branch}</code> •{' '}
                {/^https?:\/\//i.test(prInfo.pr_url || '') ? (
                  <a href={prInfo.pr_url} target="_blank" rel="noopener noreferrer">
                    {prInfo.dry_run ? 'Dry-Run PR Validated' : 'View GitHub PR'}
                  </a>
                ) : (
                  <span>{prInfo.dry_run ? 'Dry-Run PR Validated' : 'PR Blocked'}</span>
                )}
                {verificationStatus && (
                  <span style={{ marginLeft: 8, opacity: 0.85 }}>
                    • Verification: <strong>{verificationStatus}</strong>
                  </span>
                )}
              </div>
              <div style={{ display: 'flex', gap: 8 }}>
                <button
                  className="btn btn-success"
                  onClick={handleApprovePr}
                  disabled={isApproving || verificationStatus !== null}
                >
                  <CheckCircle2 size={16} />
                  {podStatus === 'Healed'
                    ? 'Merged & Healed'
                    : verificationStatus === 'verifying'
                      ? 'Verifying...'
                      : isApproving
                        ? 'Merging...'
                        : 'Approve & Merge GitOps PR'}
                </button>
                {verificationStatus !== null && (
                  <button
                    className="btn btn-warning"
                    onClick={handleRollbackPr}
                    disabled={isRollingBack || rollbackInfo !== null}
                  >
                    <RotateCcw size={16} />
                    {rollbackInfo
                      ? 'Rollback PR Open'
                      : isRollingBack
                        ? 'Rolling back...'
                        : 'One-Click Rollback'}
                  </button>
                )}
              </div>
            </div>
          )}

          {rollbackInfo && /^https?:\/\//i.test(rollbackInfo.rollback_pr_url || '') && (
            <div className="pr-banner" style={{ marginTop: 8 }}>
              <div>
                <RotateCcw size={16} style={{ verticalAlign: 'middle', marginRight: 6 }} />
                Rollback Branch <code>{rollbackInfo.rollback_branch}</code> •{' '}
                <a href={rollbackInfo.rollback_pr_url} target="_blank" rel="noopener noreferrer">
                  {rollbackInfo.dry_run ? 'Dry-Run Rollback PR' : 'View Rollback PR'}
                </a>
              </div>
            </div>
          )}
        </section>
      </main>
    </div>
  )
}
