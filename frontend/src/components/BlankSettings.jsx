import { useEffect, useState } from 'react'
import { api } from '../api.js'
import { Alert, Btn, Card } from './ui.jsx'

/** How the null checks treat blank text ('' or only spaces): as null (default), except in the columns where a blank
 *  is a valid value. Saving rebuilds the test pack. */
export default function BlankSettings({ runId, settings, columns, canEdit = true, onSaved }) {
  const [on, setOn] = useState(settings?.blank_is_null ?? true)
  const [allowed, setAllowed] = useState(settings?.blank_allowed_columns || [])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  useEffect(() => { setOn(settings?.blank_is_null ?? true); setAllowed(settings?.blank_allowed_columns || []) }, [settings])
  const dirty = on !== (settings?.blank_is_null ?? true) || [...allowed].sort().join() !== [...(settings?.blank_allowed_columns || [])].sort().join()
  const toggle = (c) => setAllowed(a => a.includes(c) ? a.filter(x => x !== c) : [...a, c])
  const save = async () => {
    setBusy(true); setErr(null)
    try { await api.put(`/runs/${runId}/settings`, { settings: { blank_is_null: on, blank_allowed_columns: allowed } }); onSaved?.() } catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  return (
    <Card title="Blank values in null checks" sub="Do the null checks count blank text ('' or only spaces) as null? Choose the columns where a blank is a valid value. Saving rebuilds the test pack.">
      <label className="row gap-s small"><input type="checkbox" checked={on} disabled={!canEdit} onChange={e => setOn(e.target.checked)} />Count blank text as null</label>
      {on && columns?.length > 0 && <div className="mt-s">
        <div className="tiny muted mb-s">Except in these columns (a blank is a valid value):</div>
        <div className="row wrap gap-s">{columns.map(c => (
          <label key={c} className="chip small" style={{ cursor: canEdit ? 'pointer' : 'default' }}>
            <input type="checkbox" checked={allowed.includes(c)} disabled={!canEdit} onChange={() => toggle(c)} /> {c}</label>))}</div>
      </div>}
      {err && <div className="mt-s"><Alert kind="err">{err}</Alert></div>}
      {canEdit && <div className="row mt"><span className="grow" /><Btn className="primary" busy={busy} disabled={!dirty} onClick={save}>Save and rebuild tests</Btn></div>}
    </Card>
  )
}
