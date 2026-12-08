import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import { ToastProvider } from '../../components/ui.jsx'
import Coverage, { inScopeBar } from './Coverage.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), put: vi.fn() } }))

const cls = (pass, fail, rate) => ({ test_cases: pass + fail, selected: pass + fail, evaluated: pass + fail, pass_rate: rate, executed_pct: 100,
  results: { PASS: pass, FAIL: fail, SKIPPED: 0, BLOCKED: 0, ERROR: 0, NOT_EXECUTED: 0, NOT_RUN: 0 } })
const COV = (w = 70, score = 72) => ({
  mode: 'STANDALONE', execution_id: 'EXE-1', requirements: null,
  classes: { VALIDATION: { label: 'Validation', ...cls(6, 4, 60) }, VERIFICATION: { label: 'Verification', ...cls(5, 0, 100) } },
  weighted: { score, weights: { VALIDATION: w, VERIFICATION: 100 - w }, formula: `${w}% × validation pass rate + ${100 - w}% × verification pass rate`, note: null },
  execution: { test_cases: 15, selected: 15, evaluated: 15, not_evaluated: {}, pct: 100 },
  edge_cases: { edge_case_tests: 0, in_data: 0, not_in_data: 0, blocked: 0, not_run: 0, pct: null, missing: [] },
})
const show = (props = {}) => render(<ToastProvider><Coverage runId="RUN-1" {...props} /></ToastProvider>)

describe('Coverage', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows the weighted score first and validation before verification', async () => {
    api.get.mockResolvedValue(COV())
    show()
    expect(await screen.findByText('Weighted quality score')).toBeInTheDocument()
    expect(screen.getByText('72%')).toBeInTheDocument()
    expect(screen.getByText(/70% × validation pass rate/)).toBeInTheDocument()
    const rows = screen.getAllByRole('row').slice(1)
    expect(within(rows[0]).getByText('Validation')).toBeInTheDocument()
    expect(within(rows[0]).getByText('70%')).toBeInTheDocument()
    expect(within(rows[1]).getByText('Verification')).toBeInTheDocument()
  })

  it('changes the weights (validation never below 50%)', async () => {
    api.get.mockResolvedValue(COV())
    api.put.mockResolvedValue(COV(80, 68))
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Change weights' }))
    const slider = screen.getByLabelText('Validation weight')
    expect(slider.min).toBe('50')
    fireEvent.change(slider, { target: { value: '80' } })
    expect(screen.getByText('· verification 20%')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })))
    expect(api.put).toHaveBeenCalledWith('/runs/RUN-1/vv-weights', { validation: 80 })
    expect(screen.getByText('68%')).toBeInTheDocument()
  })

  it('viewers cannot change the weights', async () => {
    api.get.mockResolvedValue(COV())
    show({ canEdit: false })
    await screen.findByText('Weighted quality score')
    expect(screen.queryByRole('button', { name: 'Change weights' })).toBeNull()
  })

  it('leaves the test cases not covered by the data out of the percentages', async () => {
    const cov = COV()
    cov.classes.VALIDATION = { ...cov.classes.VALIDATION, test_cases: 14, not_covered: 4, executed_pct: 100,
      results: { ...cov.classes.VALIDATION.results, SKIPPED: 4 } }
    cov.execution = { test_cases: 19, not_covered: 4, in_scope: 15, selected: 19, evaluated: 15, not_evaluated: { skipped: 4 }, pct: 100 }
    api.get.mockResolvedValue(cov)
    show()
    expect(await screen.findByText(/15 of 15 covered test cases passed or failed/)).toBeInTheDocument()
    expect(screen.getByText(/4 not covered by the data \(not counted\)/)).toBeInTheDocument()
    expect(inScopeBar(cov.classes.VALIDATION)).toEqual({ total: 10, PASS: 6, FAIL: 4, BLOCKED: 0, ERROR: 0, NOT_EXECUTED: 0 })
  })
})
