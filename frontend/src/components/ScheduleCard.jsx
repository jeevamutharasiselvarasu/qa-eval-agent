import { useEffect, useState } from 'react'
import { CalendarClock, Play, Trash2 } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, fmtDate, useLoad } from './ui.jsx'

const DAYS = ['MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN']
const empty = { enabled: true, frequency: 'DAILY', time: '06:00', days: ['MON'], every_hours: 4 }

/** Scheduled regression: the selected tests run again on a schedule; files from Azure Blob / ADLS are read again. */
export default function ScheduleCard({ runId, canEdit = true }) {
  const [view, reload] = useLoad(() => api.get(`/runs/${runId}/schedule`), [runId], 15000)
  const [form, setForm] = useState(null)
  const [busy, setBusy] = useState(null)
  const [err, setErr] = useState(null)
  const [note, setNote] = useState(null)
  const sch = view?.schedule
  useEffect(() => { if (view) setForm(sch ? { enabled: sch.enabled, frequency: sch.frequency, time: sch.time, days: sch.days || [], every_hours: sch.every_hours } : null) }, [view]) // eslint-disable-line react-hooks/exhaustive-deps
  const go = async (what, fn, msg) => {
    setBusy(what); setErr(null); setNote(null)
    try { await fn(); reload(); if (msg) setNote(msg) } catch (e) { setErr(e.message) } finally { setBusy(null) }
  }
  if (!view) return null
  const f = form || empty
  const set = (k, v) => setForm({ ...f, [k]: v })
  return (
    <Card title={<span className="row gap-s"><CalendarClock size={16} /><h3>Scheduled regression</h3>{sch && <Badge s={sch.enabled ? 'PASS' : 'SKIPPED'}>{sch.enabled ? 'on' : 'paused'}</Badge>}</span>}
      sub="Run the selected tests again on a schedule (the server's local time). Files that came from Azure Blob / ADLS are read again each time; uploaded files are tested as they are. Each run creates a report, is compared with the previous run and drafts defects (never posted)."
      actions={canEdit && sch && <div className="row gap-s">
        <Btn icon={Play} busy={busy === 'now'} onClick={() => go('now', () => api.post(`/runs/${runId}/schedule/run-now`), 'Started: the result appears below when it finishes')}>Run now</Btn>
        <Btn className="danger" icon={Trash2} busy={busy === 'del'} onClick={() => go('del', () => api.del(`/runs/${runId}/schedule`))}>Remove</Btn></div>}>
      {view.uploaded?.length > 0 && <div className="tiny muted mb-s">Uploaded files (tested as they are): {view.uploaded.map(u => u.file).join(', ')}{view.from_storage?.length > 0 && <> · read again from storage: {view.from_storage.map(u => u.alias).join(', ')}</>}</div>}
      {canEdit && <div className="row wrap gap-s" style={{ alignItems: 'flex-end' }}>
        <label className="field">Repeat<select value={f.frequency} onChange={e => set('frequency', e.target.value)}>
          <option value="HOURLY">Every few hours</option><option value="DAILY">Daily</option><option value="WEEKLY">Weekly</option></select></label>
        {f.frequency === 'HOURLY' && <label className="field">Every (hours)<input type="number" min="1" max="24" value={f.every_hours} onChange={e => set('every_hours', Number(e.target.value))} /></label>}
        <label className="field">{f.frequency === 'HOURLY' ? 'At minute' : 'At'}<input type="time" value={f.time} onChange={e => set('time', e.target.value)} /></label>
        {f.frequency === 'WEEKLY' && <div className="row wrap gap-s">{DAYS.map(d => (
          <label key={d} className="chip small"><input type="checkbox" checked={f.days.includes(d)} onChange={() => set('days', f.days.includes(d) ? f.days.filter(x => x !== d) : [...f.days, d])} /> {d}</label>))}</div>}
        <label className="row gap-s small"><input type="checkbox" checked={f.enabled} onChange={e => set('enabled', e.target.checked)} />On</label>
        <Btn className="primary" busy={busy === 'save'} onClick={() => go('save', () => api.put(`/runs/${runId}/schedule`, f), 'Schedule saved')}>{sch ? 'Save schedule' : 'Create schedule'}</Btn>
      </div>}
      {err && <div className="mt-s"><Alert kind="err">{err}</Alert></div>}
      {note && <div className="mt-s"><Alert kind="ok">{note}</Alert></div>}
      {sch && <div className="small mt">
        Next run: <b>{sch.enabled && sch.next_run_at ? sch.next_run_at.replace('T', ' ').slice(0, 16) : '–'}</b>
        {sch.history?.length > 0 && <table className="t mt-s"><thead><tr><th>When</th><th>Result</th><th>Execution</th><th>Compared with previous</th><th>Notes</th></tr></thead>
          <tbody>{sch.history.map((h, i) => (
            <tr key={i}><td className="tiny">{fmtDate(h.at)}</td><td><Badge s={h.result === 'COMPLETED' ? 'PASS' : h.result}>{h.result}</Badge>{h.summary && <div className="tiny muted">{h.summary.PASS} pass · {h.summary.FAIL} fail</div>}</td>
              <td className="mono tiny">{h.execution || '–'}</td>
              <td className="tiny">{h.changes ? `${h.changes.fixed} fixed · ${h.changes.still_failing} still failing · ${h.changes.new_failures} new` : '–'}</td>
              <td className="tiny muted">{(h.notes || []).join('; ') || '–'}</td></tr>))}</tbody></table>}
      </div>}
    </Card>
  )
}
