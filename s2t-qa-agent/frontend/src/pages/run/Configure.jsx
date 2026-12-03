import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { Save, Plus, Trash2, Wand2, KeyRound, Columns3, ShieldCheck, ListChecks, FileSearch, Pencil } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, Empty, Loading, useAction, useLoad } from '../../components/ui.jsx'
import StepNav from './StepNav.jsx'
import ColumnRuleEditor, { METHODS, ruleSummary } from './ColumnRuleEditor.jsx'

const COMPARE = [['AUTO', 'Auto'], ['NUMBER', 'Number'], ['TEXT', 'Text'], ['DATE', 'Date']]
const TYPES = ['', 'INTEGER', 'DECIMAL', 'DATE', 'TIMESTAMP', 'BOOLEAN', 'TEXT']
const CHECKS = [
  ['record_count', 'Target record count equals the source record count'],
  ['column_order', 'Target columns are in the same order as the source columns'],
  ['duplicate_rows', 'Target has no fully duplicated records'],
  ['statistics', 'Statistics (counts, distinct values, sum, min, max) match per column'],
  ['edge_cases', 'Check records with empty, blank, zero or negative source values separately'],
]
export const RULE_KINDS = {
  REGEX: { label: 'Matches a pattern', value: 'Regular expression, e.g. ^[A-Z]{3}[0-9]+$' },
  RANGE: { label: 'Number in a range', value: 'min,max (either may be empty)' },
  ALLOWED_VALUES: { label: 'One of the allowed values', value: 'Comma-separated values' },
  MAX_LENGTH: { label: 'Maximum length', value: 'Number of characters' },
  DATE_FORMAT: { label: 'Date format', value: 'e.g. %Y-%m-%d' },
  NOT_BLANK: { label: 'Not empty or blank', value: '' },
  UNIQUE: { label: 'Unique', value: '' },
  CONDITION: { label: 'Every record satisfies a condition', value: "SQL condition, e.g. CREDIT_LIMIT >= 0 AND SEGMENT <> 'X'" },
}
const STATUS = {
  MATCHED: ['Matched', 'PASS'], RENAMED: ['Matched (renamed)', 'PASS'], COMPUTED: ['Computed by a rule', 'info'], TYPE_DIFFERS: ['Type differs', 'FAIL'],
  NO_SOURCE: ['No source column or rule', 'BLOCKED'], IGNORED: ['Ignored', 'SKIPPED'],
}

/** Rule value as the user types it -> what the API expects. */
export function ruleValue(kind, text) {
  if (kind === 'RANGE') { const [a = '', b = ''] = String(text ?? '').split(','); return [a.trim() === '' ? null : Number(a), b.trim() === '' ? null : Number(b)] }
  if (kind === 'ALLOWED_VALUES') return String(text ?? '').split(',').map(x => x.trim()).filter(Boolean)
  if (kind === 'MAX_LENGTH') return Number(text)
  if (['NOT_BLANK', 'UNIQUE'].includes(kind)) return null
  return text
}
const ruleText = (r) => Array.isArray(r.value) ? r.value.map(x => x ?? '').join(',') : (r.value ?? '')

