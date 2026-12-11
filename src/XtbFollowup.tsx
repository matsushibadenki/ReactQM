import { messages, type Locale } from './i18n';

export type XtbPolicy = {
  source_job: string; source_engine: string; max_force_ev_per_angstrom: number;
  source_energy_hartree: number; budget: number; decision: 'dft' | 'out_of_scope' | 'below_threshold' | 'no_budget';
};
export type XtbReport = { policy_v1: XtbPolicy; dft_max_force_ev_per_angstrom: number | null };
export type XtbScopeIssue = 'charge' | 'spin' | 'atom_count' | 'elements';

const labels = {
  en: { title: 'Select DFT from GFN2-xTB', budget: 'DFT job budget', low: 'Stopped: force at or below 0.30 eV/Å', scope: 'Stopped: outside DFT policy scope', none: 'Stopped: no DFT budget', help: 'DFT requires a neutral gas-phase singlet of 2–16 H–Ne atoms and an xTB maximum force above 0.30 eV/Å. Force screens for nonstationary geometries.' },
  ja: { title: 'GFN2-xTBからDFTを選択', budget: 'DFT計算の予算', low: '停止・最大力が0.30 eV/Å以下', scope: '停止・DFT判定の適用範囲外', none: '停止・DFT予算なし', help: 'DFTへ進む条件は、気相の中性一重項、H〜Neの2〜16原子、xTB最大力0.30 eV/Å超です。力を使って停留点から外れた候補を拾います。' },
  'zh-CN': { title: '从 GFN2-xTB 选择 DFT', budget: 'DFT 任务预算', low: '停止：最大力不超过 0.30 eV/Å', scope: '停止：超出 DFT 策略范围', none: '停止：DFT 预算为零', help: '进入 DFT 需满足气相中性单重态、含 2–16 个 H–Ne 原子且 xTB 最大力超过 0.30 eV/Å。力用于筛选非驻点构型。' },
};

const resultLabels = {
  en: {
    advance: 'In scope · Above threshold · Budget available',
    threshold: 'Force threshold',
    scope: { charge: 'Neutral charge required', spin: 'Singlet required', atom_count: 'Requires 2–16 atoms', elements: 'Elements outside H–Ne' },
  },
  ja: {
    advance: '適用範囲内・閾値超過・予算あり',
    threshold: '力の閾値',
    scope: { charge: '中性分子が対象', spin: '一重項が対象', atom_count: '原子数2〜16が対象', elements: 'H〜Neの範囲外の元素を含む' },
  },
  'zh-CN': {
    advance: '符合适用范围 · 超过阈值 · 预算充足',
    threshold: '力阈值',
    scope: { charge: '要求中性', spin: '要求单重态', atom_count: '要求 2–16 个原子', elements: '含 H–Ne 范围外的元素' },
  },
};

export const xtbDecisionComplete = {
  en: 'Decision recorded',
  ja: '判定完了',
  'zh-CN': '判定已完成',
};

export function xtbDecision(policy: XtbPolicy, locale: Locale) {
  const t = labels[locale];
  return { dft: 'PBE0 / def2-SVP', out_of_scope: t.scope, below_threshold: t.low, no_budget: t.none }[policy.decision];
}

export function XtbQueue({ locale, disabled, submit }: { locale: Locale; disabled: boolean; submit: (budget: number) => void }) {
  const t = labels[locale];
  return <details><summary>{t.title}</summary>
    <form className="dynamics-fields" onSubmit={event => {
      event.preventDefault();
      submit(Number(new FormData(event.currentTarget).get('budget')));
    }}>
      <label>{t.budget}<input name="budget" type="number" min="0" max="1" required defaultValue="1" /></label>
      <button type="submit" disabled={disabled}>{messages[locale].enqueue}</button>
      <button type="button" className="info" aria-label={t.help}>ⓘ<span role="tooltip">{t.help}</span></button>
    </form>
  </details>;
}

export function XtbReason({ policy, locale }: { policy: XtbPolicy; locale: Locale }) {
  const t = messages[locale];
  return <dl>
    <div><dt>{t.maximumForce} · GFN2-xTB</dt><dd>{policy.max_force_ev_per_angstrom.toFixed(3)} eV/Å</dd></div>
    <div><dt>{labels[locale].budget}</dt><dd>{policy.decision === 'dft' ? 1 : 0}/{policy.budget}</dd></div>
    <div><dt>tblite {policy.source_engine}</dt><dd><code>{policy.source_job}</code></dd></div>
  </dl>;
}

export function XtbResult({ report, energy, engineVersion, formula, scopeIssue, locale }: {
  report: XtbReport; energy: number; engineVersion: string; formula: string;
  scopeIssue?: XtbScopeIssue | null; locale: Locale;
}) {
  const t = messages[locale];
  const copy = resultLabels[locale];
  const { policy_v1: policy, dft_max_force_ev_per_angstrom: dftForce } = report;
  const reason = policy.decision === 'dft' ? copy.advance
    : policy.decision === 'out_of_scope' && scopeIssue ? `${copy.scope[scopeIssue]} · ${formula}` : null;
  return <section className="transition-result thermal-results xtb-decision">
    <div className="ts-heading"><h4>{xtbDecision(policy, locale)}</h4>
      <button type="button" className="info" aria-label={labels[locale].help}>ⓘ<span role="tooltip">{labels[locale].help}</span></button>
    </div>
    {reason ? <p className="thermal-conditions">{reason}</p> : null}
    <dl>
      <div><dt>{t.maximumForce} · GFN2-xTB</dt><dd>{policy.max_force_ev_per_angstrom.toFixed(3)} eV/Å</dd></div>
      <div><dt>{copy.threshold}</dt><dd>0.30 eV/Å</dd></div>
      <div><dt>{labels[locale].budget}</dt><dd>{policy.decision === 'dft' ? 1 : 0}/{policy.budget}</dd></div>
      {dftForce !== null ? <>
        <div><dt>{t.energy} · DFT</dt><dd>{energy.toFixed(10)} Eh</dd></div>
        <div><dt>{t.maximumForce} · DFT</dt><dd>{dftForce.toFixed(3)} eV/Å</dd></div>
      </> : null}
    </dl>
    <details><summary>{t.provenance}</summary>
      <p>tblite {policy.source_engine} · {policy.source_energy_hartree.toFixed(10)} Eh</p>
      <code>{policy.source_job}</code>
      {dftForce !== null ? <p>PySCF {engineVersion}</p> : null}
    </details>
  </section>;
}
