import { useState } from 'react'
import { GitBranch, KeyRound, Plus, PlugZap, Save, Trash2 } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, Loading, useLoad } from './ui.jsx'

const blank = (provider = 'github') => ({ name: '', provider, base_url: '', owner: '', project: '', repo: '', default_branch: '', username: '', token: '' })
const OWNER = { github: ['Owner (user or organization)', 'LatentView-Analytics-Ltd'], bitbucket: ['Workspace', 'decisionpoint_in'], azure: ['Organization', 'latentview'] }
const TOKEN = {
  github: 'Fine-grained personal access token with Contents: read only',
  bitbucket: 'App password / API token with Repositories: read only',
  azure: 'Personal access token with Code: read only',
}

/** Linked code repositories for the dev code check. Tokens are stored encrypted and never shown; the agent only reads. */
export default function RepoConnections({ isAdmin }) {
  const [data, reload] = useLoad(() => api.get('/settings/repos'), [])
  const [f, setF] = useState(null)
  const [isNew, setIsNew] = useState(false)
  const [busy, setBusy] = useState(null)
  const [msg, setMsg] = useState(null)
  const go = async (what, fn) => { setBusy(what); setMsg(null); try { return await fn() } catch (e) { setMsg({ kind: 'err', text: e.message }) } finally { setBusy(null) } }
  if (!data) return <Card title="Code repositories"><Loading rows={2} /></Card>
  const set = (k) => (e) => setF({ ...f, [k]: e.target.value })
  const save = () => go('save', async () => {
    const { name, ...body } = f
    await api.put(`/settings/repos/${encodeURIComponent(name)}`, body)
    setMsg({ kind: 'ok', text: `Repository ${name} saved` }); setF(null); reload()
  })
  const test = (name) => go(`t-${name}`, async () => {
    const r = await api.post(`/settings/repos/${encodeURIComponent(name)}/test`)
    setMsg({ kind: r.warnings?.length ? 'warn' : 'ok', text: `${name}: connected to ${r.repository} (default branch ${r.default_branch || '–'})${r.warnings?.length ? `. ${r.warnings.join(' ')}` : ''}` })
  })
  const remove = (name) => window.confirm(`Remove the repository ${name}? Rounds already checked keep the code they read.`) && go(`d-${name}`, async () => { await api.del(`/settings/repos/${encodeURIComponent(name)}`); reload() })
  return (
    <Card title={<span className="row gap-s"><GitBranch size={16} /><h3>Code repositories</h3></span>}
      sub="Developer code for the dev code check, read at a branch or commit: GitHub, Bitbucket Cloud, Azure DevOps. The agent only reads .sql and .yml files. Tokens are stored encrypted on this server and never shown again: use a read-only one."
      actions={isAdmin && !f && <Btn icon={Plus} onClick={() => { setF(blank()); setIsNew(true) }}>Add repository</Btn>}>
      {msg && <div className="mb"><Alert kind={msg.kind}>{msg.text}</Alert></div>}
      {!data.connections.length && !f && <div className="small muted">No repository yet.{isAdmin ? ' Add one to read developer code in the dev code check.' : ' Ask an admin to add one.'}</div>}
      {data.connections.length > 0 && <div className="tw"><table className="t">
        <thead><tr><th>Name</th><th>Provider</th><th>Repository</th><th>Default branch</th><th /></tr></thead>
        <tbody>{data.connections.map(c => (
          <tr key={c.name}>
            <td className="mono small">{c.name}</td>
            <td className="small">{c.label}{c.has_token && <div><Badge className="outline"><KeyRound size={10} /> token saved</Badge></div>}</td>
            <td className="small mono" style={{ overflowWrap: 'anywhere' }}>{c.owner}/{c.provider === 'azure' ? `${c.project}/` : ''}{c.repo}</td>
            <td className="small mono">{c.default_branch || '–'}</td>
            <td><div className="row gap-s">
              <Btn icon={PlugZap} busy={busy === `t-${c.name}`} onClick={() => test(c.name)}>Test</Btn>
              {isAdmin && <Btn onClick={() => { setF({ ...blank(c.provider), ...Object.fromEntries(Object.entries(c).map(([k, v]) => [k, v ?? ''])), token: '' }); setIsNew(false) }}>Edit</Btn>}
              {isAdmin && <Btn className="danger" icon={Trash2} busy={busy === `d-${c.name}`} onClick={() => remove(c.name)}>Remove</Btn>}
            </div></td>
          </tr>))}</tbody>
      </table></div>}
      {f && <div className="card card-b mt" style={{ background: 'var(--surface-2)' }}>
        <div className="grid g2">
          <label className="field">Name<input value={f.name} onChange={set('name')} disabled={!isNew} placeholder="etl_repo" /></label>
          <label className="field">Provider<select value={f.provider} onChange={e => setF({ ...blank(e.target.value), name: f.name })}>
            {Object.entries(data.providers).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
          <label className="field">{OWNER[f.provider][0]}<input value={f.owner} onChange={set('owner')} placeholder={OWNER[f.provider][1]} /></label>
          {f.provider === 'azure' && <label className="field">Project<input value={f.project} onChange={set('project')} /></label>}
          <label className="field">Repository<input value={f.repo} onChange={set('repo')} placeholder="data-pipelines" /></label>
          <label className="field">Default branch (optional)<input value={f.default_branch} onChange={set('default_branch')} placeholder="main" /></label>
          {f.provider === 'bitbucket' && <label className="field">User name (for an app password; empty for an access token)<input value={f.username} onChange={set('username')} autoComplete="off" /></label>}
          <label className="field">Access token<input type="password" value={f.token} onChange={set('token')} autoComplete="new-password" placeholder={isNew ? '' : 'leave empty to keep the saved token'} /></label>
          <label className="field">API address (optional)<input value={f.base_url} onChange={set('base_url')} placeholder={f.provider === 'github' ? 'https://api.github.com (GitHub Enterprise: https://host/api/v3)' : ''} /></label>
        </div>
        <div className="tiny muted mt-s">{TOKEN[f.provider]}. Client repositories need IT approval first.</div>
        <div className="row gap-s mt"><span className="grow" /><button className="btn" onClick={() => setF(null)}>Cancel</button>
          <Btn className="primary" icon={Save} busy={busy === 'save'} disabled={!f.name || !f.owner || !f.repo || (isNew && !f.token)} onClick={save}>Save repository</Btn></div>
      </div>}
    </Card>
  )
}
