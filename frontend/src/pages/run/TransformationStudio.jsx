import { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import CodeMirror from '@uiw/react-codemirror'
import { sql as sqlLang, StandardSQL } from '@codemirror/lang-sql'
import { python } from '@codemirror/lang-python'
import { Cpu, Sparkles, BookOpen, Wrench, ShieldCheck, Save, Play, CheckCircle2, XCircle, History, Database, RotateCcw, Eye } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, DataTable, EngineBadge, Empty, Loading, Modal, fmtDate, useAction, useLoad } from '../../components/ui.jsx'
import VisualBuilder from './VisualBuilder.jsx'
import StepNav from './StepNav.jsx'

const pyTemplate = (aliases) => `import pandas as pd


def transform(sources):
    """sources: dict of dataset alias -> pandas.DataFrame (copies of the run's inputs).
    Return one pandas.DataFrame: the expected target."""
${aliases.map(a => `    ${a} = sources["${a}"]`).join('\n')}
    result = ${aliases[0] || 'pd.DataFrame()'}
    return result
`
const sqlTemplate = (aliases) => `-- DuckDB SQL. Registered datasets: ${aliases.join(', ')}\nSELECT *\nFROM ${aliases[0] || 'source'}\n`

function Diff({ a, b }) {
  const al = (a || '').split('\n'), bl = (b || '').split('\n')
  const sa = new Set(al), sb = new Set(bl)
  return (
    <div className="grid g2">
      <div className="pre">{al.map((l, i) => <div key={i} style={{ background: sb.has(l) ? undefined : '#fdecea' }}>{l || ' '}</div>)}</div>
      <div className="pre">{bl.map((l, i) => <div key={i} style={{ background: sa.has(l) ? undefined : '#e6f5ec' }}>{l || ' '}</div>)}</div>
    </div>
  )
}

