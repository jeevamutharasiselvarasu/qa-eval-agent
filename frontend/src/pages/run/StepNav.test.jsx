import { screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import StepNav from './StepNav.jsx'
import { baseRun, renderRunPage } from '../../test/render.jsx'

describe('StepNav (step heading)', () => {
  it('shows the step title and whether it is done', () => {
    renderRunPage(<StepNav step="studio" />, { path: 'studio' })
    expect(screen.getByText('Review and approve the SQL')).toBeInTheDocument()
    expect(screen.getByText('Done')).toBeInTheDocument()
  })

  it('no Done mark while the step is open', () => {
    renderRunPage(<StepNav step="studio" />, { run: baseRun({ approvals: { TRANSFORMATION: { status: 'PENDING' } } }), path: 'studio' })
    expect(screen.queryByText('Done')).not.toBeInTheDocument()
  })

  it('renders extra actions such as the approve button', () => {
    renderRunPage(<StepNav step="studio"><button>Approve SQL v1</button></StepNav>, { path: 'studio' })
    expect(screen.getByRole('button', { name: 'Approve SQL v1' })).toBeInTheDocument()
  })
})
