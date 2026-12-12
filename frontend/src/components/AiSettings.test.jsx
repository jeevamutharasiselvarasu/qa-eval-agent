import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import AiSettings from './AiSettings.jsx'
import { EngineBadge, ToastProvider } from './ui.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), put: vi.fn(), post: vi.fn() } }))

const OFF = { mode: 'without_ai', base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini', key_set: false, allow_data_samples: false, source: 'env' }
const show = (isAdmin = true) => render(<ToastProvider><AiSettings isAdmin={isAdmin} onSaved={() => {}} /></ToastProvider>)

describe('AI setting', () => {
  it('starts without AI and lists what each mode uses', async () => {
    api.get.mockResolvedValue(OFF)
    show()
    expect(await screen.findByText('Without AI · Python models')).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /Without AI/ })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByText('First SQL version from the requirements')).toBeInTheDocument()
    expect(screen.getByText('SQL compiler (never AI)')).toBeInTheDocument()
    expect(screen.queryByLabelText('API key')).not.toBeInTheDocument()
  })

  it('switching to With AI asks for the provider, warns about record values and saves', async () => {
    api.get.mockResolvedValue(OFF)
    api.put.mockResolvedValue({ ...OFF, mode: 'with_ai', key_set: true })
    show()
    await screen.findByText('Without AI · Python models')
    fireEvent.click(screen.getByRole('radio', { name: /With AI/ }))
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeDisabled() // no key yet
    fireEvent.change(screen.getByLabelText('API key'), { target: { value: 'sk-1' } })
    fireEvent.click(screen.getByLabelText(/Send sample record values/))
    expect(screen.getByText(/can contain client data/)).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Save' })))
    expect(api.put).toHaveBeenCalledWith('/settings/ai', expect.objectContaining({ mode: 'with_ai', api_key: 'sk-1', allow_data_samples: true }))
  })

  it('only an admin can change it', async () => {
    api.get.mockResolvedValue(OFF)
    show(false)
    expect(await screen.findByText('Only an admin can change this setting.')).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /With AI/ })).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
  })

  it('the engine badge says who answered', () => {
    render(<><EngineBadge p="ai" /><EngineBadge p="python" /></>)
    expect(screen.getByText('AI')).toBeInTheDocument()
    expect(screen.getByText('Python model')).toBeInTheDocument()
  })
})
