import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Play, Loader2 } from 'lucide-react'
import { api } from '../../api.js'
import RetestCard from '../../components/RetestCard.jsx'
import ScheduleCard from '../../components/ScheduleCard.jsx'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, Empty, ResultBar, useAction, useLoad } from '../../components/ui.jsx'
import ExecutionMonitor, { ResultModal } from './ExecutionMonitor.jsx'
import StepNav from './StepNav.jsx'
import { CATEGORIES, TestDetail, TypeBadge, useLatestResults } from './TestCases.jsx'
import { isStandalone } from './flow.js'
import Coverage, { VV, VV_ORDER, VVBadge } from './Coverage.jsx'

const STATUS_RANK = { FAIL: 0, ERROR: 1, BLOCKED: 2, SKIPPED: 3, PASS: 4 }
/** Failures first, then the rest in their order. */
export const sortByStatus = (list, results) => list.map((t, i) => [t, i]).sort(([a, i], [b, j]) => {
  const ra = STATUS_RANK[a.state === 'BLOCKED' ? 'BLOCKED' : results[a.id]?.status] ?? 5
  const rb = STATUS_RANK[b.state === 'BLOCKED' ? 'BLOCKED' : results[b.id]?.status] ?? 5
  return ra - rb || i - j
}).map(([t]) => t)

