import { invoke } from '@tauri-apps/api/core';
import { useEffect, useRef, useState } from 'react';
import { errorMessage, messages, type Locale } from './i18n';

export type Vibrations = { frequencies_cm1: number[]; frames_per_mode: number; source_job: string; ir_intensities_km_mol?: number[]; ir_error?: 'not_converged'; gradient_difference_step_bohr?: number };

export function VibrationPlayer({ report, jobId, revision, locale, redraw }: {
  report: Vibrations; jobId: string; revision: number; locale: Locale; redraw: () => void;
}) {
  const t = messages[locale];
  const [mode, setMode] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(Promise.resolve());
  useEffect(() => {
    let active = true;
    let phase = 0;
    let timer: ReturnType<typeof setTimeout>;
    function draw() {
      pending.current = pending.current.then(async () => {
        if (!active) return;
        await invoke('show_frame', { expectedRevision: revision, jobId, index: mode * report.frames_per_mode + phase });
        if (!active) return;
        redraw();
        if (playing) {
          phase = (phase + 1) % report.frames_per_mode;
          timer = setTimeout(draw, 65);
        }
      }).catch(cause => { if (active) { setError(String(cause)); setPlaying(false); } });
    }
    draw();
    return () => { active = false; clearTimeout(timer); };
  }, [jobId, mode, playing, redraw, report.frames_per_mode, revision]);
  const intensity = report.ir_intensities_km_mol?.[mode];
  const action = playing ? t.stopMode : t.playMode;
  return <div className="dynamics-player">
    <div className="heading"><strong>{t.frequencies}</strong>
      <button type="button" className="info" aria-label={t.modeHelp}>ⓘ<span role="tooltip">{t.modeHelp}</span></button>
    </div>
    <div className="dynamics-transport">
      <select aria-label={t.frequencies} value={mode} onChange={event => { setError(''); setMode(Number(event.target.value)); }}>
        {report.frequencies_cm1.map((frequency, i) => <option value={i} key={i}>{i + 1} · {frequency.toFixed(1)} cm⁻¹</option>)}
      </select>
      <button type="button" title={action} aria-label={action} onClick={() => { setError(''); setPlaying(!playing); }}>{playing ? '■' : '▶'}</button>
    </div>
    {intensity !== undefined && report.frequencies_cm1[mode] > 0 &&
      <small>{t.irIntensity} · {intensity.toLocaleString(locale, { maximumFractionDigits: 3 })} km/mol</small>}
    {report.ir_error && <small role="status">{t.irNotConverged}</small>}
    <small>{t.imaginaryModes} · {report.frequencies_cm1.filter(f => f < -20).length}</small>
    {error && <p role="alert">{errorMessage(error, locale)}</p>}
  </div>;
}
