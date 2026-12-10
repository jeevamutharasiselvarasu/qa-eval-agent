import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import ScheduleCard from './ScheduleCard.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), put: vi.fn(), post: vi.fn(), del: vi.fn() } }))

describe('Scheduled regression', () => {
  it('creates a weekly schedule', async () => {
    api.get.mockResolvedValue({ schedule: null, uploaded: [{ alias: 'customers', file: 'customers.csv' }], from_storage: [] })
    api.put.mockResolvedValue({})
    render(<ScheduleCard runId="RUN-1" />)
    expect(await screen.findByText(/Uploaded files \(tested as they are\): customers.csv/)).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Repeat'), { target: { value: 'WEEKLY' } })
    fireEvent.click(screen.getByLabelText('FRI'))
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Create schedule' })))
    expect(api.put).toHaveBeenCalledWith('/runs/RUN-1/schedule', expect.objectContaining({ frequency: 'WEEKLY', days: ['MON', 'FRI'], time: '06:00' }))
  })

  it('shows the history and runs now', async () => {
    api.get.mockResolvedValue({
      schedule: { enabled: true, frequency: 'DAILY', time: '06:00', days: [], every_hours: 1, next_run_at: '2026-12-10T06:00:00',
        history: [{ at: '2026-12-09T06:00:00Z', result: 'FAIL', execution: 'EXE-9', summary: { PASS: 40, FAIL: 3 }, changes: { fixed: 2, still_failing: 1, new_failures: 0 } }] },
      uploaded: [], from_storage: [{ alias: 'customers', uri: 'az://x' }],
    })
    api.post.mockResolvedValue({ started: true })
    render(<ScheduleCard runId="RUN-1" />)
    expect(await screen.findByText('2 fixed · 1 still failing · 0 new')).toBeInTheDocument()
    expect(screen.getByText('2026-12-10 06:00')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Run now' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/schedule/run-now')
  })
})
