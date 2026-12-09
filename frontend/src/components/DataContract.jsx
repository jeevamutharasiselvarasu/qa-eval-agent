import { useRef, useState } from 'react'
import { FileCheck2, Upload, Trash2, Download } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, Loading, useLoad } from './ui.jsx'

const yes = (v) => v ? <span title="yes">✓</span> : <span className="muted">–</span>

/** Optional target data contract: the agreed target structure. When present, verification checks the target file
 *  against it (declared types, length, precision, NOT NULL, primary key, allowed values, names and order). */
export default function DataContract({ runId, canEdit = true, onChange }) {
  const [view, reload] = useLoad(() => api.get(`/runs/${runId}/contract`), [runId])
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(null)
  const ref = useRef()
  const go = async (what, fn) => {
    setBusy(what); setErr(null)
    try { await fn(); reload(); onChange?.() } catch (e) { setErr(e.message) } finally { setBusy(null) }
  }
  const upload = (f) => go('up', () => { const fd = new FormData(); fd.append('file', f); return api.upload(`/runs/${runId}/contract`, fd) })
  const remove = () => go('del', () => api.del(`/runs/${runId}/contract`))
  if (!view) return <Card title="Target data contract"><Loading rows={2} /></Card>
  const c = view.contract
  const missing = c ? c.columns.filter(x => x.in_target === false) : []
  return (
    <Card title={<span className="row gap-s"><FileCheck2 size={16} /><h3>Target data contract <span className="muted small">(optional)</span></h3></span>}
      sub={c ? `From ${c.file}${c.table ? ` (table ${c.table})` : ''}: ${c.columns.length} columns. Verification checks the target file against this agreed structure; the test pack is rebuilt when it changes.`
        : 'Upload the agreed target structure: a schema sheet (CSV or Excel: column, data_type, nullable, primary_key, allowed_values, format) or a CREATE TABLE script. Verification then checks declared data types, text length, decimal precision, NOT NULL, primary key, allowed values, column names and order. Without one, the structure is compared with the expected target.'}
      actions={canEdit && <div className="row wrap gap-s">
        <button className="btn sm ghost" onClick={() => api.download('/contract-template', 'target_data_contract_template.csv')}><Download size={13} />Template</button>
        {c && <Btn className="danger" icon={Trash2} busy={busy === 'del'} onClick={remove}>Remove</Btn>}
        <Btn className={c ? '' : 'primary'} icon={Upload} busy={busy === 'up'} onClick={() => ref.current?.click()}>{c ? 'Replace contract' : 'Upload contract'}</Btn>
        <input ref={ref} type="file" hidden aria-label="Contract file" accept=".csv,.txt,.tsv,.xlsx,.xlsm,.sql,.ddl"
          onChange={e => { const f = e.target.files[0]; e.target.value = ''; if (f) upload(f) }} />
      </div>} flush>
      {err && <div className="card-b"><Alert kind="err">{err}</Alert></div>}
      {c && missing.length > 0 && <div className="card-b"><Alert kind="warn">{missing.length} contract column(s) are not in the target file {view.target_file}: {missing.map(x => x.name).join(', ')}. The verification tests will report it.</Alert></div>}
      {c && <div className="tw"><table className="t">
        <thead><tr><th>Column</th><th>Declared type</th><th>Not null</th><th>Primary key</th><th>Allowed values</th><th>Format</th><th>In target file</th></tr></thead>
        <tbody>{c.columns.map(x => (
          <tr key={x.name}>
            <td className="mono small">{x.name}</td>
            <td className="small">{x.declared_as}{x.declared && x.declared.toUpperCase() !== x.declared_as ? <span className="tiny muted"> ({x.declared})</span> : null}</td>
            <td>{yes(!x.nullable)}</td><td>{yes(x.primary_key)}</td>
            <td className="small">{(x.allowed_values || []).join(', ') || <span className="muted">–</span>}</td>
            <td className="small mono">{x.format || <span className="muted">–</span>}</td>
            <td>{x.in_target == null ? <span className="tiny muted">no target yet</span> : x.in_target ? <Badge s="PASS">yes{x.target_type ? ` · ${x.target_type}` : ''}</Badge> : <Badge s="FAIL">missing</Badge>}</td>
          </tr>))}</tbody>
      </table></div>}
    </Card>
  )
}
