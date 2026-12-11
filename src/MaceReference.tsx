import { AtomForce } from './Mace';
import { messages, type Locale } from './i18n';

export type ReferenceSelection = { source_job: string; max_disagreement: number; rank: number; budget: number; warning_v1?: { minimum_ratio: number; connectivity_ratio: number } };
export const referenceLabels = {
  en: { selected: 'Selected candidates', force: 'DFT reference force', ranking: 'Ranked by the maximum small–medium force difference', warningsOnly: 'Only structures with warnings', minimum: 'Closest distance ratio', connectivity: 'Connectivity ratio', rule: 'Warning rule v1', title: 'MACE reference calculations', select: 'Select MACE candidate', budget: 'Calculation budget', score: 'Maximum model force difference', source: 'Source MACE job', rank: 'Rank / budget', help: 'Select completed MACE jobs. Only H–Ne structures with a medium comparison are eligible. Exact duplicate structures are skipped.' },
  ja: { selected: '選択候補', force: 'DFT参照力', ranking: 'small／medium間の最大力差が大きい順', warningsOnly: '警告のある構造のみ', minimum: '最短距離比', connectivity: '連結距離比', rule: '警告ルール v1', title: 'MACE参照計算', select: 'MACE候補を選択', budget: '計算件数の上限', score: 'モデル間の最大力差', source: '元のMACEジョブ', rank: '順位／予算', help: '完了済みのMACEジョブを選びます。mediumとの比較があるH〜Neの構造が対象です。同じ座標と元素順の構造は重複を除きます。' },
  'zh-CN': { selected: '已选候选', force: 'DFT 参考力', ranking: '按 small 与 medium 的最大力差降序排列', warningsOnly: '仅选择有警告的结构', minimum: '最短距离比', connectivity: '连通距离比', rule: '警告规则 v1', title: 'MACE 参考计算', select: '选择 MACE 候选', budget: '计算数量上限', score: '模型间最大力差', source: '原始 MACE 任务', rank: '排名／预算', help: '选择已完成的 MACE 任务。仅限含 H–Ne 元素且具有 medium 比较结果的结构。会跳过元素顺序和坐标相同的重复结构。' },
};

export function ReferenceReason({ selection, locale }: { selection: ReferenceSelection; locale: Locale }) {
  const t = referenceLabels[locale];
  const warning = selection.warning_v1;
  const triggered = warning ? [
    warning.minimum_ratio < 0.80 ? `${t.minimum} < 0.80` : null,
    warning.connectivity_ratio > 1.20 ? `${t.connectivity} > 1.20` : null,
    selection.max_disagreement > 0.50 ? `${t.score} > 0.50 eV/Å` : null,
  ].filter(Boolean).join(' · ') : null;
  return <dl>
    <div><dt>{t.rank}</dt><dd>{selection.rank}/{selection.budget}</dd></div>
    <div><dt>{t.score}</dt><dd>{selection.max_disagreement.toFixed(3)} eV/Å</dd></div>
    {warning ? <>
      <div><dt>{t.rule}</dt><dd>{triggered}</dd></div>
      <div><dt>{t.minimum}</dt><dd>{warning.minimum_ratio.toFixed(3)}</dd></div>
      <div><dt>{t.connectivity}</dt><dd>{warning.connectivity_ratio.toFixed(3)}</dd></div>
    </> : null}
    <div><dt>{t.source}</dt><dd><code>{selection.source_job}</code></dd></div>
  </dl>;
}

export function ReferenceResult({ selection, locale, jobId, atomCount, revision, energy, engineVersion }: {
  selection: ReferenceSelection; locale: Locale; jobId: string; atomCount: number; revision: number; energy: number; engineVersion: string;
}) {
  const t = referenceLabels[locale];
  return <section className="transition-result thermal-results method-decision">
    <div className="ts-heading"><h4>{t.title}</h4><span>PBE0 / def2-SVP</span></div>
    <p className="thermal-conditions">{t.ranking}</p>
    <ReferenceReason selection={selection} locale={locale} />
    <AtomForce label={t.force} locale={locale} jobId={jobId} atomCount={atomCount} revision={revision} />
    <details><summary>{messages[locale].provenance}</summary><p>{messages[locale].energy} · {energy.toFixed(8)} Eh</p><code>PySCF {engineVersion} · {jobId}</code></details>
  </section>;
}
