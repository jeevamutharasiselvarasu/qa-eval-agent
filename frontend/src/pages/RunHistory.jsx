import { useState } from 'react'
import { Link } from 'react-router-dom'
import { GitCompare, Trash2 } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, Empty, Loading, Modal, PageHeader, ResultBar, StatePill, fmtDate, useAction, useLoad, useToast, ModeBadge } from '../components/ui.jsx'

const ACTIVE = ['QUEUED', 'RUNNING']

/** Why a run cannot be deleted by this user, or null when it can. */
export function deleteBlocker(run, meta) {
  if (!meta) return 'Loading'
  if (meta.role === 'viewer') return 'Viewers cannot delete runs'
  if (run.created_by !== meta.user && meta.role !== 'admin') return `Only ${run.created_by} (who created it) or an admin can delete this run`
  if ((run.executions || []).some(e => ACTIVE.includes(e.status))) return 'An execution is in progress: wait for it to finish or cancel it'
  return null
}

export default function RunHistory({ meta }) {
  const [q, setQ] = useState('')
  const [runs, reload] = useLoad(() => api.get(`/runs?q=${encodeURIComponent(q)}`), [q])
  const [sel, setSel] = useState([])
  const [picked, setPicked] = useState([]) // run IDs selected for deletion
  const [confirm, setConfirm] = useState(null) // runs to delete, shown in the confirmation dialog
  const [failed, setFailed] = useState([])
  const [cmp, setCmp] = useState(null)
  const [busy, act] = useAction()
  const toast = useToast()
  const toggle = (id) => setSel(s => s.includes(id) ? s.filter(x => x !== id) : [...s.slice(-1), id])
  const deletable = (runs || []).filter(r => !deleteBlocker(r, meta))
  const pick = (id, on) => setPicked(p => on ? [...new Set([...p, id])] : p.filter(x => x !== id))
  const allPicked = deletable.length > 0 && deletable.every(r => picked.includes(r.id))

  const remove = () => act('del', async () => {
    const out = []
    for (const r of confirm) {
      try { await api.del(`/runs/${r.id}`) } catch (e) { out.push({ run: r, error: e.message }) }
    }
    const done = confirm.length - out.length
    setFailed(out); setConfirm(null)
    setPicked(p => p.filter(id => out.some(f => f.run.id === id)))
    const gone = new Set(confirm.filter(r => !out.some(f => f.run.id === r.id)).flatMap(r => r.executions.map(e => e.id)))
    setSel(s => s.filter(id => !gone.has(id)))
    reload()
    if (done) toast(`${done} run${done === 1 ? '' : 's'} deleted`, 'ok')
  })

  return (
    <div>
      <PageHeader title="Run history" description="Search runs, open their results, compare two executions and delete runs you no longer need."
        actions={<>
          <input placeholder="Search by Jira key, name or run ID" value={q} onChange={e => setQ(e.target.value)} style={{ width: 280 }} aria-label="Search runs" />
          <Btn icon={GitCompare} disabled={sel.length !== 2} busy={busy === 'cmp'}
            onClick={() => act('cmp', async () => setCmp(await api.get(`/compare?a=${sel[0]}&b=${sel[1]}`)))}>Compare selected ({sel.length}/2)</Btn>
          <Btn className="danger" icon={Trash2} disabled={!picked.length} onClick={() => setConfirm((runs || []).filter(r => picked.includes(r.id)))}>
            Delete selected ({picked.length})</Btn>
        </>} />
      {failed.length > 0 && <Alert kind="err"><b>{failed.length} run(s) could not be deleted:</b>
        {failed.map(f => <div key={f.run.id} className="small mt-s">{f.run.name} ({f.run.id}): {f.error}</div>)}</Alert>}
      <Card flush>
        {!runs ? <Loading /> : !runs.length ? <Empty>No runs match.</Empty> : (
          <div className="tw"><table className="t">
            <thead><tr>
              <th style={{ width: 32 }}><input type="checkbox" aria-label="Select all runs that can be deleted" checked={allPicked} disabled={!deletable.length}
                onChange={e => setPicked(e.target.checked ? deletable.map(r => r.id) : [])} /></th>
              <th>Run</th><th>Mode</th><th>State</th><th>Executions (select two to compare)</th><th>Created</th><th /></tr></thead>
            <tbody>{runs.map(r => {
              const blocker = deleteBlocker(r, meta)
              return (
                <tr key={r.id} className={picked.includes(r.id) ? 'sel' : ''}>
                  <td><input type="checkbox" aria-label={`Select ${r.name} for deletion`} checked={picked.includes(r.id)} disabled={!!blocker} title={blocker || ''}
                    onChange={e => pick(r.id, e.target.checked)} /></td>
                  <td><Link to={`/runs/${r.id}`}>{r.name}</Link><div className="tiny muted mono">{r.id} · {r.created_by}</div></td>
                  <td className="nowrap"><ModeBadge run={r} />{r.jira_key && <div className="tiny mono mt-s">{r.jira_key}</div>}</td>
                  <td><div className="row wrap gap-s"><StatePill state={r.status} />{r.exception_state && <StatePill state={r.exception_state} />}</div></td>
                  <td>{r.executions.length ? <div className="col gap-s">{r.executions.map(e => (
                    <label key={e.id} className="row gap-s small">
                      <input type="checkbox" checked={sel.includes(e.id)} onChange={() => toggle(e.id)} aria-label={`Compare ${e.id}`} />
                      <span className="mono tiny">{e.id}</span><Badge s={e.status} />
                      <ResultBar s={e.summary} />
                    </label>))}</div> : <span className="muted small">Not executed</span>}</td>
                  <td className="small nowrap">{fmtDate(r.created_at)}</td>
                  <td><button className="btn sm ghost" aria-label={`Delete ${r.name}`} title={blocker || 'Delete this run'} disabled={!!blocker}
                    onClick={() => setConfirm([r])}><Trash2 size={14} /></button></td>
                </tr>)
            })}</tbody>
          </table></div>
        )}
      </Card>
      {confirm && <Modal title={confirm.length === 1 ? 'Delete this run?' : `Delete ${confirm.length} runs?`} onClose={() => setConfirm(null)}>
        <p className="small">This permanently deletes {confirm.length === 1 ? 'the run' : 'these runs'} with {confirm.length === 1 ? 'its' : 'their'} uploaded files,
          requirements, SQL versions, test cases, executions, results and reports. <b>It cannot be undone.</b> The audit log keeps a record of the deletion.</p>
        <div className="tw"><table className="t">
          <thead><tr><th>Run</th><th>State</th><th className="num">Executions</th><th>Created</th></tr></thead>
          <tbody>{confirm.map(r => <tr key={r.id}><td>{r.name}<div className="tiny muted mono">{r.id}{r.jira_key ? ` · ${r.jira_key}` : ''}</div></td>
            <td><StatePill state={r.status} /></td><td className="num">{r.executions.length}</td><td className="small nowrap">{fmtDate(r.created_at)}</td></tr>)}</tbody>
        </table></div>
        <div className="row gap-s mt"><span className="grow" />
          <button className="btn" onClick={() => setConfirm(null)}>Cancel</button>
          <Btn className="danger" icon={Trash2} busy={busy === 'del'} onClick={remove}>{confirm.length === 1 ? 'Delete run' : `Delete ${confirm.length} runs`}</Btn></div>
      </Modal>}
      {cmp && <Modal title={`Compare ${cmp.a.id} → ${cmp.b.id}`} onClose={() => setCmp(null)}>
        <p className="small">{cmp.changed} test result(s) changed between the two executions.</p>
        <div className="tw"><table className="t">
          <thead><tr><th>Test case</th><th>{cmp.a.id}</th><th>{cmp.b.id}</th></tr></thead>
          <tbody>{cmp.rows.map(r => <tr key={r.test_case_id} className={r.changed ? 'sel' : ''}><td className="mono">{r.test_case_id}</td><td>{r.a ? <Badge s={r.a} /> : '—'}</td><td>{r.b ? <Badge s={r.b} /> : '—'}</td></tr>)}</tbody>
        </table></div>
      </Modal>}
    </div>
  )
}
