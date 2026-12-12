import { useEffect, useState } from 'react'
import { Cpu, Sparkles, PlugZap, Save, CheckCircle2, XCircle } from 'lucide-react'
import { api } from '../api.js'
import { Alert, Badge, Btn, Card, Loading, fmtDate, useAction, useLoad } from './ui.jsx'

/** What each feature uses in each mode (shown so people can see exactly where AI is used). */
const FEATURES = [
  ['Rules from the Jira ticket and attachments', 'Rule parser + Python rule classifier', 'Rule parser + AI suggestions (Python models if the AI fails)'],
  ['First SQL version from the requirements', 'SQL compiler', 'SQL compiler (never AI)'],
  ['Changing the SQL from a written instruction', 'Not available: use the Visual builder or edit the code', 'AI'],
  ['Explain the SQL', 'Python SQL explainer', 'AI (Python explainer if the AI fails)'],
  ['Fix the SQL', 'Python SQL fixer (names, grouping, brackets)', 'AI (Python fixer if the AI fails)'],
  ['Failure analysis', 'Python value patterns + verified root cause', 'AI + Python value patterns + verified root cause'],
  ['Column suggestions, test cases, pass / fail, defects, dev code check', 'Python, rules and checks', 'Python, rules and checks (never AI)'],
]

/** Settings: with or without AI, and the AI provider. */
export default function AiSettings({ isAdmin, onSaved }) {
  const [cfg, reload] = useLoad(() => api.get('/settings/ai'), [])
  const [f, setF] = useState(null)
  const [test, setTest] = useState(null)
  const [busy, act] = useAction()
  useEffect(() => {
    if (cfg && !f) setF({ mode: cfg.mode, base_url: cfg.base_url || '', model: cfg.model || '', api_key: '', allow_data_samples: !!cfg.allow_data_samples })
  }, [cfg]) // eslint-disable-line react-hooks/exhaustive-deps
  if (!cfg || !f) return <Card title="AI"><Loading rows={3} /></Card>

  const set = (k) => (e) => { setF({ ...f, [k]: e.target.type === 'checkbox' ? e.target.checked : e.target.value }); setTest(null) }
  const body = () => ({ ...f, api_key: f.api_key || null })
  const save = () => act('save', async () => {
    await api.put('/settings/ai', body()); setF({ ...f, api_key: '' }); reload(); onSaved && onSaved()
  }, f.mode === 'with_ai' ? 'AI is on' : 'AI is off: the Python models are used')
  const doTest = () => act('test', async () => setTest(await api.post('/settings/ai/test', body())))
  const withAi = f.mode === 'with_ai'
  const changed = f.mode !== cfg.mode || f.base_url !== (cfg.base_url || '') || f.model !== (cfg.model || '') || !!f.api_key || f.allow_data_samples !== !!cfg.allow_data_samples

  return (
    <Card title="AI" sub={cfg.source === 'settings' ? `Saved by ${cfg.updated_by} · ${fmtDate(cfg.updated_at)}` : 'Currently from the .env file / defaults'}
      actions={<Badge s={cfg.mode === 'with_ai' ? 'AI_INFERRED' : 'MODEL_INFERRED'}>{cfg.mode === 'with_ai' ? `With AI · ${cfg.model}` : 'Without AI · Python models'}</Badge>}>
      {!isAdmin && <div className="mb"><Alert kind="info">Only an admin can change this setting.</Alert></div>}
      <div className="ai-modes" role="radiogroup" aria-label="AI mode">
        {[['without_ai', Cpu, 'Without AI', 'Python models on this machine. Nothing is sent outside. Same input, same answer.'],
          ['with_ai', Sparkles, 'With AI', 'An AI model helps with ticket text, written changes, explanations and analysis. The Python models stay as the fallback.']].map(([k, Icon, t, d]) => (
          <button key={k} type="button" role="radio" aria-checked={f.mode === k} disabled={!isAdmin}
            className={`ai-mode ${f.mode === k ? 'on' : ''}`} onClick={() => { setF({ ...f, mode: k }); setTest(null) }}>
            <span className="row gap-s"><Icon size={16} aria-hidden="true" /><b>{t}</b>{cfg.mode === k && <Badge s="CURRENT">current</Badge>}</span>
            <span className="small muted">{d}</span>
          </button>))}
      </div>

      {withAi && <div className="col mt">
        <div className="grid g3">
          <label className="field">API address<input value={f.base_url} onChange={set('base_url')} disabled={!isAdmin} placeholder="https://api.openai.com/v1" /></label>
          <label className="field">Model<input value={f.model} onChange={set('model')} disabled={!isAdmin} placeholder="gpt-4o-mini" /></label>
          <label className="field">API key<input type="password" value={f.api_key} onChange={set('api_key')} disabled={!isAdmin} autoComplete="off"
            placeholder={cfg.key_set ? 'Saved · type a new one to replace it' : 'Paste the key'} /></label>
        </div>
        <label className="row gap-s small"><input type="checkbox" checked={f.allow_data_samples} onChange={set('allow_data_samples')} disabled={!isAdmin} />
          Send sample record values to the AI for failure analysis</label>
        {f.allow_data_samples && <Alert kind="warn">Record values can contain client data. Turn this on only for a provider your IT team approved for client data.</Alert>}
        <div className="tiny muted">Any OpenAI-compatible endpoint: OpenAI, Azure OpenAI (<span className="mono">https://&lt;name&gt;.openai.azure.com/openai/v1</span>) or a model server on this
          machine (<span className="mono">http://localhost:11434/v1</span>). Use only a provider approved by IT. The key is encrypted and never sent back to the browser.</div>
      </div>}

      {isAdmin && <div className="row wrap gap-s mt">
        {withAi && <Btn icon={PlugZap} busy={busy === 'test'} onClick={doTest} disabled={!f.api_key && !cfg.key_set}>Test connection</Btn>}
        <Btn className="primary" icon={Save} busy={busy === 'save'} onClick={save} disabled={!changed || (withAi && !f.api_key && !cfg.key_set)}>Save</Btn>
        {test && (test.ok
          ? <span className="row gap-s small" style={{ color: 'var(--pass)' }}><CheckCircle2 size={15} />Connected to {test.model}</span>
          : <span className="row gap-s small" style={{ color: 'var(--fail)' }}><XCircle size={15} />{test.message} {test.hint}</span>)}
      </div>}

      <div className="tw mt"><table className="t">
        <thead><tr><th>Feature</th><th>Without AI</th><th>With AI</th></tr></thead>
        <tbody>{FEATURES.map(([what, off, on]) => <tr key={what}><td>{what}</td><td className="small">{off}</td><td className="small">{on}</td></tr>)}</tbody>
      </table></div>
    </Card>
  )
}
