import { useEffect, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { RefreshCw, Filter, SlidersHorizontal, ListChecks, Play, CheckCircle2, XCircle } from 'lucide-react'
import StepNav from './StepNav.jsx'
import Coverage, { VV, VV_ORDER, VVBadge } from './Coverage.jsx'
import DataCoverage from './DataCoverage.jsx'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, Empty, Loading, Modal, useAction, useLoad } from '../../components/ui.jsx'
import { ResultModal } from './ExecutionMonitor.jsx'
import { isStandalone } from './flow.js'

export const TYPE_STYLE = {
  POSITIVE: { bg: '#e6f5ec', fg: '#137a3e', label: 'Positive' },
  NEGATIVE: { bg: '#fdecea', fg: '#b42318', label: 'Negative' },
  EDGE: { bg: '#fff3dd', fg: '#9a5b05', label: 'Edge' },
  GENERAL: { bg: '#eef0f4', fg: '#4b5468', label: 'General' },
}
export function TypeBadge({ t }) {
  const s = TYPE_STYLE[t] || TYPE_STYLE.GENERAL
  return <span className="badge" style={{ background: s.bg, color: s.fg }}>{s.label}</span>
}

/** Latest finished result per test case. */
export function useLatestResults(runId, refreshKey = 0) {
  const [map, setMap] = useState({})
  const [execIds, setExecIds] = useState({})
  useEffect(() => {
    let alive = true
    api.get(`/runs/${runId}/executions`).then(async (execs) => {
      const latest = {}
      for (const e of execs) if (!latest[e.track] && !['QUEUED', 'RUNNING'].includes(e.status)) latest[e.track] = e
      const out = {}, ids = {}
      for (const e of Object.values(latest)) {
        const d = await api.get(`/executions/${e.id}`)
        for (const r of d.results) { out[r.test_case_id] = r; ids[r.test_case_id] = e.id }
      }
      if (alive) { setMap(out); setExecIds(ids) }
    }).catch(() => {})
    return () => { alive = false }
  }, [runId, refreshKey])
  return [map, execIds]
}

/** Standalone test categories, in pack order, with what they check. */
export const CATEGORIES = [
  ['File validation', 'How each file was read: readable, not empty, a clean header, one consistent delimiter.'],
  ['Schema validation', 'Columns of the source and the target through the configured pairs: count, missing, additional, names, order, data types.'],
  ['Record comparison', 'Records matched on the key: record count, missing and additional records, duplicate and empty keys.'],
  ['Column comparison', 'Each target column against its source column on every matched record, and separately on edge-case records.'],
  ['Data quality', 'Not-null columns, expected data types and duplicate records in the target.'],
  ['User rules', 'Only the rules you added in the configuration.'],
  ['Statistical validation', 'Counts, distinct values, sum, minimum and maximum per column pair.'],
]

/** Every field of a test case: scenario, steps, expected result and its measurable acceptance criterion. */
export function TestDetail({ t, onClose }) {
  return (
    <Modal title={`${t.id} · ${t.title}`} onClose={onClose} footer={<button className="btn" onClick={onClose}>Close</button>}>
      <dl className="kv">
        <dt>Category</dt><dd>{t.category}</dd>
        <dt>Type</dt><dd><TypeBadge t={t.test_type} /></dd>
        {t.description && t.description !== t.title && <><dt>Description</dt><dd>{t.description}</dd></>}
        <dt>Preconditions</dt><dd>{t.preconditions || '—'}</dd>
        <dt>Steps</dt><dd><ol style={{ margin: 0, paddingLeft: 18 }}>{(t.steps || []).map((x, i) => <li key={i}>{x}</li>)}</ol></dd>
        <dt>Expected result</dt><dd>{t.expected_result || '—'}</dd>
        <dt>Acceptance criteria</dt><dd><b>{t.acceptance || '—'}</b></dd>
        {t.validation?.scope && <><dt>Records checked</dt><dd>Only records with {t.validation.scope.desc} (not evaluable if there are none)</dd></>}
        {t.blocked_reason && <><dt>Blocked</dt><dd style={{ color: 'var(--blocked)' }}>{t.blocked_reason}</dd></>}
        {t.ac_ids?.length > 0 && <><dt>Jira criteria</dt><dd className="mono">{t.ac_ids.join(', ')}</dd></>}
      </dl>
    </Modal>
  )
}