export default function Configure() {
  const { runId, run, reload: reloadRun } = useRun()
  const [loaded, reloadCfg] = useLoad(() => api.get(`/runs/${runId}/standalone/config`), [runId])
  const [datasets] = useLoad(() => api.get(`/runs/${runId}/datasets`), [runId])
  const [cfg, setCfg] = useState(null)
  const [schema, setSchema] = useState(null)
  const [err, setErr] = useState(null)
  const [editing, setEditing] = useState(null)
  const [visualMeta] = useLoad(() => api.get('/standalone/visual-steps'), [])
  const [busy, act] = useAction()
  useEffect(() => { if (loaded?.config) setCfg(structuredClone({ ...loaded.config, rules: (loaded.config.rules || []).map(r => ({ ...r, text: ruleText(r) })) })) }, [loaded])

  const sources = useMemo(() => (datasets || []).filter(d => d.role === 'SOURCE'), [datasets])
  const target = (datasets || []).find(d => d.role === 'TARGET')
  const body = useMemo(() => cfg && ({ ...cfg, rules: (cfg.rules || []).map(r => ({ id: r.id, kind: r.kind, column: r.column, description: r.description, value: ruleValue(r.kind, r.text) })) }), [cfg])

  // live schema analysis of the configuration being edited
  useEffect(() => {
    if (!body) return
    const t = setTimeout(() => api.post(`/runs/${runId}/standalone/schema`, body).then(setSchema).catch(() => {}), 250)
    return () => clearTimeout(t)
  }, [body, runId])

  if (!loaded || !datasets) return <div className="col"><StepNav step="configure" /><Loading rows={5} /></div>
  if (!target || !sources.length) return (
    <div className="col"><StepNav step="configure" />
      <Card><Empty>Upload at least one source file and the target file on the <Link to={`/runs/${runId}/profiling`}>Data files</Link> tab first.</Empty></Card></div>)
  if (!cfg) return <div className="col"><StepNav step="configure" /><Alert kind="err">{(loaded.notes || []).join(' ')}</Alert></div>

  const set = (patch) => setCfg(c => ({ ...c, ...patch }))
  const used = sources.filter(s => cfg.sources.includes(s.alias))
  const base = used[0]
  const srcOptions = used.flatMap(s => s.columns.map(c => `${s.alias}.${c.name}`))
  const tcols = target.columns.map(c => c.name)
  const keyTargets = new Set(cfg.keys.map(k => k.target.toUpperCase()))
  const pairOf = (t) => cfg.columns.find(p => p.target.toUpperCase() === t.toUpperCase())
  const setPair = (t, patch) => {
    const cur = pairOf(t)
    if (patch.source === '') { set({ columns: cfg.columns.filter(p => p !== cur) }); return }
    if (cur) set({ columns: cfg.columns.map(p => p === cur ? { ...p, ...patch } : p) })
    else set({ columns: [...cfg.columns, { target: t, source: '', compare: 'AUTO', tolerance: 0, trim: false, case_insensitive: false, ...patch }] })
  }
  const setRule = (t, rule) => {
    const cur = pairOf(t)
    const keep = cur ? { compare: cur.compare, tolerance: cur.tolerance, trim: cur.trim, case_insensitive: cur.case_insensitive } : {}
    const next = { ...keep, ...rule, target: t }
    set({ columns: cur ? cfg.columns.map(x => x === cur ? next : x) : [...cfg.columns, next] })
  }
  const chooseMethod = (t, m) => {
    const cur = pairOf(t)
    if (m === 'DIRECT') setRule(t, { method: 'DIRECT', source: cur?.source || '' })
    else setEditing({ ...(cur || { target: t, compare: 'AUTO', tolerance: 0 }), target: t, method: m })
  }
  const toggleIn = (list, v, on) => on ? [...new Set([...(list || []), v])] : (list || []).filter(x => x !== v)
  const save = () => act('save', async () => {
    setErr(null)
    try {
      await api.put(`/runs/${runId}/standalone/config`, body)
    } catch (e) { setErr(e.message); throw e }
    reloadCfg(); reloadRun()
  }, 'Configuration saved and the test pack built')
  const resuggest = () => act('sug', async () => {
    const s = await api.get(`/runs/${runId}/standalone/suggestion`)
    setCfg({ ...s.config, rules: [] })
  }, 'Suggestion loaded: review it and save')

  const summary = schema?.summary || {}
  return (
    <div className="col">
      <StepNav step="configure">
        <Btn className="primary" icon={Save} busy={busy === 'save'} onClick={save}>{loaded.saved ? 'Save and rebuild tests' : 'Save configuration'}</Btn>
      </StepNav>

      {!loaded.saved && <Alert kind="info"><b>Suggested configuration.</b> It was proposed from the column names and the data; nothing is used until you save it.
        {(loaded.notes || []).map(n => <div key={n} className="small mt-s">• {n}</div>)}</Alert>}
      {loaded.status?.config_problems?.length > 0 && <Alert kind="warn">The saved configuration no longer fits the uploaded files: {loaded.status.config_problems.join('; ')}</Alert>}
      {err && <Alert kind="err">{err}</Alert>}

      <Card title={<span className="row gap-s"><FileSearch size={16} />Schema analysis</span>}
        sub="Every target column, with the source column or rule it is compared with. Each target column needs a source column or a rule (or tick Ignore). Source columns you do not map are simply not used. It updates as you edit."
        actions={<Btn icon={Wand2} busy={busy === 'sug'} onClick={resuggest} title="Replace the form with a fresh suggestion">Suggest again</Btn>} flush>
        <div className="card-b row wrap gap-l small">
          {[target, ...used].map(d => <span key={d.id}><Badge s={d.role === 'TARGET' ? 'info' : ''}>{d.role === 'TARGET' ? 'Target' : d.alias}</Badge>{' '}
            {d.filename} · {d.row_count} records · {d.columns.length} columns
            {d.parse_info?.delimiter && <> · delimiter <span className="mono">{d.parse_info.delimiter === '\t' ? 'TAB' : d.parse_info.delimiter}</span></>}
            {d.parse_info?.duplicate_columns?.length > 0 && <span style={{ color: 'var(--fail)' }}> · duplicate column names: {d.parse_info.duplicate_columns.join(', ')}</span>}</span>)}
        </div>
        <div className="card-b row wrap gap-l small" style={{ paddingTop: 0 }}>
          {Object.entries(STATUS).map(([k, [l, s]]) => <span key={k}><Badge s={s}>{l}</Badge> <b>{summary[k] ?? 0}</b></span>)}
        </div>
        {!schema ? <Loading /> : <div className="tw"><table className="t">
          <thead><tr><th>#</th><th>Target column</th><th>Target type</th><th>Source column</th><th>Source type</th><th>Result</th><th>Ignore</th></tr></thead>
          <tbody>{schema.rows.map((r, i) => {
            const [l, s] = STATUS[r.status] || [r.status, '']
            const ign = r.target ? (cfg.ignore_target || []).includes(r.target) : (cfg.ignore_source || []).includes(r.source)
            return (
              <tr key={i} className={`sch-row ${r.status}`}>
                <td className="tiny muted">{r.position ?? ''}</td>
                <td className="mono small">{r.target ?? <span className="muted">—</span>}{r.key && <> <Badge s="info">key</Badge></>}</td>
                <td className="tiny muted mono">{r.target_type}</td>
                <td className="mono small">{r.source ?? <span className="muted">—</span>}</td>
                <td className="tiny muted mono">{r.source_type}</td>
                <td><Badge s={s}>{l}</Badge></td>
                <td>{(['NO_SOURCE', 'IGNORED'].includes(r.status)) && <input type="checkbox" checked={ign} aria-label={`Ignore ${r.target || r.source}`}
                  onChange={e => r.target ? set({ ignore_target: toggleIn(cfg.ignore_target, r.target, e.target.checked) })
                    : set({ ignore_source: toggleIn(cfg.ignore_source, r.source, e.target.checked) })} />}</td>
              </tr>)
          })}</tbody>
        </table></div>}
        <div className="card-b tiny muted">A target column with "No source column or rule" fails the schema test unless you pair it, write a rule for it, or tick Ignore. Mapping every source column is not required.</div>
      </Card>

      <Card title={<span className="row gap-s"><KeyRound size={16} />Records: sources and key</span>}
        sub="Which source file(s) the target is compared with, and the key that matches a target record to its source record. Uniqueness is only checked for the key you configure.">
        <div className="grid g2">
          <div>
            <div className="small"><b>Source files to compare</b></div>
            {sources.map(s => <label key={s.alias} className="row gap-s small mt-s"><input type="checkbox" checked={cfg.sources.includes(s.alias)}
              onChange={e => set({ sources: e.target.checked ? [...cfg.sources, s.alias] : cfg.sources.filter(a => a !== s.alias) })} />
              <span className="mono">{s.alias}</span><span className="muted">({s.filename}, {s.row_count} records)</span>
              {cfg.sources[0] === s.alias && cfg.sources.length > 1 && <Badge s="info">main</Badge>}</label>)}
            {cfg.sources.length > 1 && <label className="field mt">How the source files belong together
              <select value={cfg.combine} onChange={e => set({ combine: e.target.value })} aria-label="Combine sources">
                <option value="UNION">Stacked: same columns, the target holds the records of all files</option>
                <option value="LOOKUP">By key: the first file has the records, the others add columns</option>
              </select></label>}
          </div>
          <div>
            <div className="small"><b>Key</b> <span className="muted">(add more columns for a composite key)</span></div>
            {cfg.keys.map((k, i) => (
              <div key={i} className="row gap-s mt-s">
                <select value={k.target} aria-label={`Key ${i + 1} target`} onChange={e => set({ keys: cfg.keys.map((x, j) => j === i ? { ...x, target: e.target.value } : x) })}>
                  {tcols.map(c => <option key={c}>{c}</option>)}</select>
                <span className="muted">↔ {base?.alias}.</span>
                <select value={k.source} aria-label={`Key ${i + 1} source`} onChange={e => set({ keys: cfg.keys.map((x, j) => j === i ? { ...x, source: e.target.value } : x) })}>
                  {(base?.columns || []).map(c => <option key={c.name}>{c.name}</option>)}</select>
                <button className="btn sm ghost" aria-label="Remove key column" onClick={() => set({ keys: cfg.keys.filter((_, j) => j !== i) })}><Trash2 size={13} /></button>
              </div>))}
            <button className="btn sm mt-s" onClick={() => set({ keys: [...cfg.keys, { target: tcols[0], source: base?.columns[0]?.name }] })}><Plus size={13} />Add key column</button>
            {!cfg.keys.length && <div className="tiny mt-s" style={{ color: 'var(--blocked)' }}>Without a key, missing/additional records and column values cannot be compared (those tests are blocked).</div>}
            {cfg.combine === 'LOOKUP' && used.slice(1).map(s => (
              <label key={s.alias} className="field mt">Key column(s) in {s.alias}, in key order
                <input value={(cfg.lookup_keys?.[s.alias] || []).join(', ')} placeholder={cfg.keys.map(k => k.source).join(', ')}
                  onChange={e => set({ lookup_keys: { ...(cfg.lookup_keys || {}), [s.alias]: e.target.value.split(',').map(x => x.trim()).filter(Boolean) } })} /></label>))}
            <label className="field mt">Only these source records are expected in the target (optional)
              <input className="mono" value={cfg.source_filter || ''} placeholder="e.g. STATUS = 'ACTIVE'" onChange={e => set({ source_filter: e.target.value })} /></label>
          </div>
        </div>
      </Card>

      <Card title={<span className="row gap-s"><Columns3 size={16} />Column relationships</span>}
        sub="For each target column, what it is compared with: a source column as it is (Direct), or a rule you write in SQL, Python or the visual builder. Names may differ. Leave the source empty if the column has no source counterpart." flush>
        <div className="tw"><table className="t cfg-table">
          <thead><tr><th>Target column</th><th>Rule</th><th>Source column / rule</th><th>Compare as</th><th>Tolerance</th><th>Trim</th><th>Ignore case</th><th>Expected type</th><th>Not null</th></tr></thead>
          <tbody>{tcols.filter(t => !keyTargets.has(t.toUpperCase())).map(t => {
            const p = pairOf(t)
            return (
              <tr key={t}>
                <td className="mono small">{t}{p?.suggested_by && <div className="tiny muted">suggested: {p.suggested_by}</div>}</td>
                <td><select value={p?.method || 'DIRECT'} aria-label={`Rule type for ${t}`} onChange={e => chooseMethod(t, e.target.value)}>
                  {METHODS.map(([v, l, d]) => <option key={v} value={v} title={d}>{l}</option>)}</select></td>
                <td style={{ maxWidth: 360 }}>{(p?.method || 'DIRECT') === 'DIRECT'
                  ? <select value={p?.source || ''} aria-label={`Source for ${t}`} onChange={e => setPair(t, { source: e.target.value, method: 'DIRECT' })}>
                    <option value="">— no source —</option>{srcOptions.map(o => <option key={o}>{o}</option>)}</select>
                  : <div className="row gap-s"><span className="mono tiny grow" style={{ overflowWrap: 'anywhere' }} title={ruleSummary(p)}>{ruleSummary(p) || <span className="muted">no rule yet</span>}</span>
                    <button className="btn sm" aria-label={`Edit rule for ${t}`} onClick={() => setEditing(p)}><Pencil size={12} />Edit</button></div>}</td>
                <td><select value={p?.compare || 'AUTO'} disabled={!p} aria-label={`Compare ${t} as`} onChange={e => setPair(t, { compare: e.target.value })}>
                  {COMPARE.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></td>
                <td><input type="number" min="0" step="0.0001" style={{ width: 86 }} disabled={!p} value={p?.tolerance ?? 0} aria-label={`Tolerance for ${t}`}
                  onChange={e => setPair(t, { tolerance: Number(e.target.value) })} /></td>
                <td><input type="checkbox" disabled={!p} checked={!!p?.trim} aria-label={`Trim ${t}`} onChange={e => setPair(t, { trim: e.target.checked })} /></td>
                <td><input type="checkbox" disabled={!p} checked={!!p?.case_insensitive} aria-label={`Ignore case for ${t}`} onChange={e => setPair(t, { case_insensitive: e.target.checked })} /></td>
                <td><select value={cfg.expected_types?.[t] || ''} aria-label={`Expected type of ${t}`}
                  onChange={e => { const x = { ...(cfg.expected_types || {}) }; if (e.target.value) x[t] = e.target.value; else delete x[t]; set({ expected_types: x }) }}>
                  {TYPES.map(v => <option key={v} value={v}>{v ? v.toLowerCase() : '—'}</option>)}</select></td>
                <td><input type="checkbox" checked={(cfg.not_null || []).includes(t)} aria-label={`${t} not null`} onChange={e => set({ not_null: toggleIn(cfg.not_null, t, e.target.checked) })} /></td>
              </tr>)
          })}</tbody>
        </table></div>
      </Card>

      {editing && <ColumnRuleEditor runId={runId} pair={editing} config={body} columns={srcOptions} meta={visualMeta}
        onClose={() => setEditing(null)} onSave={(rule) => { setRule(editing.target, rule); setEditing(null) }} />}

      <div className="grid g2">
        <Card title={<span className="row gap-s"><ListChecks size={16} />Checks</span>} sub="File, schema, key and column checks always run. These are optional.">
          {CHECKS.map(([k, l]) => <label key={k} className="row gap-s small mt-s"><input type="checkbox" checked={!!cfg.checks?.[k]}
            onChange={e => set({ checks: { ...cfg.checks, [k]: e.target.checked } })} />{l}</label>)}
          <label className="field mt">Expected delimiter of the target file (optional)
            <select value={cfg.expected_delimiter || ''} onChange={e => set({ expected_delimiter: e.target.value })} aria-label="Expected delimiter">
              <option value="">Any (only check it is consistent)</option><option value=",">Comma ,</option><option value=";">Semicolon ;</option>
              <option value="|">Pipe |</option><option value={'\t'}>Tab</option></select></label>
        </Card>
        <Card title={<span className="row gap-s"><ShieldCheck size={16} />Your validation rules (optional)</span>}
          sub="Rules the target must follow. Only the rules you add here are checked; nothing is assumed from the data.">
          {(cfg.rules || []).map((r, i) => {
            const upd = (patch) => set({ rules: cfg.rules.map((x, j) => j === i ? { ...x, ...patch } : x) })
            return (
              <div key={i} className="col gap-s" style={{ borderBottom: '1px solid var(--border)', paddingBottom: 8, marginBottom: 8 }}>
                <div className="row gap-s">
                  <b className="mono small">{r.id || `R${i + 1}`}</b>
                  <select value={r.kind} aria-label={`Rule ${i + 1} kind`} onChange={e => upd({ kind: e.target.value })}>
                    {Object.entries(RULE_KINDS).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}</select>
                  {r.kind !== 'CONDITION' && <select value={r.column || ''} aria-label={`Rule ${i + 1} column`} onChange={e => upd({ column: e.target.value })}>
                    <option value="">column…</option>{tcols.map(c => <option key={c}>{c}</option>)}</select>}
                  <span className="grow" />
                  <button className="btn sm ghost" aria-label="Remove rule" onClick={() => set({ rules: cfg.rules.filter((_, j) => j !== i) })}><Trash2 size={13} /></button>
                </div>
                {RULE_KINDS[r.kind]?.value && <input className="mono" value={r.text ?? ''} placeholder={RULE_KINDS[r.kind].value} aria-label={`Rule ${i + 1} value`} onChange={e => upd({ text: e.target.value })} />}
                <input value={r.description || ''} placeholder="Why (optional, shown in the report)" onChange={e => upd({ description: e.target.value })} />
              </div>)
          })}
          <button className="btn sm" onClick={() => set({ rules: [...(cfg.rules || []), { id: `R${(cfg.rules || []).length + 1}`, kind: 'REGEX', column: '', text: '', description: '' }] })}>
            <Plus size={13} />Add rule</button>
        </Card>
      </div>
      <div className="row gap-s"><span className="grow" />
        <Btn className="primary" icon={Save} busy={busy === 'save'} onClick={save}>{loaded.saved ? 'Save and rebuild tests' : 'Save configuration'}</Btn></div>
      {run.standalone?.built && !run.standalone.stale && <div className="tiny muted">The test pack has {run.standalone.test_cases} test cases. Saving again rebuilds it and keeps your test selection.</div>}
    </div>
  )
}
