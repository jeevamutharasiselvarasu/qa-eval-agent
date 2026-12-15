import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import TestCases from './TestCases.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn() } }))

const tc = (id, over = {}) => ({
  id, title: `Test ${id}`, test_type: 'POSITIVE', basis: 'ACCEPTANCE_CRITERIA', track: 'ACTUAL', ac_ids: ['AC1'], state: 'READY',
  selected: true, rationale: '', expected_result: 'ok', validation: { type: 'KEY_UNIQUE' }, blocked_reason: null, vv: 'VERIFICATION', ...over,
})
const TESTS = [
  tc('TC-AC1-01'),
  tc('TC-AC1-02', { test_type: 'NEGATIVE', vv: 'VALIDATION', validation: { type: 'COLUMN_MATCH', scope: { desc: 'no matching transactions row', sql: 'SELECT 1' } } }),
  tc('TC-AC1-03', { state: 'BLOCKED', blocked_reason: 'Question GAP-1 not answered' }),
  tc('TC-TL-01', { ac_ids: [], basis: 'TRANSFORMATION_LOGIC', title: 'NAME is upper-case', vv: 'VALIDATION', validation: { type: 'VALUE_PROPERTY', property: 'UPPER' } }),
  tc('TC-GEN-01', { ac_ids: [], basis: 'GENERAL', test_type: 'GENERAL', selected: false }),
]
const pack = (over = {}) => ({
  built: true, stale: false, transformation: 'APPROVED', pack_approved: false, can_approve: true, blockers: [], can_run: true, run_blockers: [],
  test_cases: 5, blocked_tests: 1, selected: 4, by_type: { POSITIVE: 3, NEGATIVE: 1, EDGE: 0, GENERAL: 1 },
  by_basis: { ACCEPTANCE_CRITERIA: 3, TRANSFORMATION_LOGIC: 1, GENERAL: 1 }, logic_note: null,
  artifacts: { TEST_CASES: { status: 'PENDING', artifact_version: '5 test cases' } }, ignored_requirements: [], ignored_mappings: [], ...over,
})

function setup(packOver = {}, meta = { role: 'admin' }) {
  api.get.mockImplementation(async (path) => {
    if (path.endsWith('/test-cases')) return { test_cases: TESTS, coverage: { acceptance_criteria: [{ ac_id: 'AC1', text: 'Key is unique' }] } }
    if (path.endsWith('/test-pack')) return pack(packOver)
    if (path.endsWith('/executions')) return []
    return null
  })
  api.put.mockResolvedValue({})
  api.post.mockResolvedValue([])
  return renderRunPage(<TestCases />, { meta, run: baseRun() })
}

