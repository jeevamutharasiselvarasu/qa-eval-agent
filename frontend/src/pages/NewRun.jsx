import { useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { Upload, X, Play, CheckCircle2, Circle, Loader2, Search, Cloud, Ticket, FileStack, Settings2, Database } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, PageHeader, useToast } from '../components/ui.jsx'
import BlobPath, { StoragePath, blobName, describeCheck } from '../components/BlobPath.jsx'
import { FileOptions, appendOpts, isExcel, optsOf } from '../components/FileOptions.jsx'
import SqlTablePicker from '../components/SqlTablePicker.jsx'

function Drop({ multiple, onFiles, label }) {
  const ref = useRef()
  const [over, setOver] = useState(false)
  return (
    <div className={`drop ${over ? 'over' : ''}`} onClick={() => ref.current.click()}
      onDragOver={(e) => { e.preventDefault(); setOver(true) }} onDragLeave={() => setOver(false)}
      onDrop={(e) => { e.preventDefault(); setOver(false); onFiles([...e.dataTransfer.files]) }}>
      <Upload size={18} /><div className="mt-s">{label}</div>
      <div className="tiny">CSV, TXT/TSV, XLSX, JSON, Parquet</div>
      <input ref={ref} type="file" hidden multiple={multiple} accept=".csv,.txt,.tsv,.xlsx,.json,.ndjson,.parquet"
        onChange={(e) => { onFiles([...e.target.files]); e.target.value = '' }} />
    </div>
  )
}

function SourceTabs({ mode, setMode }) {
  return (
    <div className="seg" role="tablist">
      <button role="tab" aria-selected={mode === 'file'} className={mode === 'file' ? 'on' : ''} onClick={() => setMode('file')}><Upload size={13} />Upload file</button>
      <button role="tab" aria-selected={mode === 'blob'} className={mode === 'blob' ? 'on' : ''} onClick={() => setMode('blob')}><Cloud size={13} />Azure storage path</button>
      <button role="tab" aria-selected={mode === 'sql'} className={mode === 'sql' ? 'on' : ''} onClick={() => setMode('sql')}><Database size={13} />Database table</button>
    </div>
  )
}

/** How a delimited file is read: delimiter, header row, column names (all optional; detected when left empty). */
function ModeCard({ on, icon: Icon, title, text, onClick }) {
  return (
    <button type="button" className={`mode-card ${on ? 'on' : ''}`} onClick={onClick} aria-pressed={on}>
      <span className="ic"><Icon size={18} /></span>
      <span><b>{title}</b><span className="small muted">{text}</span></span>
    </button>
  )
}

const alias = (n) => n.replace(/\.[^.]+$/, '').replace(/[^A-Za-z0-9_]+/g, '_').replace(/^_+|_+$/g, '').toLowerCase().replace(/^(\d)/, 'ds_$1')

