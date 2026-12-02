import { useEffect, useRef, useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { errorMessage, messages, type Locale } from './i18n';
import { solventLabel, type Solvent } from './Solution';

export type SolutionPathReport = {
  solvent: Solvent;
  baseline: { source_job: string; energies_hartree: [number, number, number] };
  saddle: { frequencies_cm1: number[]; branches: { converged: boolean; match: 'reactant' | 'product' | null }[] };
  endpoint_energies_hartree: [number, number];
  path_verified: boolean;
  lengths: [number, number];
};

export const solutionPathLabels = {
  en: { title: 'Solution transition state and barriers', verified: 'Both IRC endpoints verified', failed: 'Path unverified', gas: 'Gas phase (saved CI-NEB endpoints)', previous: 'Previous IRC frame', next: 'Next IRC frame', frame: 'IRC frame', saddle: 'Saddle', tip: 'IRC endpoint', barriers: 'Electronic barriers' },
  ja: { title: '溶液中の遷移状態・障壁', verified: 'IRCの両端点を確認', failed: '経路未確認', gas: '気相（保存済みCI-NEB端点）', previous: '前のIRCフレーム', next: '次のIRCフレーム', frame: 'IRCフレーム', saddle: '鞍点', tip: 'IRC終点', barriers: '電子エネルギー障壁' },
  'zh-CN': { title: '溶液过渡态与势垒', verified: '已验证 IRC 两端', failed: '路径尚未验证', gas: '气相（已保存的 CI-NEB 端点）', previous: '上一 IRC 帧', next: '下一 IRC 帧', frame: 'IRC 帧', saddle: '鞍点', tip: 'IRC 终点', barriers: '电子能垒' },
};

export function SolutionBarriers({ report, energy, locale }: { report: SolutionPathReport; energy: number; locale: Locale }) {
  const t = solutionPathLabels[locale];
  const gas = report.baseline.energies_hartree;
  const barrier = (saddle: number, endpoint: number) => ((saddle - endpoint) * 2625.499639).toFixed(2);
  return <div className="transition-result solution-barriers" role="region" aria-label={t.barriers}>
    <div className="ts-heading"><h3>{t.barriers}</h3><span>kJ/mol</span></div>
    <p className="ts-verdict" data-confirmed={report.path_verified}>{report.path_verified ? t.verified : t.failed}</p>
    <table>
      <thead><tr><th scope="col">{messages[locale].solventModel}</th><th scope="col">{messages[locale].reactant} → TS</th><th scope="col">{messages[locale].product} → TS</th></tr></thead>
      <tbody>
        <tr><th scope="row">{t.gas}</th><td>{barrier(gas[2], gas[0])}</td><td>{barrier(gas[2], gas[1])}</td></tr>
        <tr><th scope="row">{solventLabel(report.solvent, locale)}</th>
          {report.endpoint_energies_hartree.map((endpoint, index) => <td key={index}>{report.path_verified ? barrier(energy, endpoint) : '—'}</td>)}</tr>
      </tbody>
    </table>
    <details><summary>{messages[locale].frequencies} (cm⁻¹)</summary><ul>{report.saddle.frequencies_cm1.map((value, i) => <li key={i}>{value.toFixed(1)}</li>)}</ul></details>
  </div>;
}

export function SolutionIrc({ report, displayed, jobId, revision, locale, redraw }: {
  report: SolutionPathReport; displayed: number | null; jobId: string; revision: number; locale: Locale; redraw: () => void;
}) {
  const t = messages[locale];
  const labels = solutionPathLabels[locale];
  const [requested, setRequested] = useState(0);
  const [attempt, setAttempt] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const pending = useRef(Promise.resolve());
  const [forward, reverse] = report.lengths;
  const branch = requested < forward ? 0 : 1;
  const offset = branch === 0 ? 0 : forward;
  const length = report.lengths[branch];
  const shownBranch = displayed === null ? null : displayed < forward ? 0 : 1;
  useEffect(() => {
    if (!length) return;
    let current = true;
    pending.current = pending.current.then(async () => {
      if (!current) return;
      setError(null);
      await invoke('show_frame', { jobId, expectedRevision: revision, index: requested });
      redraw();
    }).catch(cause => { if (current) setError(String(cause)); });
    return () => { current = false; };
  }, [requested, attempt, jobId, length, redraw, revision]);
  if (!forward && !reverse) return null;
  const directions = [t.ircForward, t.ircReverse];
  return <div className="solution-irc">
    <div className="irc-directions" role="group" aria-label="IRC">
      {directions.map((direction, i) => {
        const tip = report.saddle.branches[i];
        const target = !tip?.converged ? t.ircNotConverged : tip.match ? t[tip.match] : t.ircUnmatched;
        return <button key={direction} type="button" aria-pressed={shownBranch === i} disabled={!report.lengths[i]}
          onClick={() => setRequested(i === 0 ? 0 : forward)}>{direction} → {target}</button>;
      })}
    </div>
    <div className="dynamics-transport">
      <button type="button" title={labels.saddle} aria-label={labels.saddle} onClick={() => setRequested(offset)}>⏮</button>
      <button type="button" title={labels.previous} aria-label={labels.previous} disabled={requested === offset}
        onClick={() => setRequested(n => Math.max(offset, n - 1))}>‹</button>
      <input type="range" aria-label={labels.frame} min={0} max={length - 1} value={requested - offset}
        onChange={event => setRequested(offset + Number(event.target.value))} />
      <button type="button" title={labels.next} aria-label={labels.next} disabled={requested === offset + length - 1}
        onClick={() => setRequested(n => Math.min(offset + length - 1, n + 1))}>›</button>
      <button type="button" title={labels.tip} aria-label={labels.tip} onClick={() => setRequested(offset + length - 1)}>⏭</button>
      <output aria-label={labels.frame}>{displayed !== null && shownBranch !== null
        ? directions[shownBranch] + ' · ' + (displayed + 1 - (shownBranch === 0 ? 0 : forward)) + '/' + report.lengths[shownBranch] : '—'}</output>
    </div>
    {error && <div role="alert">{errorMessage(error, locale)} <button type="button" onClick={() => setAttempt(n => n + 1)}>{t.retry}</button></div>}
  </div>;
}