export default function TransformationStudio() {
  const { runId, reload: reloadRun, meta } = useRun()
  const withAi = meta?.ai_mode === 'with_ai'
  const [tr, reload] = useLoad(() => api.get(`/runs/${runId}/transformations`), [runId])
  const [spec, reloadSpec] = useLoad(() => api.get(`/runs/${runId}/target-spec`), [runId])
  const [schema] = useLoad(() => api.get(`/runs/${runId}/transformations/schema`), [runId])
  const editor = useRef(null)
  const [mode, setMode] = useState('SQL')
  const [drafts, setDrafts] = useState({ SQL: '', PYTHON: '', VISUAL: null })
  const [loadedFrom, setLoadedFrom] = useState(null)
  const [out, setOut] = useState(null)
  const [explain, setExplain] = useState(null)
  const [fix, setFix] = useState(null)
  const [instruction, setInstruction] = useState('')
  const [limit, setLimit] = useState(100)
  const [view, setView] = useState(null)
  const [busy, act] = useAction()
  const [visualEdited, setVisualEdited] = useState(false)
  const [conv, setConv] = useState(null)
  const converted = useRef({})
  const aliases = Object.keys(schema?.sources || {})
  const cur = tr?.current
  // the Visual builder starts from the last visual version, else from the definition the requirements-based SQL is built from
  const visualStart = () => [...(tr?.versions || [])].reverse().find(v => v.mode === 'VISUAL')?.visual_spec
    || (schema?.visual_draft ? structuredClone(schema.visual_draft) : { sources: aliases.slice(0, 1).map(a => ({ alias: a, as: a, filters: [] })), joins: [], filters: [], columns: [] })

  useEffect(() => {
    if (!tr || !schema) return
    if (cur && loadedFrom !== cur.id) {
      setMode(cur.mode)
      setDrafts(d => ({ ...d, [cur.mode]: cur.mode === 'VISUAL' ? cur.visual_spec : cur.code }))
      setLoadedFrom(cur.id)
    } else if (!cur && loadedFrom === null) {
      setDrafts({ SQL: sqlTemplate(aliases), PYTHON: pyTemplate(aliases), VISUAL: visualStart() })
      setLoadedFrom('template')
    }
  }, [tr, schema]) // eslint-disable-line react-hooks/exhaustive-deps

  // Visual builder changes are carried over: switching to SQL or Python converts the visual definition into that language.
  const convertVisual = async (m) => {
    const json = JSON.stringify(drafts.VISUAL)
    if (!visualEdited || !drafts.VISUAL?.columns?.length || converted.current[m] === json) return false
    try {
      const r = await api.post(`/runs/${runId}/transformations/compile-visual`, { mode: m, visual_spec: drafts.VISUAL })
      const code = m === 'SQL' ? r.sql : r.python
      if (!code) { setConv({ kind: 'warn', text: `${r.python_error} The Python draft was left unchanged; the SQL tab has the converted query.` }); return false }
      const head = m === 'SQL' ? '-- Converted from the Visual builder. Review before saving.\n' : '# Converted from the Visual builder. Review before saving.\n'
      setDrafts(d => ({ ...d, [m]: head + code }))
      converted.current[m] = json
      setConv({ kind: 'info', text: `The ${m === 'SQL' ? 'SQL' : 'Python'} draft was replaced with the conversion of your Visual builder changes. Saved versions are unchanged (see Version history).` })
      return true
    } catch (e) {
      setConv({ kind: 'err', text: `The Visual builder definition could not be converted: ${e.message}` })
      return false
    }
  }
  const switchMode = async (m) => {
    setMode(m); setOut(null); setConv(null)
    if ((m === 'SQL' || m === 'PYTHON') && await convertVisual(m)) return
    if (drafts[m] === '' || drafts[m] === null) {
      const lastOfMode = [...(tr?.versions || [])].reverse().find(v => v.mode === m)
      setDrafts(d => ({ ...d, [m]: lastOfMode ? (m === 'VISUAL' ? lastOfMode.visual_spec : lastOfMode.code) : m === 'SQL' ? sqlTemplate(aliases) : m === 'PYTHON' ? pyTemplate(aliases) : visualStart() }))
    }
  }
  const body = () => ({ mode, code: mode === 'VISUAL' ? '' : drafts[mode], visual_spec: mode === 'VISUAL' ? drafts.VISUAL : null })
  const draftEqualsCurrent = cur && cur.mode === mode && (mode === 'VISUAL' ? JSON.stringify(cur.visual_spec) === JSON.stringify(drafts.VISUAL) : cur.code === drafts[mode])
  const lastErr = out?.errors?.[0]
  const ext = useMemo(() => mode === 'PYTHON' ? [python()] : [sqlLang({ dialect: StandardSQL, upperCaseKeywords: true,
    schema: Object.fromEntries(Object.entries(schema?.sources || {}).map(([a, cs]) => [a, cs.map(c => c.name)])) })], [mode, schema])

  const refresh = async () => { reload(); reloadRun(); reloadSpec() }
  const regenerate = () => act('regen', async () => { await api.post(`/runs/${runId}/target-spec/sync`, { force: true }); setLoadedFrom(null); refresh() }, 'SQL regenerated from the requirements')
  const reqLink = <Link to={`/runs/${runId}/requirements`}>Requirements</Link>
  const loadVersion = (v) => { setMode(v.mode); setDrafts(d => ({ ...d, [v.mode]: v.mode === 'VISUAL' ? v.visual_spec : v.code })); setLoadedFrom(v.id) }

  const generate = () => act('gen', async () => {
    const v = await api.post(`/runs/${runId}/transformations/generate`, { mode, instruction: withAi ? instruction : '' })
    loadVersion(v); setOut({ kind: 'validation', ...v.validation }); setInstruction(''); refresh()
  }, `AI draft saved as a new version — review it before approving`)
  const validate = () => act('val', async () => setOut({ kind: 'validation', ...(await api.post(`/runs/${runId}/transformations/validate`, body())) }))
  const save = async () => {
    const v = await api.post(`/runs/${runId}/transformations`, { ...body(), comment: '' })
    setLoadedFrom(v.id); await refresh(); return v
  }
  const preview = () => act('prev', async () => {
    const v = draftEqualsCurrent ? cur : await save()
    if (!v.validation.valid) { setOut({ kind: 'validation', ...v.validation }); return }
    setOut({ kind: 'preview', ...(await api.post(`/runs/${runId}/transformations/${v.id}/preview`, { limit: Number(limit) })) })
  })
  const doExplain = () => act('exp', async () => setExplain(await api.post(`/runs/${runId}/transformations/explain`, body())))
  const doFix = () => act('fix', async () => setFix(await api.post(`/runs/${runId}/transformations/fix`, { ...body(), error: lastErr ? `${lastErr.message}` : '' })))
  const decide = (decision) => {
    const reason = decision === 'REJECTED' ? window.prompt('Reason for rejection?') : ''
    if (decision === 'REJECTED' && !reason) return
    act('apr', async () => { await api.post(`/runs/${runId}/transformations/${cur.id}/approve`, { decision, reason }); refresh() },
      decision === 'APPROVED' ? `SQL v${cur.version} approved. Next: choose and run the test cases` : `Version ${decision.toLowerCase()}`)
  }
  const insert = (text) => {
    if (mode === 'VISUAL') return
    const view = editor.current?.view
    if (!view) { setDrafts(d => ({ ...d, [mode]: (d[mode] || '') + text })); return }
    const { from, to } = view.state.selection.main
    view.dispatch({ changes: { from, to, insert: text }, selection: { anchor: from + text.length } })
    view.focus()
  }
  const check = tr?.current_check
  const stale = cur && check && !check.valid

  if (!tr || !schema) return <Loading rows={6} />
  const apr = tr.approval
  const sqlState = spec?.sql?.state
  return (
    <div className="col">
      <StepNav step="studio">
        {cur && apr.status !== 'APPROVED' && <Btn className="primary" icon={CheckCircle2} busy={busy === 'apr'} disabled={!draftEqualsCurrent || !cur.validation?.valid || stale}
          title={!draftEqualsCurrent ? 'Save or discard your unsaved edits first' : ''} onClick={() => decide('APPROVED')}>Approve SQL v{cur.version}</Btn>}
      </StepNav>
      {spec && !spec.ready && <Alert kind="warn"><b>The requirements are not complete ({spec.open_items.length} item(s)).</b> The SQL is generated
        from the requirements: complete them on the {reqLink} tab and it is created here automatically.{cur ? ' The version below is kept until then.' : ''}</Alert>}
      {spec?.ready && sqlState === 'CURRENT' && cur?.requirements_basis && <Alert kind="ok">This SQL was generated from the {reqLink}. To change it, edit the requirements (preferred) or edit the code here.</Alert>}
      {spec?.ready && ['MANUAL_OUTDATED', 'READY_TO_GENERATE', 'WILL_REGENERATE'].includes(sqlState) && <Alert kind="warn">
        <div className="row gap-s"><span className="grow">{sqlState === 'MANUAL_OUTDATED' ? 'This SQL was edited by hand and the requirements changed since.' : 'The SQL has not been generated from the current requirements yet.'}</span>
          <Btn className="sm primary" icon={Sparkles} busy={busy === 'regen'} onClick={regenerate}>Generate from requirements</Btn></div></Alert>}
      {stale && <Alert kind="err"><b>SQL v{cur.version} no longer runs on the uploaded files.</b> The files changed after it was saved,
        so it cannot be approved or used for a run until it is updated: {check.errors.map(e => e.message).join(' · ')}</Alert>}
      {cur && check?.valid && check.warnings?.length > 0 && <Alert kind="warn">{check.warnings.join(' · ')}</Alert>}
      <Card title={<div className="row wrap gap-s"><h3>Transformation Studio</h3>
        {cur && <><Badge className="outline">v{cur.version} · {cur.mode}</Badge><Badge s={cur.origin}>{cur.origin.replaceAll('_', ' ')}</Badge><Badge s={apr.status}>approval: {apr.status}</Badge></>}
        {!draftEqualsCurrent && <Badge s="PENDING">unsaved draft</Badge>}</div>}
        sub="SQL, Python and Visual definitions all execute through the same deterministic engine. AI output is a proposal until approved."
        actions={<div className="seg">{['SQL', 'PYTHON', 'VISUAL'].map(m => <button key={m} className={mode === m ? 'on' : ''} onClick={() => switchMode(m)}>{m === 'PYTHON' ? 'Python' : m === 'VISUAL' ? 'Visual builder' : 'SQL'}</button>)}</div>}>
        <div className="split">
          <div>
            <h4 className="row gap-s mb"><Database size={14} />Datasets</h4>
            <div className="schema-tree">
              {Object.entries(schema.sources).map(([a, cs]) => (
                <div key={a}>
                  <div className="ds" onClick={() => insert(a)} style={{ cursor: 'pointer' }}>{a}</div>
                  {cs.map(c => <div key={c.name} className="c" onClick={() => insert(mode === 'PYTHON' ? `["${c.name}"]` : `${a}.${c.name}`)}><span className="mono">{c.name}</span><span className="tiny muted">{c.type.toLowerCase()}</span></div>)}
                </div>))}
              <div className="ds mt">target (uploaded)</div>
              {schema.target.map(c => <div key={c.name} className="c"><span className="mono">{c.name}</span><span className="tiny muted">{c.type.toLowerCase()}</span></div>)}
            </div>
            <div className="tiny muted mt">{mode === 'PYTHON' ? schema.python_contract : mode === 'SQL' ? `Dialect: ${meta?.sql_dialect || 'DuckDB'}. One read-only SELECT.` : 'Compiles to DuckDB SQL.'}</div>
          </div>
          <div className="col" style={{ minWidth: 0 }}>
            {conv && mode !== 'VISUAL' && <Alert kind={conv.kind}>{conv.text}</Alert>}
            {mode === 'VISUAL' ? <VisualBuilder spec={drafts.VISUAL} schema={schema} onChange={v => { setDrafts(d => ({ ...d, VISUAL: v })); setVisualEdited(true) }} /> :
              <CodeMirror ref={editor} value={drafts[mode] || ''} height="380px" extensions={ext} basicSetup={{ lineNumbers: true, foldGutter: true, highlightActiveLine: true, autocompletion: true }}
                onChange={v => setDrafts(d => ({ ...d, [mode]: v }))} />}
            <div className="row wrap gap-s">
              {withAi && mode !== 'VISUAL' && <input value={instruction} onChange={e => setInstruction(e.target.value)} aria-label="Instruction for the AI"
                placeholder="Optional instruction for the AI, e.g. “aggregate NET_AMOUNT by CUSTOMER_ID”" className="grow" style={{ minWidth: 220 }} />}
              <Btn icon={withAi && instruction.trim() ? Sparkles : Cpu} busy={busy === 'gen'} onClick={generate} disabled={spec && !spec.ready && !(instruction.trim() && cur)}
                title={spec && !spec.ready ? 'Complete the requirements first' : withAi && instruction.trim() ? 'The AI changes the code as written' : 'Built from the requirements by the compiler (no AI)'}>
                {withAi && instruction.trim() ? 'Change with AI' : 'Generate from requirements'}</Btn>
              <Btn icon={BookOpen} busy={busy === 'exp'} onClick={doExplain}>Explain</Btn>
              <Btn icon={Wrench} busy={busy === 'fix'} onClick={doFix} disabled={mode === 'VISUAL'} title={lastErr ? 'Suggest a fix for the last error' : 'Run or validate first'}>Fix</Btn>
            </div>
            <div className="row wrap gap-s">
              <Btn icon={ShieldCheck} busy={busy === 'val'} onClick={validate}>Validate</Btn>
              <Btn icon={Save} busy={busy === 'save'} disabled={draftEqualsCurrent} onClick={() => act('save', save, 'Saved as a new version')}>Save version</Btn>
              <span className="row gap-s small"><Btn className="primary" icon={Play} busy={busy === 'prev'} onClick={preview}>Run preview</Btn>
                <select value={limit} onChange={e => setLimit(e.target.value)}>{[20, 100, 500, 5000].map(n => <option key={n} value={n}>{n} rows</option>)}</select></span>
              <span className="grow" />
              {cur && <>
                <Btn icon={CheckCircle2} busy={busy === 'apr'} disabled={!draftEqualsCurrent || apr.status === 'APPROVED' || stale} title={stale ? 'This version no longer runs on the current files' : ''} onClick={() => decide('APPROVED')}>Approve v{cur.version}</Btn>
                <Btn icon={XCircle} className="danger" disabled={!draftEqualsCurrent} onClick={() => decide('REJECTED')}>Reject</Btn></>}
            </div>
            {!draftEqualsCurrent && cur && <div className="tiny muted">Approval applies to a saved version. Saving a change creates v{cur.version + 1} and invalidates the existing approval.</div>}
          </div>
        </div>
      </Card>

      {explain && <Alert kind="info"><div className="row wrap gap-s"><b>Explanation</b><EngineBadge p={explain.provider} />
        <span className="grow" /><button className="btn sm ghost" onClick={() => setExplain(null)}>dismiss</button></div>
        <div className="small mt-s" style={{ whiteSpace: 'pre-line' }}>{explain.explanation}</div></Alert>}

      {out && <Card title={out.kind === 'preview' ? `Preview · ${out.status}` : `Validation · ${out.valid ? 'passed' : 'failed'}`}
        sub={out.kind === 'preview' ? `${out.row_count} rows · ${out.duration_ms} ms · ${out.code_version}` : 'Safety, syntax and column checks against the uploaded files; no data was read.'}>
        {out.errors?.length > 0 && <div className="col gap-s mb">{out.errors.map((e, i) => <Alert key={i} kind="err"><b>{e.kind}{e.line ? ` · line ${e.line}` : ''}:</b> {e.message}</Alert>)}</div>}
        {out.warnings?.length > 0 && <div className="col gap-s mb">{out.warnings.map((w, i) => <Alert key={i} kind="warn">{w}</Alert>)}</div>}
        {out.compiled_sql && <details className="mb"><summary className="small">Compiled SQL</summary><div className="pre mt-s">{out.compiled_sql}</div></details>}
        {out.kind === 'preview' && out.status === 'SUCCESS' && <>
          <div className="row wrap gap-s mb">{out.output_schema.map(c => <span key={c.name} className="chip">{c.name}: {c.type}</span>)}</div>
          <DataTable columns={out.preview.columns} rows={out.preview.rows} />
        </>}
        {out.logs?.length > 0 && <details className="mt"><summary className="small">Logs</summary><div className="pre mt-s">{out.logs.join('\n')}</div></details>}
        {out.kind === 'validation' && out.valid && !out.errors?.length && <Alert kind="ok">No safety, syntax or column problems found{out.referenced_datasets ? ` · reads ${out.referenced_datasets.join(', ')}` : ''}.</Alert>}
        {out.kind === 'validation' && out.output_schema?.length > 0 && <div className="row wrap gap-s mt"><span className="small muted">Output columns:</span>{out.output_schema.map(c => <span key={c.name} className="chip">{c.name}: {c.type}</span>)}</div>}
      </Card>}

      <SqlHint runId={runId} />

      <Card title={<span className="row gap-s"><History size={15} /><h3>Version history</h3></span>} flush>
        {!tr.versions.length ? <Empty>No saved versions yet.</Empty> : (
          <div className="tw"><table className="t">
            <thead><tr><th>Version</th><th>Mode</th><th>Origin</th><th>Validation</th><th>Hash</th><th>By</th><th>Saved</th><th>Note</th><th /></tr></thead>
            <tbody>{[...tr.versions].reverse().map(v => (
              <tr key={v.id} className={cur?.id === v.id ? 'sel' : ''}>
                <td className="mono">v{v.version}{cur?.id === v.id && <Badge s="info" className="mt-s">current</Badge>}</td>
                <td>{v.mode}</td><td><Badge s={v.origin}>{v.origin.replaceAll('_', ' ')}</Badge></td>
                <td><Badge s={v.validation.valid ? 'PASS' : 'FAIL'}>{v.validation.valid ? 'valid' : 'invalid'}</Badge></td>
                <td className="tiny mono muted">{v.content_hash.slice(7, 17)}</td><td className="small">{v.created_by}</td><td className="small nowrap">{fmtDate(v.created_at)}</td>
                <td className="tiny muted" style={{ maxWidth: 260 }}>{v.comment}</td>
                <td className="nowrap">
                  <button className="btn sm ghost" title="View / diff" onClick={() => setView(v)}><Eye size={14} /></button>
                  {cur?.id !== v.id && <button className="btn sm ghost" title="Restore as new version" onClick={() => act('rs', async () => { const nv = await api.post(`/runs/${runId}/transformations/restore`, { version: v.version }); loadVersion(nv); refresh() }, `Restored v${v.version}`)}><RotateCcw size={14} /></button>}
                </td>
              </tr>))}</tbody>
          </table></div>
        )}
      </Card>

      {fix && <Modal title="Suggested fix" onClose={() => setFix(null)} footer={<><button className="btn" onClick={() => setFix(null)}>Discard</button>
        <button className="btn primary" onClick={() => { setDrafts(d => ({ ...d, [mode]: fix.code })); setFix(null) }}>Apply to editor (not saved)</button></>}>
        <p className="small">{fix.explanation} <EngineBadge p={fix.provider} /></p>
        <Diff a={drafts[mode]} b={fix.code} />
      </Modal>}
      {view && <Modal title={`v${view.version} · ${view.mode} · ${view.origin}`} onClose={() => setView(null)}
        footer={<button className="btn" onClick={() => { loadVersion(view); setView(null) }}>Load into editor</button>}>
        {cur && cur.id !== view.id ? <><div className="row between small muted mb"><span>v{view.version}</span><span>current v{cur.version}</span></div><Diff a={view.code} b={cur.code} /></> : <div className="pre">{view.code}</div>}
        {view.visual_spec && <details className="mt"><summary className="small">Visual definition</summary><div className="pre">{JSON.stringify(view.visual_spec, null, 2)}</div></details>}
      </Modal>}
    </div>
  )
}

