import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import DbConnections from './DbConnections.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), put: vi.fn(), post: vi.fn(), del: vi.fn() } }))

const DATA = {
  connections: [{ name: 'sales_dw', type: 'sqlserver', label: 'SQL Server / Azure SQL / Synapse', host: 'x.database.windows.net', port: 1433, database: 'dw', user: 'qa', auth: 'password', has_password: true }],
  types: { sqlserver: 'SQL Server / Azure SQL / Synapse', snowflake: 'Snowflake', postgres: 'PostgreSQL', mysql: 'MySQL / MariaDB' },
  auth: { sqlserver: ['password', 'entra_password', 'entra_interactive', 'entra_integrated', 'windows'], snowflake: ['password', 'externalbrowser'], postgres: ['password'], mysql: ['password'] },
}

describe('Database connections', () => {
  it('lists connections without passwords and tests one', async () => {
    api.get.mockResolvedValue(DATA)
    api.post.mockResolvedValue({ ok: true, server: 'Microsoft SQL Azure 12.0' })
    render(<DbConnections isAdmin />)
    expect(await screen.findByText('sales_dw')).toBeInTheDocument()
    expect(screen.getByText('password saved')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Test' })))
    expect(screen.getByText(/connected · Microsoft SQL Azure/)).toBeInTheDocument()
  })

  it('adds a Snowflake connection with SSO (no password field)', async () => {
    api.get.mockResolvedValue({ ...DATA, connections: [] })
    api.put.mockResolvedValue({})
    render(<DbConnections isAdmin />)
    fireEvent.click(await screen.findByRole('button', { name: 'Add connection' }))
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'snow' } })
    fireEvent.change(screen.getByLabelText('Database type'), { target: { value: 'snowflake' } })
    fireEvent.change(screen.getByLabelText('Account identifier'), { target: { value: 'myorg-acct' } })
    fireEvent.change(screen.getByLabelText('Warehouse'), { target: { value: 'QA_WH' } })
    fireEvent.change(screen.getByLabelText('Sign-in'), { target: { value: 'externalbrowser' } })
    expect(screen.queryByLabelText('Password')).toBeNull()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save connection' })))
    expect(api.put).toHaveBeenCalledWith('/settings/databases/snow', expect.objectContaining({ type: 'snowflake', host: 'myorg-acct', warehouse: 'QA_WH', auth: 'externalbrowser' }))
  })

  it('a non-admin can test but not change connections', async () => {
    api.get.mockResolvedValue(DATA)
    render(<DbConnections isAdmin={false} />)
    await screen.findByText('sales_dw')
    expect(screen.queryByRole('button', { name: 'Add connection' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull()
  })
})
