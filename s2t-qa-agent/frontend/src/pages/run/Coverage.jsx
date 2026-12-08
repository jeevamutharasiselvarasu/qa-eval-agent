import { useState } from 'react'
import { ShieldCheck, Database, Scale } from 'lucide-react'
import { api } from '../../api.js'
import { Btn, Card, Loading, ResultBar, useAction, useLoad } from '../../components/ui.jsx'

export const VV_ORDER = ['VALIDATION', 'VERIFICATION'] // validation first: it carries more weight
export const VV = {
  VERIFICATION: { label: 'Verification', short: 'Verif.', icon: ShieldCheck, color: '#4054d6', bg: '#eef0fd',
    text: 'Is the target file built right? File, schema, record count, keys, duplicates and data types.' },
  VALIDATION: { label: 'Validation', short: 'Valid.', icon: Database, color: '#0f7b63', bg: '#e6f5f0',
    text: 'Is the data right? Values, missing and extra records, business rules, edge cases, statistics and your rules.' },
}

export function VVBadge({ v }) {
  const s = VV[v]
  if (!s) return null
  return <span className="badge" style={{ background: s.bg, color: s.color, border: `1px solid ${s.color}33` }} title={s.text}>{s.label}</span>
}

/** Result bar over the test cases covered by the data only (the not-covered ones are left out). */
export function inScopeBar(c) {
  const r = c.results, total = c.test_cases - (c.not_covered ?? 0)
  return { total, PASS: r.PASS, FAIL: r.FAIL, BLOCKED: r.BLOCKED, ERROR: r.ERROR, NOT_EXECUTED: Math.max(0, total - r.PASS - r.FAIL - r.BLOCKED - r.ERROR) }
}

function Meter({ label, pct, detail, hint }) {
  const has = pct !== null && pct !== undefined
  const color = !has ? 'var(--border-strong)' : pct >= 90 ? 'var(--pass, #1a7f4b)' : pct >= 60 ? 'var(--blocked, #b7791f)' : 'var(--fail, #c0392b)'
  return (
    <div className="cov-meter" title={hint || ''}>
      <div className="small muted">{label}</div>
      <div style={{ fontSize: 26, fontWeight: 650, letterSpacing: '-0.02em' }}>{has ? `${pct}%` : '–'}</div>
      <div className="bar" aria-hidden="true"><span style={{ width: `${has ? pct : 0}%`, background: color }} /></div>
      <div className="tiny muted mt-s">{detail}</div>
    </div>
  )
}

/** Verification / validation split and the coverage percentages (latest finished execution). */
function Weights({ runId, weighted, onSaved }) {
  const [open, setOpen] = useState(false)
  const [v, setV] = useState(weighted.weights.VALIDATION)
  const [busy, act] = useAction()
  if (!open) return <button className="btn sm ghost" onClick={() => { setV(weighted.weights.VALIDATION); setOpen(true) }} aria-label="Change weights"><Scale size={13} />Weights</button>
  const save = () => act('w', async () => { onSaved(await api.put(`/runs/${runId}/vv-weights`, { validation: Number(v) })); setOpen(false) }, 'Weights saved')
  return (
    <span className="row wrap gap-s small">
      <label className="row gap-s">Validation <input type="range" min="50" max="100" step="5" value={v} onChange={e => setV(e.target.value)} aria-label="Validation weight" /></label>
      <b>{v}%</b><span className="muted">· verification {100 - v}%</span>
      <Btn className="sm primary" busy={busy === 'w'} onClick={save}>Save</Btn>
      <button className="btn sm" onClick={() => setOpen(false)}>Cancel</button>
    </span>)
}

