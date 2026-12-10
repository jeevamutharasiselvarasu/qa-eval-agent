import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import SqlTablePicker from './SqlTablePicker.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), post: vi.fn() } }))
const r = (ui) => render(<MemoryRouter>{ui}</MemoryRouter>)

describe('SQL table picker', () => {
  it('browses tables, previews and adds a table', async () => {
    api.get.mockImplementation(async (p) => p === '/settings/databases'
      ? { connections: [{ name: 'dw', label: 'PostgreSQL', database: 'qa' }] }
      : [{ full_name: 'sales.customers', kind: 'table' }])
    api.post.mockResolvedValue({ columns: ['ID'], rows: [{ ID: 1 }], sql: 'SELECT * FROM sales.customers' })
    const onAdd = vi.fn()
    r(<SqlTablePicker onAdd={onAdd} addLabel="Add source" />)
    await screen.findByLabelText('Table')
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Browse tables' })))
    expect(api.get).toHaveBeenCalledWith('/settings/databases/dw/tables')
    fireEvent.change(screen.getByLabelText('Table'), { target: { value: 'sales.customers' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Preview' })))
    expect(screen.getByText('SELECT * FROM sales.customers')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Add source' }))
    expect(onAdd).toHaveBeenCalledWith({ connection: 'dw', table: 'sales.customers', row_limit: 2000000 })
  })

  it('says where to set up a connection when there is none', async () => {
    api.get.mockResolvedValue({ connections: [] })
    r(<SqlTablePicker onAdd={() => {}} />)
    expect(await screen.findByText(/No database connection is set up yet/)).toBeInTheDocument()
  })

  it('takes a SELECT query instead of a table', async () => {
    api.get.mockResolvedValue({ connections: [{ name: 'dw', label: 'MySQL' }] })
    const onAdd = vi.fn()
    r(<SqlTablePicker onAdd={onAdd} />)
    fireEvent.click(await screen.findByRole('tab', { name: 'SELECT query' }))
    fireEvent.change(screen.getByLabelText('Query'), { target: { value: 'SELECT * FROM t WHERE x > 1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    expect(onAdd).toHaveBeenCalledWith({ connection: 'dw', query: 'SELECT * FROM t WHERE x > 1', row_limit: 2000000 })
  })
})
