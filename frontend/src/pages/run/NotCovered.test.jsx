import { act, fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import NotCovered from './NotCovered.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), download: vi.fn() } }))
const nav = vi.fn()
vi.mock('react-router-dom', async (orig) => ({ ...(await orig()), useNavigate: () => nav }))

const DC = { not_covered: [
  { test_case: 'TC-AC2-03', title: 'Negative amount is rejected', test_type: 'NEGATIVE', situation: 'AMOUNT < 0' },
  { test_case: 'TC-EDGE-01', title: 'Empty name', test_type: 'EDGE', situation: 'NAME is blank' },
] }
const SYN = {
  mode: 'JIRA', version: 2, approved: true, sources: { 'customers.csv': 14 }, target: { file: 'target.csv', rows: 12 },
  records: { 'Boundary value': 6, 'Negative value': 2 },
  recreated: [{ test_case: 'TC-AC2-03', synthetic_records: 2, why_synthetic: '' }],
  still_not_covered: [{ test_case: 'TC-EDGE-01', synthetic_records: '', why_synthetic: 'no synthetic record has this situation' }],
}

describe('Not covered data', () => {
  it('lists the not-covered test cases and generates source and target data only', async () => {
    api.get.mockResolvedValue(DC)
    api.post.mockResolvedValue(SYN)
    renderRunPage(<NotCovered />, { meta: { role: 'analyst' }, run: baseRun() })
    expect(await screen.findByText('Test cases not covered by the current data (2)')).toBeInTheDocument()
    expect(screen.getByText('AMOUNT < 0')).toBeInTheDocument()
    expect(screen.getAllByText('not generated yet')).toHaveLength(2)
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Generate synthetic data' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/synthetic-data')
    expect(screen.getByText('source customers.csv: 14 rows')).toBeInTheDocument()
    expect(screen.getByText('target target.csv: 12 rows')).toBeInTheDocument()
    expect(screen.getByText('recreated · 2 records')).toBeInTheDocument()
    expect(screen.getByText('not recreated')).toBeInTheDocument()
    expect(screen.queryByText(/overall/i)).toBeNull()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Download source and target' })))
    expect(api.download).toHaveBeenCalledWith('/runs/RUN-1/synthetic-data/download', 'RUN-1_synthetic_test_data.zip')
  })

  it('says so when everything is covered, and a viewer cannot generate', async () => {
    api.get.mockResolvedValue({ not_covered: [] })
    renderRunPage(<NotCovered />, { meta: { role: 'viewer' }, run: baseRun() })
    expect(await screen.findByText('Every test case is covered by the uploaded data.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Generate synthetic data' })).toBeNull()
  })

  it('starts a new run on the synthetic sources and opens its Data files tab', async () => {
    api.get.mockResolvedValue(DC)
    api.post.mockResolvedValue({ run_id: 'RUN-2' })
    renderRunPage(<NotCovered />, { meta: { role: 'analyst' }, run: baseRun() })
    expect(await screen.findByText('How to use the synthetic data')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Start a new run on the synthetic sources' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/synthetic-data/new-run')
    expect(nav).toHaveBeenCalledWith('/runs/RUN-2/profiling')
  })
})
