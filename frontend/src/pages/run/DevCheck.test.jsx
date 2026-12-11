import { act, fireEvent, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import DevCheck from './DevCheck.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), upload: vi.fn(), download: vi.fn() } }))

const PACK = {
  built: true, blockers: [], can_build: true, id: 'GPK-1', version: 1, origin: 'GENERATED', created_by: 'dev.user', created_at: '2026-12-11T08:00:00Z',
  stale: false, sql_version: 1, sql_approved: true, planted: 61, records: { 'Boundary value': 24, 'Error condition': 22 },
  tables: [{ alias: 'customers', file: 'customers.csv', rows: 80, columns: [] }, { alias: 'transactions', file: 'transactions.csv', rows: 126, columns: [] }],
  expected: { file: 'customer_master_target.csv', rows: 80, columns: [] }, coverage: { test_cases: 68, covered: 68, not_covered: 0 }, gaps: [],
}
const FAIL = {
  test_case: 'TC-AC2-01', title: 'Validate that CUSTOMER_NAME is trimmed and upper-case.', status: 'FAIL', expected: 'PADDED VALUE', actual: '  PADDED VALUE  ',
  message: '2 of 77 records differ', situation: 'whole output', records_in_pack: 80, planted: ['Edge case: CUSTOMER_NAME with leading and trailing spaces'],
  requirements: ['REQ-002: Name is trimmed and upper-case'], samples: [], triage: null,
  code: { locations: [{ file: 'load.sql', line: 2, end_line: 2, text: 'SELECT c.CUSTOMER_ID, UPPER(c.CUSTOMER_NAME) AS CUSTOMER_NAME,', note: 'builds the value' }], reference: 'UPPER(TRIM("customers"."CUSTOMER_NAME"))', dev: 'UPPER(c.CUSTOMER_NAME)' },
}
const ROUND = {
  id: 'DVC-1', round: 1, status: 'COMPLETED', method: 'CODE', pack_version: 1, created_by: 'dev.user', created_at: '2026-12-11T08:05:00Z',
  code: { origin: { kind: 'REPO', repo: 'LatentView-Analytics-Ltd/etl', commit: 'a'.repeat(40), ref: 'main' } }, output: {},
  summary: { total: 3, PASS: 1, FAIL: 1, ERROR: 0, REFERENCE_FAILS: 1, BLOCKED: 0, SKIPPED: 0, NOT_COVERED: 0, verdict: 'FAIL' },
  diff: { matched: 80, missing: 0, extra: 0, expected_rows: 80, keys: ['CUSTOMER_ID'], columns: { CUSTOMER_NAME: { records: 2, examples: [] } } },
  results: [FAIL, { ...FAIL, test_case: 'TC-AC1-01', title: 'Verify that CUSTOMER_ID is unique.', status: 'REFERENCE_FAILS', code: null },
    { ...FAIL, test_case: 'TC-AC3-01', title: 'Validate segment', status: 'PASS', code: null }],
  compare: null,
}
const LABELS = { DEV_DEFECT: 'Developer defect', REFERENCE_ERROR: 'Reference error (the agent misread the requirement)', REQUIREMENT_UNCLEAR: 'Requirement unclear' }
const DATA = (over = {}) => ({
  pack: PACK, rounds: [{ id: 'DVC-1', round: 1, status: 'COMPLETED', summary: ROUND.summary }], latest: ROUND, code: null, triage_labels: LABELS,
  dialects: { tsql: 'SQL Server', snowflake: 'Snowflake' }, repos: [{ name: 'etl', label: 'GitHub', repo: 'LatentView-Analytics-Ltd/etl', default_branch: 'main' }], ...over,
})

describe('DevCheck', () => {
  it('shows the pack, the failures with their code line, and lets a QA lead decide', async () => {
    api.get.mockResolvedValue(DATA())
    api.put.mockResolvedValue({ ...ROUND, results: [{ ...FAIL, triage: { decision: 'DEV_DEFECT', label: 'Developer defect', by: 'lead' } }] })
    renderRunPage(<DevCheck />, { meta: { role: 'admin' }, run: baseRun(), path: 'dev-check' })
    expect(await screen.findByText('1 · Golden test pack v1')).toBeInTheDocument()
    expect(screen.getByText('68 / 68')).toBeInTheDocument()
    expect(screen.getByText('3 · Results · round 1')).toBeInTheDocument()
    expect(screen.getByText('load.sql:2')).toBeInTheDocument()
    expect(screen.getByText(/1 test\(s\) fail on the expected output too/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Draft defects \(0\)/ })).toBeDisabled() // nothing decided yet
    fireEvent.click(screen.getAllByRole('button', { name: 'Review' })[0])
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).getByText('UPPER(TRIM("customers"."CUSTOMER_NAME"))')).toBeInTheDocument()
    expect(within(dlg).getByText(/^2 SELECT c.CUSTOMER_ID, UPPER\(c.CUSTOMER_NAME\)/)).toBeInTheDocument()
    fireEvent.click(within(dlg).getByLabelText('Developer defect'))
    await act(async () => fireEvent.click(within(dlg).getByRole('button', { name: 'Save decision' })))
    expect(api.put).toHaveBeenCalledWith('/runs/RUN-1/dev-check/triage/TC-AC2-01', { decision: 'DEV_DEFECT', note: '' })
  })

  it('an analyst cannot decide; the pack downloads come in two kinds', async () => {
    api.get.mockResolvedValue(DATA())
    renderRunPage(<DevCheck />, { meta: { role: 'analyst' }, run: baseRun(), path: 'dev-check' })
    await screen.findByText('1 · Golden test pack v1')
    fireEvent.click(screen.getByRole('button', { name: 'For the developer' }))
    expect(api.download).toHaveBeenCalledWith('/runs/RUN-1/dev-check/pack/download', 'RUN-1_golden_pack_v1_input.zip')
    fireEvent.click(screen.getAllByRole('button', { name: 'Review' })[0])
    expect(screen.queryByRole('button', { name: 'Save decision' })).toBeNull()
    expect(screen.getByText(/A QA lead \(approver\) decides/)).toBeInTheDocument()
  })

  it('reads code from a repository, maps its tables and runs it on the pack', async () => {
    const code = {
      id: 'CODE-1', origin: { kind: 'REPO', repo: 'o/etl', commit: 'b'.repeat(40), ref: 'main' }, kind: 'SQL', dialect: 'tsql', created_at: '2026-12-11T08:00:00Z',
      analysis: { files: [{ path: 'sql/load.sql', lines: 12 }], statements: 2, errors: [], warnings: [], external_tables: ['stg.customers', 'stg.txn'], case_insensitive: true,
        dialect_notes: [{ file: 'sql/load.sql', line: 3, note: 'SQL Server divides whole numbers as whole numbers (5 / 2 = 2): done the same way here', emulated: true }],
        suggested_mapping: { 'stg.customers': 'customers' }, outputs: [{ value: 'table:dw.cm', label: 'dw.cm (written by the code)' }], suggested_output: 'table:dw.cm' },
    }
    api.get.mockImplementation((p) => p.startsWith('/settings/repos/') ? Promise.resolve({ commit: 'b'.repeat(40), files: [{ path: 'sql/load.sql' }, { path: 'models/x.yml' }] }) : Promise.resolve(DATA({ rounds: [], latest: null, sandboxes: [{ name: 'dev_mssql', label: 'SQL Server', dialect: 'tsql' }, { name: 'dev_sf', label: 'Snowflake', dialect: 'snowflake' }] })))
    api.post.mockImplementation((p) => Promise.resolve(p.endsWith('/code/repo') ? code : { ...ROUND, round: 2 }))
    renderRunPage(<DevCheck />, { meta: { role: 'analyst' }, run: baseRun(), path: 'dev-check' })
    await screen.findByText("2 · The developer's code or output")
    fireEvent.change(screen.getByLabelText('Branch'), { target: { value: 'feature/cm' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'List files' })))
    expect(api.get).toHaveBeenCalledWith('/settings/repos/etl/files?ref=feature%2Fcm')
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Read the chosen files' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/dev-check/code/repo', { connection: 'etl', ref: 'b'.repeat(40), paths: ['sql/load.sql'] })
    expect(await screen.findByText('stg.txn')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Map stg.txn'), { target: { value: 'transactions' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Run on the golden pack and compare' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/dev-check/code/CODE-1/run', { mapping: { 'stg.customers': 'customers', 'stg.txn': 'transactions' }, output: 'table:dw.cm', case_insensitive: true })
    expect(screen.getByText(/divides whole numbers/)).toBeInTheDocument()
    // on a development database marked as a sandbox
    fireEvent.click(screen.getByRole('tab', { name: 'On a development database' }))
    expect(screen.getByLabelText('Sandbox connection')).toHaveValue('dev_mssql')
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Run on the golden pack and compare' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/dev-check/code/CODE-1/run', { mapping: { 'stg.customers': 'customers', 'stg.txn': 'transactions' }, output: 'table:dw.cm', engine: 'database', connection: 'dev_mssql' })
  })

  it('checks the strength of the pack and adds records for the missed bugs', async () => {
    const pack = { ...PACK, strength: { bugs: 18, caught: 17, score: 94, at: '2026-12-11T09:00:00Z', missed: [{ column: 'TXN_COUNT', change: 'distinct values are counted' }] } }
    api.get.mockResolvedValue(DATA({ pack }))
    api.post.mockResolvedValue({})
    renderRunPage(<DevCheck />, { meta: { role: 'analyst' }, run: baseRun(), path: 'dev-check' })
    expect(await screen.findByText('17 of 18')).toBeInTheDocument()
    expect(screen.getByText('distinct values are counted')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Add records for the missed bugs' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/dev-check/pack/strengthen')
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Check again' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/dev-check/pack/strength')
  })

  it('explains what is missing before a pack can be generated', async () => {
    api.get.mockResolvedValue(DATA({ pack: { built: false, blockers: ['Build the test pack first (Test cases step)'], can_build: false }, rounds: [], latest: null }))
    renderRunPage(<DevCheck />, { meta: { role: 'admin' }, run: baseRun(), path: 'dev-check' })
    expect(await screen.findByText('Build the test pack first (Test cases step)')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Generate the golden pack' })).toBeNull()
  })
})
