import { useState } from 'react'
import { Database, Plus, Save, PlugZap, Trash2, KeyRound } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, Loading, useLoad } from './ui.jsx'

const AUTH_LABEL = {
  password: 'User name and password', entra_password: 'Microsoft Entra ID: user name and password', entra_interactive: 'Microsoft Entra ID: sign in in a browser window',
  entra_integrated: 'Microsoft Entra ID: this Windows account', windows: 'Windows account (on-premises)', externalbrowser: 'Single sign-on in a browser window (SSO)',
}
const HOST = { sqlserver: ['Server', 'myserver.database.windows.net'], snowflake: ['Account identifier', 'myorg-myaccount'], postgres: ['Host', 'db.example.com'], mysql: ['Host', 'db.example.com'] }
const blank = (type = 'sqlserver') => ({ name: '', dev_sandbox: false, type, host: '', port: '', database: '', schema: '', user: '', password: '', auth: 'password', warehouse: '', role: '', encrypt: true, trust_server_certificate: false, sslmode: '' })

/** Named database connections for sources and targets read from SQL tables. Passwords are stored encrypted and never shown. */
export default function DbConnections({ isAdmin }) {
  const [data, reload] = useLoad(() => api.get('/settings/databases'), [])
  const [f, setF] = useState(null) // the form: a new or an edited connection
  const [isNew, setIsNew] = useState(false)
  const [busy, setBusy] = useState(null)
  const [msg, setMsg] = useState(null)
  const go = async (what, fn) => {
    setBusy(what); setMsg(null)
    try { const r = await fn(); return r } catch (e) { setMsg({ kind: 'err', text: e.message }) } finally { setBusy(null) }
  }
  if (!data) return <Card title="Database connections"><Loading rows={2} /></Card>
  const set = (k) => (e) => setF({ ...f, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value })
  const save = () => go('save', async () => {
    const { name, ...body } = f
    await api.put(`/settings/databases/${encodeURIComponent(name)}`, { ...body, port: body.port || null })
    setMsg({ kind: 'ok', text: `Connection ${name} saved` }); setF(null); reload()
  })
  const test = (name) => go(`t-${name}`, async () => { const r = await api.post(`/settings/databases/${encodeURIComponent(name)}/test`); setMsg({ kind: 'ok', text: `${name}: connected · ${r.server}` }) })
  const remove = (name) => window.confirm(`Remove the connection ${name}? Runs that read from it keep their data but cannot reload it.`) && go(`d-${name}`, async () => { await api.del(`/settings/databases/${encodeURIComponent(name)}`); reload() })
  const auths = f ? (data.auth[f.type] || ['password']) : []
  const needsPw = f && ['password', 'entra_password'].includes(f.auth)
  return (
    <Card title={<span className="row gap-s"><Database size={16} /><h3>Database connections</h3></span>}
      sub="Read sources and targets straight from SQL tables: SQL Server / Azure SQL / Synapse, Snowflake, PostgreSQL and MySQL. Passwords are stored encrypted on this server and are never shown again. Use an account that can only read."
      actions={isAdmin && !f && <Btn icon={Plus} onClick={() => { setF(blank()); setIsNew(true) }}>Add connection</Btn>}>
      {msg && <div className="mb"><Alert kind={msg.kind}>{msg.text}</Alert></div>}
      {!data.connections.length && !f && <div className="small muted">No connection yet.{isAdmin ? ' Add one to read tables as sources or targets.' : ' Ask an admin to add one.'}</div>}
      {data.connections.length > 0 && <div className="tw"><table className="t">
        <thead><tr><th>Name</th><th>Database</th><th>Server / account</th><th>Sign-in</th><th /></tr></thead>
        <tbody>{data.connections.map(c => (
          <tr key={c.name}>
            <td className="mono small">{c.name}</td>
            <td className="small">{c.label}{c.database ? <div className="tiny muted">{c.database}{c.schema ? ` · ${c.schema}` : ''}</div> : null}</td>
            <td className="small mono" style={{ overflowWrap: 'anywhere' }}>{c.host}{c.port ? `:${c.port}` : ''}</td>
            <td className="tiny">{AUTH_LABEL[c.auth] || c.auth}{c.user ? <div className="muted">{c.user}</div> : null}{c.has_password && <Badge className="outline"><KeyRound size={10} /> password saved</Badge>}{c.dev_sandbox && <Badge className="outline" title="The dev code check may create a temporary schema here">sandbox</Badge>}</td>
            <td><div className="row gap-s">
              <Btn icon={PlugZap} busy={busy === `t-${c.name}`} onClick={() => test(c.name)}>Test</Btn>
              {isAdmin && <Btn onClick={() => { setF({ ...blank(c.type), ...Object.fromEntries(Object.entries(c).map(([k, v]) => [k, v ?? ''])), password: '' }); setIsNew(false) }}>Edit</Btn>}
              {isAdmin && <Btn className="danger" icon={Trash2} busy={busy === `d-${c.name}`} onClick={() => remove(c.name)}>Remove</Btn>}
            </div></td>
          </tr>))}</tbody>
      </table></div>}
      {f && <div className="card card-b mt" style={{ background: 'var(--surface-2)' }}>
        <div className="grid g2">
          <label className="field">Name<input value={f.name} onChange={set('name')} disabled={!isNew} placeholder="sales_dw" /></label>
          <label className="field">Database type<select value={f.type} onChange={e => setF({ ...blank(e.target.value), name: f.name })}>
            {Object.entries(data.types).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></label>
          <label className="field">{HOST[f.type][0]}<input value={f.host} onChange={set('host')} placeholder={HOST[f.type][1]} /></label>
          {f.type !== 'snowflake' && <label className="field">Port<input value={f.port} onChange={set('port')} placeholder={{ sqlserver: '1433', postgres: '5432', mysql: '3306' }[f.type]} /></label>}
          <label className="field">Database<input value={f.database} onChange={set('database')} /></label>
          {['snowflake', 'postgres', 'sqlserver'].includes(f.type) && <label className="field">Default schema (optional)<input value={f.schema} onChange={set('schema')} /></label>}
          {f.type === 'snowflake' && <><label className="field">Warehouse<input value={f.warehouse} onChange={set('warehouse')} /></label>
            <label className="field">Role (optional)<input value={f.role} onChange={set('role')} /></label></>}
          <label className="field">Sign-in<select value={f.auth} onChange={set('auth')}>{auths.map(a => <option key={a} value={a}>{AUTH_LABEL[a] || a}</option>)}</select></label>
          {!['entra_integrated', 'windows'].includes(f.auth) && <label className="field">User name<input value={f.user} onChange={set('user')} autoComplete="off" /></label>}
          {needsPw && <label className="field">Password<input type="password" value={f.password} onChange={set('password')} autoComplete="new-password" placeholder={isNew ? '' : 'leave empty to keep the saved password'} /></label>}
          {f.type === 'postgres' && <label className="field">SSL mode<select value={f.sslmode} onChange={set('sslmode')}>{['', 'require', 'verify-full', 'disable'].map(m => <option key={m} value={m}>{m || 'prefer (default)'}</option>)}</select></label>}
        </div>
        {f.type === 'sqlserver' && <div className="row wrap gap-l small mt-s">
          <label className="row gap-s"><input type="checkbox" checked={!!f.encrypt} onChange={set('encrypt')} />Encrypt the connection</label>
          <label className="row gap-s"><input type="checkbox" checked={!!f.trust_server_certificate} onChange={set('trust_server_certificate')} />Trust the server certificate (self-signed, on-premises)</label>
        </div>}
        {f.type !== 'sqlite' && <label className="row gap-s small mt-s"><input type="checkbox" checked={!!f.dev_sandbox} onChange={set('dev_sandbox')} />Development sandbox: the dev code check may create a temporary schema here, run the developer's code in it and drop it (never a production database; use a login that may create a schema)</label>}
        {f.type === 'sqlserver' && f.auth !== 'password' && <div className="tiny muted mt-s">Microsoft Entra ID and Windows sign-in need the free "ODBC Driver 18 for SQL Server" from Microsoft installed on the machine that runs the app.</div>}
        <div className="row gap-s mt"><span className="grow" /><button className="btn" onClick={() => setF(null)}>Cancel</button>
          <Btn className="primary" icon={Save} busy={busy === 'save'} disabled={!f.name || !f.host} onClick={save}>Save connection</Btn></div>
      </div>}
    </Card>
  )
}
