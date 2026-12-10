import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import BlankSettings from './BlankSettings.jsx'

vi.mock('../api.js', () => ({ api: { put: vi.fn() } }))

describe('Blank values in null checks', () => {
  it('saves the columns where a blank is valid', async () => {
    api.put.mockResolvedValue({})
    const onSaved = vi.fn()
    render(<BlankSettings runId="RUN-1" settings={{ blank_is_null: true, blank_allowed_columns: [] }} columns={['NAME', 'NOTES']} onSaved={onSaved} />)
    const save = screen.getByRole('button', { name: 'Save and rebuild tests' })
    expect(save).toBeDisabled()
    fireEvent.click(screen.getByLabelText('NOTES'))
    await act(async () => fireEvent.click(save))
    expect(api.put).toHaveBeenCalledWith('/runs/RUN-1/settings', { settings: { blank_is_null: true, blank_allowed_columns: ['NOTES'] } })
    expect(onSaved).toHaveBeenCalled()
  })

  it('can stop counting blanks as null everywhere; a viewer cannot change it', () => {
    const { rerender } = render(<BlankSettings runId="RUN-1" settings={{}} columns={['A']} />)
    fireEvent.click(screen.getByLabelText('Count blank text as null'))
    expect(screen.queryByLabelText('A')).toBeNull()
    rerender(<BlankSettings runId="RUN-1" settings={{}} columns={['A']} canEdit={false} />)
    expect(screen.queryByRole('button', { name: 'Save and rebuild tests' })).toBeNull()
  })
})
