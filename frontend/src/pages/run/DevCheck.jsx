import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Bug, Code2, Download, Eye, FileUp, FlaskConical, GitBranch, Play, Plus, RefreshCw, Search, Upload } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import SqlTablePicker from '../../components/SqlTablePicker.jsx'
import { Alert, Badge, Btn, Card, DataTable, Empty, Loading, Modal, Stat, fmtDate, useLoad, useToast } from '../../components/ui.jsx'

const DECISION_BADGE = { DEV_DEFECT: 'FAIL', REFERENCE_ERROR: 'BLOCKED', REQUIREMENT_UNCLEAR: 'PENDING' }
const STATUS_TEXT = { REFERENCE_FAILS: 'Expected fails too', NOT_COVERED: 'Not in pack' }
const where = (r) => ((r.code || {}).locations || []).slice(0, 1).map(l => `${l.file}:${l.line}`).join('')

/** Dev code check: the developer's code (or its output) on the golden test pack, compared with the expected output. */
export default function DevCheck() {
  const { runId, meta } = useRun()
  const [data, reload, err] = useLoad(() => api.get(`/runs/${runId}/dev-check`), [runId])
  const [round, setRound] = useState(null) // a round other than the latest, when chosen
  const [review, setReview] = useState(null)
  const [busy, setBusy] = useState(null)
  const [msg, setMsg] = useState(null)
  const toast = useToast()
  const canEdit = meta?.role !== 'viewer'
  const canTriage = ['approver', 'admin'].includes(meta?.role)
  const go = async (what, fn, ok) => {
    setBusy(what); setMsg(null)
    try { const r = await fn(); if (ok) toast(ok, 'ok'); return r ?? true } catch (e) { setMsg(e.message); return null } finally { setBusy(null) }
  }
  if (err) return <Alert kind="err">{err}</Alert>
  if (!data) return <Card title="Dev code check"><Loading rows={4} /></Card>
  const shown = round || data.latest
  const compared = (r) => { setRound(null); reload(); if (r?.round) toast(`Round ${r.round}: ${r.status === 'FAILED' ? 'the code could not run' : r.summary.verdict === 'PASS' ? 'no failure' : `${r.summary.FAIL + r.summary.ERROR} failure(s)`}`, r?.status === 'FAILED' ? 'err' : 'ok') }
  return (
    <div className="col">
      <Alert kind="info"><b>How the check works.</b> 1 · The agent generates a small golden test pack with a record for every test case, and the expected output from the
        requirements alone. 2 · The developer's code runs on the pack: here (SQL / dbt), or in their own environment, and you upload the output. 3 · Each test case is
        compared. 4 · A failure becomes a defect only when a QA lead decides it is the developer's.</Alert>
      {msg && <Alert kind="err">{msg}</Alert>}
      <PackCard pack={data.pack} runId={runId} canEdit={canEdit} busy={busy} go={go} reload={reload} />
      {data.pack.built && !data.pack.stale && canEdit && <InputCard data={data} runId={runId} busy={busy} go={go} onDone={compared} />}
      {data.rounds.length > 0 && <ResultsCard data={data} shown={shown} runId={runId} canEdit={canEdit} busy={busy} go={go}
        pick={(id) => go('round', async () => setRound(id === data.latest?.id ? null : await api.get(`/runs/${runId}/dev-check/rounds/${id}`)))}
        open={setReview} reload={reload} />}
      {review && <TriageModal r={review} examples={(shown?.diff?.columns || {})[review.column]?.examples} isLatest={shown?.id === data.latest?.id} runId={runId} labels={data.triage_labels} canTriage={canTriage}
        onClose={() => setReview(null)} onSaved={(v) => { setRound(null); reload(); setReview(v.results.find(x => x.test_case === review.test_case)) }} />}
    </div>
  )
}