export const BASIS = {
  ACCEPTANCE_CRITERIA: 'Acceptance criteria', TRANSFORMATION_LOGIC: 'Transformation logic', GENERAL: 'General checks',
}

function TriBox({ ids, sel, onChange }) {
  const n = ids.filter(i => sel.has(i)).length
  return <input type="checkbox" checked={n > 0 && n === ids.length} ref={el => { if (el) el.indeterminate = n > 0 && n < ids.length }}
    onChange={e => onChange(ids, e.target.checked)} title={n === ids.length ? 'Deselect all in this group' : 'Select all in this group'} />
}

export default function TestCases() {
  const { runId, run, reload: reloadRun, meta } = useRun()
  const sa = isStandalone(run)
  const [detail, setDetail] = useState(null)
  const canApprove = ['approver', 'admin'].includes(meta?.role)
  const navigate = useNavigate()
  const [data, reload] = useLoad(() => api.get(`/runs/${runId}/test-cases`), [runId])
  const [pack, reloadPack] = useLoad(() => api.get(`/runs/${runId}/test-pack`), [runId])
  const [results, execIds] = useLatestResults(runId)
  const [type, setType] = useState('ALL')
  const [scopeF, setScopeF] = useState('ALL')
  const [vvF, setVvF] = useState('ALL')
  const [dataF, setDataF] = useState('ALL') // ALL | COVERED | NOT_COVERED by the uploaded data
  const [dcov] = useLoad(() => api.get(`/runs/${runId}/data-coverage`), [runId, data])
  const [groupBy, setGroupBy] = useState('VV') // VV: Verification / Validation; DEFAULT: acceptance criteria (Jira) or category (standalone)
  const [basis, setBasis] = useState('ALL')
  const [sel, setSel] = useState(null)
  const [openRes, setOpenRes] = useState(null)
  const [tune, setTune] = useState(null)
  const [busy, act] = useAction()
  const refresh = () => { reload(); reloadPack(); reloadRun() }
  useEffect(() => { if (data) setSel(new Set(data.test_cases.filter(t => t.selected !== false).map(t => t.id))) }, [data])

  const all = data?.test_cases || []
  const notCovered = new Set((dcov?.not_covered || []).map(i => i.test_case))
  const dataState = (t) => notCovered.has(t.id) ? 'NOT_COVERED' : 'COVERED'
  const tcs = all.filter(t => (type === 'ALL' || t.test_type === type) && (scopeF === 'ALL' || (scopeF === 'EDGE' ? !!t.validation?.scope : !t.validation?.scope)) && (basis === 'ALL' || t.basis === basis) && (vvF === 'ALL' || t.vv === vvF) && (dataF === 'ALL' || dataState(t) === dataF))
    .sort((x, y) => x.id.localeCompare(y.id, undefined, { numeric: true }))
  const acs = data?.coverage?.acceptance_criteria || []
  const vvGroups = VV_ORDER.map(k => ({ key: k, title: VV[k].label, text: VV[k].text, vv: k, tests: tcs.filter(t => t.vv === k) }))
  const groups = groupBy === 'VV' ? vvGroups : sa ? CATEGORIES.map(([title, text]) => ({ key: title, title, text, tests: tcs.filter(t => t.category === title) })) : [
    ...acs.map(a => ({ key: a.ac_id, title: a.ac_id, text: a.text, tests: tcs.filter(t => t.ac_ids.includes(a.ac_id)) })),
    { key: 'TL', title: 'Transformation logic', text: 'Derived from the SQL itself: every function, CASE, COALESCE, ROUND, join, filter and GROUP BY it uses.', tests: tcs.filter(t => t.basis === 'TRANSFORMATION_LOGIC') },
    { key: 'GEN', title: 'General', text: 'Reconciliation and data-quality checks that apply to every target.', tests: tcs.filter(t => !t.ac_ids.length && t.basis !== 'TRANSFORMATION_LOGIC') },
  ]
  const patch = (t, body, msg) => act(t.id, async () => { await api.patch(`/runs/${runId}/test-cases/${t.id}`, body); refresh() }, msg)
  const choose = (ids, on) => {
    if (!sel || !ids.length) return
    const next = new Set(sel); ids.forEach(i => on ? next.add(i) : next.delete(i)); setSel(next)
    api.put(`/runs/${runId}/test-cases/selection`, on ? { select: ids } : { deselect: ids }).then(() => reloadPack()).catch(() => reload())
  }
  const selected = all.filter(t => sel?.has(t.id))
  const runnable = selected.filter(t => t.state !== 'BLOCKED').length
  const sqlOk = sa || pack?.transformation === 'APPROVED'
  const approved = sa ? !!pack?.pack_approved : pack?.pack_approved && sqlOk
  const needsBuild = pack && (!pack.built || pack.stale)
  const runSelected = (approveFirst) => act('run', async () => {
    if (approveFirst) await api.post(`/runs/${runId}/test-pack/approve`, { decision: 'APPROVED', reason: '' })
    await api.post(`/runs/${runId}/run-validation`, { force: false })
    reloadRun()
    navigate(`/runs/${runId}/results`)
  }, `${approveFirst ? 'Test pack approved. ' : ''}Running ${selected.length} selected test case(s); the report is created when they finish`)
  const rejectPack = () => {
    const reason = window.prompt('Why is the test pack rejected?')
    if (reason) act('rej', async () => { await api.post(`/runs/${runId}/test-pack/approve`, { decision: 'REJECTED', reason }); refresh() }, 'Test pack rejected')
  }
  const rebuild = () => act('build', async () => { await api.post(`/runs/${runId}/test-pack`); refresh() }, 'Test pack rebuilt (your selection is kept)')
  const packSub = sa
    ? 'Built from the saved validation configuration and the uploaded files: every test compares the target file with the source file directly (no Jira, no transformation). Edge cases check only the records that have that situation and are reported as not evaluable when there are none.'
    : 'Built from the acceptance criteria and from the transformation logic. Every test checks the uploaded target against the expected target the approved SQL builds from the uploaded sources. Negative and edge cases check only the records in the uploaded data that hit that situation, and are skipped if there are none.'
  const types = sa ? ['POSITIVE', 'NEGATIVE'] : ['POSITIVE', 'NEGATIVE', 'EDGE', 'GENERAL']
  const LABELS = { REQUIREMENTS: 'Requirements & answers', DATASETS: 'Source and target files', MAPPINGS: 'Target column rules',
    TEST_CASES: 'Test cases', EXECUTION_SETTINGS: 'Execution settings' }

  return (
    <div className="col">
      <StepNav step="tests" />
      <Card title="Test pack" sub={packSub}
        actions={<>{sa ? (needsBuild && <Badge s="STALE">Needs rebuild</Badge>) : <Badge s={approved ? 'APPROVED' : needsBuild ? 'STALE' : 'PENDING'}>{approved ? 'Test pack approved' : needsBuild ? 'Needs rebuild' : 'Test pack not approved yet'}</Badge>}
          <Btn icon={RefreshCw} busy={busy === 'build'} onClick={rebuild}>Rebuild test pack</Btn></>}>
        {!pack ? <Loading /> : <>
          {pack.stale && <div className="mb"><Alert kind="warn">{sa ? 'The files or the configuration changed after this pack was built. Rebuild it before running.'
            : 'Requirements, data or the transformation changed after this pack was built. Rebuild it before approving.'}</Alert></div>}
          <div className="row wrap gap-l">
            {types.map(k => <div key={k} className="row gap-s"><TypeBadge t={k} /><b>{pack.by_type[k]}</b></div>)}
            <span className="small muted">· {pack.test_cases} test cases · {pack.blocked_tests} blocked</span>
          </div>
          <div className="row wrap gap-l small mt-s">
            {sa ? Object.entries(pack.by_category || {}).filter(([, n]) => n).map(([k, n]) => <span key={k}>{k}: <b>{n}</b></span>)
              : Object.entries(BASIS).map(([k, l]) => <span key={k}>{l}: <b>{pack.by_basis?.[k] ?? 0}</b></span>)}
          </div>
          {pack.logic_note && <div className="tiny muted mt-s">No transformation-logic tests: {pack.logic_note}</div>}
        </>}
        <div className="row wrap gap-s mt">
          <SlidersHorizontal size={14} className="muted" />
          <div className="seg">{['ALL', ...types].map(k => <button key={k} className={type === k ? 'on' : ''} onClick={() => setType(k)}>{k === 'ALL' ? 'All types' : TYPE_STYLE[k].label}</button>)}</div>
          {!sa && <div className="seg">{[['ALL', 'All sources'], ...Object.entries(BASIS)].map(([k, l]) => <button key={k} className={basis === k ? 'on' : ''} onClick={() => setBasis(k)}>{l}</button>)}</div>}
          <div className="seg">{[['ALL', 'All records'], ['WHOLE', 'Whole target'], ['EDGE', 'Edge-case records']].map(([k, l]) => <button key={k} className={scopeF === k ? 'on' : ''} onClick={() => setScopeF(k)}>{l}</button>)}</div>
          <div className="seg" aria-label="Verification or validation">{[['ALL', 'Validation + verification'], ['VALIDATION', 'Validation'], ['VERIFICATION', 'Verification']].map(([k, l]) =>
            <button key={k} className={vvF === k ? 'on' : ''} onClick={() => setVvF(k)}>{l}{k !== 'ALL' && ` (${all.filter(t => t.vv === k).length})`}</button>)}</div>
        </div>
        {dcov && <div className="row wrap gap-s mt-s small"><span className="muted">Current data</span>
          <div className="seg" aria-label="Covered by the current data">{[['ALL', 'All'], ['COVERED', `Covered (${all.length - notCovered.size})`], ['NOT_COVERED', `Not covered (${notCovered.size})`]].map(([k, l]) =>
            <button key={k} className={dataF === k ? 'on' : ''} onClick={() => setDataF(k)}>{l}</button>)}</div></div>}
        <div className="row wrap gap-s mt-s small"><span className="muted">Group by</span>
          <div className="seg">{[['VV', 'Validation / Verification'], ['DEFAULT', sa ? 'Categories' : 'Acceptance criteria groups']].map(([k, l]) =>
            <button key={k} className={groupBy === k ? 'on' : ''} onClick={() => setGroupBy(k)}>{l}</button>)}</div></div>
      </Card>

      {all.length > 0 && <DataCoverage runId={runId} refreshKey={all.length} canGenerate={meta?.role !== 'viewer'} />}
      {all.length > 0 && <Coverage runId={runId} canEdit={meta?.role !== 'viewer'} refreshKey={`${data?.test_cases?.length}-${Object.keys(results).length}`} />}

      {sel && all.length > 0 && <div className="card card-b selbar">
        <div className="row wrap gap-s">
          <ListChecks size={16} />
          <b>{selected.length} of {all.length} test cases selected</b>
          {selected.length > runnable && <span className="small muted">({selected.length - runnable} blocked: reported as BLOCKED)</span>}
          <span className="grow" />
          <button className="btn sm" onClick={() => choose(all.map(t => t.id), true)}>Select all</button>
          <button className="btn sm" onClick={() => choose(all.map(t => t.id), false)}>Select none</button>
          {tcs.length !== all.length && <>
            <button className="btn sm" onClick={() => choose(tcs.map(t => t.id), true)}>Select shown ({tcs.length})</button>
            <button className="btn sm" onClick={() => choose(tcs.map(t => t.id), false)}>Deselect shown</button></>}
          {sa && pack?.blockers?.length > 0 && !needsBuild ? <span className="btn primary" aria-disabled="true" style={{ opacity: 0.45, cursor: 'not-allowed' }}><Play size={14} />Run selected</span>
            : !sqlOk ? <span className="btn primary" aria-disabled="true" style={{ opacity: 0.45, cursor: 'not-allowed' }}><Play size={14} />Run selected</span>
            : needsBuild ? <Btn className="primary" icon={RefreshCw} busy={busy === 'build'} onClick={rebuild}>Rebuild test pack</Btn>
              : approved ? <Btn className="primary" icon={Play} busy={busy === 'run'} disabled={!selected.length} onClick={() => runSelected(false)}>Run selected ({selected.length}) and create report</Btn>
                : canApprove ? <>
                  <Btn className="danger" icon={XCircle} busy={busy === 'rej'} onClick={rejectPack}>Reject</Btn>
                  <Btn className="primary" icon={CheckCircle2} busy={busy === 'run'} disabled={!selected.length || !pack?.can_approve} onClick={() => runSelected(true)}>Approve test pack and run selected ({selected.length})</Btn></>
                  : <span className="btn primary" aria-disabled="true" style={{ opacity: 0.45, cursor: 'not-allowed' }}>Waiting for an approver</span>}
        </div>
        {sa && pack?.blockers?.length > 0 && <div className="small mt-s"><Alert kind="warn">{pack.blockers[0]}. <Link to={`/runs/${runId}/configure`}>Go to step 1</Link>.</Alert></div>}
        {sa && !pack?.blockers?.length && <div className="tiny muted mt-s">Standalone runs need no approval: the saved configuration defines what is checked.</div>}
        {!sqlOk && <div className="small mt-s"><Alert kind="warn">The SQL is not approved yet. <Link to={`/runs/${runId}/studio`}>Go back to step 2</Link> and approve it, then come back here.</Alert></div>}
        {sqlOk && !approved && !needsBuild && <div className="tiny muted mt-s">
          {canApprove ? 'Approving covers the whole test pack below; you can still change which tests run afterwards without approving again.'
            : `Your role (${meta?.role}) can choose tests but cannot approve. An approver or admin must approve the test pack.`}
          {pack?.blockers?.filter(b => !b.startsWith('Approve the transformation')).map(b => <div key={b} style={{ color: 'var(--blocked)' }}>{b}</div>)}</div>}
        {pack && !sa && <details className="mt-s"><summary className="tiny">What approving the test pack covers</summary>
          <table className="t mt-s"><tbody>{Object.entries(pack.artifacts).filter(([, v]) => v.status !== 'NOT_READY').map(([k, v]) => (
            <tr key={k}><td className="small">{LABELS[k]}</td><td className="small muted">{v.artifact_version}</td><td><Badge s={v.status} /></td></tr>))}</tbody></table>
          {pack.ignored_requirements.length + pack.ignored_mappings.length > 0 && <div className="tiny muted mt-s">
            Not used: {pack.ignored_requirements.length} AI note(s) and {pack.ignored_mappings.length} unconfirmed column suggestion(s).</div>}
        </details>}
      </div>}

      {!data ? <Loading /> : !data.test_cases.length ? <Card><Empty>{sa
        ? <>No test cases yet. Save the <Link to={`/runs/${runId}/configure`}>validation configuration</Link>; the test pack is built from it.</>
        : <>No test cases yet. Complete the <Link to={`/runs/${runId}/requirements`}>Requirements</Link>; the test pack is built automatically.</>}</Empty></Card> :
        groups.filter(g => g.tests.length).map(g => (
          <Card key={g.key} title={<div className="row top gap-s">{sel && <TriBox ids={g.tests.map(t => t.id)} sel={sel} onChange={choose} />}
            {g.vv ? <VVBadge v={g.vv} /> : <span className="badge outline">{g.title}</span>}<span className="small" style={{ fontWeight: 500 }}>{g.text}</span>
            <span className="tiny muted nowrap">{g.tests.length} test case{g.tests.length === 1 ? '' : 's'}</span></div>} flush>
            <div className="tw"><table className="t">
              <thead><tr><th style={{ width: 28 }} /><th>ID</th><th>Type</th>{groupBy !== 'VV' && <th>V&amp;V</th>}<th>Test case</th><th>Records checked</th><th>Acceptance criteria</th><th>Last result</th><th /></tr></thead>
              <tbody>{g.tests.map(t => {
                const r = results[t.id]
                const on = sel?.has(t.id)
                return (
                  <tr key={t.id} style={on ? {} : { opacity: 0.55 }}>
                    <td><input type="checkbox" checked={!!on} onChange={e => choose([t.id], e.target.checked)} aria-label={`Select ${t.id}`} /></td>
                    <td className="mono small nowrap">{t.id}</td>
                    <td><TypeBadge t={t.test_type} /></td>
                    {groupBy !== 'VV' && <td><VVBadge v={t.vv} /></td>}
                    <td style={{ maxWidth: 380 }}><button className="linklike" onClick={() => setDetail(t)} title="Show steps and acceptance criteria">{t.title}</button>
                      {t.rationale && !sa && <div className="tiny muted">{t.rationale}</div>}</td>
                    <td className="small" style={{ maxWidth: 220 }}>{t.validation?.scope
                      ? <span title={t.validation.scope.sql}><Filter size={12} /> Only records with {t.validation.scope.desc}</span>
                      : <span className="muted">{t.category === 'File validation' || t.category === 'Schema validation' ? 'File / columns' : 'Whole uploaded target'}</span>}</td>
                    <td className="small" style={{ maxWidth: 280 }}>{t.acceptance || t.expected_result}</td>
                    <td className="nowrap">
                      {t.state === 'BLOCKED' ? <span title={t.blocked_reason}><Badge s="BLOCKED" /></span>
                        : r ? <button className="btn sm ghost" style={{ padding: 0 }} onClick={() => setOpenRes({ r, ex: execIds[t.id] })}><Badge s={r.status} /></button>
                          : <span className="tiny muted">not run</span>}
                      {t.state === 'BLOCKED' && <div className="tiny" style={{ color: 'var(--blocked)', maxWidth: 220, whiteSpace: 'normal' }}>{t.blocked_reason}</div>}
                      {notCovered.has(t.id) && <div className="tiny" style={{ color: 'var(--blocked)' }} title="No record in the uploaded data has this situation">not in the current data</div>}
                    </td>
                    <td className="nowrap">{t.validation.type === 'COLUMN_MATCH' && !sa && <button className="btn sm" onClick={() => setTune(t)}>Tune</button>}</td>
                  </tr>)
              })}</tbody>
            </table></div>
          </Card>
        ))}
      {detail && <TestDetail t={detail} onClose={() => setDetail(null)} />}
      {openRes && <ResultModal r={openRes.r} exId={openRes.ex} onClose={() => setOpenRes(null)} />}
      {tune && <TuneModal t={tune} onClose={() => setTune(null)} onSave={(b) => { patch(tune, b, 'Test updated: the test pack must be approved again'); setTune(null) }} />}
    </div>
  )
}

