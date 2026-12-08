import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import DataCoverage from './DataCoverage.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), download: vi.fn() } }))

const item = (id, situation, records, status = 'COVERED') => ({ test_case: id, title: `Test ${id}`, test_type: 'NEGATIVE', situation, records, status, why: '', blocked: false })
const DC = {
  test_cases: 10, verification: 4, validation: 6, validation_pct: 66.7, overall_pct: 80,
  covered: [item('TC-1', 'whole target', 10), item('TC-2', 'a null EMAIL', 2), item('TC-3', 'a zero AMOUNT', 1), item('TC-4', 'a blank NAME', 1)],
  not_covered: [item('TC-5', 'a negative AMOUNT', 0, 'NOT_COVERED'), item('TC-6', 'no matching row', 0, 'NOT_COVERED')],
}
const SYN = {
  mode: 'STANDALONE', version: null, approved: null, sources: { 'customers.csv': 60 }, target: { file: 't.csv', rows: 60, missing_columns: [] },
  records: { 'Boundary value': 12, 'Negative value': 3, 'Error condition': 9, 'Edge case': 6 },
  coverage: { test_cases: 10, verification: 4, validation: 6, covered_by_current_data: 4, not_covered_by_current_data: 2, recreated_by_synthetic_data: 1,
    still_not_covered: 1, overall_current_pct: 80, overall_with_synthetic_pct: 90, validation_current_pct: 66.7, validation_with_synthetic_pct: 83.3 },
  recreated: [{ ...DC.not_covered[0], synthetic_records: 3 }], still_not_covered: [{ ...DC.not_covered[1], synthetic_records: 0, why_synthetic: 'no synthetic record' }],
}

describe('Data coverage', () => {
  beforeEach(() => vi.clearAllMocks())

  it('lists the covered and not-covered test cases and the overall coverage', async () => {
    api.get.mockResolvedValue(DC)
    render(<DataCoverage runId="RUN-1" />)
    expect(await screen.findByText('Covered by the current data (4)')).toBeInTheDocument()
    expect(screen.getByText('Not covered by the current data (2)')).toBeInTheDocument()
    expect(screen.getByText('80%')).toBeInTheDocument()
    expect(screen.getByText('66.7%')).toBeInTheDocument()
    expect(screen.getByText(/8 of 10 test cases \(4 verification \+ 4 data validation\)/)).toBeInTheDocument()
    expect(screen.getAllByText('not generated yet')).toHaveLength(2)
    expect(screen.getByRole('button', { name: /Generate synthetic data for 2 not covered/ })).toBeInTheDocument()
  })

  it('generates synthetic data and shows which test cases it recreates', async () => {
    api.get.mockResolvedValue(DC)
    api.post.mockResolvedValue(SYN)
    render(<DataCoverage runId="RUN-1" />)
    const gen = await screen.findByRole('button', { name: /Generate synthetic data/ })
    await act(async () => fireEvent.click(gen))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/synthetic-data')
    expect(screen.getByText('90%')).toBeInTheDocument()
    expect(screen.getByText('recreated · 3 records')).toBeInTheDocument()
    expect(screen.getByText('still not covered')).toBeInTheDocument()
    expect(screen.getByText('Boundary values: 12')).toBeInTheDocument()
    expect(screen.getByText('Negative values: 3')).toBeInTheDocument()
    expect(screen.getByText('Error conditions: 9')).toBeInTheDocument()
  })

  it('downloads the files and shows errors; viewers cannot generate', async () => {
    api.get.mockResolvedValue(DC)
    api.download.mockRejectedValue(new Error('Save the validation configuration first (step 1).'))
    const { unmount } = render(<DataCoverage runId="RUN-1" />)
    const dl = await screen.findByRole('button', { name: 'Download files' })
    await act(async () => fireEvent.click(dl))
    expect(api.download).toHaveBeenCalledWith('/runs/RUN-1/synthetic-data/download', 'RUN-1_synthetic_test_data.zip')
    expect(screen.getByText(/Save the validation configuration first/)).toBeInTheDocument()
    unmount()
    render(<DataCoverage runId="RUN-1" canGenerate={false} />)
    await screen.findByText('Covered by the current data (4)')
    expect(screen.queryByRole('button', { name: 'Download files' })).toBeNull()
  })
})
