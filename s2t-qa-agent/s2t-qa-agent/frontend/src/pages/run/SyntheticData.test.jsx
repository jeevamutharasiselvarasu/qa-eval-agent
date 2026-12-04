import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import SyntheticData from './SyntheticData.jsx'

vi.mock('../../api.js', () => ({ api: { post: vi.fn(), download: vi.fn() } }))

const SUMMARY = {
  version: 2, mode: 'SQL', approved: false, sources: { 'customers.csv': 60, 'transactions.csv': 95 },
  target: { file: 'target.csv', rows: 60, missing_columns: [] }, edge_records: 44, test_cases: 50,
  edge_case_tests: 30, covered: 29, uncovered: [{ test_case: 'TC-9', edge_case: 'a null X', why: '' }], type_changes: [],
}

describe('Synthetic test data', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows the coverage and what is not covered', async () => {
    api.post.mockResolvedValue(SUMMARY)
    render(<SyntheticData runId="RUN-1" />)
    await act(async () => fireEvent.click(screen.getByRole('button', { name: /Generate/ })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/synthetic-data')
    expect(screen.getByText('29 of 30')).toBeTruthy()
    expect(screen.getByText(/TC-9 \(a null X\)/)).toBeTruthy()
    expect(screen.getByText(/not approved yet/)).toBeTruthy()
    expect(screen.getByText('customers.csv: 60 rows')).toBeTruthy()
  })

  it('downloads the zip and reports errors', async () => {
    api.download.mockRejectedValue(new Error('There is no SQL yet.'))
    render(<SyntheticData runId="RUN-1" />)
    await act(async () => fireEvent.click(screen.getByRole('button', { name: /Download files/ })))
    expect(api.download).toHaveBeenCalledWith('/runs/RUN-1/synthetic-data/download', 'RUN-1_synthetic_test_data.zip')
    expect(screen.getByText('There is no SQL yet.')).toBeTruthy()
  })
})
