import { XtbReason, xtbDecision } from './XtbFollowup';
import { EscalationReason, decisionLabel, runsCorrelatedMethod } from './Escalation';
import { ReferenceReason, referenceLabels } from './MaceReference';
import { StoichiometryQueue, stoichiometryLabels } from './Stoichiometry';
import { solventLabel } from './Solution';
import { ensembleName } from './Dynamics';
import { refinementName } from './Refinement';
import { thermalConditionLabel } from './Thermochemistry';
import { RateComparison } from './RateComparison';
import { GridComparison } from './GridComparison';
import { BarrierComparison } from './BarrierComparison';
import { useCallback, useEffect, useRef, useState } from 'react';
import { invoke, isTauri } from '@tauri-apps/api/core';
import { listen } from '@tauri-apps/api/event';
import { messages, errorMessage, type Locale } from './i18n';
import { conditionLabel } from './CalculationControls';
import type { QueueItem, QueueProjection } from './useQueue';

type RecordStatus = 'queued' | 'running' | 'cancelling' | 'succeeded' | 'cancelled' | 'failed' | 'timed_out' | 'interrupted' | 'corrupt';
type JobRecord = QueueItem & {
  status: RecordStatus;
  resumable?: boolean;
  createdAt: number;
  error: string | null;
  energyHartree: number | null;
  retryOf: string | null;
  legacy: boolean;
};
type JobPage = { items: JobRecord[]; nextCursor: number | null };
function statusLabel(job: JobRecord, locale: Locale) {
  const t = messages[locale];
  if (job.status !== 'succeeded') return t[job.status];
  if (job.mace) return t.inferenceComplete;
  if ((job.xtbFollowup && job.xtbFollowup.decision !== 'dft') ||
      (job.escalation && !runsCorrelatedMethod(job.escalation))) return t.decisionComplete;
  return t.succeeded;
}

const restoreIcon = 'M4 10a8 8 0 1 1 0 5M4 4v6h6';
const stopIcon = 'M5 5h14v14H5Z';
const resumeIcon = 'M3 5v14m5-15 12 8-12 8Z';
const retryIcon = 'm8 4 12 8-12 8Z';
function Glyph({ path }: { path: string }) { return <svg aria-hidden="true" viewBox="0 0 24 24"><path d={path} /></svg>; }

