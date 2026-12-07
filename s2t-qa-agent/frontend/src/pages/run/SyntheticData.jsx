import { useState } from 'react'
import { Download, FlaskConical } from 'lucide-react'
import { api } from '../../api.js'
import { Alert, Badge, Btn, Card } from '../../components/ui.jsx'

// Jira runs: synthetic source and target files that contain every negative and edge case of the test pack.
export default function SyntheticData({ runId }) {
  const [s, setS] = useState(null)
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(null)
  const run = async (what) => {
    setBusy(what); setErr(null)
    try {
      if (what === 'gen') setS(await api.post(`/runs/${runId}/synthetic-data`))
      else await api.download(`/runs/${runId}/synthetic-data/download`, `${runId}_synthetic_test_data.zip`)
    } catch (e) { setErr(e.message) } finally { setBusy(null) }
  }
  return (
    <Card title={<span className="row gap-s"><FlaskConical size={15} /><h3>Synthetic test data</h3></span>}
      sub="Source files with every negative and edge case of the test pack (nulls, blanks, odd text, zero / negative / large numbers, date boundaries, duplicate and null keys, unmatched and multiple matches, rows the filter excludes) and the target the SQL produces from them. No uploaded record is copied."
      actions={<div className="row gap-s">
        <Btn icon={FlaskConical} busy={busy === 'gen'} onClick={() => run('gen')}>{s ? 'Regenerate' : 'Generate'}</Btn>
        <Btn className="primary" icon={Download} busy={busy === 'dl'} onClick={() => run('dl')}>Download files</Btn></div>}>
      {err && <Alert kind="err">{err}</Alert>}
      {!s && !err && <div className="small muted">Generate to see what the files cover, or download them straight away (zip: sources, target, the list of edge-case records and the coverage per test case).</div>}
      {s && <div className="col gap-s">
        {!s.approved && <Alert kind="warn">The target was produced by SQL v{s.version}, which is not approved yet.</Alert>}
        <div className="row wrap gap-s small">
          {Object.entries(s.sources).map(([f, n]) => <span key={f} className="chip">{f}: {n} rows</span>)}
          <span className="chip">{s.target.file}: {s.target.rows} rows (SQL v{s.version}, {s.mode.toLowerCase()})</span>
          <span className="chip">{s.edge_records} edge-case records</span>
        </div>
        <div className="row gap-s small">
          <Badge s={s.covered === s.edge_case_tests ? 'PASS' : 'PENDING'}>{s.covered} of {s.edge_case_tests}</Badge>
          <span>edge-case test cases have at least one matching record in the synthetic data.</span>
        </div>
        {s.uncovered.length > 0 && <Alert kind="warn"><b>Not covered:</b> {s.uncovered.map(u => `${u.test_case} (${u.edge_case})`).join(' · ')}</Alert>}
        {s.type_changes.length > 0 && <Alert kind="warn"><b>Read with a different type:</b> {s.type_changes.join(' · ')}</Alert>}
        {s.target.missing_columns.length > 0 && <Alert kind="warn">The SQL does not produce {s.target.missing_columns.join(', ')}; those target columns are left empty.</Alert>}
        <div className="tiny muted">Tests that compare the target with the SQL pass on this data. Data-rule tests (for example a unique or non-null key) fail where the SQL does not handle a planted case, which shows what the SQL still has to handle.</div>
      </div>}
    </Card>
  )
}
