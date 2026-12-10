import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import RetestCard from './RetestCard.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), post: vi.fn() } }))

const CMP = {
  head: 'EXE-2', base: 'EXE-1', inputs_changed: ['customer_master_target:TARGET'], same_sql: true,
  counts: { fixed: 3, still_failing: 1, new_failures: 0, still_passing: 40, newly_run: 0, not_run_again: 0 },
  fixed: [{ test_case: 'TC-AC2-01', title: 'CUSTOMER_NAME follows', before: 'FAIL', after: 'PASS' }],
  still_failing: [], new_failures: [], still_passing: [], newly_run: [], not_run_again: [],
}

describe('Re-test after a fix', () => {
  it('compares with the previous run and re-tests the failed tests', async () => {
    api.get.mockResolvedValue(CMP)
    api.post.mockResolvedValue({ executions: ['EXE-3'] })
    const onStarted = vi.fn()
    render(<RetestCard runId="RUN-1" hasFailures onStarted={onStarted} />)
    expect(await screen.findByText('Fixed')).toBeInTheDocument()
    expect(screen.getByText(/changed files: customer_master_target/)).toBeInTheDocument()
    fireEvent.click(screen.getByText('Fixed'))
    expect(screen.getByText('CUSTOMER_NAME follows')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Re-test failed and related tests' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/retest')
    expect(onStarted).toHaveBeenCalled()
  })

  it('stays out of the way before the first run', async () => {
    api.get.mockResolvedValue({ head: null, base: null })
    const { container } = render(<RetestCard runId="RUN-1" hasFailures={false} />)
    await act(async () => {})
    expect(container).toBeEmptyDOMElement()
  })
})
