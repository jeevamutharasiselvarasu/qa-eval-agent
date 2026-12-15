import { act, fireEvent, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import Attachments from './Attachments.jsx'
import { baseRun, renderRunPage } from '../test/render.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), put: vi.fn() } }))

const ROLES = { source_table: 'Source table', source_column: 'Source column', target_table: 'Target table', target_column: 'Target column', rule: 'Rule / transformation', data_type: 'Target data type' }
const GRID = [['Mapping v1'], [], ['Source Table', 'Source Field', 'Target Table', 'Target Field', 'Logic'],
  ['stg.customers', 'NAME', 'dw.CM', 'NAME', 'Trim'], ['stg.addr', 'CITY', 'dw.ADDR', 'CITY', 'Direct']]
const DATA = {
  roles: ROLES,
  attachments: [
    { id: '1', filename: 'S2T.xlsx', kind: 'TABLE', status: 'READ', rules: 4, questions: 1, pages: 0, sheets: [
      { name: 'Mapping', rows: 5, use: true, confirmed: false, header_row: 2, roles: { source_table: 'Source Table', source_column: 'Source Field', target_table: 'Target Table', target_column: 'Target Field', rule: 'Logic' },
        target_table: 'dw.CM', target_tables: ['dw.CM', 'dw.ADDR'], grid: GRID }] },
    { id: '2', filename: 'rules.pdf', kind: 'TEXT', status: 'READ', rules: 2, questions: 0, pages: 3, sheets: [] },
    { id: '3', filename: 'draft.sql', kind: 'SQL', status: 'READ', rules: 0, questions: 0, sql_lines: 4, sheets: [] },
    { id: '4', filename: 'shot.png', kind: null, status: 'SKIPPED', reason: 'Images are not read', rules: 0, questions: 0, sheets: [] },
  ],
}

describe('Attachments', () => {
  it('shows what was read and lets an analyst correct how a mapping sheet is read', async () => {
    api.get.mockImplementation(async (p) => p.endsWith('/sql') ? { filename: 'draft.sql', text: 'SELECT 1' } : DATA)
    api.put.mockResolvedValue(DATA)
    const changed = vi.fn()
    renderRunPage(<Attachments runId="RUN-1" canEdit onChanged={changed} />, { run: baseRun() })
    expect(await screen.findByText('S2T.xlsx')).toBeInTheDocument()
    expect(screen.getByText('1 question(s)')).toBeInTheDocument()
    expect(screen.getByText('Images are not read')).toBeInTheDocument()
    expect(screen.getByText(/not used for requirements/)).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'View' })))
    expect(screen.getByText('SELECT 1')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    fireEvent.click(screen.getByRole('button', { name: 'Check the columns' }))
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).getByLabelText('Target column')).toHaveValue('Target Field')
    fireEvent.change(within(dlg).getByLabelText('Rows of the target table'), { target: { value: 'dw.ADDR' } })
    await act(async () => fireEvent.click(within(dlg).getByRole('button', { name: 'Save and read again' })))
    expect(api.put).toHaveBeenCalledWith('/runs/RUN-1/attachments/1/mapping', {
      sheet: 'Mapping', use: true, header_row: 2, target_table: 'dw.ADDR',
      roles: { source_table: 'Source Table', source_column: 'Source Field', target_table: 'Target Table', target_column: 'Target Field', rule: 'Logic' },
    })
    expect(changed).toHaveBeenCalled()
  })

  it('lists every row of the sheet with what it gave, not only the first five', async () => {
    const rows = Array.from({ length: 20 }, (_, k) => ['stg.c', `S${k + 1}`, 'dw.CM', `T${k + 1}`, k < 18 ? 'Direct' : 'Lookup'])
    const status = Object.fromEntries(rows.map((_, k) => [k + 2, k < 18 ? 'RULE' : 'QUESTION']))
    const big = { roles: ROLES, attachments: [{ id: '1', filename: 'S2T.xlsx', kind: 'TABLE', status: 'READ', rules: 18, questions: 2, pages: 0, sheets: [
      { name: 'Mapping', rows: 21, use: true, confirmed: false, header_row: 0, roles: { source_column: 'Source Field', target_column: 'Target Field', rule: 'Logic' },
        target_table: null, target_tables: [], grid: [['Source Table', 'Source Field', 'Target Table', 'Target Field', 'Logic'], ...rows], row_status: status }] }] }
    api.get.mockResolvedValue(big)
    renderRunPage(<Attachments runId="RUN-1" canEdit onChanged={() => {}} />, { run: baseRun() })
    fireEvent.click(await screen.findByRole('button', { name: 'Check the columns' }))
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).getByText('T20')).toBeInTheDocument()
    expect(within(dlg).getAllByText('rule')).toHaveLength(18)
    expect(within(dlg).getAllByText('question')).toHaveLength(2)
    expect(dlg).toHaveTextContent('20 rows below the header · 18 gave a column rule · 2 became a question')
  })
})
