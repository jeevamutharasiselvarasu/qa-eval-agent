import { useState } from 'react'
import { FileSpreadsheet, FileText, FileCode2, FileX2, Columns3, Eye } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, Empty, Loading, Modal, useLoad, useToast } from './ui.jsx'

const KIND = { TABLE: ['Mapping sheet', FileSpreadsheet], TEXT: ['Document', FileText], SQL: ['SQL (hint only)', FileCode2] }

/** The ticket's attachments: what was read from each one, and how a mapping sheet's columns are used. */
export default function Attachments({ runId, canEdit, onChanged }) {
  const [data, reload, err] = useLoad(() => api.get(`/runs/${runId}/attachments`), [runId])
  const [edit, setEdit] = useState(null) // {att, sheet}
  const [sql, setSql] = useState(null)
  if (err) return <Card title="Attachments"><Alert kind="err">{err}</Alert></Card>
  if (!data) return <Card title="Attachments"><Loading rows={2} /></Card>
  const list = data.attachments
  return (
    <Card title={`Attachments (${list.length})`} sub="Rules are read from mapping sheets (Excel, CSV, tables in Word), from Word, PDF and text documents, with the file and row or page they came from. SQL files are shown on the SQL step as a hint only, so the reference SQL stays independent." flush>
      {!list.length ? <Empty>The ticket has no attachments.</Empty> : <div className="tw"><table className="t">
        <thead><tr><th>File</th><th>Read as</th><th>Found</th><th /></tr></thead>
        <tbody>{list.map(a => {
          const [label, Icon] = a.status === 'SKIPPED' ? ['Not read', FileX2] : (KIND[a.kind] || ['File', FileText])
          return (
            <tr key={a.id}>
              <td className="small" style={{ overflowWrap: 'anywhere' }}><span className="row gap-s"><Icon size={14} /><b>{a.filename}</b></span>
                {a.truncated && <div className="tiny muted">Only the first part of a very large file was read</div>}</td>
              <td className="small">{label}</td>
              <td className="small">
                {a.status === 'SKIPPED' ? <span className="muted">{a.reason}</span> : a.kind === 'SQL' ? <span className="muted">{a.sql_lines} line(s); not used for requirements</span> : <>
                  <b>{a.rules}</b> rule(s){a.questions ? <> · <span style={{ color: 'var(--blocked)' }}>{a.questions} question(s)</span></> : null}
                  {a.pages > 0 && <span className="muted"> · {a.pages} page(s)</span>}
                  {a.sheets.map(s => <div key={s.name} className="tiny mt-s">
                    <span className="mono">{s.name}</span>: {s.use
                      ? <>header row {s.header_row + 1}{s.target_table ? <>, target table <span className="mono">{s.target_table}</span></> : null} <Badge s={s.confirmed ? 'APPROVED' : 'PROPOSED'}>{s.confirmed ? 'confirmed' : 'recognised'}</Badge></>
                      : s.needs_table ? <span style={{ color: 'var(--blocked)' }}>several target tables: choose one</span>
                      : <span className="muted">not used as a mapping sheet</span>}
                    {s.needs_table && s.use && <span style={{ color: 'var(--blocked)' }}> · several target tables: choose one</span>}
                  </div>)}
                </>}
              </td>
              <td className="nowrap"><div className="col gap-s">
                {a.sheets.map(s => <Btn key={s.name} icon={Columns3} onClick={() => setEdit({ att: a, sheet: s })} title={`How ${s.name} is read`}>{a.sheets.length > 1 ? s.name : 'Check the columns'}</Btn>)}
                {a.kind === 'SQL' && a.status !== 'SKIPPED' && <Btn icon={Eye} onClick={async () => setSql(await api.get(`/runs/${runId}/attachments/${a.id}/sql`))}>View</Btn>}
              </div></td>
            </tr>)
        })}</tbody>
      </table></div>}
      {edit && <SheetEditor runId={runId} att={edit.att} sheet={edit.sheet} roles={data.roles} canEdit={canEdit} onClose={() => setEdit(null)}
        onSaved={() => { setEdit(null); reload(); onChanged && onChanged() }} />}
      {sql && <Modal title={sql.filename} onClose={() => setSql(null)}>
        <Alert kind="info">Attached to the ticket, possibly by the developer. It is not used for the requirements or the reference SQL: the check compares the developer's work with what the requirements say.</Alert>
        <pre className="pre mt-s">{sql.text}</pre></Modal>}
    </Card>
  )
}

