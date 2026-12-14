import { useRef, useState } from 'react'
import { RefreshCw, Upload, Eye, Trash2, Cloud, DownloadCloud, Settings2, Database } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, DataTable, Empty, Loading, Modal, useAction, useLoad, useToast } from '../../components/ui.jsx'
import BlobPath, { StoragePath, blobName } from '../../components/BlobPath.jsx'
import { FileOptions, appendOpts, headerDoubtful, isExcel, optsOf, readSummary } from '../../components/FileOptions.jsx'
import DataContract from '../../components/DataContract.jsx'
import BlankSettings from '../../components/BlankSettings.jsx'
import SqlTablePicker from '../../components/SqlTablePicker.jsx'

export default function Profiling() {
  const { runId, run, reload: reloadRun, meta } = useRun()
  const [profiles, reload] = useLoad(() => api.get(`/runs/${runId}/profiles`), [runId])
  const [preview, setPreview] = useState(null)
  const [adding, setAdding] = useState(null) // { role: 'sources' | 'target', from: 'file' | 'blob', file, opts }
  const [reading, setReading] = useState(null) // { d, opts }: read a stored file again with other options
  const [err, setErr] = useState(null)
  const [busy, act] = useAction()
  const toast = useToast()
  const fileRef = useRef()
  const refresh = () => { reload(); reloadRun() }
  const sa = run?.mode === 'STANDALONE'
  const rechecked = sa ? 'configuration re-checked' : 'requirements re-checked'
  const fail = (e) => { setErr(e.message); throw e }

  const add = () => act('up', async () => {
    const { role, from, file, path, opts } = adding
    setErr(null)
    try {
      if (from === 'blob') await api.post(`/runs/${runId}/datasets/${role}/blob`, { path, ...optsOf(opts) })
      else { const fd = new FormData(); fd.append('file', file); fd.append('label', file.name); appendOpts(fd, opts); await api.upload(`/runs/${runId}/datasets/${role}`, fd) }
    } catch (e) { fail(e) }
    setAdding(null); await api.post(`/runs/${runId}/profile`); refresh()
  }, `${adding?.role === 'target' ? 'Target replaced' : sa ? 'Source replaced' : 'Source added'}; ${rechecked}`)

  const addSql = (spec) => act('sql', async () => {
    setErr(null)
    try { await api.post(`/runs/${runId}/datasets/${adding.role}/sql`, spec) } catch (e) { fail(e) }
    setAdding(null); await api.post(`/runs/${runId}/profile`); refresh()
  }, `${adding?.role === 'target' ? 'Target' : 'Source'} read from the database; ${rechecked}`)

  const reread = () => act('rr', async () => {
    setErr(null)
    let r
    try { r = await api.post(`/runs/${runId}/datasets/${reading.d.id}/read-options`, optsOf(reading.opts)) } catch (e) { fail(e) }
    setReading(null)
    if (!r.unchanged) await api.post(`/runs/${runId}/profile`)
    refresh()
    toast(r.unchanged ? 'Same options: nothing changed' : `${r.dataset.filename} read again: ${r.dataset.row_count} rows, ${r.dataset.columns.length} columns; ${rechecked}`, 'ok')
  })
  const openAdd = (role) => { setErr(null); setAdding({ role, from: 'file', file: null, path: '', opts: {} }) }
  const reloadDs = (d) => act(`rl-${d.id}`, async () => {
    const r = await api.post(`/runs/${runId}/datasets/${d.id}/reload`)
    if (!r.unchanged) await api.post(`/runs/${runId}/profile`)
    refresh()
    toast(r.unchanged ? `${d.alias}: no change in storage` : `${d.alias} reloaded (${r.dataset.row_count} rows); ${rechecked}`, 'ok')
  })

  const synth = run?.settings?.synthetic_of
  return (
    <div className="col">
      {synth && run.settings.synthetic_pending && <Alert kind="info"><b>Run on synthetic data.</b> The source files were generated from {synth} to recreate the test cases its data did not cover. Run your pipeline on them and upload its output with <b>Replace target</b>: {sa ? "the original run's configuration is then applied" : 'the requirements and the SQL of the original run are then applied'} and the test pack is built.</Alert>}
      <Card title="Data files" sub={sa ? 'One source file and one target file. Originals are stored read-only with content fingerprints. Uploading a file replaces the current one, re-checks the saved configuration and rebuilds the test pack.'
          : 'The uploaded source and target files. Originals are stored read-only with content fingerprints. Changing the files re-checks the requirements and, when they are complete, regenerates the SQL.'}
        actions={<>
          <Btn icon={Upload} onClick={() => openAdd('sources')}>{sa ? 'Replace source' : 'Add source'}</Btn>
          <Btn icon={Upload} onClick={() => openAdd('target')}>Replace target</Btn>
          <Btn icon={RefreshCw} busy={busy === 'prof'} onClick={() => act('prof', async () => { await api.post(`/runs/${runId}/profile`); refresh() }, 'Profiles refreshed')}>Re-check files</Btn>
        </>} flush>
        {!profiles ? <Loading /> : !profiles.length ? <Empty>No datasets uploaded.</Empty> : (
          <div className="tw"><table className="t">
            <thead><tr><th>Role</th><th>Alias</th><th>File</th><th className="num">Rows</th><th className="num">Cols</th><th>Candidate keys</th><th>Feeds target</th><th>Fingerprint</th><th /></tr></thead>
            <tbody>{profiles.map(({ dataset: d, profile: p }) => (
              <tr key={d.id}>
                <td><Badge s={d.role === 'TARGET' ? 'info' : ''}>{d.role}</Badge></td>
                <td className="mono">{d.alias}</td>
                <td className="small" style={{ maxWidth: 320, overflowWrap: 'anywhere' }}>{d.filename}{d.sheet_name && <span className="muted"> · {d.sheet_name}</span>}<div className="tiny muted">{(d.size_bytes / 1024).toFixed(1)} KB · {readSummary(d.parse_info || { format: d.file_format })}</div>
                  {headerDoubtful(d.parse_info || {}) && <button className="linklike tiny" style={{ color: 'var(--blocked)' }} onClick={() => { setErr(null); setReading({ d, opts: { ...(d.parse_info?.options || {}) } }) }}>
                    The first row may be data, not column names: check the read options</button>}
                  {d.parse_info?.inconsistent_rows > 0 && <button className="linklike tiny" style={{ color: 'var(--fail)', display: 'block' }} onClick={() => { setErr(null); setReading({ d, opts: { ...(d.parse_info?.options || {}) } }) }}>
                    {d.parse_info.inconsistent_rows} row(s) have a different number of fields than the header{d.row_count === 0 ? ', so no record could be read' : ''}: check the delimiter</button>}
                  {d.source_uri && <StoragePath uri={d.source_uri} />}</td>
                <td className="num">{d.row_count}</td><td className="num">{d.columns.length}</td>
                <td>{p?.candidate_keys?.length ? p.candidate_keys.map(k => <span className="chip" key={k.join()}>{k.join(' + ')}</span>) : <span className="muted small">none</span>}</td>
                <td onClick={e => e.stopPropagation()}>{d.role === 'SOURCE' && !sa ? <input type="checkbox" checked={d.feeds_target}
                  onChange={e => act('f', async () => { await api.patch(`/runs/${runId}/datasets/${d.id}`, { feeds_target: e.target.checked }); refresh() })} /> : '—'}</td>
                <td className="tiny mono muted" title={d.fingerprint}>{d.fingerprint.slice(7, 19)}…</td>
                <td className="nowrap" onClick={e => e.stopPropagation()}>
                  <button className="btn sm ghost" title="Read options: delimiter, header row, column names" aria-label={`Read options for ${d.filename}`}
                    onClick={() => { setErr(null); setReading({ d, opts: { ...(d.parse_info?.options || {}) } }) }}><Settings2 size={14} /></button>
                  <button className="btn sm ghost" title="Preview rows" onClick={() => act('pv', async () => setPreview({ d, data: await api.get(`/runs/${runId}/datasets/${d.id}/preview?limit=50`) }))}><Eye size={14} /></button>
                  {d.source_uri && <button className="btn sm ghost" title="Read again from storage" aria-label={`Reload ${d.alias} from storage`} disabled={busy === `rl-${d.id}`}
                    onClick={() => reloadDs(d)}><DownloadCloud size={14} /></button>}
                  <button className="btn sm ghost" title="Remove" onClick={() => window.confirm(`Remove ${d.filename} from this run?`) && act('rm', async () => { await api.del(`/runs/${runId}/datasets/${d.id}`); refresh() })}><Trash2 size={14} /></button>
                </td>
              </tr>))}</tbody>
          </table></div>
        )}
      </Card>

      {(profiles || []).filter(({ dataset: d }) => d.parse_info?.header_auto).map(({ dataset: d }) => d.role === 'TARGET'
        ? <Alert key={d.id} kind="warn"><b>{d.filename} has no header row.</b> Its first row is a record, so its columns are named COL_1, COL_2 and so on. A target file is expected to have column names: the file check reports this as a failure. If the file is meant to be like this, give the names with the read options.</Alert>
        : <NoHeaderNames key={d.id} runId={runId} d={d} rechecked={rechecked} onDone={refresh}
            onEdit={(names) => { setErr(null); setReading({ d, opts: { ...(d.parse_info?.options || {}), header: 'no', column_names: names } }) }} />)}

      {adding && <Modal title={adding.role === 'target' ? 'Replace the target' : sa ? 'Replace the source' : 'Add a source'} onClose={() => setAdding(null)}>
        <div className="seg mb" role="tablist">
          <button role="tab" aria-selected={adding.from === 'file'} className={adding.from === 'file' ? 'on' : ''} onClick={() => setAdding(a => ({ ...a, from: 'file' }))}><Upload size={13} />Upload file</button>
          <button role="tab" aria-selected={adding.from === 'blob'} className={adding.from === 'blob' ? 'on' : ''} onClick={() => setAdding(a => ({ ...a, from: 'blob' }))}><Cloud size={13} />Azure storage path</button>
          <button role="tab" aria-selected={adding.from === 'sql'} className={adding.from === 'sql' ? 'on' : ''} onClick={() => setAdding(a => ({ ...a, from: 'sql' }))}><Database size={13} />Database table</button>
        </div>
        {adding.from === 'sql' ? <>
          <SqlTablePicker busy={busy === 'sql'} addLabel={adding.role === 'target' || sa ? 'Replace with this table' : 'Add this table'} onAdd={addSql} />
          {err && <div className="mt"><Alert kind="err">{err}</Alert></div>}
          <div className="tiny muted mt-s">The rows are read once into a snapshot, with the database's own column types. <b>Reload</b> on the Data files list reads the table again.</div>
        </> : <>
        {adding.from === 'file' ? <div className="row gap-s mb">
          <Btn icon={Upload} onClick={() => fileRef.current.click()}>{adding.file ? 'Choose another file' : 'Choose file'}</Btn>
          <span className="small">{adding.file ? <><b>{adding.file.name}</b> <span className="muted">({(adding.file.size / 1024).toFixed(1)} KB)</span></> : <span className="muted">CSV, TXT/TSV, XLSX, JSON, Parquet</span>}</span>
          <input ref={fileRef} type="file" hidden accept=".csv,.txt,.tsv,.xlsx,.json,.ndjson,.parquet" aria-label="File"
            onChange={e => { const f = e.target.files[0]; e.target.value = ''; if (f) setAdding(a => ({ ...a, file: f })) }} />
        </div> : <div className="mb">
          {adding.path ? <div className="row gap-s small"><StoragePath uri={adding.path} /><button className="btn sm ghost" onClick={() => setAdding(a => ({ ...a, path: '' }))}>Change</button></div>
            : <BlobPath addLabel="Use this path" onAdd={({ path }) => setAdding(a => ({ ...a, path }))} />}
        </div>}
        <div className="small mb-s"><b>How to read the file</b> <span className="muted">(leave as is to detect it)</span></div>
        <FileOptions excel={isExcel(adding.file?.name || (adding.path && blobName(adding.path)))} value={adding.opts} onChange={o => setAdding(a => ({ ...a, opts: o }))} />
        {err && <div className="mt"><Alert kind="err">{err}</Alert></div>}
        <div className="row gap-s mt"><span className="grow" />
          <button className="btn" onClick={() => setAdding(null)}>Cancel</button>
          <Btn className="primary" icon={Upload} busy={busy === 'up'} disabled={adding.from === 'file' ? !adding.file : !adding.path} onClick={add}>
            {adding.role === 'target' || sa ? 'Replace' : 'Add'}</Btn></div>
        </>}
        {(adding.role === 'target' || sa) && <div className="tiny muted mt-s">The current {adding.role === 'target' ? 'target' : 'source'} file is replaced. {sa ? 'The saved configuration is kept when its columns still fit, and the test pack is rebuilt.' : 'The requirements are re-checked.'}</div>}
      </Modal>}
      {reading && <Modal title={`Read options · ${reading.d.filename}`} onClose={() => setReading(null)}>
        <div className="small mb">Currently read as: <b>{readSummary(reading.d.parse_info || {})}</b> → {reading.d.row_count} rows, {reading.d.columns.length} columns
          <div className="tiny muted mono mt-s" style={{ overflowWrap: 'anywhere' }}>{reading.d.columns.map(c => c.name).join(', ')}</div>
          {reading.d.parse_info?.duplicate_columns?.length > 0 && <div className="tiny mt-s" style={{ color: 'var(--fail)' }}>Duplicate column names: {reading.d.parse_info.duplicate_columns.join(', ')}</div>}</div>
        <FileOptions excel={isExcel(reading.d.filename)} value={reading.opts} onChange={o => setReading(r => ({ ...r, opts: o }))} />
        {err && <div className="mt"><Alert kind="err">{err}</Alert></div>}
        <div className="row gap-s mt"><span className="grow" />
          <button className="btn" onClick={() => setReading(null)}>Cancel</button>
          <Btn className="primary" icon={RefreshCw} busy={busy === 'rr'} onClick={reread}>Read the file again</Btn></div>
        <div className="tiny muted mt-s">The stored file is read again with these options; nothing is uploaded. {sa ? 'The saved configuration is kept when its columns still fit, and the test pack is rebuilt.' : 'The requirements are re-checked.'} If the file cannot be read this way, the current version is kept.</div>
      </Modal>}
      <DataContract runId={runId} canEdit={meta?.role !== 'viewer'} onChange={reloadRun} />
      <BlankSettings runId={runId} settings={run?.settings} canEdit={meta?.role !== 'viewer'} onSaved={() => { reloadRun(); toast('Saved; the test pack was rebuilt', 'ok') }}
        columns={(profiles || []).find(x => x.dataset.role === 'TARGET')?.dataset.columns.map(c => c.name) || []} />
      {preview && <Modal title={`Preview · ${preview.d.alias}`} onClose={() => setPreview(null)}><DataTable columns={preview.data.columns} rows={preview.data.rows} /></Modal>}
    </div>
  )
}

