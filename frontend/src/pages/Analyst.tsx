import React, { useCallback, useEffect, useState } from 'react';
import { toast } from 'sonner';
import { BellRing, Bot, Check, FileSpreadsheet, ChevronDown, ChevronUp, Clock, Loader2, Send, ShieldCheck, ThumbsDown, ThumbsUp } from 'lucide-react';
import {
  AnalystAnswer,
  AnalystJob,
  AnalystMemoryItem,
  addDefinition,
  askAnalyst,
  getCatalog,
  getJob,
  getJobs,
  getMemory,
  sendFeedback,
  startJob,
  verifyRun,
  RunVerification,
  AnalystAlert,
  AnalystMonitor,
  AnalystReport,
  csvUrl,
  getAlerts,
  getMonitors,
  getReports,
  sendToSpreadsheet,
} from '../lib/analyst';

const EXAMPLES = [
  'Which department has the highest total approved spend in USD?',
  'How many expenses are there in each status?',
  'Plot total approved USD spend by category as a bar chart.',
  'How many slow approvals did Finance have?',
];

const card = 'rounded-xl border border-gray-200 bg-white p-5 shadow-sm dark:border-gray-800 dark:bg-gray-900';
const muted = 'text-sm text-gray-500 dark:text-gray-400';

/** Model prose with light formatting. Tables are dropped because the result table is rendered separately. */
function AnswerText({ text }: { text: string }) {
  const prose = text
    .split('\n')
    .filter((line) => !/^\s*\|/.test(line))
    .map((line) => line.replace(/^#+\s*/, ''))
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
  return (
    <p className="whitespace-pre-wrap text-gray-900 dark:text-gray-100">
      {prose.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, i) =>
        part.startsWith('**') && part.endsWith('**') ? (
          <strong key={i}>{part.slice(2, -2)}</strong>
        ) : part.startsWith('`') && part.endsWith('`') ? (
          <code key={i} className="rounded bg-gray-100 px-1 text-sm dark:bg-gray-800">{part.slice(1, -1)}</code>
        ) : (
          <React.Fragment key={i}>{part}</React.Fragment>
        ),
      )}
    </p>
  );
}

