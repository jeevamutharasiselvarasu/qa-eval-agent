import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import Configure, { editable, ruleValue } from './Configure.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn() } }))

const DATASETS = [
  { id: 'DS-1', role: 'SOURCE', alias: 'customers', filename: 'customers.csv', row_count: 10, parse_info: { delimiter: ',' },
    columns: [{ name: 'CUSTOMER_ID', type: 'string' }, { name: 'NAME', type: 'string' }, { name: 'AMT', type: 'double' }] },
  { id: 'DS-2', role: 'TARGET', alias: 'target', filename: 'dim.csv', row_count: 11, parse_info: { delimiter: ';', duplicate_columns: [] },
    columns: [{ name: 'CUST_ID', type: 'string' }, { name: 'NAME', type: 'string' }, { name: 'AMT', type: 'double' }, { name: 'LOAD_TS', type: 'timestamp' }] },
]
const CONFIG = {
  sources: ['customers'], keys: [{ target: 'CUST_ID', source: 'CUSTOMER_ID' }],
  columns: [{ target: 'NAME', source: 'customers.NAME', compare: 'TEXT', tolerance: 0, trim: false, case_insensitive: false, suggested_by: 'same name' },
    { target: 'AMT', source: 'customers.AMT', compare: 'NUMBER', tolerance: 0, trim: false, case_insensitive: false }],
  ignore_target: [], ignore_source: [], expected_types: {}, not_null: [], checks: { record_count: true, statistics: true },
  expected_delimiter: '', rules: [],
}
const SCHEMA = {
  summary: { MATCHED: 2, RENAMED: 1, NO_SOURCE: 1 },
  rows: [
    { position: 1, target: 'CUST_ID', target_type: 'string', source: 'customers.CUSTOMER_ID', source_type: 'string', key: true, status: 'RENAMED' },
    { position: 4, target: 'LOAD_TS', target_type: 'timestamp', source: null, source_type: null, key: false, status: 'NO_SOURCE' },
  ],
}

function setup(saved = false) {
  api.get.mockImplementation(async (path) => {
    if (path.endsWith('/standalone/config')) return { saved, config: CONFIG, notes: ['Suggested key CUST_ID ↔ customers.CUSTOMER_ID'], status: { config_problems: [] } }
    if (path.endsWith('/datasets')) return DATASETS
    return null
  })
  api.post.mockResolvedValue(SCHEMA)
  api.put.mockResolvedValue({ built: true })
  return renderRunPage(<Configure />, { run: baseRun({ mode: 'STANDALONE', jira_key: '', standalone: { configured: saved } }), path: 'configure' })
}

