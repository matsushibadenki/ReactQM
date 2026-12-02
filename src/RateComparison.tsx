import { useState } from 'react';
import { invoke } from '@tauri-apps/api/core';
import { thermalConditionLabel, type ThermalConditions } from './Thermochemistry';
import { solventLabel } from './Solution';
import { conditionLabel, type Settings } from './CalculationControls';
import { messages, errorMessage, type Locale } from './i18n';

type Estimate = { barrierKjMol: number; log10PerSecond: number | null };
type Pair = { forward: Estimate | null; reverse: Estimate | null };
type Conditions = ThermalConditions & {
  id: string; source: string; settings: Settings; engineVersion: string; name: string;
  gas: Pair; solution: Pair | null;
};
type Comparison = { rows: Conditions[]; comparable: boolean | null };

function rateText(log: number) {
  const exponent = Math.floor(log);
  const [mantissa, carry] = (10 ** (log - exponent)).toExponential(2).split('e');
  return `${mantissa}e${exponent + Number(carry)}`;
}

export function RateComparison({ ids, locale, onClear }: { ids: string[]; locale: Locale; onClear: () => void }) {
  const t = messages[locale];
  const [result, setResult] = useState<Comparison | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function load() {
    setPending(true);
    setResult(null);
    setError(null);
    try { setResult(await invoke<Comparison>('compare_rates', { ids })); }
    catch (cause) { setError(String(cause) === 'artifact_invalid' ? 'comparison_artifact_invalid' : String(cause)); }
    finally { setPending(false); }
  }
  const cell = (estimate: Estimate | null) => estimate
    ? <><strong>{estimate.log10PerSecond === null ? '—' : rateText(estimate.log10PerSecond)}</strong><small>ΔG‡ {estimate.barrierKjMol.toFixed(2)} kJ/mol</small></>
    : <><strong>—</strong><small>{t.rateMissingBarrier}</small></>;

  return <section className="barrier-comparison" aria-label={t.compareRates}>
    <button type="button" disabled={pending} onClick={() => void load()}>{t.compareRates} · {ids.length}/2</button>
    <button type="button" onClick={onClear}>{t.clearBarrierSelection}</button>
    {error ? <p role="alert">{errorMessage(error, locale)}</p> : null}
    {result ? <>
      {result.comparable !== null && <p role="status">{result.comparable ? t.rateComparable : t.rateIncomparable}</p>}
      <div className="rate-results">{result.rows.map(row => <article key={row.id}>
        <h4>{thermalConditionLabel(row, locale)}</h4>
        <small>{[row.name, conditionLabel(row.settings), 'PySCF ' + row.engineVersion].filter(Boolean).join(' · ')}</small>
        <table className="rate-table" aria-label={thermalConditionLabel(row, locale)}>
          <thead><tr><th scope="col">k (s⁻¹)</th><th scope="col">{t.reactant} → TS</th><th scope="col">{t.product} → TS</th></tr></thead>
          <tbody>
            <tr><th scope="row">{t.solventGas}</th><td>{cell(row.gas.forward)}</td><td>{cell(row.gas.reverse)}</td></tr>
            {row.solution && row.solvent ? <tr>
              <th scope="row">{solventLabel(row.solvent, locale)}</th>
              <td>{cell(row.solution.forward)}</td><td>{cell(row.solution.reverse)}</td>
            </tr> : null}
          </tbody>
        </table>
        <details><summary>{t.provenance}</summary><code>{row.id}</code><code>{row.source}</code></details>
      </article>)}</div>
      <details><summary>{t.rateAssumptions}</summary><code>k = (k_BT/h) exp(−ΔG‡/RT) · κ = 1</code><p>{t.rateModelHelp}</p><p>{t.rateUnavailable}</p></details>
    </> : null}
  </section>;
}