function PackCard({ pack, runId, canEdit, busy, go, reload }) {
  const [pv, setPv] = useState(null)
  const checkStrength = () => go('strength', () => api.post(`/runs/${runId}/dev-check/pack/strength`)).then(r => r && reload())
  const strengthen = () => go('strengthen', () => api.post(`/runs/${runId}/dev-check/pack/strengthen`), 'Records added: a new pack version').then(r => r && reload())
  const build = () => go('pack', () => api.post(`/runs/${runId}/dev-check/pack`), 'Golden pack generated').then(r => r && reload())
  const upload = (file) => {
    const fd = new FormData(); fd.append('file', file)
    go('edit', () => api.upload(`/runs/${runId}/dev-check/pack/upload`, fd), 'Edited pack uploaded').then(r => r && reload())
  }
  const preview = (t) => go(`pv-${t}`, async () => setPv({ t, d: await api.get(`/runs/${runId}/dev-check/pack/preview?table=${encodeURIComponent(t)}`) }))
  const title = <span className="row gap-s"><FlaskConical size={16} /><h3>1 · Golden test pack{pack.built ? ` v${pack.version}` : ''}</h3></span>
  if (!pack.built) {
    return <Card title={title} sub="Generated source tables with at least one record for every test case: boundary values, nulls, blanks, duplicates, unmatched records, records that fail the filter. Nothing is copied from the uploaded records.">
      {pack.blockers.length ? <Alert kind="warn">{pack.blockers.map(b => <div key={b}>{b}</div>)}</Alert>
        : canEdit ? <Btn className="primary" icon={FlaskConical} busy={busy === 'pack'} onClick={build}>Generate the golden pack</Btn> : <Empty>Not generated yet.</Empty>}
    </Card>
  }
  const cov = pack.coverage || {}
  return (
    <Card title={title}
      sub={`${pack.origin === 'EDITED' ? `Edited copy of v${pack.edited_from}` : pack.origin === 'STRENGTHENED' ? `v${pack.strengthened_from} with records added for missed bugs,` : 'Generated'} by ${pack.created_by} · ${fmtDate(pack.created_at)}${pack.sql_version ? ` · expected output from reference SQL v${pack.sql_version}` : ' · expected output from the saved configuration'}`}
      actions={<>
        <Btn icon={Download} onClick={() => api.download(`/runs/${runId}/dev-check/pack/download`, `${runId}_golden_pack_v${pack.version}_input.zip`)} title="Source files, the planted-record list and instructions: no expected output">For the developer</Btn>
        <Btn icon={Download} onClick={() => api.download(`/runs/${runId}/dev-check/pack/download?expected=true`, `${runId}_golden_pack_v${pack.version}_full.zip`)}>With expected output</Btn>
        {canEdit && <label className="btn" title="The downloaded pack with rows added or changed in sources/"><Upload size={14} />Upload edited pack
          <input type="file" accept=".zip" hidden onChange={e => e.target.files[0] && upload(e.target.files[0])} /></label>}
        {canEdit && <Btn icon={RefreshCw} busy={busy === 'pack'} onClick={build}>Generate again</Btn>}
      </>}>
      {pack.stale && <div className="mb"><Alert kind="warn">The requirements, reference SQL, data or test cases changed after this pack was generated: generate it again before the next round.</Alert></div>}
      <div className="grid g4">
        <Stat label="Test cases covered" value={`${cov.covered ?? 0} / ${cov.test_cases ?? 0}`} color={cov.not_covered ? 'var(--blocked)' : 'var(--pass)'} />
        <Stat label="Planted records" value={pack.planted ?? 0} sub={Object.entries(pack.records || {}).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(' · ')} />
        <Stat label="Source rows" value={(pack.tables || []).reduce((a, t) => a + t.rows, 0)} sub={`${(pack.tables || []).length} table(s)`} />
        <Stat label="Expected output rows" value={pack.expected?.rows ?? 0} sub={pack.sql_approved === false ? 'reference SQL not approved yet' : undefined} />
      </div>
      <div className="row wrap gap-s mt">
        {(pack.tables || []).map(t => <Btn key={t.alias} icon={Eye} busy={busy === `pv-${t.alias}`} onClick={() => preview(t.alias)}>{t.file} · {t.rows} rows</Btn>)}
        <Btn icon={Eye} busy={busy === 'pv-__expected__'} onClick={() => preview('__expected__')}>Expected output · {pack.expected?.rows} rows</Btn>
      </div>
      <div className="tiny muted mt-s">Both downloads include load scripts (folder load/) for SQL Server, Snowflake, PostgreSQL, MySQL and Databricks: one run loads the pack with blanks, nulls, dates and accents exactly as the agent uses them.</div>
      <Strength s={pack.strength} canEdit={canEdit} busy={busy} onCheck={checkStrength} onStrengthen={strengthen} stale={pack.stale} />
      {(pack.gaps || []).length > 0 && <div className="mt"><Alert kind="warn"><b>{pack.gaps.length} test case(s) find no record in the pack</b> and are reported as not covered:
        {pack.gaps.map(g => <div key={g.test_case} className="small"><span className="mono">{g.test_case}</span> {g.situation}: {g.why}</div>)}</Alert></div>}
      {pv && <Modal title={pv.t === '__expected__' ? 'Expected output' : `Source ${pv.t}`} onClose={() => setPv(null)}>
        <DataTable columns={pv.d.columns} rows={pv.d.rows} /><div className="tiny muted mt-s">First {pv.d.rows.length} rows</div></Modal>}
    </Card>
  )
}

