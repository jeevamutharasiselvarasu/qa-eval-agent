import { createContext, useContext, useEffect } from 'react'
import { Link, Navigate, Route, Routes, useNavigate, useParams } from 'react-router-dom'
import { ArrowLeft, ArrowRight, Check, ChevronRight } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Loading, ModeBadge, PageHeader, StatePill, fmtDate, useLoad } from '../components/ui.jsx'
import { flowFor, isStandalone, stepState } from './run/flow.js'
import Configure from './run/Configure.jsx'
import Overview, { stepCard } from './run/Overview.jsx'
import Requirements from './run/Requirements.jsx'
import Profiling from './run/Profiling.jsx'
import TransformationStudio from './run/TransformationStudio.jsx'
import TestCases from './run/TestCases.jsx'
import Results from './run/Results.jsx'
import Report from './run/Report.jsx'
import AuditTrail from './run/AuditTrail.jsx'
import NotCovered from './run/NotCovered.jsx'
import Defects from './run/Defects.jsx'
import DevCheck from './run/DevCheck.jsx'

export const RunCtx = createContext(null)

export const useRun = () => useContext(RunCtx)

// the tools next to the straight flow (the steps come from flow.js)
export const TOOLS = [['dev-check', 'Dev code check'], ['defects', 'Defects'], ['not-covered', 'Not covered data'], ['profiling', 'Data files'], ['audit', 'Audit']]
/** Tools listed for a run: standalone runs list only Data files and Audit (no Jira, SQL or synthetic data there). */
const STANDALONE_TOOLS = new Set(['profiling', 'audit'])
export const toolsFor = (run) => (isStandalone(run) ? TOOLS.filter(([k]) => STANDALONE_TOOLS.has(k)) : TOOLS)

/** Slim bar on every page of a run except the hub: back to the hub, where you are, Back / Next between steps,
 *  and a "Go to" menu to jump straight to any other step or tool. */
function RunBar({ runId, flow, done, current, tools }) {
  const nav = useNavigate()
  const i = flow.findIndex(s => s.key === current)
  const step = flow[i], prev = step && flow[i - 1], next = step && flow[i + 1]
  const tool = TOOLS.find(([k]) => k === current)
  const st = step && done[step.key]
  const all = [['overview', 'Run hub'], ...flow.map(f => [f.key, `Step ${f.n} · ${f.label}`]), ...tools]
  return (
    <div className="runbar">
      <Link className="runbar-hub" to={`/runs/${runId}/overview`}><ArrowLeft size={14} />Run hub</Link>
      <span className="runbar-where">
        {step ? <><span className="muted">Step {step.n} of {flow.length}</span><span className="runbar-dot" aria-hidden="true">·</span><b>{step.label}</b>{st?.done && <Check size={13} strokeWidth={3} color="var(--pass)" aria-label="done" />}</>
          : <><span className="muted">Tool</span><span className="runbar-dot" aria-hidden="true">·</span><b>{tool ? tool[1] : current}</b></>}
      </span>
      <span className="grow" />
      {prev && <Link className="btn ghost sm" to={`/runs/${runId}/${prev.key}`} title="Only needed if you want to change something"><ArrowLeft size={13} />{prev.label}</Link>}
      {next && (st?.done
        ? <Link className="btn primary sm" to={`/runs/${runId}/${next.key}`}>Next: {next.label}<ArrowRight size={13} /></Link>
        : <span className="btn primary sm" aria-disabled="true" title={st?.todo}>Next: {next.label}<ArrowRight size={13} /></span>)}
      <label className="runbar-go">
        <span className="sr-only">Go to</span>
        <select value={all.some(([k]) => k === current) ? current : ''} onChange={e => nav(`/runs/${runId}/${e.target.value}`)} aria-label="Go to">
          {!all.some(([k]) => k === current) && <option value="">Go to…</option>}
          {all.map(([k, l]) => <option key={k} value={k}>{l}{done[k]?.done ? ' ✓' : ''}</option>)}
        </select>
      </label>
      {next && !st?.done && st?.todo && <div className="runbar-hint tiny muted">{st.todo}</div>}
    </div>
  )
}

/** The hub's header line: how many steps are done, and the button for the next one. */
function HubProgress({ run, runId, flow, done }) {
  const n = flow.filter(f => done[f.key]?.done).length
  const next = flow.find(f => !done[f.key]?.done)
  const card = next && stepCard(run, next, false, true, flow)
  return (
    <div className="hub-progress">
      <div className="hub-progress-l">
        <div className="row between small"><b>{n} of {flow.length} steps done</b>{next ? <span className="hp-next">Next: {next.title.toLowerCase()}</span> : <span className="hp-next">All steps done</span>}</div>
        <div className="hp-bar" role="progressbar" aria-label="Steps done" aria-valuemin={0} aria-valuemax={flow.length} aria-valuenow={n}><span style={{ width: `${(100 * n) / flow.length}%` }} /></div>
      </div>
      {next
        ? <Link className="btn primary" to={`/runs/${runId}/${next.key}`}>{card.action}<ArrowRight size={14} /></Link>
        : <Link className="btn primary" to={`/runs/${runId}/report`}>Open the report<ArrowRight size={14} /></Link>}
    </div>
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
      <PageHeader className={`run-head ${current === 'overview' ? 'is-hub' : ''}`} title={run.name} docTitle={`${label} · ${run.name}`}
        extra={current === 'overview' && <HubProgress run={run} runId={runId} flow={flow} done={done} />}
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
      {current !== 'overview' && <RunBar runId={runId} flow={flow} done={done} current={current} tools={toolsFor(run)} />}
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
        <Route path="report" element={<Report />} />
        <Route path="audit" element={<AuditTrail />} />
        <Route path="not-covered" element={<NotCovered />} />
        <Route path="defects" element={<Defects />} />
        <Route path="dev-check" element={<DevCheck />} />
      </Routes>
      </div>
    </RunCtx.Provider>
  )
}
