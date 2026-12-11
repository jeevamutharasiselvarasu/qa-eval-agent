import { createContext, useContext, useEffect } from 'react'
import { Link, NavLink, Navigate, Route, Routes, useNavigate, useParams } from 'react-router-dom'
import { Check, ChevronRight } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Loading, ModeBadge, PageHeader, StatePill, fmtDate, useLoad } from '../components/ui.jsx'
import { flowFor, isStandalone, stepState } from './run/flow.js'
import Configure from './run/Configure.jsx'
import Overview from './run/Overview.jsx'
import Requirements from './run/Requirements.jsx'
import Profiling from './run/Profiling.jsx'
import TransformationStudio from './run/TransformationStudio.jsx'
import TestCases from './run/TestCases.jsx'
import Results from './run/Results.jsx'
import AuditTrail from './run/AuditTrail.jsx'
import NotCovered from './run/NotCovered.jsx'
import Defects from './run/Defects.jsx'
import DevCheck from './run/DevCheck.jsx'

export const RunCtx = createContext(null)

export const useRun = () => useContext(RunCtx)

// the tools next to the straight flow (the steps come from flow.js)
const TOOLS = [['dev-check', 'Dev code check'], ['defects', 'Defects'], ['not-covered', 'Not covered data'], ['profiling', 'Data files'], ['audit', 'Audit']]

/** One line under each step: where it stands. */
function stepStatus(run, key, done) {
  const c = run.counts || {}
  const st = run.standalone || {}
  const v = run.transformation_version
  const ex = run.last_execution
  switch (key) {
    case 'requirements':
      return done ? 'All clear' : c.open_items ? `${c.open_items} item(s) need your input` : 'Waiting for the SQL'
    case 'configure':
      return done ? 'Saved' : st.configured ? 'Save it again' : 'To do'
    case 'studio':
      return !v ? 'Not generated yet' : run.approvals?.TRANSFORMATION?.status === 'APPROVED' ? `v${v.version} approved` : `v${v.version} to approve`
    case 'tests':
      return c.test_cases ? `${c.test_cases} test cases${c.executions ? ' · run' : ''}` : 'Not built yet'
    case 'results':
      return !ex ? 'Not run yet' : ['QUEUED', 'RUNNING'].includes(ex.status) ? 'Running…' : `${ex.PASS} pass · ${ex.FAIL + ex.ERROR} fail`
    default:
      return ''
  }
}

/** Count shown next to a tool: red when it needs attention. */
function toolCount(run, key) {
  const c = run.counts || {}
  if (key === 'dev-check' && run.dev_check) return run.dev_check.status === 'FAILED' ? ['!', 'bad', 'The last round could not run'] : run.dev_check.failed ? [run.dev_check.failed, 'bad', 'Failures in the last round'] : ['✓', 'ok', 'No failure in the last round']
  if (key === 'defects' && c.defects_open) return [c.defects_open, 'bad', 'Open defects']
  if (key === 'profiling' && (c.sources || c.targets)) return [(c.sources || 0) + (c.targets || 0), '', 'Files']
  return null
}

