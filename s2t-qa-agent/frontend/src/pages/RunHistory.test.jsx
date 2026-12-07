import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import { ToastProvider } from '../components/ui.jsx'
import RunHistory, { deleteBlocker } from './RunHistory.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), del: vi.fn() } }))

const run = (id, over = {}) => ({ id, name: `Run ${id}`, mode: 'STANDALONE', jira_key: '', status: 'REPORT_GENERATED', exception_state: null,
  created_by: 'dev.user', created_at: '2026-12-01T10:00:00Z', executions: [], ...over })
const RUNS = [run('RUN-A'), run('RUN-B', { created_by: 'alice' }), run('RUN-C', { executions: [{ id: 'EXE-1', status: 'RUNNING', summary: {} }] }), run('RUN-D')]

function setup(meta = { user: 'dev.user', role: 'analyst' }) {
  api.get.mockResolvedValue(RUNS)
  return render(<MemoryRouter><ToastProvider><RunHistory meta={meta} /></ToastProvider></MemoryRouter>)
}

describe('Run history: deleting runs', () => {
  beforeEach(() => vi.clearAllMocks())

  it('knows who may delete a run', () => {
    const me = { user: 'dev.user', role: 'analyst' }
    expect(deleteBlocker(RUNS[0], me)).toBeNull()
    expect(deleteBlocker(RUNS[1], me)).toMatch(/Only alice/)
    expect(deleteBlocker(RUNS[1], { user: 'zed', role: 'admin' })).toBeNull()
    expect(deleteBlocker(RUNS[2], me)).toMatch(/in progress/)
    expect(deleteBlocker(RUNS[0], { user: 'dev.user', role: 'viewer' })).toMatch(/Viewers/)
  })

  it('deletes one run after confirmation', async () => {
    setup()
    api.del.mockResolvedValue({ deleted: 'RUN-A' })
    fireEvent.click(await screen.findByRole('button', { name: 'Delete Run RUN-A' }))
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).getByText(/cannot be undone/)).toBeInTheDocument()
    await act(async () => fireEvent.click(within(dlg).getByRole('button', { name: 'Delete run' })))
    expect(api.del).toHaveBeenCalledWith('/runs/RUN-A')
    expect(api.del).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('cancel deletes nothing; runs that may not be deleted cannot be selected', async () => {
    setup()
    expect(await screen.findByRole('button', { name: 'Delete Run RUN-B' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Delete Run RUN-C' })).toBeDisabled()
    expect(screen.getByLabelText('Select Run RUN-B for deletion')).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Delete Run RUN-A' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }))
    expect(api.del).not.toHaveBeenCalled()
  })

  it('deletes several selected runs and reports the ones that failed', async () => {
    setup()
    api.del.mockImplementation(async (p) => { if (p.endsWith('RUN-D')) throw new Error('This run has an execution in progress.'); return {} })
    fireEvent.click(await screen.findByLabelText('Select all runs that can be deleted'))
    expect(screen.getByRole('button', { name: /Delete selected \(2\)/ })).toBeEnabled()
    fireEvent.click(screen.getByRole('button', { name: /Delete selected \(2\)/ }))
    await act(async () => fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete 2 runs' })))
    expect(api.del.mock.calls.map(c => c[0])).toEqual(['/runs/RUN-A', '/runs/RUN-D'])
    expect(screen.getByText(/1 run\(s\) could not be deleted/)).toBeInTheDocument()
    expect(screen.getByText(/Run RUN-D \(RUN-D\): This run has an execution in progress/)).toBeInTheDocument()
  })
})
