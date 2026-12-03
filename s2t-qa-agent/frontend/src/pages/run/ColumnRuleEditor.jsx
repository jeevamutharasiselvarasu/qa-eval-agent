import { useState } from 'react'
import { Plus, Trash2, Eye, ArrowUp, ArrowDown, Code2, Braces, Blocks } from 'lucide-react'
import { api } from '../../api.js'
import { Alert, Badge, Btn, Modal } from '../../components/ui.jsx'

export const METHODS = [
  ['DIRECT', 'Direct', 'The source column as it is'],
  ['SQL', 'SQL', 'A SQL expression over the source columns'],
  ['PYTHON', 'Python', 'A Python expression or function body'],
  ['VISUAL', 'Visual', 'A source column and a chain of steps'],
]
const ICON = { SQL: Code2, PYTHON: Braces, VISUAL: Blocks }

/** Short text for the table: what the rule does. */
export function ruleSummary(p) {
  if (!p) return ''
  if (!p.method || p.method === 'DIRECT') return p.source || ''
  if (p.method === 'SQL') return p.expression || ''
  if (p.method === 'PYTHON') return p.python ? `value = ${p.source || '…'} → ${p.python.split('\n')[0]}` : ''
  const steps = (p.visual?.steps || []).map(s => s.op.toLowerCase().replaceAll('_', ' ')).join(' → ')
  return `${p.visual?.source || '…'}${steps ? ' → ' + steps : ''}`
}

/** One visual step: the operation and its arguments. */
function Step({ s, i, n, meta, columns, onChange, onMove, onRemove }) {
  const def = meta.steps.find(x => x.op === s.op) || { args: [] }
  const args = s.args || []
  const setArg = (k, v) => { const a = [...args]; a[k] = v; onChange({ ...s, args: a }) }
  return (
    <div className="row gap-s wrap rule-step">
      <span className="tiny muted" style={{ width: 18 }}>{i + 1}.</span>
      <select value={s.op} aria-label={`Step ${i + 1}`} onChange={e => onChange({ op: e.target.value, args: [] })}>
        {meta.steps.map(x => <option key={x.op} value={x.op}>{x.label}</option>)}</select>
      {def.args.map((name, k) => name === 'column'
        ? <select key={k} value={args[k] || ''} aria-label={`Step ${i + 1} ${name}`} onChange={e => setArg(k, e.target.value)}>
          <option value="">column…</option>{columns.map(c => <option key={c}>{c}</option>)}</select>
        : name === 'type'
          ? <select key={k} value={args[k] || ''} aria-label={`Step ${i + 1} ${name}`} onChange={e => setArg(k, e.target.value)}>
            <option value="">type…</option>{meta.types.map(t => <option key={t}>{t}</option>)}</select>
          : <input key={k} value={args[k] ?? ''} placeholder={name} aria-label={`Step ${i + 1} ${name}`} style={{ width: name === 'mapping' ? 220 : 110 }}
            onChange={e => setArg(k, e.target.value)} />)}
      <span className="grow" />
      <button className="btn sm ghost" disabled={i === 0} aria-label="Move up" onClick={() => onMove(-1)}><ArrowUp size={13} /></button>
      <button className="btn sm ghost" disabled={i === n - 1} aria-label="Move down" onClick={() => onMove(1)}><ArrowDown size={13} /></button>
      <button className="btn sm ghost" aria-label="Remove step" onClick={onRemove}><Trash2 size={13} /></button>
    </div>
  )
}

/**
 * Edit how the expected value of one target column is computed: SQL, Python or visual steps.
 * Rules are written by the user; Preview runs the rule on the first records next to the target values.
 */
