import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Database, Eye, Plus, Search } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Btn, DataTable } from './ui.jsx'

/** Pick a table (or write a read-only SELECT) on a saved database connection, preview it and add it. */
export default function SqlTablePicker({ onAdd, addLabel = 'Add', busy = false }) {
  const [conns, setConns] = useState(null)
  const [conn, setConn] = useState('')
  const [kind, setKind] = useState('table')
  const [table, setTable] = useState('')
  const [query, setQuery] = useState('')
  const [limit, setLimit] = useState(2000000)
  const [tables, setTables] = useState(null)
  const [pv, setPv] = useState(null)
  const [err, setErr] = useState(null)
  const [working, setWorking] = useState(null)
  useEffect(() => {
    api.get('/settings/databases').then(r => { setConns(r.connections); if (r.connections.length === 1) setConn(r.connections[0].name) }).catch(e => setErr(e.message))
  }, [])
  useEffect(() => { setTables(null); setPv(null) }, [conn])
  const spec = () => ({ connection: conn, ...(kind === 'table' ? { table: table.trim() } : { query: query.trim() }), row_limit: Number(limit) || 2000000 })
  const run = async (what, fn) => { setWorking(what); setErr(null); try { await fn() } catch (e) { setErr(e.message) } finally { setWorking(null) } }
  if (!conns) return <div className="small muted">Loading the database connections…</div>
  if (!conns.length) return <Alert kind="info">No database connection is set up yet. An admin adds one under <Link to="/settings">Settings → Database connections</Link> (SQL Server / Azure SQL / Synapse, Snowflake, PostgreSQL, MySQL).</Alert>
  const ready = conn && (kind === 'table' ? table.trim() : query.trim())
  return (
    <div className="col gap-s">
      <div className="row wrap gap-s" style={{ alignItems: 'flex-end' }}>
        <label className="field">Connection<select value={conn} onChange={e => setConn(e.target.value)} aria-label="Connection">
          <option value="">Choose…</option>{conns.map(c => <option key={c.name} value={c.name}>{c.name} · {c.label}{c.database ? ` · ${c.database}` : ''}</option>)}</select></label>
        <div className="seg" role="tablist">
          <button role="tab" aria-selected={kind === 'table'} className={kind === 'table' ? 'on' : ''} onClick={() => setKind('table')}>Table or view</button>
          <button role="tab" aria-selected={kind === 'query'} className={kind === 'query' ? 'on' : ''} onClick={() => setKind('query')}>SELECT query</button>
        </div>
      </div>
      {kind === 'table' ? <div className="row wrap gap-s" style={{ alignItems: 'flex-end' }}>
        <label className="field grow">Table (schema.table)<input value={table} onChange={e => setTable(e.target.value)} list="sql-tables" placeholder="dbo.customers" aria-label="Table" /></label>
        <datalist id="sql-tables">{(tables || []).map(t => <option key={t.full_name} value={t.full_name}>{t.kind}</option>)}</datalist>
        <Btn icon={Search} busy={working === 'list'} disabled={!conn} onClick={() => run('list', async () => setTables(await api.get(`/settings/databases/${conn}/tables`)))}>Browse tables</Btn>
      </div> : <label className="field">Read-only SELECT<textarea rows={4} className="mono small" value={query} onChange={e => setQuery(e.target.value)} placeholder="SELECT * FROM sales.orders WHERE order_date >= '2026-01-01'" aria-label="Query" /></label>}
      {tables && <div className="tiny muted">{tables.length} table(s) and view(s) found: type to filter, or pick from the list.</div>}
      <details><summary className="small">Row limit</summary>
        <label className="field mt-s" style={{ maxWidth: 220 }}>At most (rows)<input type="number" min="1" value={limit} onChange={e => setLimit(e.target.value)} /></label>
        <div className="tiny muted">A larger result is refused rather than cut off; filter it with a query.</div></details>
      {err && <Alert kind="err">{err}</Alert>}
      <div className="row gap-s">
        <Btn icon={Eye} busy={working === 'pv'} disabled={!ready} onClick={() => run('pv', async () => setPv(await api.post(`/settings/databases/${conn}/preview`, kind === 'table' ? { table } : { query })))}>Preview</Btn>
        <span className="grow" />
        <Btn className="primary" icon={busy ? Database : Plus} busy={busy} disabled={!ready} onClick={() => onAdd(spec())}>{addLabel}</Btn>
      </div>
      {pv && <div><div className="tiny muted mono mb-s">{pv.sql}</div><DataTable columns={pv.columns} rows={pv.rows} /></div>}
    </div>
  )
}