export default function Coverage({ runId, refreshKey = 0, title = 'Test coverage', canEdit = true }) {
  const [loaded] = useLoad(() => api.get(`/runs/${runId}/coverage`), [runId, refreshKey])
  const [saved, setSaved] = useState(null)
  const cov = saved && loaded && saved.execution_id === loaded.execution_id ? saved : loaded
  if (!cov) return <Card title={title}><Loading rows={2} /></Card>
  const ran = !!cov.execution_id
  const ac = cov.requirements?.acceptance_criteria
  const ex = cov.execution, ed = cov.edge_cases
  const nev = ex.not_evaluated || {}
  const w = cov.weighted
  return (
    <Card title={title} sub={ran ? `From execution ${cov.execution_id}.` : 'Run the test cases to measure execution and edge-case coverage.'}
      actions={canEdit && w && <Weights runId={runId} weighted={w} onSaved={setSaved} />}>
      <div className="cov-grid">
        {w && <Meter label="Weighted quality score" pct={w.score}
          detail={ran ? `${w.formula}${w.note ? `. ${w.note}` : ''}` : `Validation ${w.weights.VALIDATION}% · verification ${w.weights.VERIFICATION}% (after a run)`}
          hint="Pass rates weighted by class: validation (is the data right?) counts more than verification (is the file built right?)" />}
        {ac && <Meter label="Acceptance criteria tested" pct={ran ? ac.executed_pct : ac.tested_pct}
          detail={ran ? `${ac.executed} of ${ac.total} have a pass/fail result (${ac.passed} passed) · ${ac.tested} have test cases`
            : `${ac.tested} of ${ac.total} acceptance criteria have test cases`}
          hint="Jira acceptance criteria with at least one test case and, after a run, with at least one pass/fail result" />}
        <Meter label="Execution coverage" pct={ex.pct}
          detail={ran ? `${ex.evaluated} of ${ex.in_scope ?? ex.test_cases} covered test cases passed or failed · blocked ${nev.blocked || 0} · not run ${(nev.not_run || 0) + (nev.not_executed || 0)}${ex.not_covered ? ` · ${ex.not_covered} not covered by the data (not counted)` : ''}`
            : `${ex.test_cases} test cases, ${ex.selected} selected${ex.not_covered ? ` · ${ex.not_covered} not covered by the data (not counted)` : ''}`}
          hint="Test cases that produced a pass or fail result, out of the test cases covered by the uploaded data. Test cases whose situation is not in the data are left out." />
        <Meter label="Edge-case coverage" pct={ed.pct}
          detail={ran ? `${ed.in_data} of ${ed.edge_case_tests} edge cases occur in the uploaded data${ed.not_in_data ? ` · ${ed.not_in_data} not in the data` : ''}`
            : `${ed.edge_case_tests} edge-case tests`}
          hint="Edge-case tests whose situation exists in the uploaded data. The rest are reported as not in the data, never as passed." />
      </div>
      <div className="tw mt"><table className="t">
        <thead><tr><th>Class</th><th className="num">Weight</th><th>What it checks</th><th className="num">Test cases</th><th className="num" title="Situation not in the uploaded data: left out of the percentages">Not covered</th><th>Results</th><th className="num">Pass rate</th><th className="num">Executed</th></tr></thead>
        <tbody>{VV_ORDER.map(k => {
          const c = cov.classes[k]
          return (
            <tr key={k}>
              <td><VVBadge v={k} /></td>
              <td className="num">{w ? `${w.weights[k]}%` : '–'}</td>
              <td className="small muted" style={{ maxWidth: 360 }}>{VV[k].text}</td>
              <td className="num">{c.test_cases}</td>
              <td className="num">{c.not_covered ?? 0}</td>
              <td>{ran ? <ResultBar s={inScopeBar(c)} />
                : <span className="tiny muted">not run yet</span>}</td>
              <td className="num">{c.pass_rate === null ? '–' : `${c.pass_rate}%`}</td>
              <td className="num">{c.executed_pct === null || !ran ? '–' : `${c.executed_pct}%`}</td>
            </tr>)
        })}</tbody>
      </table></div>
      <div className="tiny muted mt-s">Pass rates, executed percentages and the weighted score count only the test cases covered by the uploaded data; test cases whose situation is not in the data are left out.</div>
      {ran && ed.missing?.length > 0 && <details className="mt"><summary className="small">Edge cases not in the uploaded data ({ed.missing.length})</summary>
        <ul className="small mt-s">{ed.missing.map(m => <li key={m.test_case}><span className="mono">{m.test_case}</span>: {m.edge_case}</li>)}</ul>
        <div className="tiny muted">To cover them, add such records to the source and target files (or use the synthetic test data).</div></details>}
      {cov.requirements?.requirements?.untested?.length > 0 && <details className="mt"><summary className="small">Requirements without a test case ({cov.requirements.requirements.untested.length})</summary>
        <ul className="small mt-s">{cov.requirements.requirements.untested.map(u => <li key={u.ref}><span className="mono">{u.ref}</span>: {u.text}</li>)}</ul></details>}
    </Card>
  )
}