function Strength({ s, canEdit, busy, onCheck, onStrengthen, stale }) {
  return (
    <div className="card card-b mt" style={{ background: 'var(--surface-2)' }}>
      <div className="row wrap gap-s">
        <b className="small">Pack strength</b>
        {s ? <span className="small">Catches <b>{s.caught} of {s.bugs}</b> typical bugs{s.score != null ? ` (${s.score}%)` : ''} · checked {fmtDate(s.at)}</span>
          : <span className="small muted">How many typical bugs the pack would catch: a function left out, another rounding, an INNER instead of a LEFT JOIN, a filter dropped …</span>}
        <span className="grow" />
        {canEdit && <Btn icon={FlaskConical} busy={busy === 'strength'} disabled={stale} onClick={onCheck}>{s ? 'Check again' : 'Check the strength'}</Btn>}
      </div>
      {s?.missed?.length > 0 && <>
        <div className="small mt-s">Missed (the pack has no record where these change the result):</div>
        <ul className="tiny" style={{ margin: '4px 0 0', paddingLeft: 18 }}>{s.missed.map((m, i) => <li key={i}>{m.column ? <span className="mono">{m.column}: </span> : null}{m.change}</li>)}</ul>
        {canEdit && <div className="row wrap gap-s mt-s"><span className="tiny muted">The agent looks for generated records that catch them and adds them as a new pack version. Some variations make no difference for data like this.</span><span className="grow" />
          <Btn className="primary" icon={Plus} busy={busy === 'strengthen'} disabled={stale} onClick={onStrengthen}>Add records for the missed bugs</Btn></div>}
      </>}
    </div>
  )
}

