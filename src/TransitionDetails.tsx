import { messages, type Locale } from './i18n';

export type Transition = {
  source_job: string;
  seed_image: number;
  sella_version: string;
  steps: number;
  max_force_ev_per_angstrom: number;
  imaginary_count: number;
  frequencies_cm1: number[];
  branches: {
    converged: boolean;
    match: 'reactant' | 'product' | null;
    reactant_rmsd_angstrom: number;
    product_rmsd_angstrom: number;
  }[];
};

export function transitionConfirmed(result: Transition) {
  const endpoints = result.branches.filter(branch => branch.converged).map(branch => branch.match);
  return result.imaginary_count === 1 && endpoints.includes('reactant') && endpoints.includes('product');
}

export function TransitionDetails({ result, confirmed, locale }: { result: Transition; confirmed: boolean; locale: Locale }) {
  const t = messages[locale];
  const unstable = result.frequencies_cm1.filter(value => value < -20);
  return <div className="transition-result" role="region" aria-label={t.transitionJob}>
    <div className="ts-heading"><h3>{t.transitionJob}</h3><span>CI-NEB · {t.nebImage} {result.seed_image + 1}</span></div>
    <p className="ts-verdict" role="status" data-confirmed={confirmed}>
      <span aria-hidden="true">{confirmed ? '✓' : '○'}</span>{confirmed ? t.transitionConfirmed : t.transitionUnconfirmed}
    </p>
    <div className="ts-modes">
      <div role="group" aria-label={t.imaginaryModes}>{t.imaginaryModes} <strong>{result.imaginary_count}</strong></div>
      {unstable.length > 0 && <ul>{unstable.map((value, i) => <li key={i}>{value.toFixed(1)} <small>cm⁻¹</small></li>)}</ul>}
    </div>
    {result.branches.length ? <table aria-label={t.ircEndpoints}>
      <thead><tr><th scope="col">IRC</th><th scope="col">{t.matchedEndpoint}</th><th scope="col">RMSD (Å)</th></tr></thead>
      <tbody>{result.branches.map((branch, i) => <tr key={i}>
        <th scope="row">{i === 0 ? t.ircForward : t.ircReverse}</th>
        <td>{!branch.converged ? t.ircNotConverged : branch.match ? t[branch.match] : t.ircUnmatched}</td>
        <td>{branch.converged && branch.match ? (branch.match === 'reactant' ? branch.reactant_rmsd_angstrom : branch.product_rmsd_angstrom).toFixed(3) : '—'}</td>
      </tr>)}</tbody>
    </table> : <p>{t.ircSkipped}</p>}
    <details><summary>{t.transitionDiagnostics}</summary>
      <div className="ts-diagnostics">
        <p>{t.frequencies} (cm⁻¹)</p>
        <ul>{result.frequencies_cm1.map((value, i) => <li key={i}>{value.toFixed(1)}</li>)}</ul>
        <p>{t.maximumForce} · {result.max_force_ev_per_angstrom.toPrecision(3)} eV/Å</p>
        {result.branches.map((branch, i) => <p key={i}>{i === 0 ? t.ircForward : t.ircReverse} · RMSD<br/>
          {t.reactant} {branch.reactant_rmsd_angstrom.toFixed(3)} Å · {t.product} {branch.product_rmsd_angstrom.toFixed(3)} Å</p>)}
        <p>Sella {result.sella_version} · {t.optimizationStep} {result.steps}</p>
        <code>CI-NEB {result.source_job}</code>
      </div>
    </details>
  </div>;
}