export default function ColumnRuleEditor({ runId, pair, config, columns, meta, onSave, onClose }) {
  const [p, setP] = useState(() => ({
    ...pair,
    method: pair.method && pair.method !== 'DIRECT' ? pair.method : 'SQL',
    expression: pair.expression || (pair.source ? pair.source : ''),
    python: pair.python || '',
    visual: pair.visual || { source: pair.source || columns[0] || '', steps: [] },
  }))
  const [preview, setPreview] = useState(null)
  const [busy, setBusy] = useState(false)
  const set = (patch) => { setP(x => ({ ...x, ...patch })); setPreview(null) }
  const steps = p.visual?.steps || []
  const setSteps = (s) => set({ visual: { ...p.visual, steps: s } })
  const clean = () => {
    const out = { target: p.target, method: p.method, compare: p.compare || 'AUTO', tolerance: p.tolerance || 0, trim: !!p.trim, case_insensitive: !!p.case_insensitive }
    if (p.method === 'SQL') out.expression = p.expression
    if (p.method === 'PYTHON') { out.python = p.python; out.source = p.source }
    if (p.method === 'VISUAL') out.visual = p.visual
    return out
  }
  const runPreview = async () => {
    setBusy(true)
    try { setPreview({ ok: true, ...(await api.post(`/runs/${runId}/standalone/preview-column`, { config, column: clean() })) }) } catch (e) { setPreview({ ok: false, error: e.message }) }
    setBusy(false)
  }
  const insert = (c) => set(p.method === 'PYTHON' ? { python: `${p.python}${p.python ? ' ' : ''}row["${c}"]` } : { expression: `${p.expression}${p.expression ? ' ' : ''}${c}` })

  return (
    <Modal title={`How is ${p.target} computed?`} onClose={onClose} footer={<>
      <button className="btn" onClick={onClose}>Cancel</button>
      <Btn icon={Eye} busy={busy} onClick={runPreview}>Preview</Btn>
      <button className="btn primary" onClick={() => onSave(clean())}>Use this rule</button></>}>
      <div className="seg mb" role="tablist" aria-label="Rule type">
        {METHODS.filter(([m]) => m !== 'DIRECT').map(([m, label]) => {
          const I = ICON[m]
          return <button key={m} role="tab" aria-selected={p.method === m} className={p.method === m ? 'on' : ''} onClick={() => set({ method: m })}><I size={13} />{label}</button>
        })}
      </div>

      {p.method === 'SQL' && <>
        <label className="field">SQL expression for one record
          <textarea className="mono" rows={4} value={p.expression} aria-label={`SQL for ${p.target}`} onChange={e => set({ expression: e.target.value })}
            placeholder="UPPER(TRIM(customers.FIRST_NAME)) || ' ' || customers.LAST_NAME" /></label>
        <div className="tiny muted mt-s">Use source.COLUMN (or just COLUMN when only one file has it). Functions such as UPPER, TRIM, ROUND, COALESCE,
          CASE WHEN, CAST and strptime work; aggregates, window functions and queries do not.</div>
      </>}

      {p.method === 'PYTHON' && <>
        <label className="field">Input column (passed to the rule as value)
          <select value={p.source || ''} aria-label={`Python input for ${p.target}`} onChange={e => set({ source: e.target.value })}>
            <option value="">choose…</option>{columns.map(c => <option key={c}>{c}</option>)}</select></label>
        <label className="field mt">Python expression, or statements ending with return
          <textarea className="mono" rows={5} value={p.python} aria-label={`Python for ${p.target}`} onChange={e => set({ python: e.target.value })}
            placeholder={'value.strip().upper() if value else None\n\n# or:\n# total = (row["AMOUNT"] or 0) - (row["DISCOUNT"] or 0)\n# return round(total, 2)'} /></label>
        <div className="tiny muted mt-s"><span className="mono">row</span> holds every column of the compared source files (as <span className="mono">row["source.COLUMN"]</span>,
          or <span className="mono">row["COLUMN"]</span> when the name is unique). Empty values are None. It runs in the same sandbox as Python transformations:
          math, re, datetime and decimal are available; files and network are not.</div>
      </>}

      {p.method === 'VISUAL' && meta && <>
        <label className="field">Start from the source column
          <select value={p.visual.source || ''} aria-label={`Visual input for ${p.target}`} onChange={e => set({ visual: { ...p.visual, source: e.target.value } })}>
            {columns.map(c => <option key={c}>{c}</option>)}</select></label>
        <div className="col gap-s mt">
          {steps.map((s, i) => <Step key={i} s={s} i={i} n={steps.length} meta={meta} columns={columns}
            onChange={v => setSteps(steps.map((x, j) => j === i ? v : x))}
            onMove={d => { const a = [...steps]; [a[i], a[i + d]] = [a[i + d], a[i]]; setSteps(a) }}
            onRemove={() => setSteps(steps.filter((_, j) => j !== i))} />)}
          {!steps.length && <div className="tiny muted">No steps yet: the column is used as it is.</div>}
        </div>
        <button className="btn sm mt-s" onClick={() => setSteps([...steps, { op: 'TRIM', args: [] }])}><Plus size={13} />Add step</button>
        <div className="tiny muted mt-s">Steps run top to bottom. "Map values" takes value=result pairs, e.g. A=Active, I=Inactive.</div>
      </>}

      {p.method !== 'VISUAL' && <div className="mt-s small"><span className="muted">Insert a column: </span>
        {columns.map(c => <button key={c} type="button" className="chip-btn mono" onClick={() => insert(c)}>{c}</button>)}</div>}

      {preview && (preview.ok ? <div className="mt">
        {preview.rule?.expression && p.method === 'VISUAL' && <div className="tiny muted mb">Compiled to SQL: <span className="mono">{preview.rule.expression}</span></div>}
        <div className="tw"><table className="t">
          <thead><tr>{preview.keys.map(k => <th key={k}>{k}</th>)}<th>Expected (from the rule)</th><th>Target</th><th /></tr></thead>
          <tbody>{preview.rows.map((r, i) => <tr key={i}>{preview.keys.map(k => <td key={k} className="mono small">{String(r[k] ?? '')}</td>)}
            <td className="mono small">{r.expected == null ? <span className="muted">empty</span> : String(r.expected)}</td>
            <td className="mono small">{r.target == null ? <span className="muted">empty</span> : String(r.target)}</td>
            <td>{r.match === true ? <Badge s="PASS">same</Badge> : r.match === false ? <Badge s="FAIL">differs</Badge> : null}</td></tr>)}</tbody>
        </table></div>
        <div className="tiny muted mt-s">First {preview.rows.length} records. The test cases compare every record, with the compare options of the column.</div>
      </div> : <div className="mt"><Alert kind="err">{preview.error}</Alert></div>)}
    </Modal>
  )
}