export default function NewRun({ meta }) {
  const nav = useNavigate()
  const toast = useToast()
  const [mode, setMode] = useState('JIRA')
  const sa = mode === 'STANDALONE'
  const [tgtOpts, setTgtOpts] = useState({})
  const [optsFor, setOptsFor] = useState(null)
  const [key, setKey] = useState('DATA-1234')
  const [name, setName] = useState('')
  const [sources, setSources] = useState([])
  const [target, setTarget] = useState(null)
  const [settings, setSettings] = useState({ default_numeric_tolerance: 0, trim: false, ci: false })
  const [steps, setSteps] = useState([])
  const [err, setErr] = useState(null)
  const [ticket, setTicket] = useState(null)
  const [checking, setChecking] = useState(false)
  const [srcMode, setSrcMode] = useState('file')
  const [tgtMode, setTgtMode] = useState('file')
  const busy = steps.some(s => s.state === 'run')

  // without Jira there is exactly one source file: a new one replaces it
  const addSources = (files) => setSources(s => { const add = files.map(f => ({ file: f, alias: alias(f.name), label: f.name })); return sa ? add.slice(0, 1) : [...s, ...add] })
  const addBlobSource = ({ path, check }) => setSources(s => { const add = { path, check, alias: alias(blobName(path)), label: blobName(path) }; return sa ? [add] : [...s, add] })
  const sqlName = (spec) => spec.table ? spec.table.split('.').pop().replace(/[[\]"`]/g, '') : 'query'
  const addSqlSource = (spec) => setSources(s => { const add = { sql: spec, alias: alias(sqlName(spec)), label: `${spec.table || 'query'} (${spec.connection})` }; return sa ? [add] : [...s, add] })
  const sendSource = (runId, s) => s.sql
    ? api.post(`/runs/${runId}/datasets/sources/sql`, { ...s.sql, alias: s.alias, label: s.label })
    : s.path
    ? api.post(`/runs/${runId}/datasets/sources/blob`, { path: s.path, alias: s.alias, label: s.label, ...optsOf(s.opts) })
    : (() => { const fd = new FormData(); fd.append('file', s.file); fd.append('alias', s.alias); fd.append('label', s.label); appendOpts(fd, s.opts); return api.upload(`/runs/${runId}/datasets/sources`, fd) })()
  const sendTarget = (runId) => target.sql
    ? api.post(`/runs/${runId}/datasets/target/sql`, { ...target.sql, label: target.name })
    : target.path
    ? api.post(`/runs/${runId}/datasets/target/blob`, { path: target.path, label: target.name, ...optsOf(tgtOpts) })
    : (() => { const fd = new FormData(); fd.append('file', target); fd.append('label', target.name); appendOpts(fd, tgtOpts); return api.upload(`/runs/${runId}/datasets/target`, fd) })()
  // the source files and the target are sent at the same time; each step is marked as its own upload finishes
  const sendAll = async (runId, first, mark, srcNote) => {
    const jobs = [...sources.map(s => () => sendSource(runId, s).then(srcNote)), () => sendTarget(runId).then(t => `${t.row_count} rows · ${t.columns.length} columns`)]
    jobs.forEach((_, k) => mark(first + k, 'run'))
    const res = await Promise.allSettled(jobs.map((job, k) => job().then(note => { mark(first + k, 'done', note); return note })))
    const bad = res.findIndex(r => r.status === 'rejected')
    if (bad >= 0) { const e = res[bad].reason; e.step = first + bad; throw e }
    return first + jobs.length
  }
  const canGo = (sa || key.trim()) && sources.length && (!sa || sources.length === 1) && target && !busy

  async function goStandalone() {
    setErr(null)
    const plan = ['Create standalone run (no Jira)', ...sources.map(s => `${s.sql ? 'Read from the database' : s.path ? 'Read' : 'Upload'} source: ${s.alias}`),
      target?.sql ? 'Read target from the database' : target?.path ? 'Read target from storage' : 'Upload target', 'Read and profile the files', 'Suggest a validation configuration']
    setSteps(plan.map(l => ({ label: l, state: 'todo' })))
    const mark = (i, state, note) => setSteps(prev => prev.map((p, j) => j === i ? { ...p, state, note } : p))
    let i = 0
    let runId = null
    try {
      mark(i, 'run')
      const run = await api.post('/runs', { mode: 'STANDALONE', name: name.trim() || `Standalone validation · ${target.name}` })
      runId = run.id
      mark(i++, 'done', run.id)
      i = await sendAll(runId, i, mark, d => `${d.row_count} rows · ${d.columns.length} columns${d.parse_info?.delimiter ? ` · delimiter ${d.parse_info.delimiter === '\t' ? 'TAB' : d.parse_info.delimiter}` : ''}`)
      mark(i, 'run'); await api.post(`/runs/${runId}/profile`); mark(i++, 'done')
      mark(i, 'run')
      const cfg = await api.get(`/runs/${runId}/standalone/config`)
      mark(i++, 'done', cfg.config ? `${cfg.config.columns.length} column pair(s) suggested${cfg.config.keys.length ? ` · key ${cfg.config.keys.map(k => `target ${String(target.name || 'target').replace(/\.[^.]+$/, '')}.${k.target} ↔ source ${sources[0]?.alias}.${k.source}`).join(' + ')}` : ' · no key suggested'}` : 'No suggestion')
      toast('Run created: review the suggested configuration and save it')
      nav(`/runs/${runId}/configure`)
    } catch (e) {
      mark(e.step ?? i, 'err', e.message)
      setErr({ msg: e.message, runId })
    }
  }

  async function go() {
    setErr(null)
    const plan = ['Create QA run', 'Retrieve Jira issue', ...sources.map(s => `${s.sql ? 'Read from the database' : s.path ? 'Read' : 'Upload'} source: ${s.alias}`), target?.sql ? 'Read target from the database' : target?.path ? 'Read target from storage' : 'Upload target', 'Parse & profile datasets', 'Read how each target column is built',
      'Generate the SQL and test pack (when the requirements are complete)']
    const st = plan.map(l => ({ label: l, state: 'todo' }))
    setSteps(st)
    const mark = (i, state, note) => setSteps(prev => prev.map((p, j) => j === i ? { ...p, state, note } : p))
    let i = 0
    let runId = null
    try {
      mark(i, 'run')
      const run = await api.post('/runs', { jira_key: key.trim(), name, settings: {
        default_numeric_tolerance: Number(settings.default_numeric_tolerance), string_compare: { trim: settings.trim, case_insensitive: settings.ci } } })
      runId = run.id
      mark(i++, 'done', run.id)
      mark(i, 'run')
      const j = await api.post(`/runs/${runId}/jira/retrieve`)
      mark(i++, 'done', `${j.source === 'MOCK' ? 'Mock fixture' : 'Jira Cloud'} · ${j.payload.summary}`)
      i = await sendAll(runId, i, mark, d => `${d.row_count} rows · ${d.columns.length} columns`)
      mark(i, 'run'); await api.post(`/runs/${runId}/profile`); mark(i++, 'done')
      mark(i, 'run'); await api.post(`/runs/${runId}/mappings/generate`)
      const { sync, spec } = await api.post(`/runs/${runId}/target-spec/sync`, {})
      mark(i++, 'done', `${spec.columns.length} target columns · ${spec.columns.filter(c => c.state === 'CLEAR').length} clear`)
      mark(i, 'run')
      if (!sync.ready) {
        mark(i++, 'done', `Waiting: ${sync.open_items.length} item(s) in the requirements need your input`)
        toast('Run created: complete the requirements to generate the SQL')
        nav(`/runs/${runId}/requirements`)
        return
      }
      const pk = await api.get(`/runs/${runId}/test-pack`)
      mark(i++, 'done', `SQL v${sync.version ?? ''} · ${pk.test_cases} test cases (${pk.by_type.POSITIVE} positive, ${pk.by_type.NEGATIVE} negative, ${pk.by_type.EDGE} edge)`)
      toast('Requirements are complete and the SQL is ready: check them, then continue to step 2')
      nav(`/runs/${runId}/requirements`)
    } catch (e) {
      mark(e.step ?? i, 'err', e.message)
      setErr({ msg: e.message, runId })
    }
  }

  return (
    <div>
      <PageHeader title="New QA run" description={sa ? 'Add one source file and the target file to compare. No Jira ticket is needed.'
        : 'Enter a Jira ticket, add one or more source files and the target file to validate.'} />
      <Card title="Validation mode" className="mb">
        <div className="mode-pick" role="radiogroup" aria-label="Validation mode">
          <ModeCard on={!sa} icon={Ticket} title="Jira-driven validation" onClick={() => { setMode('JIRA'); setSteps([]) }}
            text="Requirements and acceptance criteria come from a Jira ticket. The app builds the SQL from them and tests the target against it." />
          <ModeCard on={sa} icon={FileStack} title="Standalone validation" onClick={() => { setMode('STANDALONE'); setSteps([]) }}
            text="No Jira, no transformations. Compare one target file with one source file, column by column, using a key and simple checks." />
        </div>
      </Card>
      <div className="grid g2" style={{ gridTemplateColumns: 'minmax(0,1.4fr) minmax(0,1fr)' }}>
        <div className="col">
          {sa && <Card title="1 · Run details">
            <label className="field">Run name<input value={name} onChange={e => setName(e.target.value)} placeholder="Customer dimension load check" /></label>
            <div className="tiny muted mt-s">No Jira ticket, requirements or transformation are used. After the upload you configure the key and the column pairs.</div>
          </Card>}
          {!sa && <Card title="1 · Jira ticket" actions={meta && <Badge s={meta.jira_mode === 'mock' ? 'MOCK' : 'APPROVED'} title={meta.jira_site}>{meta.jira_mode === 'mock' ? 'Sample tickets' : 'Jira Cloud connected'}</Badge>}>
            <div className="grid g2">
              <div className="field">
                <label htmlFor="jira-key">Issue key</label>
                <span className="row gap-s"><input id="jira-key" value={key} onChange={e => { setKey(e.target.value.toUpperCase()); setTicket(null) }} placeholder="DATA-1234" className="grow" />
                  <Btn icon={Search} busy={checking} onClick={async () => {
                    setChecking(true)
                    try { setTicket({ ok: true, ...(await api.post('/jira/preview', { jira_key: key.trim() })) }) } catch (e) { setTicket({ ok: false, error: e.message }) }
                    setChecking(false)
                  }}>Check</Btn></span></div>
              <label className="field">Run name (optional)<input value={name} onChange={e => setName(e.target.value)} placeholder="Customer master validation" /></label>
            </div>
            {ticket && (ticket.ok ? (
              <div className="mt ticket-text"><Alert kind="ok"><b>{ticket.key}</b> · {ticket.summary} <span className="tiny">({ticket.issue_type}, {ticket.status}{ticket.source === 'MOCK' ? ', sample ticket' : ''})</span>
                <div className="tiny mt-s">{ticket.acceptance_criteria.length} acceptance criteria found · {ticket.comments} comments · {ticket.attachments} attachments</div>
                {ticket.acceptance_criteria.length === 0 && <div className="tiny mt-s">No acceptance criteria were found. Tests will be limited to general reconciliation.</div>}
              </Alert></div>) : <div className="mt"><Alert kind="err">{ticket.error}</Alert></div>)}
            {meta?.jira_mode === 'mock' && <div className="tiny muted mt-s">Using built-in sample tickets (try DATA-1234 or SALES-77). Connect your Jira Cloud site in <Link to="/settings">Settings</Link>.</div>}
          </Card>}
          <Card title={sa ? '2 · Source file' : '2 · Source datasets'} sub={sa ? 'One source file. The target is compared with it column by column, as it is (no transformations).' : 'Each source becomes a SQL table / Python sources[...] key under its alias.'} actions={<SourceTabs mode={srcMode} setMode={setSrcMode} />}>
            {srcMode === 'file' ? <Drop multiple={!sa} onFiles={addSources} label={sa ? (sources.length ? 'Drop another file to replace the source' : 'Drop the source file or click to browse') : 'Drop source files or click to browse'} />
              : srcMode === 'sql' ? <SqlTablePicker onAdd={addSqlSource} addLabel={sa && sources.length ? 'Replace source' : 'Add source'} />
              : <BlobPath onAdd={addBlobSource} addLabel={sa && sources.length ? 'Replace source' : 'Add source'} />}
            {sa && sources.length > 1 && <Alert kind="err">Validation without Jira compares one source file with one target file. Remove the extra source file(s), or switch to a Jira-driven run to combine several sources.</Alert>}
            {sources.length > 0 && <div className="tw mt"><table className="t">
              <thead><tr><th>File or path</th><th>Alias (table name)</th><th>Label</th><th /></tr></thead>
              <tbody>{sources.map((s, i) => ([
                <tr key={i}>
                  <td className="small" style={{ maxWidth: 260, overflowWrap: 'anywhere' }}>{s.sql
                    ? <><Database size={12} /> {s.sql.table || 'SELECT query'}<div className="tiny muted">on {s.sql.connection}</div></>
                    : s.path
                    ? <><StoragePath uri={s.path} /><div className="tiny muted">{describeCheck(s.check)}</div></>
                    : <>{s.file.name}<div className="tiny muted">{(s.file.size / 1024).toFixed(1)} KB</div></>}</td>
                  <td><input value={s.alias} onChange={e => setSources(x => x.map((y, j) => j === i ? { ...y, alias: e.target.value } : y))} style={{ width: 150 }} /></td>
                  <td><input value={s.label} onChange={e => setSources(x => x.map((y, j) => j === i ? { ...y, label: e.target.value } : y))} /></td>
                  <td className="nowrap">{!s.sql && <button className={`btn ghost sm ${s.opts && Object.values(s.opts).some(Boolean) ? 'on' : ''}`} title="File options: delimiter, header, column names"
                    aria-label={`File options for ${s.alias}`} onClick={() => setOptsFor(optsFor === i ? null : i)}><Settings2 size={14} /></button>}
                    <button className="btn ghost sm" onClick={() => setSources(x => x.filter((_, j) => j !== i))} aria-label="Remove"><X size={14} /></button></td>
                </tr>,
                optsFor === i && <tr key={`o${i}`}><td colSpan={4}><FileOptions excel={isExcel(s.file?.name || s.path)} value={s.opts} onChange={o => setSources(x => x.map((y, j) => j === i ? { ...y, opts: o } : y))} /></td></tr>,
                ])).flat()}</tbody>
            </table></div>}
          </Card>
          <Card title="3 · Existing target dataset" sub="Exactly one target per run. It is never modified." actions={!target && <SourceTabs mode={tgtMode} setMode={setTgtMode} />}>
            {target ? (
              <div className="row between"><div style={{ overflowWrap: 'anywhere' }}>{target.sql
                ? <><b>{target.name}</b><div className="tiny muted">Database {target.sql.table ? 'table' : 'query'} on {target.sql.connection}</div></>
                : target.path
                ? <><b>{target.name}</b><StoragePath uri={target.path} /><div className="tiny muted">{describeCheck(target.check)}</div></>
                : <><b>{target.name}</b> <span className="muted small">{(target.size / 1024).toFixed(1)} KB</span></>}</div>
                <button className="btn ghost sm" onClick={() => { setTarget(null); setTgtOpts({}) }}><X size={14} />Remove</button></div>
            ) : tgtMode === 'file' ? <Drop onFiles={(f) => setTarget(f[0])} label="Drop the target file or click to browse" />
              : tgtMode === 'sql' ? <SqlTablePicker addLabel="Use as target" onAdd={(spec) => setTarget({ sql: spec, name: spec.table || 'SELECT query' })} />
              : <BlobPath addLabel="Use as target" onAdd={({ path, check }) => setTarget({ path, check, name: blobName(path) })} />}
            {target && !target.sql && <details className="mt-s"><summary className="small">File options (delimiter, header row, column names)</summary>
              <div className="mt-s"><FileOptions excel={isExcel(target?.name || target?.path)} value={tgtOpts} onChange={setTgtOpts} /></div></details>}
          </Card>
        </div>
        <div className="col">
          {!sa && <Card title="Execution settings">
            <div className="grid g2">
              <label className="field">Default numeric tolerance<input type="number" step="0.0001" min="0" value={settings.default_numeric_tolerance} onChange={e => setSettings({ ...settings, default_numeric_tolerance: e.target.value })} /></label>
            </div>
            <div className="row mt gap-l small">
              <label className="row gap-s"><input type="checkbox" checked={settings.trim} onChange={e => setSettings({ ...settings, trim: e.target.checked })} />Trim strings when comparing</label>
              <label className="row gap-s"><input type="checkbox" checked={settings.ci} onChange={e => setSettings({ ...settings, ci: e.target.checked })} />Case-insensitive</label>
            </div>
            <div className="tiny muted mt-s">Column tolerances derived from Jira precision rules override the default. Settings are part of the approval set.</div>
          </Card>}
          <Card title="Start">
            <Btn className="primary" icon={Play} onClick={sa ? goStandalone : go} disabled={!canGo} busy={busy}>{sa ? 'Create standalone run' : 'Create run'}</Btn>
            {!canGo && !busy && <div className="tiny muted mt-s">{sa ? 'Requires one source file and a target.' : 'Requires a Jira key, at least one source and a target.'}</div>}
            {steps.length > 0 && <div className="col gap-s mt">
              {steps.map((s, i) => (
                <div key={i} className="row top gap-s small">
                  {s.state === 'done' ? <CheckCircle2 size={16} color="#1f9d55" /> : s.state === 'run' ? <Loader2 size={16} className="spin" /> : s.state === 'err' ? <X size={16} color="#d64545" /> : <Circle size={16} color="#c9ced9" />}
                  <div><div>{s.label}</div>{s.note && <div className="tiny muted">{s.note}</div>}</div>
                </div>))}
            </div>}
            {err && <div className="mt"><Alert kind="err">{err.msg}{err.runId && <> — <a href={`/runs/${err.runId}`}>open the run</a> to continue.</>}</Alert></div>}
          </Card>
        </div>
      </div>
    </div>
  )
}
