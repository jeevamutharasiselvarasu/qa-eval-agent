import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import NewRun from './NewRun.jsx'
import { ToastProvider } from '../components/ui.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), upload: vi.fn() } }))

const file = (name) => new File(['A,B\n1,2\n'], name, { type: 'text/csv' })
const page = () => render(<MemoryRouter><ToastProvider><NewRun meta={{ jira_mode: 'mock', role: 'admin' }} /></ToastProvider></MemoryRouter>)

describe('New run: validation mode', () => {
  beforeEach(() => vi.clearAllMocks())

  it('Jira-driven is the default and asks for a ticket', () => {
    page()
    expect(screen.getByRole('button', { name: /Jira-driven validation/ })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('1 · Jira ticket')).toBeInTheDocument()
    expect(screen.getByText('Execution settings')).toBeInTheDocument()
  })

  it('standalone hides every Jira part and never calls Jira', async () => {
    api.post.mockImplementation(async (path) => path === '/runs' ? { id: 'RUN-9' } : {})
    api.upload.mockResolvedValue({ row_count: 1, columns: [{}, {}], parse_info: { delimiter: ',' } })
    api.get.mockResolvedValue({ config: { columns: [{}], keys: [{ target: 'A' }] } })
    const { container } = page()
    fireEvent.click(screen.getByRole('button', { name: /Standalone validation/ }))
    expect(screen.queryByText('1 · Jira ticket')).not.toBeInTheDocument()
    expect(screen.queryByText('Execution settings')).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Run name'), { target: { value: 'Dim check' } })
    const inputs = container.querySelectorAll('input[type=file]')
    fireEvent.change(inputs[0], { target: { files: [file('src.csv')] } })
    fireEvent.change(container.querySelectorAll('input[type=file]')[1], { target: { files: [file('tgt.csv')] } })
    fireEvent.click(screen.getByLabelText('File options for src'))
    fireEvent.change(screen.getAllByLabelText('Delimiter')[0], { target: { value: ';' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Create standalone run' })))
    await waitFor(() => expect(api.get).toHaveBeenCalledWith('/runs/RUN-9/standalone/config'))
    expect(api.post).toHaveBeenCalledWith('/runs', { mode: 'STANDALONE', name: 'Dim check' })
    expect(api.post.mock.calls.map(c => c[0]).filter(p => p.includes('jira') || p.includes('target-spec') || p.includes('mappings'))).toEqual([])
    const srcForm = api.upload.mock.calls[0][1]
    expect(api.upload.mock.calls[0][0]).toBe('/runs/RUN-9/datasets/sources')
    expect(srcForm.get('delimiter')).toBe(';')
  })
})