function ResultTable({ columns, rows }: { columns: string[]; rows: unknown[][] }) {
  const shown = rows.slice(0, 20);
  return (
    <div className="overflow-x-auto rounded-lg border border-gray-200 dark:border-gray-800">
      <table className="min-w-full text-sm">
        <thead className="bg-gray-50 dark:bg-gray-800/60">
          <tr>
            {columns.map((c) => (
              <th key={c} className="px-3 py-2 text-left font-medium text-gray-600 dark:text-gray-300">{c}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {shown.map((row, i) => (
            <tr key={i} className="border-t border-gray-100 dark:border-gray-800">
              {row.map((cell, j) => (
                <td key={j} className="px-3 py-1.5 tabular-nums text-gray-800 dark:text-gray-200">
                  {typeof cell === 'number' ? cell.toLocaleString(undefined, { maximumFractionDigits: 2 }) : String(cell ?? '')}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {rows.length > shown.length && <p className={`${muted} px-3 py-2`}>Showing {shown.length} of {rows.length} rows.</p>}
    </div>
  );
}

function AnswerCard({ answer, onMemoryChanged, onSheetSaved }: { answer: AnalystAnswer; onMemoryChanged: () => void; onSheetSaved: () => void }) {
  const [showDetails, setShowDetails] = useState(false);
  const [correcting, setCorrecting] = useState(false);
  const [correction, setCorrection] = useState('');
  const [sent, setSent] = useState<string | null>(null);
  const [verification, setVerification] = useState<RunVerification | null>(null);

  const verify = async () => {
    try {
      setVerification(await verifyRun(answer.run_id));
    } catch (e) {
      toast.error((e as Error).message);
    }
  };

  const feedback = async (verdict: 'correct' | 'incorrect') => {
    try {
      await sendFeedback(answer.run_id, verdict, verdict === 'incorrect' ? correction : undefined);
      setSent(verdict === 'correct' ? 'Saved as a verified query.' : 'Correction saved to memory.');
      setCorrecting(false);
      onMemoryChanged();
    } catch (e) {
      toast.error((e as Error).message);
    }
  };

  return (
    <div className={`${card} space-y-4`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className={`rounded-full px-2 py-0.5 text-xs font-medium ${answer.status === 'COMPLETED' ? 'bg-green-100 text-green-800 dark:bg-green-900/30 dark:text-green-300' : 'bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-300'}`}>
          {answer.status === 'COMPLETED' ? 'Answered from data' : 'No data-backed answer'}
        </span>
        <span className={muted}>{(answer.latency_ms / 1000).toFixed(1)} s · {answer.steps.length} tool calls · scope {answer.scope}</span>
        {answer.memory_used.length > 0 && <span className={muted}>· used {answer.memory_used.length} memory notes</span>}
      </div>
      <AnswerText text={answer.answer} />
      {answer.chart_png_base64 && (
        <img alt="Chart produced in the sandbox" className="max-h-96 rounded-lg border border-gray-200 dark:border-gray-800" src={`data:image/png;base64,${answer.chart_png_base64}`} />
      )}
      {answer.rows.length > 0 && <ResultTable columns={answer.columns} rows={answer.rows} />}
      <button className="flex items-center gap-1 text-sm text-blue-600 dark:text-blue-400" onClick={() => setShowDetails(!showDetails)}>
        {showDetails ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />} SQL and audit trail
      </button>
      {showDetails && (
        <div className="space-y-3">
          {answer.sql && <pre className="overflow-x-auto rounded-lg bg-gray-950 p-3 text-xs text-gray-100">{answer.sql}</pre>}
          <ol className="space-y-1 text-sm">
            {answer.steps.map((s) => (
              <li key={s.index} className="flex items-center gap-2">
                <span className={`h-2 w-2 rounded-full ${s.outcome === 'ok' ? 'bg-green-500' : s.outcome === 'rejected' ? 'bg-red-500' : 'bg-amber-500'}`} />
                <code>{s.tool}</code> <span className={muted}>{s.outcome} · {s.duration_ms} ms {s.detail ? `· ${s.detail}` : ''}</span>
                {s.step_hash && <code className={`${muted} ml-auto`} title={s.step_hash}>#{s.step_hash.slice(0, 10)}</code>}
              </li>
            ))}
          </ol>
          <p className={`${muted} flex items-center gap-1`}><ShieldCheck className="h-4 w-4" /> Run hash <code className="break-all">{answer.run_hash}</code></p>
          <div className="flex items-center gap-3">
            <button className="rounded-lg border border-gray-300 px-3 py-1.5 text-sm hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800" onClick={verify}>Verify audit trail</button>
            {verification && (
              <span className={`text-sm ${verification.valid ? 'text-green-700 dark:text-green-400' : 'text-red-700 dark:text-red-400'}`}>
                {verification.valid
                  ? `Intact: ${verification.steps_checked} chained step ${verification.steps_checked === 1 ? 'hash' : 'hashes'} and the run hash match.`
                  : `Tampered: ${verification.first_invalid_step ? `step ${verification.first_invalid_step}` : 'run record'} does not match its hash.`}
              </span>
            )}
          </div>
        </div>
      )}
      {sent ? (
        <p className="flex items-center gap-1 text-sm text-green-700 dark:text-green-400"><Check className="h-4 w-4" /> {sent}</p>
      ) : (
        <div className="space-y-2">
          <div className="flex items-center gap-2">
            <span className={muted}>Was this right?</span>
            <button className="rounded-lg border border-gray-300 p-2 hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800" disabled={!answer.sql} onClick={() => feedback('correct')} title="Yes: remember this query"><ThumbsUp className="h-4 w-4" /></button>
            <button className="rounded-lg border border-gray-300 p-2 hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800" onClick={() => setCorrecting(!correcting)} title="No: teach the analyst"><ThumbsDown className="h-4 w-4" /></button>
          </div>
          {correcting && (
            <div className="flex gap-2">
              <input className="flex-1 rounded-lg border border-gray-300 bg-transparent px-3 py-2 text-sm dark:border-gray-700" placeholder='What should it have done? e.g. "Spend means approved claims only."' value={correction} onChange={(e) => setCorrection(e.target.value)} />
              <button className="rounded-lg bg-blue-600 px-3 py-2 text-sm text-white disabled:opacity-50" disabled={correction.trim().length < 3} onClick={() => feedback('incorrect')}>Teach</button>
            </div>
          )}
        </div>
      )}
      {answer.sql && <SpreadsheetControls answer={answer} onSaved={onSheetSaved} />}
    </div>
  );
}

function SpreadsheetControls({ answer, onSaved }: { answer: AnalystAnswer; onSaved: () => void }) {
  const [sheet, setSheet] = useState('');
  const [keep, setKeep] = useState(true);
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState<string | null>(null);

  const send = async () => {
    setBusy(true);
    try {
      const result = await sendToSpreadsheet(answer.run_id, sheet, keep, answer.scope);
      onSaved();
      setDone(`n8n wrote ${result.receipt.rows} rows to ${result.receipt.file ?? result.receipt.sheet}${keep ? '; it will keep this sheet updated.' : '.'}`);
    } catch (e) {
      toast.error((e as Error).message);
    }
    setBusy(false);
  };

  return (
    <div className="flex flex-wrap items-center gap-2 border-t border-gray-100 pt-3 dark:border-gray-800">
      <FileSpreadsheet className="h-4 w-4 text-gray-500" />
      <input className="w-56 rounded-lg border border-gray-300 bg-transparent px-2 py-1.5 text-sm dark:border-gray-700" placeholder="Sheet name, e.g. spend_by_department" value={sheet} onChange={(e) => setSheet(e.target.value)} />
      <label className="flex items-center gap-1 text-sm text-gray-600 dark:text-gray-300">
        <input type="checkbox" checked={keep} onChange={(e) => setKeep(e.target.checked)} /> Keep updated
      </label>
      <button className="rounded-lg border border-gray-300 px-3 py-1.5 text-sm disabled:opacity-50 dark:border-gray-700" disabled={busy || sheet.trim().length < 1} onClick={send}>Send to spreadsheet</button>
      <a className="text-sm text-blue-600 dark:text-blue-400" href={csvUrl(answer.run_id)}>Download CSV</a>
      {done && <span className="text-sm text-green-700 dark:text-green-400">{done}</span>}
    </div>
  );
}

function MonitorsPanel() {
  const [monitors, setMonitors] = useState<AnalystMonitor[]>([]);
  const [alerts, setAlerts] = useState<AnalystAlert[]>([]);
  const [reports, setReports] = useState<AnalystReport[]>([]);

  useEffect(() => {
    getMonitors().then(setMonitors).catch(() => undefined);
    getAlerts().then(setAlerts).catch(() => undefined);
    getReports().then(setReports).catch(() => undefined);
  }, []);

  return (
    <div className={card}>
      <h2 className="mb-1 flex items-center gap-2 font-medium text-gray-900 dark:text-gray-100"><BellRing className="h-4 w-4" /> Monitors and spreadsheets</h2>
      <p className={`${muted} mb-3`}>An n8n schedule runs these checks every 15 minutes (guarded SQL against a threshold, no model) and rewrites every kept spreadsheet in exports/analyst.</p>
      <ul className="mb-3 space-y-1 text-sm">
        {monitors.map((m) => (
          <li key={m.monitor_id} className="flex items-center justify-between gap-3">
            <span className="text-gray-800 dark:text-gray-200">{m.name}</span>
            <span className={m.last_status === 'ALERT' ? 'font-medium text-red-700 dark:text-red-400' : muted}>
              {m.last_status ?? 'not run yet'}{m.last_value !== null ? ` · ${m.last_value}` : ''}
            </span>
          </li>
        ))}
      </ul>
      {alerts.length > 0 && (
        <div className="mb-3 space-y-1 text-sm">
          {alerts.slice(0, 5).map((a) => <p key={a.alert_id} className="text-red-700 dark:text-red-400">{a.message}</p>)}
        </div>
      )}
      <p className={muted}>Kept spreadsheets: {reports.length ? reports.map((r) => `${r.sheet}.xlsx`).join(', ') : 'none yet'}</p>
    </div>
  );
}

export default function Analyst() {
  const [scopes, setScopes] = useState<string[]>(['all']);
  const [scope, setScope] = useState('all');
  const [question, setQuestion] = useState('');
  const [background, setBackground] = useState(false);
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState<AnalystAnswer | null>(null);
  const [jobs, setJobs] = useState<AnalystJob[]>([]);
  const [memory, setMemory] = useState<AnalystMemoryItem[]>([]);
  const [definition, setDefinition] = useState('');
  const [openJob, setOpenJob] = useState<AnalystJob | null>(null);
  const [panelKey, setPanelKey] = useState(0);

  const refreshMemory = useCallback(() => { getMemory().then(setMemory).catch(() => undefined); }, []);
  const refreshJobs = useCallback(() => { getJobs().then(setJobs).catch(() => undefined); }, []);

  useEffect(() => {
    getCatalog().then((c) => setScopes(c.scopes)).catch(() => undefined);
    refreshMemory();
    refreshJobs();
  }, [refreshMemory, refreshJobs]);

  useEffect(() => {
    if (!jobs.some((j) => j.status === 'PENDING' || j.status === 'RUNNING')) return;
    const timer = setInterval(refreshJobs, 2000);
    return () => clearInterval(timer);
  }, [jobs, refreshJobs]);

  const submit = async () => {
    if (question.trim().length < 3) return;
    setBusy(true);
    try {
      if (background) {
        await startJob(question, scope);
        toast.success('Handed off. Come back for the result.');
        refreshJobs();
      } else {
        setAnswer(null);
        setAnswer(await askAnalyst(question, scope));
        refreshMemory(); // use counts change when memory was recalled
      }
    } catch (e) {
      toast.error((e as Error).message);
    }
    setBusy(false);
  };

  const viewJob = async (job: AnalystJob) => {
    try { setOpenJob(await getJob(job.job_id)); } catch (e) { toast.error((e as Error).message); }
  };

  const saveDefinition = async () => {
    try { await addDefinition(definition); setDefinition(''); refreshMemory(); } catch (e) { toast.error((e as Error).message); }
  };

  return (
    <div className="mx-auto max-w-4xl space-y-6">
      <div>
        <h1 className="flex items-center gap-2 text-2xl font-semibold text-gray-900 dark:text-gray-100"><Bot className="h-6 w-6" /> Analyst</h1>
        <p className={muted}>Ask questions about expense data. The agent writes read-only SQL against scoped views, can chart results in an isolated sandbox, and remembers corrections.</p>
      </div>

      <div className={`${card} space-y-3`}>
        <div className="flex flex-wrap items-center gap-3">
          <label className="text-sm text-gray-600 dark:text-gray-300" htmlFor="scope">Data scope</label>
          <select id="scope" value={scope} onChange={(e) => setScope(e.target.value)} className="rounded-lg border border-gray-300 bg-transparent px-2 py-1.5 text-sm dark:border-gray-700">
            {scopes.map((s) => <option key={s} value={s}>{s === 'all' ? 'All departments (finance)' : s}</option>)}
          </select>
          <span className={muted}>Set by the server from your identity, never by the model.</span>
        </div>
        <textarea className="w-full rounded-lg border border-gray-300 bg-transparent p-3 text-sm dark:border-gray-700" rows={2} maxLength={500} placeholder="Ask a question about the expense data…" value={question} onChange={(e) => setQuestion(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) submit(); }} />
        <div className="flex flex-wrap gap-2">
          {EXAMPLES.map((example) => (
            <button key={example} className="rounded-full border border-gray-300 px-3 py-1 text-xs hover:bg-gray-50 dark:border-gray-700 dark:hover:bg-gray-800" onClick={() => setQuestion(example)}>{example}</button>
          ))}
        </div>
        <div className="flex items-center justify-between">
          <label className="flex items-center gap-2 text-sm text-gray-600 dark:text-gray-300">
            <input type="checkbox" checked={background} onChange={(e) => setBackground(e.target.checked)} /> Run in background and come back later
          </label>
          <button className="flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-50" disabled={busy || question.trim().length < 3} onClick={submit}>
            {busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Send className="h-4 w-4" />} {background ? 'Hand off' : 'Ask'}
          </button>
        </div>
      </div>

      {answer && <AnswerCard answer={answer} onMemoryChanged={refreshMemory} onSheetSaved={() => setPanelKey((k) => k + 1)} />}

      {jobs.length > 0 && (
        <div className={card}>
          <h2 className="mb-3 flex items-center gap-2 font-medium text-gray-900 dark:text-gray-100"><Clock className="h-4 w-4" /> Background jobs</h2>
          <ul className="space-y-2 text-sm">
            {jobs.slice(0, 8).map((job) => (
              <li key={job.job_id} className="flex items-center justify-between gap-3">
                <span className="truncate text-gray-800 dark:text-gray-200">{job.question}</span>
                <span className="flex items-center gap-3">
                  <span className={muted}>{job.status}</span>
                  {job.status === 'COMPLETED' && <button className="text-blue-600 dark:text-blue-400" onClick={() => viewJob(job)}>View result</button>}
                </span>
              </li>
            ))}
          </ul>
          {openJob?.run && (
            <div className="mt-3 rounded-lg bg-gray-50 p-3 text-sm dark:bg-gray-800/60">
              <AnswerText text={openJob.run.answer} />
              {openJob.run.sql && <pre className="mt-2 overflow-x-auto rounded bg-gray-950 p-2 text-xs text-gray-100">{openJob.run.sql}</pre>}
            </div>
          )}
        </div>
      )}

      <MonitorsPanel key={panelKey} />

      <div className={card}>
        <h2 className="mb-1 font-medium text-gray-900 dark:text-gray-100">Team memory</h2>
        <p className={`${muted} mb-3`}>Definitions and corrections the analyst follows. Thumbs-up and corrections above add to this list.</p>
        <div className="mb-3 flex gap-2">
          <input className="flex-1 rounded-lg border border-gray-300 bg-transparent px-3 py-2 text-sm dark:border-gray-700" placeholder='Add a business definition, e.g. "A late submission is more than 30 days after the spend."' value={definition} onChange={(e) => setDefinition(e.target.value)} />
          <button className="rounded-lg border border-gray-300 px-3 py-2 text-sm disabled:opacity-50 dark:border-gray-700" disabled={definition.trim().length < 3} onClick={saveDefinition}>Add</button>
        </div>
        <ul className="space-y-2 text-sm">
          {memory.slice(0, 10).map((m) => (
            <li key={m.memory_id} className="rounded-lg bg-gray-50 p-2 dark:bg-gray-800/60">
              <span className="mr-2 rounded bg-gray-200 px-1.5 py-0.5 text-xs dark:bg-gray-700">{m.kind.replace('_', ' ')}</span>
              <span className="text-gray-800 dark:text-gray-200">{m.kind === 'verified_query' ? m.question : m.text}</span>
              <span className={`${muted} ml-2`}>used {m.use_count}×</span>
            </li>
          ))}
          {memory.length === 0 && <li className={muted}>No memory yet.</li>}
        </ul>
      </div>
    </div>
  );
}