describe('Test cases', () => {
  it('hides the test cases the data does not cover and points to the Not covered data tab', async () => {
    api.get.mockImplementation(async (path) => {
      if (path.endsWith('/test-cases')) return { test_cases: TESTS, coverage: { acceptance_criteria: [{ ac_id: 'AC1', text: 'Key is unique' }] } }
      if (path.endsWith('/test-pack')) return pack()
      if (path.endsWith('/executions')) return []
      if (path.endsWith('/data-coverage')) return { not_covered: [{ test_case: 'TC-AC1-02', title: 'x', situation: 'no matching row' }] }
      return null
    })
    api.put.mockResolvedValue({})
    renderRunPage(<TestCases />, { meta: { role: 'admin' }, run: baseRun() })
    expect(await screen.findByText('3 of 4 test cases selected')).toBeInTheDocument()
    expect(screen.queryByText('Test TC-AC1-02')).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Not covered data' })).toHaveAttribute('href', '/runs/RUN-1/not-covered')
  })

  beforeEach(() => vi.clearAllMocks())

  it('groups tests by acceptance criterion, transformation logic and general checks', async () => {
    setup()
    expect(await screen.findByText('4 of 5 test cases selected')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Acceptance criteria groups' }))
    expect(screen.getByText('Transformation logic', { selector: '.badge.outline' })).toBeInTheDocument()
    expect(screen.getByText('General', { selector: '.badge.outline' })).toBeInTheDocument()
    expect(screen.getByText('Only records with no matching transactions row')).toBeInTheDocument()
    expect(screen.getAllByText('Whole uploaded target').length).toBeGreaterThan(0)
    expect(screen.getByText('(1 blocked: reported as BLOCKED)')).toBeInTheDocument()
  })

  it('selecting and deselecting is saved immediately', async () => {
    setup()
    const box = await screen.findByLabelText('Select TC-GEN-01')
    expect(box).not.toBeChecked()
    await act(async () => fireEvent.click(box))
    expect(api.put).toHaveBeenCalledWith('/runs/RUN-1/test-cases/selection', { select: ['TC-GEN-01'] })
    expect(screen.getByText('5 of 5 test cases selected')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Select none' })))
    expect(api.put).toHaveBeenLastCalledWith('/runs/RUN-1/test-cases/selection', { deselect: TESTS.map(t => t.id) })
    expect(screen.getByText('0 of 5 test cases selected')).toBeInTheDocument()
  })

  it('a group checkbox selects the whole group', async () => {
    setup()
    await screen.findByText('4 of 5 test cases selected')
    fireEvent.click(screen.getByRole('button', { name: 'Acceptance criteria groups' }))
    const card = screen.getByText('General', { selector: '.badge.outline' }).closest('.card')
    await act(async () => fireEvent.click(within(card).getAllByRole('checkbox')[0]))
    expect(api.put).toHaveBeenCalledWith('/runs/RUN-1/test-cases/selection', { select: ['TC-GEN-01'] })
  })

  it('filters by source', async () => {
    setup()
    await screen.findByText('4 of 5 test cases selected')
    fireEvent.click(screen.getByRole('button', { name: 'Transformation logic' }))
    expect(screen.queryByText('Test TC-AC1-01')).not.toBeInTheDocument()
    expect(screen.getByText('NAME is upper-case')).toBeInTheDocument()
  })

  it('runs the selection without any approval', async () => {
    setup()
    const btn = await screen.findByRole('button', { name: 'Run selected (4) and create report' })
    expect(btn).toBeEnabled()
    await act(async () => fireEvent.click(btn))
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/run-validation', { force: false }))
    expect(api.post.mock.calls.some(c => c[0].endsWith('/test-pack/approve'))).toBe(false)
    expect(screen.getByText(/Approval is optional/)).toBeInTheDocument()
  })

  it('an approver can still approve the pack as an optional sign-off', async () => {
    setup()
    await screen.findByRole('button', { name: 'Run selected (4) and create report' })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Approve test pack' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/test-pack/approve', { decision: 'APPROVED', reason: '' })
  })

  it('an analyst runs too, but sees no approve button', async () => {
    setup({}, { role: 'analyst' })
    expect(await screen.findByRole('button', { name: 'Run selected (4) and create report' })).toBeEnabled()
    expect(screen.queryByRole('button', { name: 'Approve test pack' })).toBeNull()
  })

  it('an unapproved SQL does not stop the run; an invalid one does', async () => {
    setup({ transformation: 'PENDING', can_approve: false })
    expect(await screen.findByRole('button', { name: 'Run selected (4) and create report' })).toBeEnabled()
    expect(screen.getByText(/The SQL and the test pack are not approved yet; the report says so/)).toBeInTheDocument()
  })

  it('cannot run while the SQL does not validate', async () => {
    setup({ can_run: false, run_blockers: ['SQL v2 does not validate: fix it on the SQL step'] })
    expect(await screen.findByRole('button', { name: 'Run selected (4) and create report' })).toBeDisabled()
    expect(screen.getByText(/SQL v2 does not validate/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Go to the SQL step' })).toHaveAttribute('href', '/runs/RUN-1/studio')
  })

  it('asks for a rebuild when the pack is out of date', async () => {
    setup({ stale: true })
    expect((await screen.findAllByRole('button', { name: /Rebuild test pack/ })).length).toBeGreaterThan(0)
  })

  it('a standalone run groups by category, needs no approval and opens the test details', async () => {
    api.get.mockImplementation(async (path) => {
      if (path.endsWith('/test-cases')) return { test_cases: [
        tc('TC-FILE-01', { ac_ids: [], basis: 'STANDALONE', category: 'File validation', acceptance: 'The target file is read without errors.', steps: ['Read', 'Compare'], preconditions: 'Files uploaded.' }),
        tc('TC-COL-01', { ac_ids: [], basis: 'STANDALONE', category: 'Column comparison', test_type: 'NEGATIVE', acceptance: '0 records differ.' }),
      ].map((t, i) => ({ ...t, vv: i ? 'VALIDATION' : 'VERIFICATION' })), coverage: { acceptance_criteria: [] } }
      if (path.endsWith('/test-pack')) return { built: true, stale: false, pack_approved: true, approval_required: false, blockers: [], test_cases: 2, selected: 2,
        by_type: { POSITIVE: 1, NEGATIVE: 1 }, by_category: { 'File validation': 1, 'Column comparison': 1 }, artifacts: {} }
      if (path.endsWith('/executions')) return []
      return null
    })
    renderRunPage(<TestCases />, { run: baseRun({ mode: 'STANDALONE', jira_key: '', standalone: { configured: true, built: true } }) })
    fireEvent.click(await screen.findByRole('button', { name: 'Categories' }))
    expect(await screen.findByText('File validation', { selector: '.badge.outline' })).toBeInTheDocument()
    expect(screen.getByText('Column comparison', { selector: '.badge.outline' })).toBeInTheDocument()
    expect(screen.queryByText(/Approve test pack/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Run selected (2) and create report' })).toBeEnabled()
    expect(screen.getByText(/need no approval/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Test TC-FILE-01' }))
    expect(await screen.findByText('Files uploaded.')).toBeInTheDocument()
    expect(screen.getAllByText('The target file is read without errors.').length).toBeGreaterThan(1)
  })

  it('separates verification and validation and shows the coverage', async () => {
    api.get.mockImplementation(async (path) => {
      if (path.endsWith('/test-cases')) return { test_cases: TESTS, coverage: { acceptance_criteria: [{ ac_id: 'AC1', text: 'Key is unique' }] } }
      if (path.endsWith('/test-pack')) return pack()
      if (path.endsWith('/executions')) return []
      if (path.endsWith('/coverage')) return COVERAGE
      return null
    })
    api.put.mockResolvedValue({})
    renderRunPage(<TestCases />, { meta: { role: 'admin' }, run: baseRun() })
    await screen.findByText('4 of 5 test cases selected')
    const ver = screen.getByText('Is the target file built right? File checks, row count, schema (column count, column names, order), data types, null values, keys and duplicates.', { selector: '.card-h .small' }).closest('.card')
    expect(within(ver).getByText('Test TC-AC1-01')).toBeInTheDocument()
    expect(within(ver).queryByText('NAME is upper-case')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Validation (2)' }))
    expect(screen.queryByText('Test TC-AC1-01')).not.toBeInTheDocument()
    expect(screen.getByText('NAME is upper-case')).toBeInTheDocument()
    expect(await screen.findByText('Execution coverage')).toBeInTheDocument()
    expect(screen.getByText('85.7%')).toBeInTheDocument()
    expect(screen.queryByText('Edge-case coverage')).toBeNull()
    expect(screen.getByText(/2 of 3 have a pass\/fail result/)).toBeInTheDocument()
  })

  it('shows the actual result of the last run next to the expected result', async () => {
    const RES = [
      { test_case_id: 'TC-AC1-01', status: 'FAIL', expected: '0 duplicate keys', actual: '1 duplicate keys', message: '1 key value(s) occur more than once in the target' },
      { test_case_id: 'TC-AC1-02', status: 'SKIPPED', expected: '', actual: '', message: 'Not applicable: no record in the uploaded data has no matching transactions row' },
      { test_case_id: 'TC-TL-01', status: 'PASS', expected: '0 values not upper-case', actual: '0 values not upper-case', message: '0 values not upper-case' },
    ]
    api.get.mockImplementation(async (path) => {
      if (path.endsWith('/test-cases')) return { test_cases: TESTS, coverage: { acceptance_criteria: [] } }
      if (path.endsWith('/test-pack')) return pack()
      if (path.endsWith('/executions')) return [{ id: 'EXE-1', track: 'ACTUAL', status: 'COMPLETED' }]
      if (path.endsWith('/executions/EXE-1')) return { results: RES }
      return null
    })
    renderRunPage(<TestCases />, { meta: { role: 'admin' }, run: baseRun() })
    expect((await screen.findAllByText('Actual result')).length).toBeGreaterThan(0)
    expect(await screen.findByText('1 duplicate keys')).toBeInTheDocument()
    expect(screen.getByText('1 key value(s) occur more than once in the target')).toBeInTheDocument()
    expect(screen.getAllByText('Not run: blocked').length).toBeGreaterThan(0)
    expect(screen.getByText('Not run yet')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Test TC-AC1-01' }))
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).getByText('Actual result')).toBeInTheDocument()
    expect(within(dlg).getByText('1 duplicate keys')).toBeInTheDocument()
  })
})

const COVERAGE = {
  mode: 'JIRA', execution_id: 'EXE-1',
  classes: {
    VERIFICATION: { label: 'Verification', test_cases: 3, selected: 3, results: { PASS: 3, FAIL: 0, SKIPPED: 0, BLOCKED: 0, ERROR: 0, NOT_EXECUTED: 0, NOT_RUN: 0 }, evaluated: 3, pass_rate: 100, executed_pct: 100 },
    VALIDATION: { label: 'Validation', test_cases: 4, selected: 4, results: { PASS: 1, FAIL: 2, SKIPPED: 1, BLOCKED: 0, ERROR: 0, NOT_EXECUTED: 0, NOT_RUN: 0 }, evaluated: 3, pass_rate: 33.3, executed_pct: 75 },
  },
  execution: { test_cases: 7, selected: 7, evaluated: 6, not_evaluated: { skipped: 1, blocked: 0, error: 0, not_executed: 0, not_run: 0 }, pct: 85.7 },
  edge_cases: { edge_case_tests: 5, in_data: 3, not_in_data: 2, blocked: 0, not_run: 0, pct: 60, missing: [{ test_case: 'TC-AC1-02', edge_case: 'a null X' }] },
  requirements: { acceptance_criteria: { total: 3, tested: 3, executed: 2, passed: 1, tested_pct: 100, executed_pct: 66.7, items: [] },
    requirements: { total: 4, tested: 4, executed: 4, tested_pct: 100, executed_pct: 100, untested: [] } },
}
