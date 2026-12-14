import { act, fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../api.js'
import Profiling from './Profiling.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

vi.mock('../../api.js', () => ({ api: { get: vi.fn(), post: vi.fn(), upload: vi.fn(), del: vi.fn(), patch: vi.fn() } }))

const SRC = { id: 'DS-1', role: 'SOURCE', alias: 'customers', filename: 'customers.csv', file_format: 'csv', size_bytes: 2048, row_count: 10, fingerprint: 'sha256:abcdef0123456789',
  columns: [{ name: 'ID', type: 'string' }], parse_info: { format: 'csv', delimiter: ',', header: true, header_detected: true, options: {} } }
const TGT = { ...SRC, id: 'DS-2', role: 'TARGET', alias: 'target', filename: 'dim.txt', columns: [{ name: 'column0', type: 'string' }, { name: 'column1', type: 'string' }],
  parse_info: { format: 'txt', delimiter: '|', header: false, options: { delimiter: '|', header: 'no' } } }

function setup() {
  api.get.mockImplementation(async (p) => p.endsWith('/profiles') ? [{ dataset: SRC, profile: {} }, { dataset: TGT, profile: {} }] : null)
  api.post.mockResolvedValue({ unchanged: false, dataset: { ...TGT, filename: 'dim.txt', row_count: 10, columns: [{ name: 'ID' }, { name: 'NAME' }] } })
  api.upload.mockResolvedValue({})
  return renderRunPage(<Profiling />, { run: baseRun({ mode: 'STANDALONE', jira_key: '' }), path: 'profiling' })
}

describe('Data files (standalone)', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows how each file was read and reads a file again with other options', async () => {
    setup()
    expect(await screen.findByText(/TXT · pipe-separated · no header row/)).toBeInTheDocument()
    fireEvent.click(screen.getByLabelText('Read options for dim.txt'))
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).getByLabelText('Delimiter').value).toBe('|')
    expect(within(dlg).getByLabelText('Header row').value).toBe('no')
    fireEvent.change(within(dlg).getByLabelText('Column names'), { target: { value: 'ID, NAME' } })
    await act(async () => fireEvent.click(within(dlg).getByRole('button', { name: /Read the file again/ })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/datasets/DS-2/read-options', { delimiter: '|', header: 'no', column_names: 'ID, NAME', sheet_name: '' })
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/profile')
  })

  it('replaces the target with read options chosen before the upload', async () => {
    setup()
    fireEvent.click(await screen.findByRole('button', { name: 'Replace target' }))
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).getByRole('button', { name: 'Replace' })).toBeDisabled()
    const file = new File(['a;b\n1;2\n'], 'new.csv', { type: 'text/csv' })
    fireEvent.change(within(dlg).getByLabelText('File'), { target: { files: [file] } })
    fireEvent.change(within(dlg).getByLabelText('Delimiter'), { target: { value: ';' } })
    fireEvent.change(within(dlg).getByLabelText('Header row'), { target: { value: 'no' } })
    await act(async () => fireEvent.click(within(dlg).getByRole('button', { name: 'Replace' })))
    const [path, fd] = api.upload.mock.calls[0]
    expect(path).toBe('/runs/RUN-1/datasets/target')
    expect(fd.get('file').name).toBe('new.csv')
    expect(fd.get('delimiter')).toBe(';')
    expect(fd.get('header')).toBe('no')
    expect(fd.get('column_names')).toBeNull()
  })

  it('flags a first row that does not look like a header', async () => {
    api.get.mockImplementation(async (p) => p.endsWith('/profiles') ? [{ dataset: { ...TGT, parse_info: { format: 'csv', delimiter: ',', header: true, header_detected: false, options: {} } }, profile: {} }] : null)
    renderRunPage(<Profiling />, { run: baseRun({ mode: 'STANDALONE', jira_key: '' }), path: 'profiling' })
    expect(await screen.findByText(/first row used as column names/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /The first row may be data/ }))
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('offers the sheet only for Excel files and shows a read error in the dialog', async () => {
    setup()
    api.post.mockRejectedValueOnce(new Error('dim.txt could not be read with these options, so the previous version is kept.'))
    fireEvent.click(await screen.findByLabelText('Read options for dim.txt'))
    const dlg = screen.getByRole('dialog')
    expect(within(dlg).queryByLabelText('Sheet name')).toBeNull()
    await act(async () => fireEvent.click(within(dlg).getByRole('button', { name: /Read the file again/ })))
    expect(within(dlg).getByText(/previous version is kept/)).toBeInTheDocument()
  })

  it('a source without a header row: suggests names from the target data and applies them', async () => {
    const NOH = { ...SRC, columns: [{ name: 'COL_1', type: 'string' }, { name: 'COL_2', type: 'string' }],
      parse_info: { format: 'csv', delimiter: ',', header: false, header_auto: true, header_detected: false, options: {} } }
    api.get.mockImplementation(async (p) => p.endsWith('/profiles') ? [{ dataset: NOH, profile: {} }, { dataset: TGT, profile: {} }]
      : p.endsWith('/name-suggestions') ? { columns: [{ column: 'COL_1', suggested: 'CUST_ID', why: '100% of its values are in the target column' }, { column: 'COL_2', suggested: null, why: 'no target column holds this data' }], names: 'CUST_ID, COL_2' } : null)
    api.post.mockResolvedValue({ unchanged: false, dataset: NOH })
    renderRunPage(<Profiling />, { run: baseRun({ mode: 'STANDALONE', jira_key: '' }), path: 'profiling' })
    expect(await screen.findByText(/no header row found \(columns named COL_1/)).toBeInTheDocument()
    expect(await screen.findByText('CUST_ID')).toBeInTheDocument()
    expect(screen.getByText('keep COL_2')).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Use these names' })))
    expect(api.post).toHaveBeenCalledWith('/runs/RUN-1/datasets/DS-1/read-options', { delimiter: '', sheet_name: '', header: 'no', column_names: 'CUST_ID, COL_2' })
  })
})
