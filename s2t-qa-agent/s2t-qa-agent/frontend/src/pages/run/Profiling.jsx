import { useRef, useState } from 'react'
import { RefreshCw, Upload, Eye, Trash2, Cloud, DownloadCloud } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Badge, Btn, Card, DataTable, Empty, Loading, Modal, useAction, useLoad, useToast } from '../../components/ui.jsx'
import BlobPath, { StoragePath } from '../../components/BlobPath.jsx'

export default function Profiling() {
  const { runId, run, reload: reloadRun } = useRun()
  const [profiles, reload] = useLoad(() => api.get(`/runs/${runId}/profiles`), [runId])
  const [preview, setPreview] = useState(null)
  const [fromStorage, setFromStorage] = useState(null) // 'sources' | 'target' | null
  const [busy, act] = useAction()
  const toast = useToast()
  const srcRef = useRef(); const tgtRef = useRef()
  const refresh = () => { reload(); reloadRun() }
  const sa = run?.mode === 'STANDALONE'

  const upload = (role, f) => act('up', async () => {
    const fd = new FormData(); fd.append('file', f); fd.append('label', f.name)
    await api.upload(`/runs/${runId}/datasets/${role}`, fd); await api.post(`/runs/${runId}/profile`); refresh()
  }, sa ? (role === 'target' ? 'Target replaced; configuration re-checked' : 'Source replaced; configuration re-checked') : 'File added; requirements re-checked')

  const addFromStorage = (role, path) => act('blob', async () => {
    await api.post(`/runs/${runId}/datasets/${role}/blob`, { path }); setFromStorage(null)
    await api.post(`/runs/${runId}/profile`); refresh()
  }, role === 'target' ? 'Target read from storage; requirements re-checked' : 'Source read from storage; requirements re-checked')
  const reloadDs = (d) => act(`rl-${d.id}`, async () => {
    const r = await api.post(`/runs/${runId}/datasets/${d.id}/reload`)
    if (!r.unchanged) await api.post(`/runs/${runId}/profile`)
    refresh()
    toast(r.unchanged ? `${d.alias}: no change in storage` : `${d.alias} reloaded (${r.dataset.row_count} rows); requirements re-checked`, 'ok')
  })

  return (
    <div className="col">
      <Card title="Data files" sub={sa ? 'One source file and one target file. Originals are stored read-only with content fingerprints. Uploading a file replaces the current one, re-checks the saved configuration and rebuilds the test pack.'
          : 'The uploaded source and target files. Originals are stored read-only with content fingerprints. Changing the files re-checks the requirements and, when they are complete, regenerates the SQL.'}
        actions={<>
          <Btn icon={Upload} onClick={() => srcRef.current.click()} busy={busy === 'up'}>{sa ? 'Replace source' : 'Add source'}</Btn>
          <Btn icon={Upload} onClick={() => tgtRef.current.click()}>Replace target</Btn>
          <Btn icon={Cloud} onClick={() => setFromStorage('sources')}>From Azure storage</Btn>
          <Btn icon={RefreshCw} busy={busy === 'prof'} onClick={() => act('prof', async () => { await api.post(`/runs/${runId}/profile`); refresh() }, 'Profiles refreshed')}>Re-check files</Btn>
          <input ref={srcRef} type="file" hidden onChange={e => { const f = e.target.files[0]; e.target.value = ''; if (f) upload('sources', f) }} />
          <input ref={tgtRef} type="file" hidden onChange={e => { const f = e.target.files[0]; e.target.value = ''; if (f) upload('target', f) }} />
        </>} flush>
        {!profiles ? <Loading /> : !profiles.length ? <Empty>No datasets uploaded.</Empty> : (
          <div className="tw"><table className="t">
            <thead><tr><th>Role</th><th>Alias</th><th>File</th><th className="num">Rows</th><th className="num">Cols</th><th>Candidate keys</th><th>Feeds target</th><th>Fingerprint</th><th /></tr></thead>
            <tbody>{profiles.map(({ dataset: d, profile: p }) => (
              <tr key={d.id}>
                <td><Badge s={d.role === 'TARGET' ? 'info' : ''}>{d.role}</Badge></td>
                <td className="mono">{d.alias}</td>
                <td className="small" style={{ maxWidth: 320, overflowWrap: 'anywhere' }}>{d.filename}{d.sheet_name && <span className="muted"> · {d.sheet_name}</span>}<div className="tiny muted">{d.file_format} · {(d.size_bytes / 1024).toFixed(1)} KB</div>
                  {d.source_uri && <StoragePath uri={d.source_uri} />}</td>
                <td className="num">{d.row_count}</td><td className="num">{d.columns.length}</td>
                <td>{p?.candidate_keys?.length ? p.candidate_keys.map(k => <span className="chip" key={k.join()}>{k.join(' + ')}</span>) : <span className="muted small">none</span>}</td>
                <td onClick={e => e.stopPropagation()}>{d.role === 'SOURCE' && !sa ? <input type="checkbox" checked={d.feeds_target}
                  onChange={e => act('f', async () => { await api.patch(`/runs/${runId}/datasets/${d.id}`, { feeds_target: e.target.checked }); refresh() })} /> : '—'}</td>
                <td className="tiny mono muted" title={d.fingerprint}>{d.fingerprint.slice(7, 19)}…</td>
                <td className="nowrap" onClick={e => e.stopPropagation()}>
                  <button className="btn sm ghost" title="Preview rows" onClick={() => act('pv', async () => setPreview({ d, data: await api.get(`/runs/${runId}/datasets/${d.id}/preview?limit=50`) }))}><Eye size={14} /></button>
                  {d.source_uri && <button className="btn sm ghost" title="Read again from storage" aria-label={`Reload ${d.alias} from storage`} disabled={busy === `rl-${d.id}`}
                    onClick={() => reloadDs(d)}><DownloadCloud size={14} /></button>}
                  <button className="btn sm ghost" title="Remove" onClick={() => window.confirm(`Remove ${d.filename} from this run?`) && act('rm', async () => { await api.del(`/runs/${runId}/datasets/${d.id}`); refresh() })}><Trash2 size={14} /></button>
                </td>
              </tr>))}</tbody>
          </table></div>
        )}
      </Card>

      {fromStorage && <Modal title="Add data from Azure storage" onClose={() => setFromStorage(null)}>
        <div className="seg mb" role="tablist">
          <button role="tab" aria-selected={fromStorage === 'sources'} className={fromStorage === 'sources' ? 'on' : ''} onClick={() => setFromStorage('sources')}>New source</button>
          <button role="tab" aria-selected={fromStorage === 'target'} className={fromStorage === 'target' ? 'on' : ''} onClick={() => setFromStorage('target')}>Replace target</button>
        </div>
        <BlobPath busy={busy === 'blob'} addLabel={fromStorage === 'target' ? 'Use as target' : 'Add source'} onAdd={({ path }) => addFromStorage(fromStorage, path)} />
      </Modal>}
      {preview && <Modal title={`Preview · ${preview.d.alias}`} onClose={() => setPreview(null)}><DataTable columns={preview.data.columns} rows={preview.data.rows} /></Modal>}
    </div>
  )
}