describe('Configure (standalone)', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows the suggestion as not yet saved, with the schema analysis', async () => {
    setup()
    expect(await screen.findByText(/nothing is used until you save it/)).toBeInTheDocument()
    expect(screen.getByText(/Suggested key CUST_ID/)).toBeInTheDocument()
    expect(await screen.findByText('Matched (renamed)', { selector: '.badge' })).toBeInTheDocument()
    expect(screen.getByText('Configure the validation')).toBeInTheDocument()
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/standalone/schema', expect.objectContaining({ sources: ['customers'] })))
  })

  it('saves the edited configuration: ignored column, not-null, type and a rule', async () => {
    setup()
    fireEvent.click(await screen.findByLabelText('Ignore LOAD_TS'))
    fireEvent.click(screen.getByLabelText('NAME not null'))
    fireEvent.change(screen.getByLabelText('Expected type of AMT'), { target: { value: 'DECIMAL' } })
    fireEvent.change(screen.getByLabelText('Compare NAME as'), { target: { value: 'TEXT' } })
    fireEvent.click(screen.getByLabelText('Ignore case for NAME'))
    fireEvent.click(screen.getByRole('button', { name: 'Add rule' }))
    fireEvent.change(screen.getByLabelText('Rule 1 kind'), { target: { value: 'RANGE' } })
    fireEvent.change(screen.getByLabelText('Rule 1 column'), { target: { value: 'AMT' } })
    fireEvent.change(screen.getByLabelText('Rule 1 value'), { target: { value: '0,' } })
    await act(async () => fireEvent.click(screen.getAllByRole('button', { name: 'Save configuration' })[0]))
    const [path, body] = api.put.mock.calls[0]
    expect(path).toBe('/runs/RUN-1/standalone/config')
    expect(body.ignore_target).toEqual(['LOAD_TS'])
    expect(body.not_null).toEqual(['NAME'])
    expect(body.expected_types).toEqual({ AMT: 'DECIMAL' })
    expect(body.columns.find(c => c.target === 'NAME').case_insensitive).toBe(true)
    expect(body.rules).toEqual([{ id: 'R1', kind: 'RANGE', column: 'AMT', description: '', value: [0, null] }])
  })

  it('clearing a source removes the pair and shows the server error on save', async () => {
    setup()
    fireEvent.change(await screen.findByLabelText('Source for AMT'), { target: { value: '' } })
    api.put.mockRejectedValueOnce(new Error("Key: target column 'NOPE' not found in the target file"))
    await act(async () => fireEvent.click(screen.getAllByRole('button', { name: 'Save configuration' })[0]))
    expect(api.put.mock.calls[0][1].columns.map(c => c.target)).toEqual(['NAME'])
    expect((await screen.findAllByText(/'NOPE' not found/)).length).toBeGreaterThan(0)
  })

  it('offers source columns only (no rule types) and shows one source file', async () => {
    setup()
    const sel = await screen.findByLabelText('Source for NAME')
    expect([...sel.options].map(o => o.textContent)).toEqual(['— no source —', 'CUSTOMER_ID', 'NAME', 'AMT'])
    expect(screen.queryByLabelText('Rule type for NAME')).toBeNull()
    expect(screen.queryByLabelText('Combine sources')).toBeNull()
    expect(screen.queryByText(/Only these source records/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Add rule' }))
    expect([...screen.getByLabelText('Rule 1 kind').options].map(o => o.value)).not.toContain('CONDITION')
  })

  it('refuses a run with more than one source file', async () => {
    api.get.mockImplementation(async (path) => {
      if (path.endsWith('/standalone/config')) return { saved: false, config: CONFIG, notes: [], status: { config_problems: [] } }
      if (path.endsWith('/datasets')) return [{ ...DATASETS[0], id: 'DS-3', alias: 'extra', filename: 'extra.csv' }, ...DATASETS]
      return null
    })
    renderRunPage(<Configure />, { run: baseRun({ mode: 'STANDALONE', jira_key: '', standalone: { configured: false } }), path: 'configure' })
    expect(await screen.findByText(/compares one source file with one target file/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save configuration' })).toBeNull()
  })

  it('drops what an older version allowed and says so', () => {
    const { cfg, dropped } = editable({
      ...CONFIG, sources: ['a', 'b'], combine: 'LOOKUP', lookup_keys: { b: ['ID'] }, source_filter: "S = 'X'",
      columns: [{ target: 'NAME', method: 'SQL', expression: 'UPPER(a.NAME)', source: 'a.NAME', uses: ['a.NAME'] }, { target: 'AMT', method: 'DIRECT', source: 'a.AMT', uses: ['a.AMT'] }],
      rules: [{ id: 'R1', kind: 'CONDITION', value: 'AMT > 0' }, { id: 'R2', kind: 'UNIQUE', column: 'AMT', value: null }],
    })
    expect(cfg.sources).toEqual(['a'])
    expect(cfg.columns).toEqual([{ target: 'AMT', source: 'a.AMT', compare: 'AUTO', tolerance: 0, trim: false, case_insensitive: false }])
    expect(cfg.rules.map(r => r.id)).toEqual(['R2'])
    expect('combine' in cfg || 'lookup_keys' in cfg || 'source_filter' in cfg).toBe(false)
    expect(dropped).toHaveLength(4)
  })

  it('converts rule values for the API', () => {
    expect(ruleValue('RANGE', ',10')).toEqual([null, 10])
    expect(ruleValue('ALLOWED_VALUES', 'A, B,,C')).toEqual(['A', 'B', 'C'])
    expect(ruleValue('MAX_LENGTH', '12')).toBe(12)
    expect(ruleValue('NOT_BLANK', 'x')).toBeNull()
    expect(ruleValue('REGEX', '^a$')).toBe('^a$')
  })

  it('marks pairs to check, lets you confirm one, and offers the configuration of a run with the same layout', async () => {
    const low = { ...CONFIG, columns: [{ ...CONFIG.columns[0], confidence: 'LOW', alternatives: ['customers.AMT'] }, { ...CONFIG.columns[1], confidence: 'HIGH' }] }
    const reuse = { run_id: 'RUN-OLD', name: 'Last week', saved_at: '2026-12-01T10:00:00', config: { ...CONFIG, not_null: ['NAME'] } }
    api.get.mockImplementation(async (path) => path.endsWith('/standalone/config') ? { saved: false, config: low, notes: [], status: { config_problems: [] }, reuse }
      : path.endsWith('/datasets') ? DATASETS : null)
    api.post.mockResolvedValue(SCHEMA)
    renderRunPage(<Configure />, { run: baseRun({ mode: 'STANDALONE', jira_key: '', standalone: { configured: false } }), path: 'configure' })
    expect(await screen.findByText(/1 pair to check:/)).toBeInTheDocument()
    expect(screen.getByText('check')).toBeInTheDocument()
    expect(screen.getByText('sure')).toBeInTheDocument()
    expect(screen.getByText(/also fits: AMT/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'The pair is right' }))
    expect(await screen.findByText('confirmed')).toBeInTheDocument()
    expect(screen.queryByText(/pair to check:/)).not.toBeInTheDocument()
    expect(screen.getByText(/Same file layout as an earlier run/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Use that configuration' }))
    expect(await screen.findByText(/The configuration of RUN-OLD is loaded/)).toBeInTheDocument()
    expect(screen.getByLabelText('NAME not null')).toBeChecked()
  })

  it('changing the key column moves it out of the pairs and gives the old key column its pair back', async () => {
    setup()
    await screen.findByLabelText('Key 1 target')
    fireEvent.change(screen.getByLabelText('Key 1 target'), { target: { value: 'NAME' } })
    expect(screen.getByLabelText('Key 1 source')).toHaveValue('NAME')  // the source of its pair
    expect(screen.queryByLabelText('Source for NAME')).not.toBeInTheDocument()  // no longer a column pair
    expect(screen.getByLabelText('Source for CUST_ID')).toHaveValue('customers.CUSTOMER_ID')  // the old key column, paired again
    await act(async () => fireEvent.click(screen.getAllByRole('button', { name: /Save configuration/ })[0]))
    const sent = api.put.mock.calls.at(-1)[1]
    expect(sent.keys).toEqual([{ target: 'NAME', source: 'NAME' }])
    expect(sent.columns.map(c => c.target).sort()).toEqual(['AMT', 'CUST_ID'])
  })

  it('names the target and source tables in the key', async () => {
    setup()
    await screen.findByLabelText('Key 1 target')
    expect(screen.getByText(/matches a record of the target table/)).toHaveTextContent('target table dim (dim.csv) to its record in the source table customers (customers.csv)')
    expect(screen.getAllByText('Target').length).toBeGreaterThan(0)
    expect(screen.getAllByText('Source').length).toBeGreaterThan(0)
  })
})