function InputCard({ data, runId, busy, go, onDone }) {
  const [mode, setMode] = useState('code')
  const [outKind, setOutKind] = useState('file')
  const [file, setFile] = useState(null)
  const sendFile = () => {
    const fd = new FormData(); fd.append('file', file)
    go('out', () => api.upload(`/runs/${runId}/dev-check/output`, fd)).then(r => r && onDone(r))
  }
  return (
    <Card title={<span className="row gap-s"><Code2 size={16} /><h3>2 · The developer's code or output</h3></span>}
      sub="Run the SQL / dbt code here on the pack (it never touches a real database), or upload what the pipeline produced from the pack in its own environment (any technology: PySpark, SSIS, ADF, stored procedures).">
      <div className="seg mb" role="tablist">
        <button role="tab" aria-selected={mode === 'code'} className={mode === 'code' ? 'on' : ''} onClick={() => setMode('code')}>Run SQL / dbt code here</button>
        <button role="tab" aria-selected={mode === 'output'} className={mode === 'output' ? 'on' : ''} onClick={() => setMode('output')}>Upload the pipeline's output</button>
      </div>
      {mode === 'output' ? <div className="col gap-s">
        <div className="seg" role="tablist">
          <button role="tab" aria-selected={outKind === 'file'} className={outKind === 'file' ? 'on' : ''} onClick={() => setOutKind('file')}>File</button>
          <button role="tab" aria-selected={outKind === 'db'} className={outKind === 'db' ? 'on' : ''} onClick={() => setOutKind('db')}>Database table</button>
        </div>
        {outKind === 'file' ? <div className="row wrap gap-s" style={{ alignItems: 'flex-end' }}>
          <label className="field grow">Output file (CSV, Excel, Parquet or JSON)<input type="file" accept=".csv,.txt,.tsv,.xlsx,.xls,.parquet,.json" onChange={e => setFile(e.target.files[0] || null)} aria-label="Output file" /></label>
          <Btn className="primary" icon={Play} busy={busy === 'out'} disabled={!file} onClick={sendFile}>Compare</Btn>
        </div> : <SqlTablePicker addLabel="Compare" busy={busy === 'outdb'} onAdd={(spec) => go('outdb', () => api.post(`/runs/${runId}/dev-check/output/sql`, spec)).then(r => r && onDone(r))} />}
        <div className="tiny muted">The output must come from the files in the pack (download "For the developer"). Column names may differ in upper / lower case only.</div>
      </div> : <CodeInput data={data} runId={runId} busy={busy} go={go} onDone={onDone} />}
    </Card>
  )
}

function CodeInput({ data, runId, busy, go, onDone }) {
  const [src, setSrc] = useState(data.repos.length ? 'repo' : 'upload')
  const [repo, setRepo] = useState(data.repos[0]?.name || '')
  const [ref, setRef] = useState('')
  const [listing, setListing] = useState(null)
  const [chosen, setChosen] = useState([])
  const [filter, setFilter] = useState('')
  const [files, setFiles] = useState([])
  const [sql, setSql] = useState('')
  const [code, setCode] = useState(data.code)
  const [mapping, setMapping] = useState({})
  const [output, setOutput] = useState('')
  const [engine, setEngine] = useState('local')
  const [conn, setConn] = useState('')
  const [ci, setCi] = useState(false)
  useEffect(() => {
    const a = code?.analysis || {}
    setMapping(a.suggested_mapping || {}); setOutput(a.suggested_output || ''); setCi(!!a.case_insensitive)
  }, [code])
  const sandboxes = (data.sandboxes || []).filter(x => !code || x.dialect === code.dialect)
  useEffect(() => { setConn(sandboxes[0]?.name || '') }, [code?.dialect, data.sandboxes]) // eslint-disable-line react-hooks/exhaustive-deps
  const tables = (data.pack.tables || []).map(t => t.alias)
  const read = (what, fn) => go(what, fn).then(r => r && r.id && setCode(r))
  const list = () => go('list', async () => { const r = await api.get(`/settings/repos/${encodeURIComponent(repo)}/files?ref=${encodeURIComponent(ref)}`); setListing(r); setChosen(r.files.filter(f => f.path.endsWith('.sql')).length <= 20 ? r.files.filter(f => f.path.endsWith('.sql')).map(f => f.path) : []) })
  const a = code?.analysis
  const reAnalyze = (kind, dialect) => read('an', () => api.post(`/runs/${runId}/dev-check/code/${code.id}/analyze`, { kind, dialect }))
  const shownFiles = (listing?.files || []).filter(f => !filter || f.path.toLowerCase().includes(filter.toLowerCase()))
  return (
    <div className="col gap-s">
      <div className="seg" role="tablist">
        {[['repo', 'Repository'], ['upload', 'Upload files'], ['paste', 'Paste SQL']].map(([k, l]) =>
          <button key={k} role="tab" aria-selected={src === k} className={src === k ? 'on' : ''} onClick={() => setSrc(k)}>{l}</button>)}
      </div>
      {src === 'repo' && (!data.repos.length ? <Alert kind="info">No code repository is linked yet. An admin adds one under <Link to="/settings">Settings → Code repositories</Link> (GitHub, Bitbucket, Azure DevOps; read-only token).</Alert> : <>
        <div className="row wrap gap-s" style={{ alignItems: 'flex-end' }}>
          <label className="field">Repository<select value={repo} onChange={e => { setRepo(e.target.value); setListing(null) }} aria-label="Repository">
            {data.repos.map(r => <option key={r.name} value={r.name}>{r.name} · {r.repo}</option>)}</select></label>
          <label className="field grow">Branch, tag or commit<input value={ref} onChange={e => setRef(e.target.value)} placeholder={data.repos.find(r => r.name === repo)?.default_branch || 'main'} aria-label="Branch" /></label>
          <Btn icon={GitBranch} busy={busy === 'list'} disabled={!repo} onClick={list}>List files</Btn>
        </div>
        {listing && <div className="card card-b" style={{ background: 'var(--surface-2)' }}>
          <div className="row wrap gap-s mb-s"><span className="small">Commit <span className="mono">{listing.commit.slice(0, 12)}</span> · {listing.files.length} .sql / .yml file(s)</span><span className="grow" />
            <label className="field"><input value={filter} onChange={e => setFilter(e.target.value)} placeholder="Filter, e.g. models/marts" aria-label="Filter files" /></label></div>
          <div style={{ maxHeight: 220, overflow: 'auto' }}>{shownFiles.map(f => <label key={f.path} className="row gap-s small mono">
            <input type="checkbox" checked={chosen.includes(f.path)} onChange={e => setChosen(c => e.target.checked ? [...c, f.path] : c.filter(x => x !== f.path))} />{f.path}</label>)}</div>
          <div className="row wrap gap-s mt-s"><span className="tiny muted">{chosen.length} chosen</span><span className="grow" />
            <Btn className="primary" icon={Search} busy={busy === 'read'} disabled={!chosen.length} onClick={() => read('read', () => api.post(`/runs/${runId}/dev-check/code/repo`, { connection: repo, ref: listing.commit, paths: chosen }))}>Read the chosen files</Btn></div>
        </div>}
      </>)}
      {src === 'upload' && <div className="row wrap gap-s" style={{ alignItems: 'flex-end' }}>
        <label className="field grow">.sql files, or a .zip of the project (dbt projects too)<input type="file" multiple accept=".sql,.zip,.yml,.yaml" onChange={e => setFiles([...e.target.files])} aria-label="Code files" /></label>
        <Btn className="primary" icon={FileUp} busy={busy === 'read'} disabled={!files.length} onClick={() => read('read', () => { const fd = new FormData(); files.forEach(f => fd.append('files', f)); return api.upload(`/runs/${runId}/dev-check/code/upload`, fd) })}>Read the code</Btn>
      </div>}
      {src === 'paste' && <div className="col gap-s">
        <label className="field">SQL<textarea rows={8} className="mono small" value={sql} onChange={e => setSql(e.target.value)} placeholder="INSERT INTO dw.customer_master (...) SELECT ... FROM stg.customers ..." aria-label="SQL" /></label>
        <div className="row wrap"><span className="grow" /><Btn className="primary" icon={Search} busy={busy === 'read'} disabled={!sql.trim()} onClick={() => read('read', () => api.post(`/runs/${runId}/dev-check/code/paste`, { sql }))}>Read the code</Btn></div>
      </div>}

      {code && a && <div className="card card-b mt-s" style={{ background: 'var(--surface-2)' }}>
        <div className="row wrap gap-s mb-s">
          <b className="small">Code read</b>
          <span className="small muted">{code.origin?.kind === 'REPO' ? <>{code.origin.repo} @ <span className="mono">{(code.origin.commit || '').slice(0, 12)}</span> ({code.origin.ref})</> : code.origin?.kind === 'PASTE' ? 'pasted SQL' : 'uploaded files'} · {a.files.length} file(s) · {a.statements} statement(s) · {fmtDate(code.created_at)}</span>
          <span className="grow" />
          <label className="field"><select value={code.kind} onChange={e => reAnalyze(e.target.value, code.dialect)} aria-label="Kind"><option value="SQL">Plain SQL / procedure</option><option value="DBT">dbt project</option></select></label>
          <label className="field"><select value={code.dialect} onChange={e => reAnalyze(code.kind, e.target.value)} aria-label="Dialect">
            {Object.entries(data.dialects).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
        </div>
        {a.errors.length > 0 && <Alert kind="err">{a.errors.map(e => <div key={e}>{e}</div>)}</Alert>}
        {a.warnings.length > 0 && <div className="tiny muted">{a.warnings.join(' · ')}</div>}
        {!a.errors.length && <>
          <div className="small mt-s mb-s">Tables the code reads, and the pack table each one stands for:</div>
          {a.external_tables.length ? <div className="tw"><table className="t"><thead><tr><th>Table in the code</th><th>Golden pack table</th></tr></thead><tbody>
            {a.external_tables.map(t => <tr key={t}><td className="mono small">{t}</td><td>
              <select value={mapping[t] || ''} onChange={e => setMapping(m => ({ ...m, [t]: e.target.value }))} aria-label={`Map ${t}`}>
                <option value="">Not mapped</option>{tables.map(x => <option key={x} value={x}>{x}</option>)}</select></td></tr>)}
          </tbody></table></div> : <div className="tiny muted">The code reads no outside table.</div>}
          <label className="field mt-s">The output to compare<select value={output} onChange={e => setOutput(e.target.value)} aria-label="Output">
            <option value="">Choose…</option>{a.outputs.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select></label>
          <div className="small mt">Where to run it</div>
          <div className="seg mt-s" role="tablist">
            <button role="tab" aria-selected={engine === 'local'} className={engine === 'local' ? 'on' : ''} onClick={() => setEngine('local')}>Here (in memory)</button>
            <button role="tab" aria-selected={engine === 'database'} className={engine === 'database' ? 'on' : ''} onClick={() => setEngine('database')}>On a development database</button>
          </div>
          {engine === 'local' ? <>
            <label className="row gap-s small mt-s"><input type="checkbox" checked={ci} onChange={e => setCi(e.target.checked)} />Text comparisons ignore upper / lower case (the default collation of SQL Server and MySQL)</label>
            {(a.dialect_notes || []).length > 0 && <details className="mt-s" open><summary className="small">How {data.dialects[code.dialect]} behaviour is handled here ({a.dialect_notes.length})</summary>
              <ul className="tiny" style={{ margin: '4px 0 0', paddingLeft: 18 }}>{a.dialect_notes.map((n, i) => <li key={i}>
                <Badge s={n.emulated ? 'PASS' : 'BLOCKED'}>{n.emulated ? 'handled' : 'check'}</Badge> {n.line ? <span className="mono">{n.file}:{n.line} </span> : null}{n.note}</li>)}</ul></details>}
          </> : sandboxes.length ? <div className="row wrap gap-s mt-s" style={{ alignItems: 'flex-end' }}>
            <label className="field">Sandbox connection<select value={conn} onChange={e => setConn(e.target.value)} aria-label="Sandbox connection">
              {sandboxes.map(x => <option key={x.name} value={x.name}>{x.name} · {x.label}</option>)}</select></label>
            <span className="tiny muted grow">A temporary schema is created, the pack is loaded into it, the code runs there with the database's own behaviour, and the schema is dropped.</span>
          </div> : <Alert kind="info">No development database is marked as a sandbox for {data.dialects[code.dialect]}. An admin marks one under <Link to="/settings">Settings → Database connections</Link> (development databases only, with a login that may create a schema).</Alert>}
          <div className="row wrap gap-s mt"><span className="tiny muted">{engine === 'local' ? 'Runs in an in-memory database that holds only the golden pack (no file or network access).' : 'Statements that could reach outside the sandbox schema are refused before anything runs.'}</span><span className="grow" />
            <Btn className="primary" icon={Play} busy={busy === 'run'} disabled={!output || (engine === 'database' && !conn)}
              onClick={() => go('run', () => api.post(`/runs/${runId}/dev-check/code/${code.id}/run`, engine === 'local' ? { mapping, output, case_insensitive: ci } : { mapping, output, engine, connection: conn })).then(r => r && onDone(r))}>Run on the golden pack and compare</Btn></div>
        </>}
      </div>}
    </div>
  )
}

function ResultsCard({ data, shown, runId, canEdit, busy, go, pick, open, reload }) {
  const [all, setAll] = useState(false)
  if (!shown) return null
  const s = shown.summary || {}
  const results = shown.results || []
  const failed = results.filter(r => ['FAIL', 'ERROR'].includes(r.status))
  const refFails = results.filter(r => r.status === 'REFERENCE_FAILS')
  const devDefects = failed.filter(r => r.triage?.decision === 'DEV_DEFECT').length
  const cmp = shown.compare
  const d = shown.diff || {}
  const origin = shown.code?.origin || {}
  return (
    <Card title={<span className="row gap-s"><h3>3 · Results · round {shown.round}</h3>
      {shown.status === 'FAILED' ? <Badge s="ERROR">Could not run</Badge> : <Badge s={s.verdict === 'PASS' ? 'PASS' : 'FAIL'}>{s.verdict === 'PASS' ? 'No failure' : `${failed.length} failure(s)`}</Badge>}</span>}
      sub={`${shown.method === 'CODE' ? (shown.code?.engine === 'database' ? `Code run on ${shown.code.connection} (sandbox)` : 'Code run here') : 'Uploaded output'}${origin.repo ? ` · ${origin.repo} @ ${(origin.commit || '').slice(0, 12)}` : ''} · golden pack v${shown.pack_version} · ${shown.created_by} · ${fmtDate(shown.created_at)}`}
      actions={<>
        <label className="field"><select value={shown.id} onChange={e => pick(e.target.value)} aria-label="Round">
          {data.rounds.map(r => <option key={r.id} value={r.id}>Round {r.round} · {r.status === 'FAILED' ? 'could not run' : r.summary?.verdict === 'PASS' ? 'no failure' : `${(r.summary?.FAIL || 0) + (r.summary?.ERROR || 0)} failure(s)`}</option>)}</select></label>
        {canEdit && shown.id === data.latest?.id && <Btn icon={Bug} busy={busy === 'def'} disabled={!devDefects} title="Defects are drafted only for failures marked as developer defects"
          onClick={() => go('def', () => api.post(`/runs/${runId}/dev-check/defects`)).then(r => r && (reload(), r))}>Draft defects ({devDefects})</Btn>}
      </>}>
      {shown.status === 'FAILED' ? <>
        <Alert kind="err">{shown.error}</Alert>
        <div className="tiny muted mt-s">Fix the code (or choose another table mapping / output) and run it again, or run it in your environment and upload its output.</div>
      </> : <>
        {cmp && <div className="row wrap gap-s mb small">Compared with round {cmp.previous_round}:
          <Badge s="PASS">{cmp.fixed.length} fixed</Badge><Badge s="FAIL">{cmp.still_failing.length} still failing</Badge><Badge s={cmp.new_failures.length ? 'ERROR' : ''}>{cmp.new_failures.length} new failure(s)</Badge></div>}
        <div className="grid g4">
          <Stat label="Passed" value={s.PASS || 0} color="var(--pass)" />
          <Stat label="Failed" value={(s.FAIL || 0) + (s.ERROR || 0)} color={(s.FAIL || 0) + (s.ERROR || 0) ? 'var(--fail)' : undefined} />
          <Stat label="Expected output fails too" value={s.REFERENCE_FAILS || 0} sub="the requirement leaves these cases open" />
          <Stat label="Blocked / skipped / not in pack" value={(s.BLOCKED || 0) + (s.SKIPPED || 0) + (s.NOT_COVERED || 0)} />
        </div>
        <div className="small mt">Records: <b>{d.matched ?? '–'}</b> matched · <b>{d.missing ?? 0}</b> missing · <b>{d.extra ?? 0}</b> extra of {d.expected_rows} expected{d.keys?.length ? ` (on ${d.keys.join(', ')})` : ''}.
          {Object.keys(d.columns || {}).length > 0 && <> Values differ in {Object.entries(d.columns).map(([c, v]) => <span key={c} className="chip">{c} · {v.records}</span>)}</>}
          {shown.output?.blank_equals_null && <span className="tiny muted"> A CSV cannot tell a blank from a null: they count as the same.</span>}</div>

        <h4 className="mt">Failures</h4>
        {!failed.length ? <Empty>No test failed in this round.</Empty> : <FindingTable rows={failed} open={open} />}
        {refFails.length > 0 && <details className="mt"><summary className="small"><b>{refFails.length} test(s) fail on the expected output too</b>: the requirements do not say how to handle these records (a question, not the developer's defect)</summary>
          <FindingTable rows={refFails} open={open} /></details>}
        <details className="mt" open={all} onToggle={e => setAll(e.target.open)}><summary className="small">All {results.length} test cases</summary>
          {all && <div className="tw"><table className="t"><thead><tr><th>Test case</th><th>Result</th><th>Records in pack</th><th>Message</th></tr></thead><tbody>
            {results.map(r => <tr key={r.test_case}><td className="small"><span className="mono tiny">{r.test_case}</span> {r.title}</td><td><Badge s={r.status === 'REFERENCE_FAILS' ? 'BLOCKED' : r.status === 'NOT_COVERED' ? 'SKIPPED' : r.status}>{STATUS_TEXT[r.status] || r.status}</Badge></td>
              <td className="num mono small">{r.records_in_pack ?? '–'}</td><td className="tiny">{r.message}</td></tr>)}</tbody></table></div>}
        </details>
      </>}
    </Card>
  )
}

function FindingTable({ rows, open }) {
  return (
    <div className="tw"><table className="t">
      <thead><tr><th>Test case</th><th>Expected</th><th>Developer output</th><th>Where in the code</th><th>Decision</th><th /></tr></thead>
      <tbody>{rows.map(r => (
        <tr key={r.test_case}>
          <td className="small"><span className="mono tiny">{r.test_case}</span> {r.title}{r.added_by && <div><Badge className="outline" title="No test case looks at this: the whole-output comparison found it">no test case covers it</Badge></div>}{r.planted?.length ? <div className="tiny muted">Test records: {r.planted.slice(0, 2).join('; ')}</div> : null}</td>
          <td className="small mono" style={{ whiteSpace: 'pre-wrap' }}>{r.expected || '–'}</td>
          <td className="small mono" style={{ whiteSpace: 'pre-wrap' }}>{r.actual || '–'}</td>
          <td className="small mono">{where(r) || <span className="muted">–</span>}</td>
          <td>{r.triage ? <Badge s={DECISION_BADGE[r.triage.decision]}>{r.triage.label.split(' (')[0]}</Badge> : <span className="tiny muted">Not decided</span>}</td>
          <td><Btn onClick={() => open(r)}>Review</Btn></td>
        </tr>))}</tbody>
    </table></div>
  )
}

function CodeLines({ loc }) {
  const lines = (loc.text || '').split('\n')
  return (
    <div className="mt-s">
      <div className="tiny muted">{loc.file} · line {loc.line}{loc.end_line > loc.line ? `–${loc.end_line}` : ''} · {loc.note}</div>
      <pre className="pre" style={{ margin: '2px 0 0' }}>{lines.map((l, i) => `${String(loc.line + i).padStart(4)}  ${l}`).join('\n')}</pre>
    </div>
  )
}

const quoted = (v) => v === null || v === undefined ? 'null' : `"${v}"`

function TriageModal({ r, examples, isLatest, runId, labels, canTriage, onClose, onSaved }) {
  const [decision, setDecision] = useState(r.triage?.decision || '')
  const [note, setNote] = useState(r.triage?.note || '')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const save = async (dec) => {
    setBusy(true); setErr(null)
    try { onSaved(await api.put(`/runs/${runId}/dev-check/triage/${r.test_case}`, { decision: dec, note })) } catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  const code = r.code || {}
  return (
    <Modal title={`${r.test_case} · ${r.title}`} onClose={onClose}>
      <div className="grid g3 triage">
        <div><div className="tiny muted">Requirement</div>
          {(r.requirements || []).map(x => <div key={x} className="small">{x}</div>)}
          {r.expected_result && <div className="small mt-s">{r.expected_result}</div>}
          <div className="tiny muted mt-s">Situation: {r.situation || '–'}{r.records_in_pack != null ? ` · ${r.records_in_pack} record(s) in the pack` : ''}</div>
          {r.planted?.length > 0 && <div className="tiny muted mt-s">Test records: {r.planted.join('; ')}</div>}
        </div>
        <div><div className="tiny muted">Expected (from the requirements)</div>
          <div className="small mono" style={{ whiteSpace: 'pre-wrap' }}>{r.expected || '–'}</div>
          {code.reference && <><div className="tiny muted mt-s">The reference computes it as</div><pre className="pre" style={{ margin: 0 }}>{code.reference}</pre></>}
          {r.status === 'REFERENCE_FAILS' && <Alert kind="warn">The expected output fails this test too: {r.reference_message}</Alert>}
        </div>
        <div><div className="tiny muted">Developer output</div>
          <div className="small mono" style={{ whiteSpace: 'pre-wrap' }}>{r.actual || '–'}</div>
          {(code.locations || []).map((l, i) => <CodeLines key={i} loc={l} />)}
          {code.note && <div className="tiny muted mt-s">{code.note}</div>}
        </div>
      </div>
      <div className="small mt">{r.message}</div>
      {examples?.length > 0 ? <div className="tw mt-s"><table className="t">
        <thead><tr><th>Record</th><th>Expected</th><th>Developer output</th><th>Test record</th></tr></thead>
        <tbody>{examples.map((e, i) => <tr key={i}><td className="mono small">{e.key}</td>
          <td className="mono small" style={{ whiteSpace: 'pre' }}>{quoted(e.expected)}</td><td className="mono small" style={{ whiteSpace: 'pre' }}>{quoted(e.dev)}</td>
          <td className="tiny muted">{(e.planted || []).join('; ') || '–'}</td></tr>)}</tbody></table></div>
        : r.samples?.length > 0 && <div className="mt-s"><DataTable rows={r.samples} /></div>}
      <div className="mt">
        <div className="small"><b>Decision</b>{r.triage ? <span className="tiny muted"> · {r.triage.label} by {r.triage.by}{r.triage.gap_id ? ` · question ${r.triage.gap_id} on the Requirements step` : ''}</span> : null}</div>
        {canTriage && !isLatest && <div className="tiny muted mt-s">Decisions are made on the latest round: switch to it to decide.</div>}
        {canTriage && isLatest ? <>
          <div className="col gap-s mt-s">{Object.entries(labels).map(([k, l]) => <label key={k} className="row gap-s small"><input type="radio" name="decision" checked={decision === k} onChange={() => setDecision(k)} />{l}</label>)}</div>
          <label className="field mt-s">Note (optional)<textarea rows={2} value={note} onChange={e => setNote(e.target.value)} /></label>
          <div className="tiny muted mt-s">Developer defect: can be drafted as a defect. Reference error: correct the SQL on the SQL step and generate the pack again. Requirement unclear: opens a question on the Requirements step.</div>
          {err && <div className="mt-s"><Alert kind="err">{err}</Alert></div>}
          <div className="row wrap gap-s mt">{r.triage && <Btn busy={busy} onClick={() => save('CLEAR')}>Clear the decision</Btn>}<span className="grow" />
            <button className="btn" onClick={onClose}>Close</button>
            <Btn className="primary" busy={busy} disabled={!decision} onClick={() => save(decision)}>Save decision</Btn></div>
        </> : !canTriage && <div className="tiny muted mt-s">A QA lead (approver) decides whether a failure is the developer's.</div>}
      </div>
    </Modal>
  )
}
