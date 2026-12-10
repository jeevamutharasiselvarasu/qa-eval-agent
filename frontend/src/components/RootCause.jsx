import { Badge } from './ui.jsx'

/** A value as it is: text quoted with its spaces kept (so ' ASHA RAO ' and 'ASHA RAO' look different). */
const V = ({ v }) => typeof v === 'string' ? <span className="mono" style={{ whiteSpace: 'pre' }}>'{v}'</span> : <span className="mono">{v === null ? 'empty' : String(v)}</span>

/** Deterministic root cause of a failed test: verified variations of the logic and the traced source rows. */
export default function RootCause({ rc }) {
  if (!rc) return null
  const ex = rc.explanations || []
  return (
    <div className="card card-b" style={{ borderLeft: `3px solid ${ex.length ? 'var(--fail)' : 'var(--blocked)'}` }}>
      <div className="row wrap gap-s"><b>Root cause</b><Badge className="outline">verified, not AI</Badge>{ex[0] && <Badge s={ex[0].confidence === 'HIGH' ? 'FAIL' : 'BLOCKED'}>{ex[0].confidence} confidence</Badge>}</div>
      <div className="small mt-s">{rc.summary}</div>
      {ex.length > 0 && <ul className="small" style={{ margin: '6px 0', paddingLeft: 18 }}>{ex.map((e, i) => (
        <li key={i}><b>{e.change}</b>: reproduces {e.explains} of {e.of} wrong {e.level === 'records' ? 'records' : 'values'} and agrees with {e.consistent} of {e.of_other} others{e.exact ? ' (exactly the uploaded target)' : ''}.
          {e.before && e.after !== undefined && e.level === 'value' && e.after && <div className="tiny mono muted">{e.before} → {e.after}</div>}</li>))}</ul>}
      {rc.traced_records?.length > 0 && <div className="mt-s">
        <div className="tiny muted mb-s">Traced records (expected → uploaded, and the source rows behind them)</div>
        {rc.traced_records.map(t => (
          <div key={t.key} className="small mb-s">
            <span className="mono">{t.key}</span>: <V v={t.expected} /> → <b><V v={t.actual} /></b>
            {Object.entries(t.source_rows || {}).map(([s, rows]) => (
              <div key={s} className="tiny mono muted" style={{ overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }}>{s}: {rows.map(r => Object.entries(r).map(([k, v]) => `${k}=${v}`).join(', ')).join(' ‖ ')}</div>))}
          </div>))}
      </div>}
      <div className="tiny muted mt-s">{rc.method}. The test status is never changed by this.</div>
    </div>
  )
}
