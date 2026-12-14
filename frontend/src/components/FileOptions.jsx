// How a file is read: delimiter, header row, column names and (for Excel) the sheet. Shared by the New QA run screen
// and the Data files tab, so a file can be read the same way when it is first uploaded, replaced or read again.

export function FileOptions({ value = {}, onChange, excel = false }) {
  const set = (k, v) => onChange({ ...value, [k]: v })
  return (
    <div className="grid g3 small" style={{ gap: 8 }}>
      <label className="field">Delimiter<select value={value.delimiter || ''} onChange={e => set('delimiter', e.target.value)} aria-label="Delimiter">
        <option value="">Detect</option><option value=",">Comma ,</option><option value=";">Semicolon ;</option><option value="|">Pipe |</option><option value={'\t'}>Tab</option></select></label>
      <label className="field">Header row<select value={value.header || ''} onChange={e => set('header', e.target.value)} aria-label="Header row">
        <option value="">Detect</option><option value="yes">First row has the column names</option><option value="no">No header row</option></select></label>
      <label className="field">Column names (optional)<input value={value.column_names || ''} placeholder="ID, NAME, AMOUNT" aria-label="Column names" onChange={e => set('column_names', e.target.value)}
        title="Comma-separated, one per column. Replaces the names in the file, or names a file without a header row." /></label>
      {excel && <label className="field">Sheet (optional)<input value={value.sheet_name || ''} placeholder="first sheet" aria-label="Sheet name" onChange={e => set('sheet_name', e.target.value)} /></label>}
      {value.header === 'no' && !String(value.column_names || '').trim() && <div className="tiny muted" style={{ gridColumn: '1 / -1' }}>Without column names, the columns are named COL_1, COL_2, … (or column0, column1, … for a CSV file)</div>}
    </div>
  )
}

export const optsOf = (o = {}) => ({ delimiter: o.delimiter || '', header: o.header || '', column_names: o.column_names || '', sheet_name: o.sheet_name || '' })
export const appendOpts = (fd, o = {}) => { Object.entries(optsOf(o)).forEach(([k, v]) => v && fd.append(k, v)) }
export const hasOpts = (o) => !!o && Object.values(optsOf(o)).some(Boolean)
export const isExcel = (name = '') => /\.xlsx?$/i.test(name)

const DELIMS = { ',': 'comma', ';': 'semicolon', '|': 'pipe', '\t': 'tab' }

/** True when the first row was used as column names although it does not look like a header (it may be data). */
export const headerDoubtful = (info = {}) => info.header !== false && info.header_detected === false && !info.column_names_given

/** One line saying how a stored file was read, from its parse_info. */
export function readSummary(info = {}) {
  if (info.format === 'sql') return `Database ${info.sql?.table ? `table ${info.sql.table}` : 'query'} on ${info.sql?.connection || '?'}${info.database ? ` (${info.database})` : ''}`
  const parts = []
  if (info.format) parts.push(String(info.format).toUpperCase())
  if (info.delimiter) parts.push(`${DELIMS[info.delimiter] || `'${info.delimiter}'`}-separated`)
  if (info.header_auto) parts.push('no header row found (columns named COL_1, COL_2 …)')
  else if (info.header === false) parts.push(info.column_names_given ? 'no header row, column names given' : 'no header row')
  else if (info.column_names_given) parts.push('column names given')
  else if (headerDoubtful(info)) parts.push('first row used as column names (it does not look like a header)')
  else parts.push('header row')
  if (info.sheet) parts.push(`sheet ${info.sheet}`)
  return parts.join(' · ')
}