export default function Results() {
  const { runId, run, reload: reloadRun, meta } = useRun()
  const sa = isStandalone(run)
  const [detail, setDetail] = useState(null)
  const [pack, reloadPack] = useLoad(() => api.get(`/runs/${runId}/test-pack`), [runId])
  const [execs, reloadExecs] = useLoad(() => api.get(`/runs/${runId}/executions`), [runId], 2500)
  const [tick, setTick] = useState(0)
  const [results, execIds] = useLatestResults(runId, tick)
  const [tcData] = useLoad(() => api.get(`/runs/${runId}/test-cases`), [runId, tick])
  const [dcov] = useLoad(() => api.get(`/runs/${runId}/data-coverage`), [runId, tick])
  const [force, setForce] = useState(false)
  const [groupBy, setGroupBy] = useState('VV')
  const [show, setShow] = useState('FAILED') // FAILED | ALL: the table lists only what needs a look by default
  const [open, setOpen] = useState(null)
  const [busy, act] = useAction()
  const running = (execs || []).some(e => ['QUEUED', 'RUNNING'].includes(e.status))
  const [wasRunning, setWasRunning] = useState(false)
  useEffect(() => {
    if (wasRunning && !running) { setTimeout(() => setTick(t => t + 1), 1500); reloadRun(); reloadPack() }
    setWasRunning(running)
  }, [running]) // eslint-disable-line react-hooks/exhaustive-deps

  const runAll = () => act('run', async () => {
    const ex = await api.post(`/runs/${runId}/run-validation`, { force })
    reloadExecs()
    if (ex.every(e => !['QUEUED', 'RUNNING'].includes(e.status))) setTick(t => t + 1)
  }, 'Validation started for the selected test cases')
  const latest = {}
  for (const e of execs || []) if (!latest[e.track]) latest[e.track] = e
  const allTcs = [...(tcData?.test_cases || [])].sort((x, y) => x.id.localeCompare(y.id, undefined, { numeric: true }))
  const notCovered = new Set((dcov?.not_covered || []).map(i => i.test_case))
  const tcs = allTcs.filter(t => t.selected !== false && !notCovered.has(t.id)) // not-covered test cases are not run
  const acs = tcData?.coverage?.acceptance_criteria || []
  const rowsFor = (id) => VV[id] ? tcs.filter(t => t.vv === id) : sa ? tcs.filter(t => t.category === id) : tcs.filter(t => id === 'TL' ? t.basis === 'TRANSFORMATION_LOGIC' : id === 'GEN' ? (!t.ac_ids.length && t.basis !== 'TRANSFORMATION_LOGIC') : t.ac_ids.includes(id))
  const needsLook = (t) => t.state === 'BLOCKED' || ['FAIL', 'ERROR', 'BLOCKED'].includes(results[t.id]?.status)
  const tally = (list) => {
    const c = { PASS: 0, FAIL: 0, BLOCKED: 0, ERROR: 0, SKIPPED: 0 }
    list.forEach(t => { const s = t.state === 'BLOCKED' ? 'BLOCKED' : results[t.id]?.status; if (s && c[s] !== undefined) c[s]++ })
    return { ...c, total: list.length }
  }

  return (
    <div className="col">
      <StepNav step="results" />
      <Card title="Run validation" sub={sa
        ? 'Runs the selected test cases on the uploaded files: the target file is compared directly with the source file through the saved configuration. A report covering exactly those tests is created at the end.'
        : 'Runs the selected test cases on the uploaded files: the uploaded target is compared with the expected target the reference SQL builds from the uploaded sources. A report covering exactly those tests is created at the end.'}
        actions={<Btn className="primary" icon={running ? Loader2 : Play} busy={busy === 'run'} disabled={running || !tcs.length || (sa ? !pack?.pack_approved : !pack?.can_run)} onClick={runAll}>
          {running ? 'Running…' : `Run selected (${tcs.length})`}</Btn>}>
        {pack && <div className="small mb">{tcs.length} test cases selected. <Link to={`/runs/${runId}/tests`}>Change the selection</Link>
          {notCovered.size > 0 && <> · {notCovered.size} not covered by the uploaded data are not run (<Link to={`/runs/${runId}/not-covered`}>Not covered data</Link>)</>}</div>}
        {pack && sa && !pack.pack_approved && <div className="mb"><Alert kind="warn">{(pack.blockers || [])[0] || 'The test pack is not ready'}. <Link to={`/runs/${runId}/configure`}>Go to step 1</Link>.</Alert></div>}
        {pack && !sa && pack.run_blockers?.length > 0 && <div className="mb"><Alert kind="warn">{pack.run_blockers[0]}.</Alert></div>}
        {pack && !sa && !pack.run_blockers?.length && (!pack.pack_approved || pack.transformation !== 'APPROVED') &&
          <div className="tiny muted mb">Approval is optional. Not approved yet: {pack.transformation !== 'APPROVED' ? 'SQL' : ''}{pack.transformation !== 'APPROVED' && !pack.pack_approved ? ' and ' : ''}{!pack.pack_approved ? 'test pack' : ''}; the report says so.</div>}
        {latest.ACTUAL ? (['QUEUED', 'RUNNING'].includes(latest.ACTUAL.status)
          ? <span className="small row gap-s"><Loader2 size={13} className="spin" />{latest.ACTUAL.progress.done}/{latest.ACTUAL.progress.total} tests</span>
          : <>
            <div className="row gap-s"><Badge s={latest.ACTUAL.status} /><div className="grow"><ResultBar s={latest.ACTUAL.summary} notRun={notCovered.size} /></div></div>
            {!sa && pack && pack.transformation !== 'APPROVED' && <div className="small mt-s"><Alert kind="warn"><b>Provisional result.</b> The reference SQL is not approved: every test compares the target with what this SQL builds, so an unreviewed SQL can make wrong data pass. <Link to={`/runs/${runId}/studio`}>Review the SQL</Link>.</Alert></div>}
            {notCovered.size > 0 && <div className="small mt-s"><Alert kind="info">{notCovered.size} of {allTcs.filter(t => t.selected !== false).length} selected test cases were not run because the uploaded data has no record in their situation, so this result does not cover them. <Link to={`/runs/${runId}/not-covered`}>Not covered data</Link>.</Alert></div>}
          </>)
          : <span className="small muted">Not run yet</span>}
        <label className="row gap-s small mt"><input type="checkbox" checked={force} onChange={e => setForce(e.target.checked)} />Run again even if nothing changed (otherwise the previous identical results are reused)</label>
      </Card>

      <Card title="Results of the selected test cases" sub={groupBy === 'VV' ? 'Verification (is the target file built right?) and validation (is the data right?). Click a status to see the evidence and, for failures, the analysis.'
        : sa ? 'Grouped by category. Click a status to see the evidence and, for failures, the analysis; click a test to see its acceptance criteria.'
          : 'Grouped by acceptance criterion, transformation logic and general checks. Click a status to see the evidence and, for failures, the analysis.'}
        actions={<><div className="seg" aria-label="Show">{[['FAILED', 'Needs a look'], ['ALL', 'All tests']].map(([k, l]) =>
          <button key={k} className={show === k ? 'on' : ''} onClick={() => setShow(k)}>{l}</button>)}</div>
          <div className="seg">{[['VV', 'Validation / Verification'], ['DEFAULT', sa ? 'Categories' : 'Acceptance criteria groups']].map(([k, l]) =>
          <button key={k} className={groupBy === k ? 'on' : ''} onClick={() => setGroupBy(k)}>{l}</button>)}</div></>} flush>
        {!tcs.length ? <Empty>No test cases selected. <Link to={`/runs/${runId}/tests`}>Choose test cases</Link>.</Empty> : <div className="tw"><table className="t">
          <thead><tr><th>Group</th><th>Summary</th><th>Tests</th></tr></thead>
          <tbody>{(groupBy === 'VV' ? VV_ORDER.map(k => ({ id: k, label: VV[k].label, text: VV[k].text, vv: k })) : sa ? CATEGORIES.map(([title, text]) => ({ id: title, label: title, text })) : [...acs.map(a => ({ id: a.ac_id, label: a.ac_id, text: a.text })), { id: 'TL', label: 'Transformation logic', text: 'Checks derived from the SQL itself' },
            { id: 'GEN', label: 'General', text: 'General reconciliation and data quality' }]).map(a => {
            const list = rowsFor(a.id)
            if (!list.length) return null
            return (
              <tr key={a.id}>
                <td style={{ maxWidth: 320 }}>{a.vv ? <VVBadge v={a.vv} /> : <span className="badge outline">{a.label}</span>}<div className="small mt-s">{a.text}</div></td>
                <td style={{ minWidth: 140 }}><ResultBar s={tally(list)} /></td>
                <td>{show === 'FAILED' && !list.some(needsLook) ? <span className="small muted">Nothing to look at: {list.length} test{list.length === 1 ? '' : 's'} passed or not run. <button className="linklike" style={{ color: 'var(--accent)' }} onClick={() => setShow('ALL')}>Show all</button></span>
                  : <div className={`trows ${groupBy !== 'VV' ? 'with-vv' : ''}`}>{sortByStatus(show === 'FAILED' ? list.filter(needsLook) : list, results).map(t => {
                  const r = results[t.id]
                  const st = t.state === 'BLOCKED' ? 'BLOCKED' : r?.status
                  return (
                    <div key={t.id} className="trow">
                      <span className="trow-type"><TypeBadge t={t.test_type} /></span>
                      {groupBy !== 'VV' && <span className="trow-vv"><VVBadge v={t.vv} /></span>}
                      <span className="trow-st">{r ? <button className="linklike" onClick={() => setOpen({ r, ex: execIds[t.id] })} title="Evidence and analysis"><Badge s={st} /></button>
                        : st ? <span title={t.blocked_reason}><Badge s={st} /></span> : <span className="tiny muted">not run</span>}</span>
                      <span className="trow-title"><button className="linklike" onClick={() => setDetail(t)}>{t.title}</button>
                        {t.validation?.scope && <span className="tag-edge" title={`Checked only on the records with ${t.validation.scope.desc}`}>edge case</span>}</span>
                    </div>)
                })}</div>}</td>
              </tr>)
          })}</tbody>
        </table></div>}
      </Card>

      <RetestCard runId={runId} refreshKey={tick} canRun={meta?.role !== 'viewer' && !running} hasFailures={!!(latest.ACTUAL?.summary?.FAIL || latest.ACTUAL?.summary?.ERROR)}
        onStarted={() => { reloadExecs(); reloadPack() }} />
      <Coverage runId={runId} canEdit={meta?.role !== 'viewer'} refreshKey={tick} />
      <ScheduleCard runId={runId} canEdit={meta?.role !== 'viewer'} />


      <details className="card card-b"><summary className="small"><b>Execution details</b> (executions, logs, retry and cancel)</summary>
        <div className="mt"><ExecutionMonitor compact onFinished={() => setTick(t => t + 1)} /></div></details>
      {detail && <TestDetail t={detail} r={results[detail.id]} onClose={() => setDetail(null)} />}
      {open && <ResultModal r={open.r} exId={open.ex} onClose={() => setOpen(null)} />}
    </div>
  )
}