/** A source read without a header row: suggest a name for each column from the target column holding the same data. */
function NoHeaderNames({ runId, d, rechecked, onDone, onEdit }) {
  const [sug] = useLoad(() => api.get(`/runs/${runId}/datasets/${d.id}/name-suggestions`), [runId, d.id])
  const [busy, act] = useAction()
  const named = (sug?.columns || []).filter(c => c.suggested)
  const apply = () => act('nm', async () => {
    await api.post(`/runs/${runId}/datasets/${d.id}/read-options`, { delimiter: d.parse_info?.options?.delimiter || '', sheet_name: d.parse_info?.options?.sheet_name || '', header: 'no', column_names: sug.names })
    await api.post(`/runs/${runId}/profile`)
    onDone()
  }, `${d.filename}: columns named; ${rechecked}`)
  return (
    <Card title={`${d.filename} has no header row`} sub="Its first row is a record, so it was kept as data and the columns were named COL_1, COL_2 and so on. The columns are paired with the target by their data. You can also give them names, suggested from the target column that holds the same values.">
      {!sug ? <Loading /> : <>
        <div className="tw"><table className="t">
          <thead><tr><th>Column</th><th>Suggested name</th><th>Why</th></tr></thead>
          <tbody>{sug.columns.map(c => (
            <tr key={c.column}><td className="mono small">{c.column}</td><td className="mono small">{c.suggested || <span className="muted">keep {c.column}</span>}</td><td className="small muted">{c.why}</td></tr>))}</tbody>
        </table></div>
        <div className="row wrap gap-s mt">
          <Btn className="primary" busy={busy === 'nm'} disabled={!named.length} onClick={apply}>Use these names</Btn>
          <Btn onClick={() => onEdit(sug.names)}>Edit the names</Btn>
          <span className="tiny muted">The file is read again with these names; nothing is uploaded.</span>
        </div>
      </>}
    </Card>
  )
}