function SheetEditor({ runId, att, sheet, roles, canEdit, onClose, onSaved }) {
  const [use, setUse] = useState(sheet.use || sheet.needs_table)
  const [hr, setHr] = useState(sheet.header_row ?? 0)
  const [r, setR] = useState(sheet.roles || {})
  const [tt, setTt] = useState(sheet.target_table || '')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const toast = useToast()
  const grid = sheet.grid || []
  const header = (grid[hr] || []).filter(Boolean)
  const tables = (() => { // target tables under the chosen header, for the choice
    const col = r.target_table ? (grid[hr] || []).indexOf(r.target_table) : -1
    if (col < 0) return sheet.target_tables || []
    return [...new Set(grid.slice(hr + 1).map(x => x[col]).filter(Boolean))]
  })()
  const save = async () => {
    setBusy(true); setErr(null)
    try {
      const roles_ = Object.fromEntries(Object.entries(r).filter(([, v]) => v && header.includes(v)))
      await api.put(`/runs/${runId}/attachments/${att.id}/mapping`, use ? { sheet: sheet.name, use: true, header_row: hr, roles: roles_, target_table: tt || null } : { sheet: sheet.name, use: false })
      toast('Read again with these columns: the rules were updated', 'ok'); onSaved()
    } catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  return (
    <Modal title={`${att.filename} · ${sheet.name}`} onClose={onClose}>
      <label className="row gap-s small"><input type="checkbox" checked={use} disabled={!canEdit} onChange={e => setUse(e.target.checked)} />Read this sheet as a source-to-target mapping</label>
      {use && <>
        <div className="grid g2 mt">
          <label className="field">Header row<select value={hr} disabled={!canEdit} onChange={e => { setHr(Number(e.target.value)); setR({}) }} aria-label="Header row">
            {grid.map((row, i) => <option key={i} value={i}>Row {i + 1}: {row.filter(Boolean).slice(0, 4).join(' | ').slice(0, 60) || '(empty)'}</option>)}</select></label>
          {Object.entries(roles).map(([k, label]) => <label key={k} className="field">{label}<select value={r[k] || ''} disabled={!canEdit} onChange={e => setR(x => ({ ...x, [k]: e.target.value }))} aria-label={label}>
            <option value="">— not in this sheet —</option>{header.map(h => <option key={h} value={h}>{h}</option>)}</select></label>)}
          {tables.length > 0 && <label className="field">Rows of the target table<select value={tt} disabled={!canEdit} onChange={e => setTt(e.target.value)} aria-label="Rows of the target table">
            <option value="">All rows</option>{tables.map(t => <option key={t} value={t}>{t}</option>)}</select></label>}
        </div>
        <div className="tiny muted mt-s">The target column and either the source column or the rule are needed. A rule is used as SQL, read from common words ("Trim and convert to upper case"), or raised as a question.</div>
        {(() => {
          const body = grid.slice(hr + 1).map((row, i) => ({ row, n: hr + 2 + i })).filter(x => x.row.some(Boolean))
          const st = sheet.row_status || {}
          const saved = hr === (sheet.header_row ?? -1)  // the statuses belong to the header row that was read
          const nRule = body.filter(x => st[x.n] === 'RULE').length, nQ = body.filter(x => st[x.n] === 'QUESTION').length
          return <>
            <div className="small mt-s"><b>{body.length}</b> row{body.length === 1 ? '' : 's'} below the header{saved && <> · <b>{nRule}</b> gave a column rule · <b>{nQ}</b> became a question</>}{sheet.rows > grid.length && <span className="muted"> · the first {grid.length} of {sheet.rows} rows are shown</span>}</div>
            <div className="tw mt-s sheet-grid"><table className="t">
              <thead><tr><th>Row</th>{saved && <th>Read as</th>}{(grid[hr] || []).map((h, i) => <th key={i}>{h}{Object.entries(r).filter(([, v]) => v && v === h).map(([k]) => <div key={k}><Badge s="info">{roles[k]}</Badge></div>)}</th>)}</tr></thead>
              <tbody>{body.map(({ row, n }) => <tr key={n}><td className="tiny muted mono">{n}</td>
                {saved && <td>{st[n] === 'RULE' ? <Badge s="PASS">rule</Badge> : st[n] === 'QUESTION' ? <Badge s="QUESTION">question</Badge> : <span className="tiny muted" title="No target column, or a row of another target table">not used</span>}</td>}
                {row.map((c, j) => <td key={j} className="small">{c}</td>)}</tr>)}</tbody>
            </table></div>
          </>
        })()}
      </>}
      {err && <div className="mt-s"><Alert kind="err">{err}</Alert></div>}
      {canEdit && <div className="row wrap gap-s mt"><span className="grow" /><button className="btn" onClick={onClose}>Cancel</button>
        <Btn className="primary" busy={busy} onClick={save}>Save and read again</Btn></div>}
    </Modal>
  )
}
