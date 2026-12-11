import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import RepoConnections from './RepoConnections.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), put: vi.fn(), post: vi.fn(), del: vi.fn() } }))

describe('RepoConnections', () => {
  it('lists repositories without their token and saves a new one', async () => {
    api.get.mockResolvedValue({ connections: [{ name: 'etl', provider: 'github', label: 'GitHub', owner: 'LatentView-Analytics-Ltd', repo: 'etl', default_branch: 'main', has_token: true }],
      providers: { github: 'GitHub', bitbucket: 'Bitbucket Cloud', azure: 'Azure DevOps' } })
    api.put.mockResolvedValue({})
    api.post.mockResolvedValue({ repository: 'LatentView-Analytics-Ltd/etl', default_branch: 'main', warnings: ['This token can also write to the repository'] })
    render(<RepoConnections isAdmin />)
    expect(await screen.findByText('LatentView-Analytics-Ltd/etl')).toBeInTheDocument()
    expect(screen.getByText('token saved')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Test' })))
    expect(screen.getByText(/can also write/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Add repository' }))
    fireEvent.change(screen.getByPlaceholderText('etl_repo'), { target: { value: 'dbt' } })
    fireEvent.change(screen.getByLabelText('Provider'), { target: { value: 'azure' } })
    fireEvent.change(screen.getByPlaceholderText('latentview'), { target: { value: 'lv' } })
    fireEvent.change(screen.getByLabelText('Project'), { target: { value: 'Data' } })
    fireEvent.change(screen.getByPlaceholderText('data-pipelines'), { target: { value: 'dbt-models' } })
    fireEvent.change(screen.getByLabelText('Access token'), { target: { value: 'pat' } })
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save repository' })))
    expect(api.put).toHaveBeenCalledWith('/settings/repos/dbt', expect.objectContaining({ provider: 'azure', owner: 'lv', project: 'Data', repo: 'dbt-models', token: 'pat' }))
  })
})
