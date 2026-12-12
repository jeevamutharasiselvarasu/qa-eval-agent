import { useState } from 'react'
import { Bug, Download, ExternalLink, RefreshCw, Send, Trash2, Save } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, Empty, Loading, Modal, fmtDate, useLoad, useToast } from '../../components/ui.jsx'

const STATUS = { DRAFT: '', POSTED: 'info', FIXED: 'PASS', REOPENED: 'FAIL', DISCARDED: 'SKIPPED' }
const SEV = { CRITICAL: 'FAIL', MAJOR: 'BLOCKED', MINOR: '' }

/** Defects the agent drafted from the failed tests, one per distinct cause. Posting to Jira needs a confirmation
 *  that shows exactly what is sent; later runs verify each defect (FIXED / REOPENED). */
export default function Defects() {
  const { runId, run, meta } = useRun()
  const [all, reload] = useLoad(() => api.get(`/runs/${runId}/defects`), [runId])
  // drafts merged into another defect (same problem) are not listed
  const list = all && all.filter(d => !(d.status === 'DISCARDED' && (d.history || []).some(h => (h.event || '').startsWith('Merged into'))))
  const [open, setOpen] = useState(null) // the defect being edited: {id, title, description, severity}
  const [posting, setPosting] = useState(null) // {d, project, issue_type}
  const [busy, setBusy] = useState(null)
  const [err, setErr] = useState(null)
  const toast = useToast()
  const canEdit = meta?.role !== 'viewer'
  const canPost = ['approver', 'admin'].includes(meta?.role)
  const go = async (what, fn, ok) => {
    setBusy(what); setErr(null)
    try { await fn(); reload(); if (ok) toast(ok, 'ok'); return true } catch (e) { setErr(e.message); return false } finally { setBusy(null) }
  }
  const save = () => go('save', () => api.patch(`/defects/${open.id}`, { title: open.title, description: open.description, severity: open.severity }), 'Defect saved').then(ok => ok && setOpen(null))
  const discard = (d) => go(`del-${d.id}`, () => api.patch(`/defects/${d.id}`, { status: 'DISCARDED' }), 'Defect discarded')
  const post = () => go('post', () => api.post(`/defects/${posting.d.id}/post`, { confirm: true, project: posting.project, issue_type: posting.issue_type, title: posting.d.title }), 'Posted to Jira').then(ok => ok && setPosting(null))
  if (!list) return <Card title="Defects"><Loading rows={4} /></Card>
  const live = list.filter(d => d.status !== 'DISCARDED')
  return (
    <div className="col">
      <Card title={<span className="row gap-s"><Bug size={16} /><h3>Defects ({live.length})</h3></span>}
        sub="Drafted by the agent after every run (one defect per distinct cause, with the verified root cause, the failed tests and the traced records) and from the dev code check failures a QA lead marked as developer defects. Nothing is posted to Jira until you confirm it. Later runs and rounds verify each defect: fixed when all its tests pass, reopened when they fail again."
        actions={<div className="row wrap gap-s">
          {canEdit && <Btn icon={RefreshCw} busy={busy === 'draft'} onClick={() => go('draft', () => api.post(`/runs/${runId}/defects/draft`), 'Defects drafted from the latest run')}>Draft from latest run</Btn>}
          <Btn icon={Download} disabled={!live.length} onClick={() => api.download(`/runs/${runId}/defects/export.csv`, `${runId}_defects.csv`)}>Export CSV</Btn>
        </div>} flush>
        {err && <div className="card-b"><Alert kind="err">{err}</Alert></div>}
        {!list.length ? <Empty>No defects: no test has failed yet.</Empty> : <div className="tw"><table className="t">
          <thead><tr><th>Defect</th><th>Status</th><th>Severity</th><th>Title</th><th>Tests</th><th>Jira</th><th /></tr></thead>
          <tbody>{list.map(d => (
            <tr key={d.id} style={d.status === 'DISCARDED' ? { opacity: 0.55 } : undefined}>
              <td className="mono tiny">{d.id}<div className="muted">{fmtDate(d.updated_at)}</div>{d.source === 'DEV_CHECK' && <Badge className="outline" title="Found by the dev code check">dev code</Badge>}</td>
              <td><Badge s={STATUS[d.status]}>{d.status.toLowerCase()}</Badge></td>
              <td><Badge s={SEV[d.severity]}>{d.severity.toLowerCase()}</Badge></td>
              <td className="small"><button className="linklike" onClick={() => setOpen({ ...d })}>{d.title}</button>
                {d.likely_cause && <div className="tiny muted">Cause: {d.likely_cause}</div>}</td>
              <td className="tiny mono">{(d.test_case_ids || []).join(' ')}</td>
              <td className="small">{d.jira_key ? <a href={d.jira_url} target="_blank" rel="noreferrer">{d.jira_key} <ExternalLink size={11} /></a> : <span className="muted">–</span>}</td>
              <td><div className="row gap-s">
                {canPost && ['DRAFT', 'REOPENED'].includes(d.status) && !d.jira_key && <Btn icon={Send} onClick={() => setPosting({ d, project: (run?.jira_key || '').split('-')[0], issue_type: 'Bug' })}>Post to Jira</Btn>}
                {canEdit && ['DRAFT', 'REOPENED'].includes(d.status) && !d.jira_key && <Btn className="danger" icon={Trash2} busy={busy === `del-${d.id}`} onClick={() => discard(d)} title="Discard">Discard</Btn>}
              </div></td>
            </tr>))}</tbody>
        </table></div>}
      </Card>

      {open && <Modal title={`${open.id} · ${open.status.toLowerCase()}`} onClose={() => setOpen(null)}>
        <label className="field">Title<input value={open.title} disabled={!canEdit || open.status === 'POSTED'} onChange={e => setOpen(o => ({ ...o, title: e.target.value }))} /></label>
        <label className="field mt-s">Severity<select value={open.severity} disabled={!canEdit || open.status === 'POSTED'} onChange={e => setOpen(o => ({ ...o, severity: e.target.value }))}>
          {['CRITICAL', 'MAJOR', 'MINOR'].map(s => <option key={s}>{s}</option>)}</select></label>
        <label className="field mt-s">Description<textarea rows={14} className="mono tiny" value={open.description} disabled={!canEdit || open.status === 'POSTED'} onChange={e => setOpen(o => ({ ...o, description: e.target.value }))} /></label>
        <div className="tiny muted mt-s">History: {(open.history || []).map(h => `${h.event}${h.execution ? ` (${h.execution})` : ''}`).join(' · ')}</div>
        {err && <div className="mt-s"><Alert kind="err">{err}</Alert></div>}
        {canEdit && open.status !== 'POSTED' && <div className="row mt"><span className="grow" /><button className="btn" onClick={() => setOpen(null)}>Cancel</button><Btn className="primary" icon={Save} busy={busy === 'save'} onClick={save}>Save</Btn></div>}
      </Modal>}

      {posting && <Modal title="Post this defect to Jira?" onClose={() => setPosting(null)}>
        <div className="small mb">This creates <b>one {posting.issue_type || 'Bug'}</b> in Jira project <b>{posting.project || '…'}</b>{run?.jira_key ? <> linked to <b>{run.jira_key}</b></> : null}, with exactly this text:</div>
        <div className="card card-b" style={{ background: 'var(--surface-2)' }}>
          <div className="small"><b>{posting.d.title}</b></div>
          <pre className="tiny mono" style={{ whiteSpace: 'pre-wrap', maxHeight: 260, overflow: 'auto', margin: '6px 0 0' }}>{posting.d.description}</pre>
        </div>
        <div className="row gap-s mt">
          <label className="field grow">Jira project key<input value={posting.project} onChange={e => setPosting(p => ({ ...p, project: e.target.value.toUpperCase() }))} /></label>
          <label className="field grow">Issue type<input value={posting.issue_type} onChange={e => setPosting(p => ({ ...p, issue_type: e.target.value }))} /></label>
        </div>
        {err && <div className="mt-s"><Alert kind="err">{err}</Alert></div>}
        <div className="row mt"><span className="grow" /><button className="btn" onClick={() => setPosting(null)}>Cancel</button>
          <Btn className="primary" icon={Send} busy={busy === 'post'} disabled={!posting.project} onClick={post}>Confirm and post</Btn></div>
      </Modal>}
    </div>
  )
}