function RunNav({ run, runId, flow, done, current }) {
  const nav = useNavigate()
  const all = [['overview', 'Overview'], ...flow.map(f => [f.key, `Step ${f.n} of ${flow.length} · ${f.label}`]), ...TOOLS]
  return (
    <>
      <nav className="run-rail" aria-label="Run">
        <NavLink to={`/runs/${runId}/overview`} className="rail-link">Overview</NavLink>
        <div className="rail-h">Steps</div>
        <ol className="rail-steps">
          {flow.map(f => {
            const ok = !!done[f.key]?.done
            return (
              <li key={f.key}>
                <NavLink to={`/runs/${runId}/${f.key}`} className={`rail-step ${ok ? 'done' : ''}`}>
                  <span className="rail-n" aria-hidden="true">{ok ? <Check size={12} strokeWidth={3} /> : f.n}</span>
                  <span className="rail-l"><b>{f.label}</b><small>{stepStatus(run, f.key, ok)}</small></span>
                  {f.key === 'requirements' && run.counts.open_items > 0 && <Badge s="OPEN" title="Items that need your input">{run.counts.open_items}</Badge>}
                  {f.key === 'studio' && ['PENDING', 'STALE'].includes(run.approvals?.TRANSFORMATION?.status) && !!run.transformation_version && <Badge s="PENDING" title="Waiting for approval">To approve</Badge>}
                </NavLink>
              </li>)
          })}
        </ol>
        <div className="rail-h">Tools</div>
        {TOOLS.map(([k, l]) => {
          const n = toolCount(run, k)
          return <NavLink key={k} to={`/runs/${runId}/${k}`} className="rail-link">{l}{n && <span className={`rail-count ${n[1]}`} title={n[2]}>{n[0]}</span>}</NavLink>
        })}
      </nav>
      <label className="run-picker field">
        <span className="sr-only">Go to</span>
        <select value={current} onChange={e => nav(`/runs/${runId}/${e.target.value}`)} aria-label="Go to">
          {all.map(([k, l]) => <option key={k} value={k}>{l}{done[k]?.done ? ' ✓' : ''}</option>)}
        </select>
      </label>
    </>
  )
}

export default function RunWorkspace({ meta }) {
  const { runId, '*': sub } = useParams()
  const current = (sub || 'overview').split('/')[0]
  const [run, reload, err] = useLoad(() => api.get(`/runs/${runId}`), [runId])
  useEffect(() => { reload() }, [current, reload]) // counts in the navigation stay current
  if (err) return <Alert kind="err">{err}</Alert>
  if (!run) return <Loading rows={4} />
  const done = stepState(run)
  const sa = isStandalone(run)
  const flow = flowFor(run)
  const label = sa ? 'Standalone' : run.jira_key
  return (
    <RunCtx.Provider value={{ run, reload, runId, meta }}>
      <PageHeader title={run.name} docTitle={`${label} · ${run.name}`}
        crumbs={<><Link to="/runs">Run history</Link><ChevronRight size={13} /><span>{label}</span></>}
        meta={<>
          <StatePill state={run.status} />
          {run.exception_state && <StatePill state={run.exception_state} />}
          <ModeBadge run={run} />
          {!sa && <><span>Jira <b className="mono" style={{ color: 'var(--text-2)' }}>{run.jira_key}</b></span><span className="sep" /></>}
          <span>Created by {run.created_by} · {fmtDate(run.created_at)}</span><span className="sep" />
          <span className="mono">{run.id}</span>
          {run.project !== 'default' && <><span className="sep" /><span>Project {run.project}</span></>}
        </>} />
      <div className={`run-layout ${current === 'overview' ? 'is-hub' : ''}`}>
        <RunNav run={run} runId={runId} flow={flow} done={done} current={current} />
        <div className="run-main">
      <Routes>
        <Route index element={<Navigate to="overview" replace />} />
        <Route path="configure" element={sa ? <Configure /> : <Navigate to="../requirements" replace />} />
        <Route path="overview" element={<Overview />} />
        <Route path="requirements" element={sa ? <Navigate to="../configure" replace /> : <Requirements />} />
        <Route path="profiling" element={<Profiling />} />
        <Route path="mapping" element={<Navigate to="../requirements" replace />} />
        <Route path="studio" element={sa ? <Navigate to="../configure" replace /> : <TransformationStudio />} />
        <Route path="tests" element={<TestCases />} />
        <Route path="review" element={<Navigate to="../tests" replace />} />
        <Route path="results" element={<Results />} />
        <Route path="approvals" element={<Navigate to="../tests" replace />} />
        <Route path="execution" element={<Navigate to="../results" replace />} />
        <Route path="report" element={<Navigate to="../results" replace />} />
        <Route path="audit" element={<AuditTrail />} />
        <Route path="not-covered" element={<NotCovered />} />
        <Route path="defects" element={<Defects />} />
        <Route path="dev-check" element={<DevCheck />} />
      </Routes>
        </div>
      </div>
    </RunCtx.Provider>
  )
}
