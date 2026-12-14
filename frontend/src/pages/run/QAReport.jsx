import { FileText, FileSpreadsheet, FileJson, BarChart3, ExternalLink } from 'lucide-react'
import { api } from '../../api.js'
import { useRun } from '../RunWorkspace.jsx'
import { Alert, Badge, Btn, Card, DataTable, Empty, Ids, Loading, STATUS_COLORS, Stat, fmtDate, humanize, useAction, useLoad } from '../../components/ui.jsx'

export default function QAReport({ refreshKey = 0 }) {
  const { runId, reload: reloadRun } = useRun()
  const [d, reloadData] = useLoad(() => api.get(`/runs/${runId}/report-data`), [runId, refreshKey])
  const [reports, reload] = useLoad(() => api.get(`/runs/${runId}/reports`), [runId, refreshKey])
  const [busy, act] = useAction()
  const gen = () => act('gen', async () => { await api.post(`/runs/${runId}/reports`, {}); reload(); reloadData(); reloadRun() }, 'Report generated (Excel, HTML, JSON, Power BI)')
  const dl = (r, fmt) => act(fmt, () => api.download(`/reports/${r.id}/download/${fmt}`, `${runId}_${fmt === 'powerbi' ? 'powerbi_tables.zip' : 'report.' + fmt}`))
  if (!d) return <Loading rows={5} />
  const s = d.summary
  const c = s.counts
  const sa = s.validation_mode === 'STANDALONE'
  const dc = d.data_comparison || {}
  return (
    <div className="col">
      <Card title={<div className="row gap-s"><h3>QA report · {sa ? 'standalone validation' : s.jira_ticket}</h3><Badge s={s.overall === 'PASS' && !s.provisional ? 'PASS' : s.overall === 'NO_EXECUTION' ? '' : s.overall.startsWith('PASS') ? 'BLOCKED' : 'FAIL'}>{s.overall.replaceAll('_', ' ')}{s.provisional && s.overall.startsWith('PASS') ? ' (provisional)' : ''}</Badge></div>}
        sub={`${s.selection ? `${s.selection.selected} of ${s.selection.in_pack} test cases run · ` : ''}Execution: ${s.executions.map(e => e.execution_id).join(', ') || 'none'}`}
        actions={<Btn className="primary" icon={FileText} busy={busy === 'gen'} disabled={!s.executions.length} onClick={gen}>Generate report files</Btn>}>
        <div className="grid g6">
          <Stat label="Total tests" value={c.total} />
          {['PASS', 'FAIL', 'BLOCKED', 'ERROR', 'SKIPPED'].map(k => <Stat key={k} label={k.toLowerCase()} value={c[k] || 0} color={STATUS_COLORS[k]} />)}
        </div>
        {d.conclusion && s.executions.length > 0 && <div className="mt"><Alert kind={s.overall === 'PASS' && !s.provisional ? 'ok' : s.overall === 'FAIL' ? 'err' : 'warn'}>
          <b>{d.conclusion.title}.</b> {d.conclusion.text}{s.pass_percentage != null && <span className="tiny"> Pass percentage: {s.pass_percentage}% of evaluated test cases.</span>}</Alert></div>}
        {s.executions.length > 0 && (s.caveats || []).length > 0 && <div className="mt col gap-s">{s.caveats.map(n => <Alert key={n} kind="warn">{n}</Alert>)}</div>}
        {s.open_gaps.length > 0 && <div className="small mt" style={{ color: 'var(--blocked)' }}>Open gaps at report time: {s.open_gaps.map(g => g.id).join(', ')}</div>}
      </Card>
      <Card title="Generated reports" flush>
        {!reports?.length ? <Empty>No report files yet.</Empty> : <div className="tw"><table className="t"><tbody>{reports.map(r => (
          <tr key={r.id}><td className="mono small">{r.id}</td><td><Badge s={r.overall.startsWith('PASS') ? 'PASS' : 'FAIL'}>{r.overall}</Badge></td><td className="small">{fmtDate(r.created_at)} · {r.created_by}</td><td className="tiny"><Ids ids={r.execution_ids} /></td>
            <td><div className="row wrap gap-s">
              <button className="btn sm" onClick={() => dl(r, 'xlsx')}><FileSpreadsheet size={13} />Excel</button>{' '}
              <button className="btn sm" onClick={() => dl(r, 'html')}><FileText size={13} />HTML</button>{' '}
              <button className="btn sm" onClick={() => dl(r, 'json')}><FileJson size={13} />JSON</button>{' '}
              <button className="btn sm" onClick={() => dl(r, 'powerbi')}><BarChart3 size={13} />Power BI</button>{' '}
              <a className="btn sm ghost" href={`/api/reports/${r.id}/download/html?inline=true`} target="_blank" rel="noreferrer"><ExternalLink size={13} />Open</a>
            </div></td></tr>))}</tbody></table></div>}
      </Card>
      {dc.status === 'OK' && <Card title="Data comparison" sub={`Records matched on ${dc.key_text || (dc.keys || []).join(' + ')}: ${dc.expected_records} expected, ${dc.target_records} in the target.`}>
        <div className="grid g4">
          {[['Matched records', dc.matched_records], ['Missing target records', dc.missing_target_records], ['Additional target records', dc.additional_target_records],
            ['Duplicate keys in target', dc.duplicate_keys_in_target], ['Duplicate rows in target', dc.duplicate_rows_in_target],
            ['Column-level mismatches', dc.column_level_mismatches], ['Records with mismatches', dc.record_level_mismatches], ['Unmatched records', dc.unmatched_records]]
            .map(([l, v]) => <Stat key={l} label={l} value={v ?? '—'} color={v ? (l.startsWith('Matched') ? undefined : STATUS_COLORS.FAIL) : undefined} />)}
        </div>
      </Card>}
      {!sa && <Card title="Requirement traceability" sub="Jira acceptance criterion → requirement → mapping → test case → execution → evidence" flush>
        {!d.traceability.length ? <Empty>No acceptance criteria.</Empty> : <div className="tw"><table className="t">
          <thead><tr><th>AC</th><th>Criterion</th><th>Requirements</th><th>Mappings</th><th>Test cases</th><th>Executions</th><th>Evidence</th><th>Coverage</th></tr></thead>
          <tbody>{d.traceability.map(t => (
            <tr key={t.acceptance_criterion}><td className="mono">{t.acceptance_criterion}</td><td className="small" style={{ maxWidth: 320 }}>{t.criterion_text}</td>
              <td><Ids ids={t.requirement_ids} /></td><td><Ids ids={t.mapping_ids} /></td><td><Ids ids={t.test_case_ids} /></td><td><Ids ids={t.execution_ids} /></td><td className="small">{t.evidence_ids.length ? `${t.evidence_ids.length} item(s)` : '—'}</td>
              <td><Badge s={t.coverage === 'PARTIAL' ? 'BLOCKED' : t.coverage === 'NOT_COVERED' ? 'FAIL' : t.coverage}>{t.coverage.replaceAll('_', ' ')}</Badge></td></tr>))}</tbody>
        </table></div>}
      </Card>}
      {!dc.status && d.reconciliation && Object.keys(d.reconciliation).length > 0 && <Card title="Reconciliation">
        <div className="grid g6">{Object.entries(d.reconciliation).map(([k, v]) => <Stat key={k} label={humanize(k)} value={v ?? '—'} />)}</div>
      </Card>}
      <Card title="Column-level differences" flush>{d.column_differences.length ? <DataTable rows={d.column_differences} columns={['business_key', 'column', 'expected', 'actual', 'difference']} /> : <Empty>No column differences.</Empty>}</Card>
      <Card title="Failure analysis" sub="Facts come from the deterministic checks and decide pass/fail. AI observations and recommendations are advisory and never change a result." flush>
        {d.failure_analysis.length ? <div className="tw"><table className="t">
          <thead><tr><th>Failed validation</th><th>Category</th><th>Affected</th><th>Facts</th><th>AI observation</th><th>Recommendation</th><th>Confirmed root cause</th></tr></thead>
          <tbody>{d.failure_analysis.map(f => (
            <tr key={f.test_case_id + f.execution_id}><td className="small" style={{ maxWidth: 220 }}><span className="mono">{f.test_case_id}</span><div className="tiny muted">{f.title}</div></td>
              <td className="small">{humanize(f.category || '')}</td>
              <td className="tiny">{f.affected_columns || '—'}{f.affected_records != null && <div>{f.affected_records} record(s)</div>}</td>
              {['confirmed_facts', 'ai_observation', 'ai_recommendation'].map(k => <td key={k} className="tiny" style={{ maxWidth: 240 }}>{(f[k] || []).map((x, i) => <div key={i}>• {x}</div>)}</td>)}
              <td className="tiny">{f.confirmed_root_cause || <span className="muted">Not established</span>}</td></tr>))}</tbody>
        </table></div> : <Empty>No failures analysed.</Empty>}
      </Card>
    </div>
  )
}
