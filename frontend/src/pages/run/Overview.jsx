import { Link } from 'react-router-dom'
import { ArrowRight, Check, ClipboardList, Code2, Bug, CircleDashed, Database, History } from 'lucide-react'
import { api } from '../../api.js'
import { useRun, toolsFor } from '../RunWorkspace.jsx'
import { Badge, useLoad } from '../../components/ui.jsx'
import { flowFor, isStandalone, stepState } from './flow.js'

const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`

/** Badge, one line of detail and (for the next step) the button label of each step card. */
export function stepCard(run, step, done, isNext, flow) {
  const c = run.counts || {}
  const v = run.transformation_version
  const ex = run.last_execution
  const st = run.standalone || {}
  const sqlOk = run.approvals?.TRANSFORMATION?.status === 'APPROVED'
  const todo = isNext ? ['To do', 'info'] : ['Not started', '']
  switch (step.key) {
    case 'requirements':
      if (done) return { badge: ['Done', 'COMPLETED'], detail: `All clear · ${plural(c.requirements || 0, 'rule')} from Jira`, action: 'Open requirements' }
      return c.open_items
        ? { badge: ['Needs input', 'OPEN'], detail: `${plural(c.open_items, 'item')} ${c.open_items === 1 ? 'needs' : 'need'} your input`, action: 'Answer the open items' }
        : { badge: todo, detail: 'The SQL is generated once the requirements are complete', action: 'Open requirements' }
    case 'configure':
      if (done) return { badge: ['Done', 'COMPLETED'], detail: 'Configuration saved · test pack built', action: 'Open configuration' }
      return { badge: (st.config_problems || []).length || st.stale ? ['Out of date', 'STALE'] : todo,
        detail: !st.configured ? 'Key, column pairs, checks and rules' : (st.blockers || [])[0] || 'Save the configuration again', action: 'Configure' }
    case 'studio':
      if (!v) return { badge: ['Not ready', ''], detail: 'Generated from the requirements', action: 'Open SQL' }
      return { badge: sqlOk ? ['Approved', 'APPROVED'] : ['To approve', 'PENDING'],
        detail: `v${v.version} ${/USER|EDIT/i.test(v.origin || '') ? 'edited by hand' : 'generated from the requirements'}`, action: 'Review and approve' }
    case 'tests':
      if (done) return { badge: ['Done', 'COMPLETED'], detail: `${plural(c.test_cases || 0, 'test case')} · ${plural(c.executions, 'run')}`, action: 'Open test cases' }
      return { badge: todo, detail: c.test_cases ? `${c.test_cases} ready` : 'Built once the SQL is approved',
        action: run.approvals?.TEST_CASES?.status === 'APPROVED' || isStandalone(run) ? 'Run the tests' : 'Approve and run' }
    case 'results': {
      const prev = flow[flow.findIndex(s => s.key === 'results') - 1]
      if (!ex) return { badge: ['Not run', ''], detail: `Runs after step ${prev?.n}`, action: 'Open results' }
      if (['QUEUED', 'RUNNING'].includes(ex.status)) return { badge: ['Running', 'RUNNING'], detail: 'The tests are running', action: 'Watch the run' }
      return { badge: ex.FAIL + ex.ERROR ? ['Failures', 'FAIL'] : ['Passed', 'PASS'],
        detail: `${ex.PASS} pass · ${ex.FAIL + ex.ERROR} fail`, action: 'Review the results' }
    }
    case 'report': {
      if (done) return { badge: ['Ready', 'COMPLETED'], detail: `${plural(c.reports, 'report')} · Excel, HTML, JSON, Power BI`, action: 'Download the report' }
      return { badge: ex ? todo : ['Not ready', ''], detail: ex ? 'Generate the report files' : 'Created after the run', action: 'Generate the report' }
    }
    default:
      return { badge: todo, detail: '', action: 'Open' }
  }
}

/** Badge and one line of detail for each tool card. */
export function toolCards(run, notCovered) {
  const c = run.counts || {}
  const dc = run.dev_check, gp = run.golden_pack
  return [
    { key: 'dev-check', label: 'Dev code check', icon: Code2,
      badge: !dc ? null : dc.status === 'FAILED' ? ['Could not run', 'FAILED'] : dc.failed ? [plural(dc.failed, 'failure'), 'FAIL'] : ['Passed', 'PASS'],
      detail: dc ? `Round ${dc.round} · golden pack v${dc.pack_version ?? gp?.version ?? 1}` : gp ? `Golden pack v${gp.version} ready` : "Test the developers' code with a golden pack" },
    { key: 'defects', label: 'Defects', icon: Bug,
      badge: c.defects_open ? [`${c.defects_open} open`, 'OPEN'] : null,
      detail: c.defects_posted ? `${c.defects_posted} posted to Jira` : c.defects_open ? 'None posted to Jira yet' : 'No open defects' },
    { key: 'not-covered', label: 'Not covered data', icon: CircleDashed,
      badge: notCovered ? [String(notCovered), 'PENDING'] : null,
      detail: notCovered == null ? 'Test cases the data cannot check' : notCovered ? 'Synthetic data available' : 'Every test case is covered by the data' },
    { key: 'profiling', label: 'Data files', icon: Database, badge: null,
      detail: `${plural(c.sources || 0, 'source')} · ${plural(c.targets || 0, 'target')}` },
    { key: 'audit', label: 'Audit', icon: History, badge: null, detail: plural(c.audit_events || 0, 'event') },
  ]
}

/** The run's home page: one card per step (the next one highlighted with its action) and one per tool. */
export default function Overview() {
  const { run, runId } = useRun()
  const [dc] = useLoad(() => api.get(`/runs/${runId}/data-coverage`).catch(() => null), [runId, run.updated_at])
  const flow = flowFor(run)
  const state = stepState(run)
  const next = flow.find(s => !state[s.key]?.done)
  const shown = new Set(toolsFor(run).map(([k]) => k))
  const tools = toolCards(run, dc ? dc.not_covered?.length ?? 0 : null).filter(t => shown.has(t.key))
  return (
    <div className="hub">
      <section aria-labelledby="hub-steps">
        <h2 className="hub-h" id="hub-steps">Steps</h2>
        <div className="hub-grid">
          {flow.map(s => {
            const done = !!state[s.key]?.done
            const isNext = s === next
            const card = stepCard(run, s, done, isNext, flow)
            return (
              <div key={s.key} className={`hub-card ${isNext ? 'next' : ''} ${done ? 'done' : ''}`} data-testid={`step-${s.key}`}>
                <div className="hub-top">
                  <span className="hub-kicker">{done ? <Check size={12} strokeWidth={3} /> : null}Step {s.n}{isNext ? ' · Next' : ''}</span>
                  <Badge s={card.badge[1]}>{card.badge[0]}</Badge>
                </div>
                <Link className="hub-title stretch" to={`/runs/${runId}/${s.key}`}>{s.label}</Link>
                <div className="hub-detail">{card.detail}</div>
                {isNext && <Link className="btn primary hub-action" to={`/runs/${runId}/${s.key}`}>{card.action}<ArrowRight size={14} /></Link>}
              </div>
            )
          })}
        </div>
        {!next && <div className="small muted mt-s"><ClipboardList size={13} style={{ verticalAlign: -2 }} /> All steps are done. The report can be downloaded from Results &amp; report.</div>}
      </section>
      {tools.length > 0 && <section aria-labelledby="hub-tools">
        <h2 className="hub-h" id="hub-tools">Tools</h2>
        <div className="hub-grid tools">
          {tools.map(t => (
            <div key={t.key} className="hub-card tool" data-testid={`tool-${t.key}`}>
              <div className="hub-top">
                <t.icon size={16} className="hub-icon" aria-hidden="true" />
                {t.badge && <Badge s={t.badge[1]}>{t.badge[0]}</Badge>}
              </div>
              <Link className="hub-title stretch" to={`/runs/${runId}/${t.key}`}>{t.label}</Link>
              <div className="hub-detail">{t.detail}</div>
            </div>
          ))}
        </div>
      </section>}
      <p className="tiny muted">{isStandalone(run)
        ? 'Standalone validation: the target file is compared directly with one source file, column by column. No Jira ticket, requirements or transformation logic are used.'
        : 'The requirements are read from Jira and its attachments. When they are complete, the SQL and the test cases are generated for you.'}</p>
    </div>
  )
}
