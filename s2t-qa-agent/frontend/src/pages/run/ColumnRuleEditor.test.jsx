import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import ColumnRuleEditor, { ruleSummary } from './ColumnRuleEditor.jsx'

vi.mock('../../api.js', () => ({ api: { post: vi.fn() } }))

const META = { steps: [{ op: 'TRIM', label: 'Trim spaces', args: [] }, { op: 'ROUND', label: 'Round', args: ['decimals'] },
  { op: 'MAP_VALUES', label: 'Map values', args: ['mapping', 'otherwise'] }], types: ['TEXT', 'DECIMAL'] }
const COLS = ['c.NAME', 'c.AMT', 'c.SEG']
const CONFIG = { sources: ['c'], keys: [{ target: 'ID', source: 'ID' }], columns: [] }

function open(pair, onSave = vi.fn()) {
  render(<ColumnRuleEditor runId="RUN-1" pair={{ target: 'X', compare: 'AUTO', tolerance: 0, ...pair }} config={CONFIG} columns={COLS} meta={META} onSave={onSave} onClose={vi.fn()} />)
  return onSave
}

describe('Column rule editor', () => {
  beforeEach(() => vi.clearAllMocks())

  it('summarises each kind of rule', () => {
    expect(ruleSummary({ method: 'DIRECT', source: 'c.NAME' })).toBe('c.NAME')
    expect(ruleSummary({ method: 'SQL', expression: 'UPPER(c.NAME)' })).toBe('UPPER(c.NAME)')
    expect(ruleSummary({ method: 'VISUAL', visual: { source: 'c.SEG', steps: [{ op: 'MAP_VALUES' }] } })).toBe('c.SEG → map values')
    expect(ruleSummary({ method: 'PYTHON', source: 'c.AMT', python: 'value * 2' })).toBe('value = c.AMT → value * 2')
  })

  it('SQL: insert a column, preview against the target and use the rule', async () => {
    api.post.mockResolvedValue({ keys: ['ID'], rule: {}, rows: [{ ID: 'C1', expected: 'ANN', target: 'ANN', match: true }, { ID: 'C2', expected: 'BOB', target: 'BOBBY', match: false }] })
    const onSave = open({ method: 'SQL', expression: 'UPPER(' })
    fireEvent.click(screen.getByRole('button', { name: 'c.NAME' }))
    fireEvent.change(screen.getByLabelText('SQL for X'), { target: { value: 'UPPER(c.NAME)' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Preview' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/standalone/preview-column', { config: CONFIG, column: expect.objectContaining({ method: 'SQL', expression: 'UPPER(c.NAME)' }) })
    expect(screen.getByText('differs')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Use this rule' }))
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ target: 'X', method: 'SQL', expression: 'UPPER(c.NAME)' }))
    expect(onSave.mock.calls[0][0].python).toBeUndefined()
  })

  it('Visual: builds the step chain', () => {
    const onSave = open({ method: 'VISUAL', visual: { source: 'c.AMT', steps: [] } })
    fireEvent.click(screen.getByRole('button', { name: 'Add step' }))
    fireEvent.change(screen.getByLabelText('Step 1'), { target: { value: 'ROUND' } })
    fireEvent.change(screen.getByLabelText('Step 1 decimals'), { target: { value: '2' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add step' }))
    fireEvent.click(screen.getAllByRole('button', { name: 'Move up' })[1])
    fireEvent.click(screen.getByRole('button', { name: 'Use this rule' }))
    expect(onSave.mock.calls[0][0].visual).toEqual({ source: 'c.AMT', steps: [{ op: 'TRIM', args: [] }, { op: 'ROUND', args: ['2'] }] })
  })

  it('Python: input column and code, and server errors are shown', async () => {
    api.post.mockRejectedValue(new Error("Rule for X: Python rule: Use of 'open' is not allowed"))
    const onSave = open({ method: 'PYTHON' })
    fireEvent.change(screen.getByLabelText('Python input for X'), { target: { value: 'c.AMT' } })
    fireEvent.change(screen.getByLabelText('Python for X'), { target: { value: "open('x')" } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Preview' })))
    expect(screen.getByText(/'open' is not allowed/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: /SQL/ }))
    fireEvent.click(screen.getByRole('tab', { name: /Python/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Use this rule' }))
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ method: 'PYTHON', source: 'c.AMT', python: "open('x')" }))
  })
})
