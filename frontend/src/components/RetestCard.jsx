import { useState } from 'react'
import { RotateCcw, ArrowRight } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, useLoad } from './ui.jsx'

const GROUPS = [
  ['fixed', 'Fixed', 'PASS'], ['still_failing', 'Still failing', 'FAIL'], ['new_failures', 'New failures', 'FAIL'],
  ['still_passing', 'Still passing', ''], ['newly_run', 'Run for the first time', 'info'], ['not_run_again', 'Not run again', 'SKIPPED'],
]

/** Re-test after a fix: run the failed tests again with their related tests, and compare with the previous run. */
export default function RetestCard({ runId, refreshKey, canRun = true, hasFailures, onStarted }) {
  const [cmp] = useLoad(() => api.get(`/runs/${runId}/executions/compare`), [runId, refreshKey])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const [open, setOpen] = useState(null)
  const start = async () => {
    setBusy(true); setErr(null)
    try { const r = await api.post(`/runs/${runId}/retest`); onStarted?.(r) } catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  if (!cmp?.head && !hasFailures) return null
  return (
    <Card title="Re-test after a fix" sub="After the developer delivers a fix, upload the new target and re-test: the failed tests run again together with the tests on the same columns, acceptance criteria and defects. The result is compared with the previous run, and the defects are verified."
      actions={canRun && hasFailures && <Btn className="primary" icon={RotateCcw} busy={busy} onClick={start}>Re-test failed and related tests</Btn>}>
      {err && <Alert kind="err">{err}</Alert>}
      {cmp?.base ? <>
        <div className="small mb-s"><span className="mono">{cmp.base}</span> <ArrowRight size={12} /> <span className="mono">{cmp.head}</span>
          {cmp.inputs_changed?.length > 0 && <span className="muted"> · changed files: {cmp.inputs_changed.map(k => k.split(':')[0]).join(', ')}</span>}
          {!cmp.same_sql && <span className="muted"> · the SQL changed too</span>}</div>
        <div className="row wrap gap-s">{GROUPS.filter(([k]) => cmp.counts[k]).map(([k, label, s]) => (
          <button key={k} className={`chip small ${open === k ? 'on' : ''}`} onClick={() => setOpen(open === k ? null : k)}><Badge s={s}>{cmp.counts[k]}</Badge> {label}</button>))}</div>
        {open && <ul className="small mt-s" style={{ paddingLeft: 18 }}>{cmp[open].map(x => <li key={x.test_case}><span className="mono tiny">{x.test_case}</span> {x.title} <span className="tiny muted">({x.before || '–'} → {x.after || '–'})</span></li>)}</ul>}
      </> : <div className="small muted">Only one run so far: the comparison appears after the next run.</div>}
      {canRun && hasFailures && <div className="tiny muted mt-s">Re-testing changes the test selection to these tests; choose Select all on the Test cases step for a full run.</div>}
    </Card>
  )
}
