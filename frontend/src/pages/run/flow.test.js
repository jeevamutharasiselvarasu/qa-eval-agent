import { describe, expect, it } from 'vitest'
import { FLOW, FLOWS, flowFor, stepState } from './flow.js'
import { baseRun } from '../../test/render.jsx'

describe('straight flow', () => {
  it('has four numbered steps in order', () => {
    expect(FLOW.map(s => `${s.n}:${s.key}`)).toEqual(['1:requirements', '2:studio', '3:tests', '4:results'])
  })

  it('a step is done only when its condition holds', () => {
    const open = stepState(baseRun({ requirements_ready: false, transformation_version: null, approvals: { TRANSFORMATION: { status: 'PENDING' } },
      counts: { open_items: 2, executions: 0, reports: 0 } }))
    expect(Object.values(open).map(s => s.done)).toEqual([false, false, false, false])
    expect(open.requirements.todo).toBe('2 item(s) still need your input')
    expect(open.studio.todo).toBe('Approve the SQL to continue')

    const done = stepState(baseRun({ counts: { open_items: 0, executions: 1, reports: 1 } }))
    expect(Object.values(done).map(s => s.done)).toEqual([true, true, true, true])
  })

  it('requirements are not done until the SQL exists', () => {
    expect(stepState(baseRun({ transformation_version: null })).requirements.done).toBe(false)
  })

  it('a standalone run has its own three steps and no Jira steps', () => {
    const run = baseRun({ mode: 'STANDALONE', jira_key: '', standalone: { configured: false, built: false, blockers: ['Save the validation configuration (step 1)'] } })
    expect(flowFor(run).map(s => `${s.n}:${s.key}`)).toEqual(['1:configure', '2:tests', '3:results'])
    expect(flowFor(baseRun())).toBe(FLOWS.JIRA)
    const st = stepState(run)
    expect(st.configure).toEqual({ done: false, todo: 'Save the validation configuration to continue' })
    expect(st.requirements).toBeUndefined()
    const ready = stepState({ ...run, standalone: { configured: true, built: true, stale: false, config_problems: [] } })
    expect(ready.configure.done).toBe(true)
    const stale = stepState({ ...run, standalone: { configured: true, built: true, stale: true, blockers: ['Files changed: rebuild it'] } })
    expect(stale.configure).toEqual({ done: false, todo: 'Files changed: rebuild it' })
  })
})
