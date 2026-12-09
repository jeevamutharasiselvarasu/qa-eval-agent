import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { api } from '../api.js'
import DataContract from './DataContract.jsx'

vi.mock('../api.js', () => ({ api: { get: vi.fn(), upload: vi.fn(), del: vi.fn(), download: vi.fn() } }))

const VIEW = {
  target_file: 'target.csv',
  contract: {
    file: 'contract.sql', table: 'CUSTOMER_DIM', columns: [
      { name: 'CUST_ID', type: 'TEXT', length: 10, declared: 'VARCHAR(10)', declared_as: 'TEXT(10)', nullable: false, primary_key: true, in_target: true, target_type: 'VARCHAR' },
      { name: 'AMT', type: 'DECIMAL', precision: 9, scale: 2, declared: 'DECIMAL(9,2)', declared_as: 'DECIMAL(9,2)', nullable: true, primary_key: false, in_target: false },
    ],
  },
}

describe('Target data contract', () => {
  it('uploads a contract and shows its columns, flagging the ones the target lacks', async () => {
    api.get.mockResolvedValueOnce({ contract: null }).mockResolvedValue(VIEW)
    api.upload.mockResolvedValue(VIEW)
    const onChange = vi.fn()
    render(<DataContract runId="RUN-1" onChange={onChange} />)
    expect(await screen.findByText(/Upload the agreed target structure/)).toBeInTheDocument()
    const f = new File(['CREATE TABLE t (a INT)'], 'contract.sql')
    await act(async () => fireEvent.change(screen.getByLabelText('Contract file'), { target: { files: [f] } }))
    expect(api.upload).toHaveBeenCalledWith('/runs/RUN-1/contract', expect.any(FormData))
    expect(onChange).toHaveBeenCalled()
    expect(await screen.findByText('CUST_ID')).toBeInTheDocument()
    expect(screen.getByText(/From contract.sql \(table CUSTOMER_DIM\): 2 columns/)).toBeInTheDocument()
    expect(screen.getByText(/1 contract column\(s\) are not in the target file target.csv: AMT/)).toBeInTheDocument()
    expect(screen.getByText('missing')).toBeInTheDocument()
  })

  it('shows the reason when a contract is refused, and can be removed', async () => {
    api.get.mockResolvedValue(VIEW)
    api.upload.mockRejectedValue(new Error("unknown data type 'FOO'"))
    api.del.mockResolvedValue({ contract: null })
    render(<DataContract runId="RUN-1" />)
    await screen.findByText('CUST_ID')
    await act(async () => fireEvent.change(screen.getByLabelText('Contract file'), { target: { files: [new File(['x'], 'c.csv')] } }))
    expect(screen.getByText("unknown data type 'FOO'")).toBeInTheDocument()
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Remove' })))
    expect(api.del).toHaveBeenCalledWith('/runs/RUN-1/contract')
  })

  it('a viewer sees the contract but cannot change it', async () => {
    api.get.mockResolvedValue(VIEW)
    render(<DataContract runId="RUN-1" canEdit={false} />)
    await screen.findByText('CUST_ID')
    expect(screen.queryByRole('button', { name: 'Replace contract' })).toBeNull()
  })
})
