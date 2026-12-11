import { CheckCircle2 } from 'lucide-react'
import { useRun } from '../RunWorkspace.jsx'
import { FLOW, flowFor, stepState } from './flow.js'

export { FLOW, stepState }

/** Heading of a step page: what this step is for, whether it is done, and the step's own actions (e.g. Approve).
 *  Moving between steps (Run hub, Back, Next) is in the run bar above every page. */
export default function StepNav({ step, children }) {
  const { run } = useRun()
  const cur = flowFor(run).find(s => s.key === step)
  const st = stepState(run)[step]
  return (
    <div className="stepnav">
      <div className="row gap-s grow">
        <span className="stepno">{cur.n}</span>
        <b>{cur.title}</b>
        {st.done && <span className="row gap-s small" style={{ color: 'var(--pass)' }}><CheckCircle2 size={15} />Done</span>}
      </div>
      {children}
    </div>
  )
}