function TuneModal({ t, onClose, onSave }) {
  const [tol, setTol] = useState(t.validation.tolerance ?? 0)
  const [trim, setTrim] = useState(!!t.validation.trim)
  const [ci, setCi] = useState(!!t.validation.case_insensitive)
  return (
    <Modal title={`Comparison options · ${t.id}`} onClose={onClose} footer={<><button className="btn" onClick={onClose}>Cancel</button>
      <button className="btn primary" onClick={() => onSave({ tolerance: Number(tol), trim, case_insensitive: ci })}>Save</button></>}>
      <p className="small">{t.title}</p>
      <label className="field">Numeric tolerance (absolute)<input type="number" step="0.0001" min="0" value={tol} onChange={e => setTol(e.target.value)} /></label>
      <div className="row gap-l mt small">
        <label className="row gap-s"><input type="checkbox" checked={trim} onChange={e => setTrim(e.target.checked)} />Ignore leading/trailing whitespace</label>
        <label className="row gap-s"><input type="checkbox" checked={ci} onChange={e => setCi(e.target.checked)} />Case-insensitive</label>
      </div>
      <div className="tiny muted mt">Loosening a comparison can hide defects the requirement cares about (e.g. TRIM/UPPER rules). The change is audited.</div>
    </Modal>
  )
}
