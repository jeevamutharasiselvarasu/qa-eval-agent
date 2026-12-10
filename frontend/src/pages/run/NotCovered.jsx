import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Download, FlaskConical, CircleDashed, PlusCircle } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, Empty, Loading, useLoad } from '../../components/ui.jsx'
import { TypeBadge } from './TestCases.jsx'

const KIND_STYLE = {
  'Boundary value': ['#175cd3', '#e8f0fe'], 'Negative value': ['#b42318', '#fdecea'],
  'Error condition': ['#9a5b05', '#fff3dd'], 'Edge case': ['#475467', '#f2f4f7'],
}

/** Test cases whose situation has no record in the uploaded data: they are not executed and not counted in any
 *  percentage. Synthetic source and target data recreates them (boundary values, negative values, error conditions). */
export default function NotCovered() {
  const { runId, meta } = useRun()
  const [dc] = useLoad(() => api.get(`/runs/${runId}/data-coverage`), [runId])
  const [syn, setSyn] = useState(null)
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(null)
  const canGenerate = meta?.role !== 'viewer'
  const navigate = useNavigate()
  const startRun = async () => {
    setBusy('new'); setErr(null)
    try {
      const r = await api.post(`/runs/${runId}/synthetic-data/new-run`)
      navigate(`/runs/${r.run_id}/profiling`)
    } catch (e) { setErr(e.message) } finally { setBusy(null) }
  }
  const go = async (what) => {
    setBusy(what); setErr(null)
    try {
      if (what === 'gen') setSyn(await api.post(`/runs/${runId}/synthetic-data`))
      else await api.download(`/runs/${runId}/synthetic-data/download`, `${runId}_synthetic_test_data.zip`)
    } catch (e) { setErr(e.message) } finally { setBusy(null) }
  }
  if (!dc) return <Card title="Not covered data"><Loading rows={4} /></Card>
  const fate = Object.fromEntries([...(syn?.recreated || []), ...(syn?.still_not_covered || [])].map(x => [x.test_case, x]))
  const list = dc.not_covered
  return (
    <div className="col">
      <Card title={<span className="row gap-s"><CircleDashed size={16} color="var(--blocked)" /><h3>Test cases not covered by the current data ({list.length})</h3></span>}
        sub="The uploaded data has no record in the situation these test cases check, so they are not executed, not shown with the results and not counted in any percentage. Generate synthetic data to recreate them, then upload the source and target files into a new run."
        actions={canGenerate && list.length > 0 && <div className="row wrap gap-s">
          <Btn icon={FlaskConical} busy={busy === 'gen'} onClick={() => go('gen')}>{syn ? 'Regenerate synthetic data' : 'Generate synthetic data'}</Btn>
          <Btn className="primary" icon={Download} busy={busy === 'dl'} onClick={() => go('dl')}>Download source and target</Btn></div>} flush>
        {list.length > 0 && <div className="card-b">
          <div className="small"><b>How to use the synthetic data</b></div>
          <ol className="small" style={{ margin: '6px 0 0', paddingLeft: 20 }}>
            <li><b>Generate</b> the synthetic source files (they contain the situations listed below).</li>
            <li>Run <b>your pipeline</b> (the code under test) on those source files. The synthetic target in the download is what the reference SQL (or, standalone, the source copied as configured) produces: use it only to compare by eye, never as the target under test.</li>
            <li><b>Start a new run on the synthetic sources</b>: it copies this run's setup (requirements, SQL, configuration, data contract) and uploads the synthetic sources. Upload your pipeline's output there as the target and run the tests.</li>
          </ol>
          {canGenerate && <div className="row mt-s"><Btn icon={PlusCircle} busy={busy === 'new'} onClick={startRun}>Start a new run on the synthetic sources</Btn></div>}
        </div>}
        {err && <div className="card-b"><Alert kind="err">{err}</Alert></div>}
        {syn && <div className="card-b row wrap gap-s small">
          <span className="muted">Synthetic data:</span>
          {Object.entries(syn.sources).map(([f, n]) => <span key={f} className="chip">source {f}: {n} rows</span>)}
          <span className="chip">target {syn.target.file}: {syn.target.rows} rows</span>
          {Object.entries(syn.records).map(([k, n]) => <span key={k} className="badge" style={{ color: KIND_STYLE[k][0], background: KIND_STYLE[k][1] }}>{k}s: {n}</span>)}
          {syn.mode === 'JIRA' && !syn.approved && <span className="tiny muted">The target was produced by SQL v{syn.version}, which is not approved yet.</span>}
        </div>}
        {!list.length ? <Empty>Every test case is covered by the uploaded data.</Empty> : <div className="tw"><table className="t">
          <thead><tr><th>Test case</th><th>Type</th><th>Situation not in the data</th><th>Synthetic data</th></tr></thead>
          <tbody>{list.map(i => {
            const f = fate[i.test_case]
            return (
              <tr key={i.test_case}>
                <td><span className="mono tiny">{i.test_case}</span><div className="small">{i.title}</div></td>
                <td><TypeBadge t={i.test_type} /></td>
                <td className="small">{i.situation}</td>
                <td className="small nowrap">{!f ? <span className="muted">not generated yet</span> : f.synthetic_records > 0
                  ? <Badge s="PASS">recreated · {f.synthetic_records} record{f.synthetic_records === 1 ? '' : 's'}</Badge>
                  : <span title={f.why_synthetic}><Badge s="FAIL">not recreated</Badge></span>}</td>
              </tr>)
          })}</tbody>
        </table></div>}
      </Card>
    </div>
  )
}
