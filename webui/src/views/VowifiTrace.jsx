import React, { useEffect, useState } from 'react'
import { api } from '../api.js'
import { useI18n } from '../i18n.jsx'

export default function VowifiTrace({ devices = [], loading, loadError, showToast }) {
  const { t } = useI18n()
  const lines = devices.filter(device => device.instance_id)
  const [selected, setSelected] = useState('')
  const line = lines.some(device => String(device.instance_id) === selected)
    ? selected : String(lines[0]?.instance_id || '')
  return <div className="card u-panel u-trace">
    <h2>{t('VoWiFi recording')}</h2>
    <p className="u-note">{t('Record one line for up to 60 minutes while testing incoming calls. Automatic recovery stays enabled. The support bundle includes anonymized signaling and connection evidence.')}</p>
    {loadError ? <p className="u-error" role="alert">{t('Loading failed')}</p>
      : loading ? <p role="status">{t('Loading')}…</p>
        : !line ? <p className="u-note">{t('Configure a VoWiFi line before recording.')}</p>
          : <LineTrace key={line} line={line} lines={lines} setLine={setSelected} showToast={showToast} />}
  </div>
}

function LineTrace({ line, lines, setLine, showToast }) {
  const { t } = useI18n()
  const [minutes, setMinutes] = useState(60)
  const [unavailable, setUnavailable] = useState(false)
  const [state, setState] = useState(null)
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState('incoming_failed')
  const [error, setError] = useState('')
  useEffect(() => {
    if (busy) return
    let cancelled = false
    let timer
    const load = async () => {
      try {
        const value = await api.vowifiTrace(line)
        if (!cancelled) { setState(value); setUnavailable(false) }
      } catch {
        if (!cancelled) setUnavailable(true)
      }
      if (!cancelled) timer = setTimeout(load, 5000)
    }
    load()
    return () => { cancelled = true; clearTimeout(timer) }
  }, [line, busy])

  const act = async action => {
    setBusy(true); setError('')
    try {
      const value = await action()
      if (value?.result) {
        showToast?.(t('Test result marked'))
      } else setState(value)
    } catch (failure) {
      const reason = failure.message
      setError(['A recording is already active', 'Start VoWiFi before recording'].includes(reason)
        ? reason : 'Recording request failed')
    } finally { setBusy(false) }
  }
  const active = !!state?.active
  return <>
    <label className="field"><span>{t('Line')}</span><select aria-label={t('Recording line')} value={line} disabled={busy} onChange={event => setLine(event.target.value)}>
      {lines.map(device => <option key={device.instance_id} value={String(device.instance_id)}>{device.display_name || device.hardware_name || device.name || device.label || `#${device.instance_id}`}</option>)}
    </select></label>
    {error && <p className="u-error" role="alert">{t(error)}</p>}
    {unavailable && <p className="u-error" role="alert">{t('Recording status unavailable')}</p>}
    {!unavailable && !state && <p role="status">{t('Loading')}…</p>}
    {!unavailable && state && <>
      <p role="status" className="u-note">{active
        ? state.recording ? t('Recording · {minutes} min remaining', { minutes: Math.ceil(state.remaining_seconds / 60) }) : t('Waiting for the line recorder…')
        : state.has_records ? t('Recording stopped. Download the support bundle to share the results.') : t('Recording is off')}
      </p>
      {active && !state?.recording && state?.created_at && Date.now() / 1000 - state.created_at > 20 && <p className="u-error">{t('The recorder is not responding. Check that the Engine was upgraded and VoWiFi is running.')}</p>}
      {active && state?.recording && (state.unavailable?.length > 0 || state.packet_capture !== 'running') && <p className="u-note">{t('Some connection evidence is unavailable; available evidence will still be included.')}</p>}
      {!active && <p className="u-note">{t('Starting a new recording replaces the previous capture for this line.')}</p>}
      <div className="u-trace-actions">
        {active ? <button className="btn btn-ghost" disabled={busy} onClick={() => act(() => api.stopVowifiTrace(line))}>{t('Stop recording')}</button>
          : <>
            <select aria-label={t('Recording duration')} value={minutes} disabled={busy} onChange={e => setMinutes(Number(e.target.value))}>
              {[15, 30, 60].map(value => <option key={value} value={value}>{value} {t('minutes')}</option>)}
            </select>
            <button className="btn btn-primary" disabled={busy} onClick={() => act(() => api.startVowifiTrace(line, minutes))}>{t('Start recording')}</button>
          </>}
        {active && <><select aria-label={t('Test result')} value={result} disabled={busy} onChange={event => setResult(event.target.value)}>
          <option value="incoming_failed">{t('Incoming call failed')}</option><option value="incoming_rang">{t('Incoming call rang')}</option><option value="incoming_answered">{t('Incoming call answered')}</option>
        </select><button className="btn btn-ghost" disabled={busy || !state?.recording} onClick={() => act(() => api.markVowifiTrace(line, result))}>{t('Mark test result')}</button></>}
      </div>
      <p className="u-note">{t('Start recording before testing. When a call fails, mark the result and leave the line unchanged for another minute, then stop and download the support bundle.')}</p>
    </>}
  </>
}
