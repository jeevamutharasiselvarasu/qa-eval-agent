import QAReport from './QAReport.jsx'
import StepNav from './StepNav.jsx'

/** Last step: the QA report of the run (summary, conclusion, files to download, comparison and traceability). */
export default function Report() {
  return (
    <div className="col">
      <StepNav step="report" />
      <QAReport />
    </div>
  )
}
