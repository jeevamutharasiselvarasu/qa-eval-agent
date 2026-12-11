import { screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import Overview from './Overview.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn() } }))

const RUN = () => baseRun({
  counts: { open_items: 0, open_gaps: 0, executions: 0, reports: 0, target_columns: 5, requirements: 7, test_cases: 56, sources: 2, targets: 1,
    defects_open: 9, defects_posted: 2, audit_events: 146 },
  dev_check: { round: 1, pack_version: 2, status: 'COMPLETED', failed: 3 },
  golden_pack: { version: 2, origin: 'GENERATED' },
})

describe('Run overview (hub)', () => {
  it('shows each step with its state and highlights the next one with its action', async () => {
    api.get.mockResolvedValue({ not_covered: Array(12).fill({}) })
    renderRunPage(<Overview />, { run: RUN(), path: 'overview' })
    const req = screen.getByTestId('step-requirements')
    expect(within(req).getByText('Done')).toBeInTheDocument()
    expect(within(req).getByText('All clear · 7 rules from Jira')).toBeInTheDocument()
    expect(within(screen.getByTestId('step-studio')).getByText('Approved')).toBeInTheDocument()
    const tests = screen.getByTestId('step-tests')
    expect(tests).toHaveClass('next')
    expect(within(tests).getByText('Step 3 · Next')).toBeInTheDocument()
    expect(within(tests).getByText('56 ready')).toBeInTheDocument()
    expect(within(tests).getByRole('link', { name: /Approve and run/ })).toHaveAttribute('href', '/runs/RUN-1/tests')
    expect(within(screen.getByTestId('step-results')).getByText('Runs after step 3')).toBeInTheDocument()
  })

  it('shows the tools with their counts', async () => {
    api.get.mockResolvedValue({ not_covered: Array(12).fill({}) })
    renderRunPage(<Overview />, { run: RUN(), path: 'overview' })
    const dev = screen.getByTestId('tool-dev-check')
    expect(within(dev).getByText('3 failures')).toBeInTheDocument()
    expect(within(dev).getByText('Round 1 · golden pack v2')).toBeInTheDocument()
    expect(within(screen.getByTestId('tool-defects')).getByText('9 open')).toBeInTheDocument()
    expect(within(screen.getByTestId('tool-defects')).getByText('2 posted to Jira')).toBeInTheDocument()
    expect(await within(screen.getByTestId('tool-not-covered')).findByText('12')).toBeInTheDocument()
    expect(within(screen.getByTestId('tool-not-covered')).getByText('Synthetic data available')).toBeInTheDocument()
    expect(within(screen.getByTestId('tool-profiling')).getByText('2 sources · 1 target')).toBeInTheDocument()
    expect(within(screen.getByTestId('tool-audit')).getByText('146 events')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Audit' })).toHaveAttribute('href', '/runs/RUN-1/audit')
  })

  it('asks for the open requirement items first', () => {
    api.get.mockResolvedValue({ not_covered: [] })
    const run = baseRun({ requirements_ready: false, transformation_version: null, approvals: {}, counts: { ...RUN().counts, open_items: 2 } })
    renderRunPage(<Overview />, { run, path: 'overview' })
    const req = screen.getByTestId('step-requirements')
    expect(req).toHaveClass('next')
    expect(within(req).getByText('Needs input')).toBeInTheDocument()
    expect(within(req).getByRole('link', { name: /Answer the open items/ })).toBeInTheDocument()
    expect(within(screen.getByTestId('step-studio')).getByText('Not ready')).toBeInTheDocument()
  })
})
