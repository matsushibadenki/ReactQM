import { messages, type Locale } from './i18n';

export type Solvent = { model: 'c_pcm' | 'ief_pcm'; medium: 'water' | 'acetonitrile' };
export type SolutionReport = {
  solvent: Solvent;
  ase_version: string;
  steps: number;
  max_force_ev_per_angstrom: number;
  frequencies_cm1: number[];
  minimum_confirmed: boolean;
};

const labels = {
  en: { title: 'Solution optimization and frequencies', lowest: 'Lowest frequency', criteria: 'A minimum requires a maximum force below 0.01 eV/Å and every vibrational frequency above 20 cm⁻¹. Negative values indicate imaginary modes.', minimum: 'Minimum confirmed', uncertain: 'Minimum unconfirmed', help: 'Optimizes an RHF structure in PCM and computes harmonic frequencies in the same solvent. Restore the completed job from history to view the optimized structure.' },
  ja: { title: '溶液中の最適化・振動数', lowest: '最低振動数', criteria: '最大力が0.01 eV/Å未満で、すべての振動数が20 cm⁻¹を超える場合に極小と判定します。負の値は虚振動です。', minimum: '極小を確認', uncertain: '極小未確認', help: 'PCM溶媒中でRHF構造を最適化し、同じ溶媒条件で調和振動数を求めます。完了したジョブを履歴から復元すると、最適化構造を表示できます。' },
  'zh-CN': { title: '溶液结构优化与频率', lowest: '最低频率', criteria: '最大力低于 0.01 eV/Å 且所有振动频率高于 20 cm⁻¹ 时确认极小值。负值代表虚频。', minimum: '已确认极小值', uncertain: '尚未确认极小值', help: '在 PCM 溶剂中优化 RHF 结构，并在相同溶剂条件下计算谐振频率。从历史记录恢复已完成的任务可查看优化结构。' },
};

export function solventLabel(solvent: Solvent, locale: Locale) {
  const t = messages[locale];
  return `${solvent.model === 'c_pcm' ? 'C-PCM' : 'IEF-PCM'} · ${solvent.medium === 'water' ? t.solventWater : t.solventAcetonitrile}`;
}

export function SolutionQueue({ locale, disabled, queue, title }: { locale: Locale; disabled: boolean; queue: (solvent: Solvent) => void; title?: string }) {
  const t = messages[locale];
  return <details>
    <summary title={title ? undefined : labels[locale].help}>{title ?? labels[locale].title}</summary>
    <form onSubmit={event => {
      event.preventDefault();
      const values = new FormData(event.currentTarget);
      queue({ model: values.get('model') as Solvent['model'], medium: values.get('medium') as Solvent['medium'] });
    }}>
      <fieldset disabled={disabled} className="dynamics-fields">
        <label>{t.solventModel}<select name="model"><option value="c_pcm">C-PCM</option><option value="ief_pcm">IEF-PCM</option></select></label>
        <label>{t.solventMedium}<select name="medium"><option value="water">{t.solventWater}</option><option value="acetonitrile">{t.solventAcetonitrile}</option></select></label>
        <button type="submit">{t.enqueue}</button>
      </fieldset>
    </form>
  </details>;
}

export function SolutionDetails({ locale, report }: { locale: Locale; report: SolutionReport }) {
  const t = messages[locale];
  const text = labels[locale];
  const lowest = Math.min(...report.frequencies_cm1);
  return <div className="transition-result pcm-minimum" role="region" aria-label={text.title}>
    <div className="ts-heading"><h3>{solventLabel(report.solvent, locale)}</h3>
      <button type="button" className="info" aria-label={text.criteria}>ⓘ<span role="tooltip">{text.criteria}</span></button>
    </div>
    <p className="ts-verdict" role="status" data-confirmed={report.minimum_confirmed}>{report.minimum_confirmed ? text.minimum : text.uncertain}</p>
    <dl className="pcm-metrics">
      <div><dt>{text.lowest}</dt><dd>{lowest.toFixed(1)} cm⁻¹</dd></div>
      <div><dt>{t.maximumForce}</dt><dd>{report.max_force_ev_per_angstrom.toPrecision(3)} eV/Å</dd></div>
    </dl>
    <details><summary>{t.frequencies} (cm⁻¹) · {report.frequencies_cm1.length}</summary>
      <ul>{report.frequencies_cm1.map((value, i) => <li key={i}>{value.toFixed(2)}</li>)}</ul>
    </details>
    <small>ASE BFGS {report.ase_version} · {t.optimizationStep} {report.steps}</small>
  </div>;
}