export function JobHistory({ locale, busy, queueState, onAction }: { locale: Locale; busy: boolean; queueState: QueueProjection; onAction: (name: string, args: Record<string, unknown>) => Promise<boolean> }) {
  const t = messages[locale];
  const native = isTauri();
  const [page, setPage] = useState<JobPage>({ items: [], nextCursor: null });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [candidates, setCandidates] = useState<string[]>([]);
  const reference = referenceLabels[locale];
  const [rates, setRates] = useState<string[]>([]);
  const [grids, setGrids] = useState<string[]>([]);
  const [barriers, setBarriers] = useState<string[]>([]);
  const [selectingExport, setSelectingExport] = useState(false);
  const [exportIds, setExportIds] = useState<string[]>([]);
  const [exportState, setExportState] = useState<'idle' | 'saving' | 'saved'>('idle');
  const [exportError, setExportError] = useState<string | null>(null);
  const [acting, setActing] = useState(false);
  const { queue, loading: queueLoading, refresh: refreshQueue } = queueState;
  const generation = useRef(0);
  const mounted = useRef(false);
  const refresh = useCallback(async (before: number | null = null) => {
    if (!native) return;
    const request = ++generation.current;
    setLoading(true);
    try {
      const next = await invoke<JobPage>('list_jobs', { before });
      if (!mounted.current || generation.current !== request) return;
      setPage(previous => ({ items: before === null ? next.items : [...previous.items, ...next.items], nextCursor: next.nextCursor }));
      setError(null);
    } catch (cause) { if (mounted.current && generation.current === request) setError(String(cause)); }
    finally { if (mounted.current && generation.current === request) setLoading(false); }
  }, [native]);
  useEffect(() => {
    mounted.current = true;
    let disposed = false;
    let stop: (() => void) | undefined;
    if (native) void listen('job-history-changed', () => { if (!disposed) { void refresh(); } }).then(unlisten => {
      if (disposed) unlisten(); else { stop = unlisten; void refresh(); }
    }).catch(cause => { if (!disposed) setError(String(cause)); });
    return () => { disposed = true; mounted.current = false; generation.current++; stop?.(); };
  }, [native, refresh]);
  async function act(command: string, args: Record<string, unknown>) {
    setActing(true);
    try { await onAction(command, args); }
    finally { setActing(false); await Promise.all([refresh(), refreshQueue()]); }
  }
  async function exportResults(format: 'csv' | 'xyz' | 'trajectory') {
    setExportError(null);
    setExportState('saving');
    try {
      const saved = await invoke<boolean>('export_history', { ids: exportIds, format });
      setExportState(saved ? 'saved' : 'idle');
    } catch (cause) {
      setExportState('idle');
      setExportError(String(cause) === 'artifact_invalid' ? 'export_invalid' : String(cause));
    }
  }
  return <div className="history-panel">
    <div className="heading"><h3>{t.queue} <small>· {queue.waiting}</small></h3>
      <div className="history-tools"><button type="button" className="info" aria-label={t.queueHelp}>ⓘ<span role="tooltip">{t.queueHelp}</span></button></div>
    </div>
    {!queue.items.length ? <p className="history-empty">{queueLoading ? t.connecting : t.queueEmpty}</p> : null}
    <ol className="queue-list" aria-label={t.queue} aria-busy={queueLoading}>
      {queue.items.map(item => <li key={item.id}><div><strong>{item.formula}</strong><span>{item.name || t.untitled}</span><small>{t.queued}{item.remotePort ? ` · ${t.remoteWorker}` : ''}{item.xtbFollowup ? ` · ${xtbDecision(item.xtbFollowup, locale)}` : item.escalation ? ` · ${decisionLabel(item.escalation, locale)}` : item.maceReference ? ` · ${reference.title} #${item.maceReference.rank}` : item.mace ? ' · MACE-OFF23-small' : item.stoichiometry ? ` · ${stoichiometryLabels[locale].title}` : item.solutionPath ? ` · IRC · ${solventLabel(item.solutionPath, locale)}` : item.solution ? ` · ${solventLabel(item.solution, locale)}` : item.dynamics ? ` · ${ensembleName(item.dynamics.ensemble)}` : item.refinement ? ` · ${refinementName(item.refinement)}` : item.thermochemistry ? ` · ${t.thermalTitle}` : item.transition ? ` · ${t.transitionJob}` : item.neb != null ? ` · ${item.neb ? 'CI-NEB' : 'NEB'}` : item.vibrations ? ` · ${t.frequencies}` : item.optimize ? ` · ${t.optimizeStructure}` : ''}{item.settings ? ` · ${conditionLabel(item.settings)}${item.multiplicity ? ` · 2S+1 = ${item.multiplicity}` : ''}` : ''}</small></div>
        <button type="button" title={t.cancelQueued} aria-label={`${t.cancelQueued}: ${item.name || item.formula}`} disabled={busy || acting} onClick={() => void act('cancel_queued_job', { id: item.id })}><Glyph path={stopIcon} /></button>
      </li>)}
    </ol>
    {queue.nextCursor !== null ? <button type="button" className="history-more" disabled={queueLoading} onClick={() => void refreshQueue(queue.nextCursor)}>{t.moreQueue}</button> : null}
    <div className="heading history-heading"><h3>{t.jobHistory}</h3>
      <div className="history-tools">
        <button type="button" title={t.exportResults} aria-label={t.exportResults} aria-pressed={selectingExport}
          disabled={!native || exportState === 'saving'} onClick={() => {
            setSelectingExport(!selectingExport); setExportIds([]); setExportError(null); setExportState('idle');
          }}><Glyph path="M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5" /></button>
        <button type="button" title={t.refreshHistory} aria-label={t.refreshHistory} disabled={!native || loading} onClick={() => void refresh()}><Glyph path={restoreIcon} /></button>
        <button type="button" className="info" aria-label={t.historyHelp}>ⓘ<span role="tooltip">{t.historyHelp}</span></button></div>
    </div>
    {selectingExport && <div className="export-tools" role="group" aria-label={t.exportResults}>
      <span>{t.exportSelect} · {exportIds.length}</span>
      <button disabled={!exportIds.length || exportState === 'saving'} onClick={() => void exportResults('xyz')}>XYZ</button>
      <button disabled={!exportIds.length || exportState === 'saving'} onClick={() => void exportResults('csv')}>CSV</button>
      {exportIds.length === 1 && page.items.some(job => job.id === exportIds[0] && job.dynamics) &&
        <button disabled={exportState === 'saving'} onClick={() => void exportResults('trajectory')}>{t.exportTrajectory} · XYZ</button>}
      {exportState !== 'idle' && <small role="status">{exportState === 'saving' ? t.exportBusy : t.exportSaved}</small>}
      {exportError && <small className="error" role="alert">{errorMessage(exportError, locale)}</small>}
    </div>}
    {error || queueState.error ? <div className="error" role="alert">{errorMessage(error ?? queueState.error!, locale)}<details><summary>{t.details}</summary><code>{error ?? queueState.error}</code></details></div> : null}
    {!page.items.length ? <p className="history-empty" role="status">{loading ? t.connecting : t.noHistory}</p> : null}
    <StoichiometryQueue locale={locale} disabled={!native || busy || acting}
      jobs={page.items.filter(job => job.status === 'succeeded' && !job.legacy && !job.transition && job.neb == null
        && !job.thermochemistry && !job.refinement && !job.solution && !job.solutionPath && !job.dynamics
        && !job.stoichiometry && !job.mace && !job.maceReference && !job.escalation && !job.xtbFollowup && job.settings?.method !== 'GFN2-xTB')}
      saddles={page.items.filter(job => job.status === 'succeeded' && !job.legacy && job.neb == null
        && !job.thermochemistry && !job.refinement && !job.solution && !job.solutionPath && !job.dynamics
        && !job.stoichiometry && !job.mace && !job.maceReference && !job.escalation && !job.xtbFollowup && job.settings?.method !== 'GFN2-xTB')}
      queue={selection => void act('start_stoichiometry', { selection })} />
    {grids.length > 0 && <GridComparison key={grids.join('/')} ids={grids} locale={locale} busy={busy || acting}
      onQueue={() => void act('queue_other_grid', { id: grids[0] })} onClear={() => setGrids([])} />}
    {barriers.length ? <BarrierComparison key={barriers.join('/')} ids={barriers} locale={locale} onClear={() => setBarriers([])} /> : null}
    {rates.length ? <RateComparison key={rates.join('/')} ids={rates} locale={locale} onClear={() => setRates([])} /> : null}
    {candidates.length ? <form className="dynamics-fields" onSubmit={async event => {
      event.preventDefault();
      const data = new FormData(event.currentTarget);
      const budget = Number(data.get('budget'));
      setActing(true);
      try {
        if (await onAction('start_mace_reference', { ids: candidates, budget, warningsOnly: data.has('warningsOnly') })) setCandidates([]);
      } finally { setActing(false); await Promise.all([refresh(), refreshQueue()]); }
    }}>
      <label>{reference.budget}<select aria-label={reference.budget} name="budget" defaultValue="1">
        {Array.from({ length: Math.min(20, candidates.length) }, (_, i) => <option key={i + 1}>{i + 1}</option>)}
      </select></label>
      <label><input type="checkbox" name="warningsOnly" /> {reference.warningsOnly}</label>
      <button type="submit" disabled={busy || acting}>{`${reference.title} · ${t.enqueue}`}</button>
      <small>{reference.selected} · {candidates.length}</small>
      <button type="button" className="info" aria-label={reference.help}>ⓘ<span role="tooltip">{reference.help}</span></button>
    </form> : null}
    <ul className="job-list" aria-label={t.jobHistory} aria-busy={loading}>
      {page.items.map(job => <li key={job.id}>
        {selectingExport && <input type="checkbox" aria-label={`${t.exportSelect}: ${job.name || job.formula} · ${job.id}`}
          checked={exportIds.includes(job.id)} disabled={exportState === 'saving' ||
            (!exportIds.includes(job.id) && (job.status !== 'succeeded' || exportIds.length >= 100))}
          onChange={event => {
            const checked = event.currentTarget.checked;
            setExportIds(ids => checked ? [...ids, job.id] : ids.filter(id => id !== job.id));
            setExportState('idle'); setExportError(null);
          }} />}
        <div className="job-record">
          <div className="job-record-title"><strong>{job.formula}</strong><span>{job.name || t.untitled}</span></div>
          {job.xtbFollowup ? <small className="history-workflow-condition">{xtbDecision(job.xtbFollowup, locale)}</small> : job.escalation ? <small className="history-workflow-condition">{decisionLabel(job.escalation, locale)}</small> : job.maceReference ? <small className="history-workflow-condition">{reference.title} #{job.maceReference.rank}</small> : job.mace ? <small className="history-workflow-condition">MACE-OFF23-small · {job.id.slice(0, 8)}</small> : job.stoichiometry ? <small>{stoichiometryLabels[locale].title}</small> : job.solutionPath ? <small>IRC · {solventLabel(job.solutionPath, locale)} </small> : job.solution ? <small>{solventLabel(job.solution, locale)} </small> : job.dynamics ? <small>{ensembleName(job.dynamics.ensemble)} </small> : job.refinement ? <small>{refinementName(job.refinement)} </small> : job.thermochemistry ? <small className="history-workflow-condition">{job.thermalConditions ? thermalConditionLabel(job.thermalConditions, locale) : t.thermalTitle} </small> : job.transition ? <small>{t.transitionJob} </small> : job.neb != null ? <small>{job.neb ? 'CI-NEB' : 'NEB'} </small> : job.vibrations ? <small>{t.frequencies}</small> : job.optimize ? <small>{t.optimizeStructure} </small> : null}{job.settings && !job.escalation ? <small>{conditionLabel(job.settings)}{job.settings.grid_level && ` · ${t.dftGrid} ${job.settings.grid_level}`}{job.multiplicity ? ` · 2S+1 = ${job.multiplicity}` : ''}</small> : null}<div className="job-record-meta"><time dateTime={new Date(job.createdAt).toISOString()}>{new Intl.DateTimeFormat(locale, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(job.createdAt)}</time><span className={'job-status ' + job.status}>{statusLabel(job, locale)}</span></div>
          {!job.stoichiometry && !job.mace && (!job.escalation || runsCorrelatedMethod(job.escalation)) && (!job.xtbFollowup || job.xtbFollowup.decision === 'dft') && job.energyHartree !== null ? <div className="history-energy">{job.energyHartree.toFixed(10)} <small>Eh</small></div> : null}
          {job.error === 'remote_artifact_invalid' ? <small className="job-status failed">{errorMessage(job.error, locale)}</small> : null}
          <details><summary>{t.details}</summary><code>{job.id}</code>{job.remotePort ? <p>{t.remoteWorker} · 127.0.0.1:{job.remotePort}</p> : null}{job.xtbFollowup ? <XtbReason policy={job.xtbFollowup} locale={locale} /> : null}{job.escalation ? <EscalationReason policy={job.escalation} locale={locale} /> : null}{job.maceReference ? <ReferenceReason selection={job.maceReference} locale={locale} /> : null}{job.retryOf ? <p>{t.retryOf}<code>{job.retryOf}</code></p> : null}{job.legacy ? <p>{t.legacyRecord}</p> : null}{job.error && job.error !== 'remote_artifact_invalid' ? <p>{errorMessage(job.error, locale)}</p> : null}</details>
        </div>
        <div className="job-record-actions">
          <button type="button" title={t.restoreResult} aria-label={`${t.restoreResult}: ${job.name || job.formula}${job.maceReference ? ` · ${reference.title} #${job.maceReference.rank} · ${job.id.slice(0, 8)}` : ''}`} disabled={busy || acting || job.status !== 'succeeded'} onClick={() => void act('restore_job', { id: job.id })}><Glyph path={restoreIcon} /></button>
          {job.mace && job.status === 'succeeded' ? <button type="button" title={reference.select}
            aria-label={`${reference.select}: ${job.name || job.formula} · ${job.id.slice(0, 8)}`} aria-pressed={candidates.includes(job.id)}
            disabled={acting || (candidates.length >= 100 && !candidates.includes(job.id))}
            onClick={() => setCandidates(current => current.includes(job.id) ? current.filter(id => id !== job.id) : [...current, job.id])}><Glyph path="M5 12h14m-7-7v14" /></button> : null}
          {job.status === 'succeeded' && (job.neb != null || job.transition) ? <button type="button" title={t.selectBarrier}
            aria-label={`${t.selectBarrier}: ${job.name || job.formula} · ${job.transition ? t.transitionJob : job.neb ? 'CI-NEB' : 'NEB'} · ${job.id.slice(0, 8)}`} aria-pressed={barriers.includes(job.id)}
            disabled={barriers.length === 2 && !barriers.includes(job.id)}
            onClick={() => setBarriers(current => current.includes(job.id) ? current.filter(id => id !== job.id) : [...current, job.id])}><Glyph path="M4 19h16M6 15V9m6 6V4m6 11v-5" /></button> : null}
          {job.status === 'succeeded' && job.thermochemistry ? <button type="button" title={t.selectRates} aria-label={`${t.selectRates}: ${job.name || job.formula} · ${job.thermalConditions ? thermalConditionLabel(job.thermalConditions, locale) + ' · ' : ''}${job.id.slice(0, 8)}`}
            aria-pressed={rates.includes(job.id)} disabled={rates.length === 2 && !rates.includes(job.id)}
            onClick={() => setRates(current => current.includes(job.id) ? current.filter(id => id !== job.id) : [...current, job.id])}><Glyph path="M4 19h16M6 15V9m6 6V4m6 11v-5" /></button> : null}
          {job.neb === true && job.status === 'succeeded' ? <button type="button" title={t.queueTransition} aria-label={t.queueTransition} disabled={busy || acting} onClick={() => void act('start_transition', { id: job.id })}><Glyph path="M3 19 12 5l9 14M9 7l3-3 3 3" /></button> : null}
          {job.gridCandidate && job.status === 'succeeded' && <button type="button" title={t.selectGrid}
            aria-label={`${t.selectGrid}: ${job.name || job.formula} · ${job.settings?.grid_level}`} aria-pressed={grids.includes(job.id)}
            disabled={grids.length === 2 && !grids.includes(job.id)}
            onClick={() => setGrids(ids => ids.includes(job.id) ? ids.filter(id => id !== job.id) : [...ids, job.id])}><Glyph path="M3 3h18v18H3z M9 3v18m6-18v18M3 9h18M3 15h18" /></button>}
          {job.canAnalyzeVibrations && job.status === 'succeeded' ? <button type="button" title={t.queueVibrations} aria-label={t.queueVibrations} disabled={busy || acting} onClick={() => void act('start_vibrations', { id: job.id })}><Glyph path="M2 12h3l3-7 4 14 4-14 3 7h3" /></button> : null}
          {job.resumable ? <button type="button" title={t.resumeOptimization} aria-label={`${t.resumeOptimization}: ${job.name || job.formula}`} disabled={busy || acting} onClick={() => void act('resume_optimization', { id: job.id })}><Glyph path={resumeIcon} /></button> : null}
          <button type="button" title={t.retryCalculation} aria-label={`${t.retryCalculation}: ${job.name || job.formula}`} disabled={busy || acting || job.status === 'running' || job.status === 'cancelling' || job.status === 'queued'} onClick={() => void act('retry_job', { id: job.id })}><Glyph path={retryIcon} /></button>
        </div>
      </li>)}
    </ul>
    {page.nextCursor !== null ? <button type="button" className="history-more" disabled={loading} onClick={() => void refresh(page.nextCursor)}>{t.moreHistory}</button> : null}
  </div>;
}
