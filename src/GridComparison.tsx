import { useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { type Settings } from './CalculationControls';
import { errorMessage, messages, type Locale } from './i18n';

type Comparison = {
  ids: [string, string]; energies: [number, number]; differenceHartree: number;
  maxForceDifference: number; rmsForceDifference: number; atomNumber: number;
  settings: Settings; formula: string; charge: number; multiplicity: number; engine: string; libxc: string;
};

export function GridComparison({ ids, locale, busy, onQueue, onClear }: {
  ids: string[]; locale: Locale; busy: boolean; onQueue: () => void; onClear: () => void;
}) {
  const t = messages[locale];
  const [result, setResult] = useState<Comparison | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function compare() {
    setPending(true); setResult(null); setError(null);
    try { setResult(await invoke<Comparison>('compare_dft_grids', { ids })); }
    catch (cause) { setError(String(cause) === 'artifact_invalid' ? 'comparison_artifact_invalid' : String(cause)); }
    finally { setPending(false); }
  }
  return <section className="barrier-comparison" aria-label={t.compareGrids}>
    <div className="export-tools">
      <button disabled={ids.length !== 2 || pending} onClick={() => void compare()}>{t.compareGrids} · {ids.length}/2</button>
      {ids.length === 1 && <button disabled={busy} onClick={onQueue}>{t.queueOtherGrid}</button>}
      <button onClick={onClear}>{t.clearBarrierSelection}</button>
      <button type="button" className="info" aria-label={t.gridHelp}>ⓘ<span role="tooltip">{t.gridHelp}</span></button>
    </div>
    {error && <p role="alert">{errorMessage(error, locale)}</p>}
    {result && <div className="barrier-cards" role="status"><article>
      <strong>{result.formula} · {result.settings.method}/{result.settings.xc} · {result.settings.basis}</strong>
      <dl>
        <div><dt>ΔE (5 − 3)</dt><dd>{result.differenceHartree.toExponential(5)} Eh</dd></div>
        <div><dt>{t.maxGridForce} (#{result.atomNumber})</dt><dd>{result.maxForceDifference.toExponential(4)} eV/Å</dd></div>
        <div><dt>RMS |ΔF|</dt><dd>{result.rmsForceDifference.toExponential(4)} eV/Å</dd></div>
      </dl>
      <details><summary>{t.provenance}</summary>
        <small>{t.charge} {result.charge} · 2S+1 = {result.multiplicity} · PySCF {result.engine} · Libxc {result.libxc}</small>
        <small>SCF · {result.settings.max_cycle} · {result.settings.conv_tol.toExponential()} Eh</small>
        {result.ids.map((id, i) => <div key={id}><small>{t.dftGrid} {i === 0 ? 3 : 5} · {result.energies[i].toFixed(12)} Eh</small><code>{id}</code></div>)}
      </details>
    </article></div>}
  </section>;
}
