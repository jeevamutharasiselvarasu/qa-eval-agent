/** The straight flow of a run, per validation mode. Each step is done when its condition holds. */
export const FLOWS = {
  JIRA: [
    { key: 'requirements', n: 1, label: 'Requirements', title: 'Complete the requirements' },
    { key: 'studio', n: 2, label: 'SQL', title: 'Review and approve the SQL' },
    { key: 'tests', n: 3, label: 'Test cases', title: 'Choose, approve and run the test cases' },
    { key: 'results', n: 4, label: 'Results', title: 'Review the results' },
    { key: 'report', n: 5, label: 'Report', title: 'Generate and download the QA report' },
  ],
  STANDALONE: [
    { key: 'configure', n: 1, label: 'Configure', title: 'Configure the validation' },
    { key: 'tests', n: 2, label: 'Test cases', title: 'Choose and run the test cases' },
    { key: 'results', n: 3, label: 'Results', title: 'Review the results' },
    { key: 'report', n: 4, label: 'Report', title: 'Generate and download the QA report' },
  ],
}
/** Kept for existing imports: the Jira-driven flow. */
export const FLOW = FLOWS.JIRA

export const isStandalone = (run) => run?.mode === 'STANDALONE'
export const flowFor = (run) => FLOWS[isStandalone(run) ? 'STANDALONE' : 'JIRA']

export function stepState(run) {
  const tests = { done: run.counts.executions > 0, todo: 'Run the selected test cases to continue' }
  const ex = run.last_execution
  const finished = !!ex && !['QUEUED', 'RUNNING'].includes(ex.status)
  const results = { done: finished || run.counts.reports > 0, todo: ex ? 'Wait for the run to finish' : 'Run the test cases first' }
  const report = { done: run.counts.reports > 0, todo: '' }
  if (isStandalone(run)) {
    const st = run.standalone || {}
    return {
      configure: { done: !!st.configured && !!st.built && !st.stale && !(st.config_problems || []).length,
        todo: !st.configured ? 'Save the validation configuration to continue' : (st.blockers || [])[0] || 'Save the configuration again' },
      tests, results, report,
    }
  }
  const sqlApproved = run.approvals?.TRANSFORMATION?.status === 'APPROVED'
  return {
    requirements: { done: !!run.requirements_ready && !!run.transformation_version,
      todo: run.counts.open_items ? `${run.counts.open_items} item(s) still need your input` : 'Waiting for the SQL to be generated' },
    studio: { done: sqlApproved, todo: 'Approve the SQL to continue' },
    tests, results, report,
  }
}
