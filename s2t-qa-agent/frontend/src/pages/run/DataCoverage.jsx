import { useState } from 'react'
import { Download, FlaskConical, CheckCircle2, CircleDashed } from 'lucide-react'
import { api } from '../../api.js'
import { Alert, Badge, Btn, Card, Loading, useLoad } from '../../components/ui.jsx'

const KIND_STYLE = {
  'Boundary value': ['#175cd3', '#e8f0fe'], 'Negative value': ['#b42318', '#fdecea'],
  'Error condition': ['#9a5b05', '#fff3dd'], 'Edge case': ['#475467', '#f2f4f7'],
}

function Tile({ label, pct, detail, accent }) {
  return (
    <div className="cov-meter" style={accent ? { borderColor: '#9fb0f5' } : {}}>
      <div className="small muted">{label}</div>
      <div style={{ fontSize: 26, fontWeight: 650 }}>{pct === null || pct === undefined ? '–' : `${pct}%`}</div>
      <div className="bar" aria-hidden="true"><span style={{ width: `${pct || 0}%`, background: pct >= 90 ? 'var(--pass)' : pct >= 60 ? 'var(--blocked)' : 'var(--fail)' }} /></div>
      <div className="tiny muted mt-s">{detail}</div>
    </div>
  )
}

/** Data-validation test cases covered / not covered by the uploaded data, overall coverage, and the synthetic data
 *  that recreates the ones the data does not cover (boundary values, negative values, error conditions). */
export default function DataCoverage({ runId, refreshKey = 0, canGenerate = true }) {
  const [dc] = useLoad(() => api.get(`/runs/${runId}/data-coverage`), [runId, refreshKey])
  const [syn, setSyn] = useState(null)
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(null)
  const go = async (what) => {
    setBusy(what); setErr(null)
    try {
      if (what === 'gen') setSyn(await api.post(`/runs/${runId}/synthetic-data`))
      else await api.download(`/runs/${runId}/synthetic-data/download`, `${runId}_synthetic_test_data.zip`)
    } catch (e) { setErr(e.message) } finally { setBusy(null) }
  }
  if (!dc) return <Card title="Data coverage"><Loading rows={3} /></Card>
  if (!dc.test_cases) return null
  const fate = Object.fromEntries([...(syn?.recreated || []), ...(syn?.still_not_covered || [])].map(x => [x.test_case, x]))
  const c = syn?.coverage
  return (
    <Card title="Data coverage"
      sub="Which data-validation test cases the uploaded data covers: a test case is covered when the data has at least one record in its situation. Verification test cases check the files themselves, so they count as covered. No run is needed."
      actions={canGenerate && <div className="row wrap gap-s">
        <Btn icon={FlaskConical} busy={busy === 'gen'} onClick={() => go('gen')}>{syn ? 'Regenerate synthetic data' : `Generate synthetic data${dc.not_covered.length ? ` for ${dc.not_covered.length} not covered` : ''}`}</Btn>
        <Btn className="primary" icon={Download} busy={busy === 'dl'} onClick={() => go('dl')}>Download files</Btn></div>}>
      {err && <Alert kind="err">{err}</Alert>}
      <div className="cov-grid">
        <Tile label="Overall coverage · current data" pct={dc.overall_pct} accent
          detail={`${dc.verification + dc.covered.length} of ${dc.test_cases} test cases (${dc.verification} verification + ${dc.covered.length} data validation)`} />
        <Tile label="Data-validation coverage · current data" pct={dc.validation_pct}
          detail={`${dc.covered.length} of ${dc.validation} covered · ${dc.not_covered.length} not covered`} />
        <Tile label="Overall coverage · with synthetic data" pct={c ? c.overall_with_synthetic_pct : null} accent
          detail={c ? `${c.recreated_by_synthetic_data} of ${c.not_covered_by_current_data} not-covered test cases recreated${c.still_not_covered ? ` · ${c.still_not_covered} still not covered` : ''} · data validation ${c.validation_with_synthetic_pct}%`
            : dc.not_covered.length ? 'Generate synthetic data to recreate the test cases the current data does not cover' : 'The current data covers every test case'} />
      </div>
      {syn && <div className="row wrap gap-s mt small">
        {Object.entries(syn.records).map(([k, n]) => <span key={k} className="badge" style={{ color: KIND_STYLE[k][0], background: KIND_STYLE[k][1] }}>{k}s: {n}</span>)}
        {Object.entries(syn.sources).map(([f, n]) => <span key={f} className="chip">{f}: {n} rows</span>)}
        <span className="chip">{syn.target.file}: {syn.target.rows} rows</span>
        <span className="tiny muted">The zip also has error-condition files (invalid values, wrong number of fields) for the file and data-type checks.</span>
      </div>}
      {syn && syn.mode === 'JIRA' && !syn.approved && <div className="mt-s"><Alert kind="warn">The synthetic target was produced by SQL v{syn.version}, which is not approved yet.</Alert></div>}
      <div className="cov-lists mt">
        <div>
          <h4 className="row gap-s"><CheckCircle2 size={15} color="var(--pass)" />Covered by the current data ({dc.covered.length})</h4>
          <div className="tw cov-list"><table className="t">
            <thead><tr><th>Test case</th><th>Situation</th><th className="num">Records</th></tr></thead>
            <tbody>{dc.covered.map(i => <tr key={i.test_case}><td><span className="mono tiny">{i.test_case}</span><div className="small">{i.title}</div></td>
              <td className="small">{i.situation}</td><td className="num">{i.records}</td></tr>)}
              {!dc.covered.length && <tr><td colSpan={3} className="muted small">None.</td></tr>}</tbody>
          </table></div>
        </div>
        <div>
          <h4 className="row gap-s"><CircleDashed size={15} color="var(--blocked)" />Not covered by the current data ({dc.not_covered.length})</h4>
          <div className="tw cov-list"><table className="t">
            <thead><tr><th>Test case</th><th>Situation</th><th>Synthetic data</th></tr></thead>
            <tbody>{dc.not_covered.map(i => {
              const f = fate[i.test_case]
              return (<tr key={i.test_case}><td><span className="mono tiny">{i.test_case}</span><div className="small">{i.title}</div></td>
                <td className="small">{i.situation}</td>
                <td className="small">{!f ? <span className="muted">not generated yet</span> : f.synthetic_records > 0
                  ? <Badge s="PASS">recreated · {f.synthetic_records} record{f.synthetic_records === 1 ? '' : 's'}</Badge>
                  : <span title={f.why_synthetic}><Badge s="FAIL">still not covered</Badge></span>}</td></tr>)
            })}
              {!dc.not_covered.length && <tr><td colSpan={3} className="muted small">None: every situation occurs in the uploaded data.</td></tr>}</tbody>
          </table></div>
        </div>
      </div>
    </Card>
  )
}