/** SQL files attached to the Jira ticket: shown for reference only, never used as the reference SQL. */
function SqlHint({ runId }) {
  const [data] = useLoad(() => api.get(`/runs/${runId}/attachments`).catch(() => ({ attachments: [] })), [runId])
  const [open, setOpen] = useState({})
  const files = (data?.attachments || []).filter(a => a.kind === 'SQL' && a.status !== 'SKIPPED')
  if (!files.length) return null
  const show = async (a) => {
    if (open[a.id]) { setOpen(o => ({ ...o, [a.id]: null })); return }
    setOpen(o => ({ ...o, [a.id]: 'loading' }))
    const r = await api.get(`/runs/${runId}/attachments/${a.id}/sql`)
    setOpen(o => ({ ...o, [a.id]: r.text }))
  }
  return (
    <Card title="SQL attached to the Jira ticket" sub="For reference only. The reference SQL above is generated from the requirements, not from this file, so the check stays independent of the developer's code. To check this code, use the Dev code check tab.">
      {files.map(a => <div key={a.id} className="mb-s">
        <button className="linklike small" onClick={() => show(a)}>{open[a.id] ? 'Hide' : 'Show'} {a.filename} ({a.sql_lines} lines)</button>
        {open[a.id] && open[a.id] !== 'loading' && <pre className="pre mt-s">{open[a.id]}</pre>}
      </div>)}
    </Card>
  )
}
