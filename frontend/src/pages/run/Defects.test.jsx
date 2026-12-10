import { act, fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import Defects from './Defects.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), download: vi.fn() } }))

const D = (over = {}) => ({
  id: 'DEF-1', status: 'DRAFT', severity: 'CRITICAL', title: 'CUSTOMER_NAME: TRIM is not applied', likely_cause: 'TRIM is not applied',
  description: 'Failed tests:\n- TC-AC2-01', test_case_ids: ['TC-AC2-01', 'TC-AC2-04'], jira_key: null, history: [{ event: 'Drafted' }], updated_at: '2026-12-09T10:00:00Z', ...over,
})

describe('Defects', () => {
  it('shows the drafts and posts one only after the confirmation that shows its exact text', async () => {
    api.get.mockResolvedValue([D(), D({ id: 'DEF-2', status: 'FIXED', title: 'Old one', severity: 'MINOR' })])
    api.post.mockResolvedValue({})
    renderRunPage(<Defects />, { meta: { role: 'admin' }, run: baseRun() })
    expect(await screen.findByText('Defects (2)')).toBeInTheDocument()
    expect(screen.getByText('fixed')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Post to Jira' }))
    expect(screen.getByText('Post this defect to Jira?')).toBeInTheDocument()
    expect(screen.getByDisplayValue('DATA')).toBeInTheDocument() // project from the run's ticket
    expect(api.post).not.toHaveBeenCalled()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Confirm and post' })))
    expect(api.post).toHaveBeenCalledWith('/defects/DEF-1/post', { confirm: true, project: 'DATA', issue_type: 'Bug', title: 'CUSTOMER_NAME: TRIM is not applied' })
  })

  it('an analyst can edit and discard but not post', async () => {
    api.get.mockResolvedValue([D()])
    api.patch.mockResolvedValue({})
    renderRunPage(<Defects />, { meta: { role: 'analyst' }, run: baseRun() })
    await screen.findByText('Defects (1)')
    expect(screen.queryByRole('button', { name: 'Post to Jira' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'CUSTOMER_NAME: TRIM is not applied' }))
    fireEvent.change(screen.getByDisplayValue('CUSTOMER_NAME: TRIM is not applied'), { target: { value: 'Names keep spaces' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })))
    expect(api.patch).toHaveBeenCalledWith('/defects/DEF-1', expect.objectContaining({ title: 'Names keep spaces' }))
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Discard' })))
    expect(api.patch).toHaveBeenCalledWith('/defects/DEF-1', { status: 'DISCARDED' })
  })
})
