import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { Save, Plus, Trash2, Wand2, KeyRound, Columns3, ShieldCheck, ListChecks, FileSearch } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, Empty, Loading, fmtDate, useAction, useLoad, useToast } from '../../components/ui.jsx'
import StepNav from './StepNav.jsx'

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
}
const STATUS = {
  MATCHED: ['Matched', 'PASS'], RENAMED: ['Matched (renamed)', 'PASS'], TYPE_DIFFERS: ['Type differs', 'FAIL'],
  NO_SOURCE: ['No source column', 'BLOCKED'], IGNORED: ['Ignored', 'SKIPPED'],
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

/** A configuration as the form edits it. Without Jira every target column is compared with one source column as it is,
 *  so anything an older version allowed (column rules, several sources, a source filter, SQL conditions) is dropped
 *  and reported, and the user pairs those columns again. */
const CONF = {
  HIGH: ['sure', 'PASS', 'Same name, or the values agree record by record'],
  MEDIUM: ['likely', 'SUGGESTED', 'A similar name, or most of the values match'],
  LOW: ['check', 'BLOCKED', 'Found by position, or another source column fits equally well'],
  CONFIRMED: ['confirmed', 'USER_CONFIRMED', 'You confirmed this pair'],
}

export function editable(config) {
  const dropped = []
  const columns = []
  for (const p of config.columns || []) {
    if ((p.method || 'DIRECT') !== 'DIRECT') { dropped.push(`the ${p.method.toLowerCase()} rule for ${p.target}`); continue }
    const { target, source, compare = 'AUTO', tolerance = 0, trim = false, case_insensitive = false, suggested_by, confidence, alternatives } = p
    columns.push({ target, source, compare, tolerance, trim, case_insensitive, ...(suggested_by ? { suggested_by } : {}), ...(confidence ? { confidence } : {}), ...(alternatives?.length ? { alternatives } : {}) })
  }
  if ((config.sources || []).length > 1 || (config.combine && config.combine !== 'SINGLE')) dropped.push('the combination of several source files')
  if (config.source_filter) dropped.push(`the source filter (${config.source_filter})`)
  const rules = []
  for (const r of config.rules || []) {
    if (r.kind === 'CONDITION') dropped.push(`rule ${r.id} (condition ${r.value})`)
    else rules.push({ ...r, text: ruleText(r) })
  }
  const { combine: _c, lookup_keys: _l, source_filter: _f, ...rest } = config
  return { cfg: { ...rest, sources: (config.sources || []).slice(0, 1), columns, rules }, dropped }
}

export default function Configure() {
  const { runId, run, reload: reloadRun } = useRun()
  const [loaded, reloadCfg] = useLoad(() => api.get(`/runs/${runId}/standalone/config`), [runId])
  const [datasets] = useLoad(() => api.get(`/runs/${runId}/datasets`), [runId])
  const [cfg, setCfg] = useState(null)
  const [schema, setSchema] = useState(null)
  const [err, setErr] = useState(null)
  const [dropped, setDropped] = useState([])
  const [reused, setReused] = useState(null)
  const [busy, act] = useAction()
  const toast = useToast()
  useEffect(() => {
    if (!loaded?.config) return
    const e = editable(structuredClone(loaded.config))
    setCfg(e.cfg); setDropped(e.dropped)
  }, [loaded])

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
      <Card><Empty>Upload the source file and the target file on the <Link to={`/runs/${runId}/profiling`}>Data files</Link> tab first.</Empty></Card></div>)
  if (sources.length > 1) return (
    <div className="col"><StepNav step="configure" />
      <Alert kind="err"><b>Validation without Jira compares one source file with one target file.</b> This run has {sources.length} source
        files ({sources.map(s => s.filename).join(', ')}). Remove the extra file(s) on the <Link to={`/runs/${runId}/profiling`}>Data files</Link> tab,
        or use a Jira-driven run to combine several sources.</Alert></div>)
  if (!cfg) return <div className="col"><StepNav step="configure" /><Alert kind="err">{(loaded.notes || []).join(' ')}</Alert></div>

  const set = (patch) => setCfg(c => ({ ...c, ...patch }))
  const base = sources[0]
  const srcOptions = base.columns.map(c => [`${base.alias}.${c.name}`, c.name])
  const tcols = target.columns.map(c => c.name)
  const tTable = target.filename.replace(/\.[^.]+$/, '')  // the target file as a table: its name without the extension
  const keyTargets = new Set(cfg.keys.map(k => k.target.toUpperCase()))
  const pairOf = (t) => cfg.columns.find(p => p.target.toUpperCase() === t.toUpperCase())
  const setPair = (t, patch) => {
    const cur = pairOf(t)
    if (patch.source === '') { set({ columns: cfg.columns.filter(p => p !== cur) }); return }
    const mine = 'source' in patch ? { suggested_by: undefined, confidence: undefined, alternatives: undefined } : {}  // a source picked by hand needs no check
    if (cur) set({ columns: cfg.columns.map(p => p === cur ? { ...p, ...mine, ...patch } : p) })
    else set({ columns: [...cfg.columns, { target: t, source: '', compare: 'AUTO', tolerance: 0, trim: false, case_insensitive: false, ...patch }] })
  }
  // the key and the column pairs never overlap: a column that becomes a key leaves the pairs (its source becomes the key's
  // source), and a column that stops being a key gets its pair back
  const srcName = (ref) => (ref || '').split('.').slice(1).join('.') || ref
  const setKeys = (keys) => {
    const now = new Set(keys.map(k => k.target.toUpperCase()))
    const columns = cfg.columns.filter(p => !now.has(p.target.toUpperCase()))
    for (const k of cfg.keys) {
      const t = k.target.toUpperCase()
      if (!now.has(t) && !columns.some(p => p.target.toUpperCase() === t)) {
        columns.push({ target: k.target, source: `${base.alias}.${k.source}`, compare: 'AUTO', tolerance: 0, trim: false, case_insensitive: false })
      }
    }
    set({ keys, columns })
  }
  const keyTarget = (i, target) => {
    const pair = pairOf(target)
    const same = base.columns.find(c => c.name.toUpperCase() === target.toUpperCase())
    const source = pair?.source ? srcName(pair.source) : same ? same.name : cfg.keys[i].source
    setKeys(cfg.keys.map((x, j) => j === i ? { target, source } : x))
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
    setCfg({ ...editable(s.config).cfg, rules: [] }); setDropped([])
  }, 'Suggestion loaded: review it and save')

  const useSaved = () => { setCfg({ ...editable(structuredClone(loaded.reuse.config)).cfg }); setDropped([]); setReused(loaded.reuse.run_id); toast(`Configuration of ${loaded.reuse.run_id} loaded: review it and save`, 'ok') }
  const toCheck = cfg.columns.filter(p => p.confidence === 'LOW')
  const summary = schema?.summary || {}
  return (
    <div className="col">
      <StepNav step="configure">
        <Btn className="primary" icon={Save} busy={busy === 'save'} onClick={save}>{loaded.saved ? 'Save and rebuild tests' : 'Save configuration'}</Btn>
      </StepNav>

      {!loaded.saved && loaded.reuse && reused !== loaded.reuse.run_id && <Alert kind="info"><div className="row wrap between gap-s">
        <span><b>Same file layout as an earlier run.</b> {loaded.reuse.run_id}{loaded.reuse.name ? ` (${loaded.reuse.name})` : ''} has a saved configuration for files with these columns{loaded.reuse.saved_at ? `, saved ${fmtDate(loaded.reuse.saved_at)}` : ''}: its key, pairs, rules and settings can be used here.</span>
        <Btn className="sm primary" onClick={useSaved}>Use that configuration</Btn></div></Alert>}
      {reused && !loaded.saved && <Alert kind="ok">The configuration of {reused} is loaded. Review it and save.</Alert>}
      {!loaded.saved && toCheck.length > 0 && <Alert kind="warn"><b>{toCheck.length} pair{toCheck.length > 1 ? 's' : ''} to check:</b> {toCheck.map(p => p.target).join(', ')}. They were found by position, or another source column fits equally well. Pick the right source column or confirm the pair on the list below.</Alert>}
      {!loaded.saved && <Alert kind="info"><b>Suggested configuration.</b> It was proposed from the column names and the data; nothing is used until you save it.
        {(loaded.notes || []).map(n => <div key={n} className="small mt-s">• {n}</div>)}</Alert>}
      {loaded.status?.config_problems?.length > 0 && <Alert kind="warn">The saved configuration no longer fits the uploaded files: {loaded.status.config_problems.join('; ')}</Alert>}
      {err && <Alert kind="err">{err}</Alert>}
      {dropped.length > 0 && <Alert kind="warn"><b>Not available without Jira:</b> {dropped.join('; ')}. Without Jira each target column is compared
        with one source column as it is. Pair those columns with a source column (or ignore them) and save; use a Jira-driven run for transformed data.</Alert>}

      <Card title={<span className="row gap-s"><FileSearch size={16} />Schema analysis</span>}
        sub="Every target column, with the source column it is compared with. Each target column needs a source column (or tick Ignore). Source columns you do not map are simply not used. It updates as you edit."
        actions={<Btn icon={Wand2} busy={busy === 'sug'} onClick={resuggest} title="Replace the form with a fresh suggestion">Suggest again</Btn>} flush>
        <div className="card-b row wrap gap-l small">
          {[target, base].map(d => <span key={d.id}><Badge s={d.role === 'TARGET' ? 'info' : ''}>{d.role === 'TARGET' ? 'Target' : 'Source'}</Badge>{' '}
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
        <div className="card-b tiny muted">A target column with "No source column" fails the schema test unless you pair it or tick Ignore. Mapping every source column is not required.</div>
      </Card>

      <Card title={<span className="row gap-s"><KeyRound size={16} />Records: key</span>}
        sub={<>The key matches a record of the target table <span className="mono">{tTable}</span> ({target.filename}) to its record in the source table <span className="mono">{base.alias}</span> ({base.filename}). Uniqueness is only checked for the key you configure.</>}>
        <div className="small"><b>Key</b> <span className="muted">(add more columns for a composite key)</span></div>
        {cfg.keys.map((k, i) => (
          <div key={i} className="row wrap gap-s mt-s">
            <span className="kp-role">Target</span><span className="mono small"><b>{tTable}</b>.</span>
            <select value={k.target} aria-label={`Key ${i + 1} target`} onChange={e => keyTarget(i, e.target.value)}>
              {tcols.map(c => <option key={c}>{c}</option>)}</select>
            <span className="muted">↔</span>
            <span className="kp-role">Source</span><span className="mono small"><b>{base.alias}</b>.</span>
            <select value={k.source} aria-label={`Key ${i + 1} source`} onChange={e => set({ keys: cfg.keys.map((x, j) => j === i ? { ...x, source: e.target.value } : x) })}>
              {base.columns.map(c => <option key={c.name}>{c.name}</option>)}</select>
            <button className="btn sm ghost" aria-label="Remove key column" onClick={() => setKeys(cfg.keys.filter((_, j) => j !== i))}><Trash2 size={13} /></button>
          </div>))}
        <button className="btn sm mt-s" onClick={() => { const t = tcols.find(c => !keyTargets.has(c.toUpperCase())) || tcols[0]; const pair = pairOf(t); setKeys([...cfg.keys, { target: t, source: pair?.source ? srcName(pair.source) : base.columns[0]?.name }]) }}><Plus size={13} />Add key column</button>
        {!cfg.keys.length && <div className="tiny mt-s" style={{ color: 'var(--blocked)' }}>Without a key, missing/additional records and column values cannot be compared (those tests are blocked).</div>}
      </Card>

      <Card title={<span className="row gap-s"><Columns3 size={16} />Column relationships</span>}
        sub="For each target column, the source column it is compared with, as it is (no calculations). Names may differ. Leave the source empty if the column has no source counterpart." flush>
        <div className="tw"><table className="t cfg-table">
          <thead><tr><th>Target column</th><th>Source column</th><th>Compare as</th><th>Tolerance</th><th>Trim</th><th>Ignore case</th><th>Expected type</th><th>Not null</th></tr></thead>
          <tbody>{tcols.filter(t => !keyTargets.has(t.toUpperCase())).map(t => {
            const p = pairOf(t)
            return (
              <tr key={t} className={p?.confidence === 'LOW' ? 'row-check' : ''}>
                <td className="mono small">{t}{p?.confidence && <> <Badge s={CONF[p.confidence][1]} title={CONF[p.confidence][2]}>{CONF[p.confidence][0]}</Badge></>}
                  {p?.suggested_by && <div className="tiny muted">suggested: {p.suggested_by}</div>}
                  {p?.alternatives?.length > 0 && <div className="tiny" style={{ color: 'var(--blocked)' }}>also fits: {p.alternatives.map(a => a.split('.').slice(1).join('.')).join(', ')}</div>}
                  {p?.confidence === 'LOW' && <button className="linklike tiny" style={{ color: 'var(--accent)', textDecoration: 'underline', fontFamily: 'Inter, sans-serif' }} onClick={() => setPair(t, { confidence: 'CONFIRMED', alternatives: undefined })}>The pair is right</button>}</td>
                <td><select value={p?.source || ''} aria-label={`Source for ${t}`} onChange={e => setPair(t, { source: e.target.value })}>
                  <option value="">— no source —</option>{srcOptions.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></td>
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
          sub="Simple checks the target values must pass. Only the rules you add here are checked; nothing is assumed from the data.">
          {(cfg.rules || []).map((r, i) => {
            const upd = (patch) => set({ rules: cfg.rules.map((x, j) => j === i ? { ...x, ...patch } : x) })
            return (
              <div key={i} className="col gap-s" style={{ borderBottom: '1px solid var(--border)', paddingBottom: 8, marginBottom: 8 }}>
                <div className="row wrap gap-s">
                  <b className="mono small">{r.id || `R${i + 1}`}</b>
                  <select value={r.kind} aria-label={`Rule ${i + 1} kind`} onChange={e => upd({ kind: e.target.value })}>
                    {Object.entries(RULE_KINDS).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}</select>
                  <select value={r.column || ''} aria-label={`Rule ${i + 1} column`} onChange={e => upd({ column: e.target.value })}>
                    <option value="">column…</option>{tcols.map(c => <option key={c}>{c}</option>)}</select>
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
