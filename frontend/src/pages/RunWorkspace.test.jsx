import { render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import RunWorkspace from './RunWorkspace.jsx'
import { ToastProvider } from '../components/ui.jsx'
import { baseRun } from '../test/render.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), put: vi.fn() } }))

function open(path, run = baseRun()) {
  api.get.mockImplementation((p) => p === `/runs/${run.id}` ? Promise.resolve(run) : new Promise(() => {}))
  return render(
    <MemoryRouter initialEntries={[`/runs/${run.id}/${path}`]}>
      <ToastProvider><Routes><Route path="/runs/:runId/*" element={<RunWorkspace meta={{ role: 'admin' }} />} /></Routes></ToastProvider>
    </MemoryRouter>)
}

describe('Run bar (option C)', () => {
  it('the hub has no bar; a step page shows Run hub, where you are, Back and Next', async () => {
    const { unmount } = open('overview')
    await screen.findByText('Steps')
    expect(screen.queryByRole('link', { name: /Run hub/ })).not.toBeInTheDocument()
    unmount()
    open('studio')
    const bar = (await screen.findByRole('link', { name: /Run hub/ })).closest('.runbar')
    expect(within(bar).getByRole('link', { name: /Run hub/ })).toHaveAttribute('href', '/runs/RUN-1/overview')
    expect(within(bar).getByText('Step 2 of 5')).toBeInTheDocument()
    expect(within(bar).getByRole('link', { name: /Requirements/ })).toHaveAttribute('href', '/runs/RUN-1/requirements')
    expect(within(bar).getByRole('link', { name: /Next: Test cases/ })).toHaveAttribute('href', '/runs/RUN-1/tests')
  })

  it('blocks Next until the step is done and says what is missing', async () => {
    open('studio', baseRun({ approvals: { TRANSFORMATION: { status: 'PENDING' } } }))
    const next = await screen.findByText('Next: Test cases')
    expect(next).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByText('Approve the SQL to continue')).toBeInTheDocument()
  })

  it('a tool page says which tool it is and offers the Go to menu', async () => {
    open('audit')
    const bar = (await screen.findByRole('link', { name: /Run hub/ })).closest('.runbar')
    expect(within(bar).getByText('Audit', { selector: 'b' })).toBeInTheDocument()
    expect(within(bar).queryByText(/^Next:/)).not.toBeInTheDocument()
    const go = within(bar).getByLabelText('Go to')
    expect(go).toHaveValue('audit')
    expect([...go.options].map(o => o.value)).toEqual(['overview', 'requirements', 'studio', 'tests', 'results', 'report', 'dev-check', 'defects', 'not-covered', 'profiling', 'audit'])
  })

  it('a standalone run lists only Data files and Audit, on the hub and in the Go to menu', async () => {
    const run = baseRun({ mode: 'STANDALONE', jira_key: null, standalone: { configured: true, built: true }, counts: { open_items: 0, executions: 0, reports: 0, sources: 1, targets: 1, audit_events: 7 } })
    const { unmount } = open('overview', run)
    await screen.findByText('Steps')
    expect(screen.getByText('Tools')).toBeInTheDocument()
    expect(screen.getByTestId('tool-profiling')).toBeInTheDocument()
    expect(screen.getByTestId('tool-audit')).toBeInTheDocument()
    for (const k of ['dev-check', 'defects', 'not-covered']) expect(screen.queryByTestId(`tool-${k}`)).not.toBeInTheDocument()
    unmount()
    open('tests', run)
    const go = await screen.findByLabelText('Go to')
    expect([...go.options].map(o => o.value)).toEqual(['overview', 'configure', 'tests', 'results', 'report', 'profiling', 'audit'])
  })

  it('the hub header shows the progress and the next step button', async () => {
    open('overview', baseRun({ counts: { open_items: 0, executions: 0, reports: 0, test_cases: 56 } }))
    expect(await screen.findByText('2 of 5 steps done')).toBeInTheDocument()
    expect(screen.getByRole('progressbar', { name: 'Steps done' })).toHaveAttribute('aria-valuenow', '2')
  })
})
