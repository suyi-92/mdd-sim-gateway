import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api.js'
import { deviceTitle } from '../deviceNames.js'
import { newerEsimRecovery, profileRecoveryStatus, waitForEsimLine } from '../esimRecovery.js'
import { isEsimRecoverySuperseded } from '../cellularPresentation.js'
import { applyNotificationChange, mergeNotificationSnapshot, newerNotificationStatus, notificationReaderFailureRecovered } from '../esimNotifications.js'
import { boundedRead } from '../pollRequest.js'
import { esimErrorMessage, profileOperationFeedback } from '../esimErrors.js'
import { acceptDownloadEvent, canDismissDownload, dismissDownload, isDownloadDismissed, shouldAutoDismissDownload } from '../esimDownloadFeedback.js'
import { acceptsEsimReadResult, canRetainEsimRead, canRetainEsimView, esimReadOwner, esimText, matchesLiveEsimRead } from '../esimViewState.js'
import { useI18n } from '../i18n.jsx'

const DOWNLOAD_STEPS = [
  ['es10a_get_euicc_configured_addresses', 'Read default SM-DP+'],
  ['es10b_get_euicc_challenge_and_info', 'Get eUICC challenge'],
  ['es9p_initiate_authentication', 'Authenticate with SM-DP+'],
  ['es10b_authenticate_server', 'Authenticate server'],
  ['es9p_authenticate_client', 'Authenticate client'],
  ['es8p_metadata_parse', 'Profile preview'],
  ['es10b_prepare_download', 'Prepare download'],
  ['es9p_get_bound_profile_package', 'Fetch profile package'],
  ['es10b_load_bound_profile_package', 'Install on eUICC'],
]

/** Map lpac progress/error names onto the pipeline. Ignore cancel_session etc. */
function resolveDownloadStep(step) {
  const s = String(step || '')
  if (!s || s === 'started' || s === 'completed' || s === 'cancelling') return null
  // lpac may emit "es10b_load_bound_profile_package:result"
  const base = s.split(':')[0]
  const idx = DOWNLOAD_STEPS.findIndex(([k]) => k === s || k === base)
  return idx >= 0 ? DOWNLOAD_STEPS[idx][0] : null
}

function downloadFromOperation(operation, t) {
  if (!operation?.operation_id) return null
  const state = operation.state
  const errors = {
    interrupted: 'The gateway restarted during the eSIM download. The write was not replayed.',
    reader_busy: 'The eSIM reader is busy.', card_unavailable: 'The eSIM card became unavailable.',
    download_timeout: 'The eSIM download reached its time limit.',
    remote_rejected: 'The remote eSIM service rejected the download.',
    network_transport: 'The eSIM download network request failed.',
    process_error: 'The eSIM helper process failed.',
    cancelled: 'The eSIM download was cancelled.',
    profile_already_installed: 'This eSIM profile is already installed.',
    not_euicc: 'This card is not an eUICC / eSIM.', unknown_error: 'The eSIM download failed.',
  }
  return {
    operationId: operation.operation_id,
    step: resolveDownloadStep(operation.step) || operation.step || 'started',
    event: state === 'cancelling' ? 'cancelling' : state,
    done: state === 'success',
    lineRecovery: operation.line_recovery,
    error: ['failed', 'cancelled'].includes(state)
      ? t(errors[operation.error_code] || errors.unknown_error) : '',
  }
}

function lineRecoveryFeedback(state, t) {
  const messages = {
    recovering: 'Restoring the original line after eSIM access…',
    started: 'The original line has been started. Check its registration status in Devices.',
    failed: 'The original line could not recover. Check its SIM and registration status in Devices.',
    cancelled: 'Original line recovery was cancelled because the device, SIM, or user settings changed.',
  }
  return messages[state] ? t(messages[state]) : ''
}

function isNonEuiccError(msg) {
  const s = String(msg || '')
  return /euicc_init|does not appear to be an eUICC|not an eUICC|ordinary USIM/i.test(s)
}

function notificationFeedback(status, t) {
  if (['pending', 'processing'].includes(status?.state)) {
    if (status.reason_code === 'flight_mode') {
      return t('The eSIM notification is pending. Click Load when the card bridge is ready.')
    }
    if (status.reason_code === 'baseband_initialization') {
      return t('Waiting for the modem to finish initialization before processing the eSIM notification.')
    }
    return t('Processing the eSIM notification…')
  }
  if (status?.state === 'failed') {
    const messages = {
      reader_busy: 'The reader remained busy; the eSIM notification is still pending.',
      card_unavailable: 'The card became unavailable while processing the eSIM notification.',
      reader_unavailable: 'The reader became unavailable while processing the eSIM notification.',
      process_error: 'The notification helper process failed; the notification is still pending.',
      network_transport: 'The notification could not reach the remote service; it is still pending.',
      remote_rejected: 'The remote service rejected the eSIM notification; it is still pending.',
      notification_timeout: 'eSIM notification processing reached its time limit; it is still pending.',
      interrupted: 'eSIM notification processing was interrupted; it is still pending.',
      unknown_error: 'eSIM notification processing failed for an unknown reason; it is still pending.',
    }
    const summary = t(messages[status.reason_code] || 'eSIM notification pending; click Load, then Process all to retry.')
    return `${summary} ${t('Stage: notification delivery · {attempts} attempt(s) · {seconds}s', {
      attempts: status.attempts || 0, seconds: Math.ceil((status.elapsed_ms || 0) / 1000),
    })}`
  }
  return ''
}

function recoveryFeedback(status, t) {
  if (!status || ['success', 'cancelled'].includes(status.state)) return ''
  if (status.phase === 'card_access') return t(status.state === 'failed'
    ? 'Card access recovery failed; profile state is still unconfirmed.'
    : status.state === 'waiting_flight_mode'
      ? 'Card access recovery will continue when flight mode is turned off; profile state is still unconfirmed.'
      : 'Recovering card access; profile state is still unconfirmed.')
  if (status.state === 'network_rejected') {
    const rejection = status.network_reject || {}
    return Number(rejection.cause_code) === 7
      ? t('The eSIM is readable, but LTE/EPS service was rejected (cause 7: EPS services not allowed).')
      : t('The eSIM is readable, but cellular service was rejected by the network.')
  }
  if (status.state === 'failed') {
    const messages = {
      modemmanager_timeout: 'The eSIM profile is enabled, but cellular recovery is incomplete because the modem query timed out.',
      modemmanager_unavailable: 'The eSIM profile is enabled, but cellular recovery is incomplete because the modem service is temporarily unavailable.',
    }
    if (Object.hasOwn(messages, status.error_code)) return t(messages[status.error_code])
    return t('The eSIM profile is enabled, but cellular recovery failed: {code}', {
      code: status.error_code || t('unknown error'),
    })
  }
  if (status.state === 'waiting_flight_mode') return t('Profile enabled; cellular initialization will continue when flight mode is turned off.')
  if (status.state === 'registering') return t('Profile enabled; applying automatic network selection and waiting for registration…')
  return t('Profile enabled; completing SIM and baseband initialization…')
}

function withNotificationStatus(list, iccid, status) {
  return list.map((se) => ({ ...se, profiles: (se.profiles || []).map((profile) => (
    profile.iccid === iccid ? { ...profile,
      notification_status: newerNotificationStatus(profile.notification_status, status) } : profile
  )) }))
}

function withRecoveryStatus(list, iccid, status) {
  return list.map((se) => ({ ...se, profiles: (se.profiles || []).map((profile) => (
    profile.iccid === iccid
      ? { ...profile, recovery_status: newerEsimRecovery(profile.recovery_status, status) } : profile
  )) }))
}

/** An empty reader fails euicc_init exactly like an ordinary USIM does, so without this the
 * UI accuses a perfectly good eSIM of not being one — the modem's virtual reader is empty
 * whenever its SIM bridge is down. Check this first: lpac reports both symptoms at once. */
function isNoCardError(msg) {
  const s = String(msg || '')
  return /SCARD_E_NO_SMARTCARD|SCARD_W_REMOVED_CARD|no smart ?card|card (is )?(absent|removed|not present)|SCardConnect/i.test(s)
}

function modemReaderGroup(name) {
  const match = String(name || '').match(/^(VoWiFi Modem .+?)\s+\d{2}\s+\d{2}$/)
  return match?.[1] || ''
}

/** One modem exposes three active VPCD readers plus a driver spare. They all address one
 * physical eUICC, so offering each as a separate download target invites duplicate installs. */
function collapseEsimReaders(cards) {
  const groups = new Map()
  for (const card of cards.filter((c) => c.present)) {
    const modem = modemReaderGroup(card.name)
    const key = modem ? `modem:${modem}` : `reader:${card.name}`
    const current = groups.get(key)
    if (!current || (!current.iccid && card.iccid)
      || (!!current.iccid === !!card.iccid && (card.index ?? 0) < (current.index ?? 0))) {
      groups.set(key, card)
    }
  }
  return [...groups.values()].sort((a, b) => (a.index ?? 0) - (b.index ?? 0))
}

function copyText(text, showToast, t) {
  if (!text) return
  navigator.clipboard?.writeText(text).then(
    () => showToast?.(t('Copied')),
    () => showToast?.(t('Copy failed')),
  )
}

function parseActivationCode(raw) {
  let s = (raw || '').trim()
  if (!s) return null
  if (/^LPA:/i.test(s)) s = s.slice(4)
  const parts = s.split('$')
  if (parts.length < 3 || parts[0] !== '1') return null
  return {
    smdp: parts[1] || '',
    matching_id: parts[2] || '',
    confirmation_required: parts[4] === '1',
  }
}

/** Decode a QR code from an image file entirely in the browser — the image never leaves the
 * gateway UI. Photos need native resolution for small modules while huge screenshots decode
 * faster downscaled, so a few sizes are attempted. */
async function decodeQrImage(file) {
  const jsQR = (await import('jsqr')).default
  const bitmap = await createImageBitmap(file)
  try {
    for (const max of [1500, 800, 3000]) {
      const scale = Math.min(1, max / Math.max(bitmap.width, bitmap.height))
      const w = Math.max(1, Math.round(bitmap.width * scale))
      const h = Math.max(1, Math.round(bitmap.height * scale))
      const canvas = document.createElement('canvas')
      canvas.width = w
      canvas.height = h
      const ctx = canvas.getContext('2d', { willReadFrequently: true })
      ctx.drawImage(bitmap, 0, 0, w, h)
      const pixels = ctx.getImageData(0, 0, w, h)
      const hit = jsQR(pixels.data, w, h, { inversionAttempts: 'attemptBoth' })
      if (hit?.data?.trim()) return hit.data.trim()
      if (scale === 1) break // retrying identical dimensions cannot find more
    }
  } finally {
    bitmap.close?.()
  }
  return null
}

function withEnabledProfile(list, iccid) {
  return list.map((se) => {
    const profiles = se.profiles || []
    if (!profiles.some((profile) => profile.iccid === iccid)) return se
    return {
      ...se,
      profiles: profiles.map((profile) => ({
        ...profile,
        profileState: profile.iccid === iccid ? 'enabled'
          : String(profile.profileState || '').toLowerCase() === 'enabled'
            ? 'disabled' : profile.profileState,
      })),
    }
  })
}

function StatePill({ state, pending = false, cached = false }) {
  const { t } = useI18n()
  const enabled = String(state || '').toLowerCase() === 'enabled'
  return (
    <span style={{
      fontSize: 11, fontWeight: 700, padding: '2px 8px', borderRadius: 999,
      flexShrink: 0, whiteSpace: 'nowrap',
      background: pending ? '#fef3c7' : enabled ? '#dcfce7' : 'var(--hover)',
      color: pending ? '#92400e' : enabled ? '#166534' : 'var(--text-dim)',
    }}>
      {t(pending ? 'Switching…' : enabled ? (cached ? 'Previously enabled' : 'Enabled')
        : String(state || '').toLowerCase() === 'disabled' ? (cached ? 'Previously disabled' : 'Disabled') : 'Unconfirmed')}
    </span>
  )
}

/** Match sigmo: nickname takes priority, else profileName. */
function profileDisplayName(p, fallback = 'Profile') {
  const nick = esimText(p.profileNickname).trim()
  if (nick) return nick
  return (esimText(p.profileName) || esimText(p.serviceProviderName) || fallback).trim() || fallback
}

function RenameModal({ profile, runningLine, busy, error, onClose, onSave, local = false }) {
  const { t } = useI18n()
  const [nick, setNick] = useState(() => local ? profile.local_label || '' : profileDisplayName(profile))
  useEffect(() => {
    setNick(local ? profile.local_label || '' : profileDisplayName(profile))
  }, [profile, local])
  if (!profile) return null
  return (
    <div style={{ position: 'fixed', inset: 0, background: '#0008', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 50 }}
      onClick={() => { if (!busy) onClose() }}>
      <div className="card" role="dialog" aria-modal="true" aria-label={t(local ? 'Local note' : 'Rename')}
        style={{ width: 360, maxWidth: '92vw', padding: 20 }} onClick={(e) => e.stopPropagation()}>
        <div style={{ fontWeight: 700, fontSize: 16, marginBottom: 6 }}>{t(local ? 'Local note' : 'Rename')}</div>
        <div style={{ fontSize: 12, color: 'var(--text-mute)', marginBottom: 14, wordBreak: 'break-all' }}>
          {profile.iccid}
        </div>
        {local && <p style={{ fontSize: 13, color: 'var(--text-dim)' }}>
          {t('Saved only on this gateway. WiFi Calling stays connected. Clear the note to show the card nickname.')}
        </p>}
        {!local && runningLine && <p style={{ fontSize: 13, color: 'var(--text-dim)' }}>
          {t('Renaming writes to the eSIM. Line {id} will stop briefly and restart after the attempt. Any current call will end.', { id: runningLine.id })}
        </p>}
        {error && <p className="u-error" role="alert">{error}</p>}
        <label className="u-field-stack u-esim-modal-field">
          <div>{t(local ? 'Local note' : 'Nickname')}</div>
          <input
            autoFocus
            disabled={busy}
            maxLength={local ? 120 : undefined}
            value={nick}
            onChange={(e) => setNick(e.target.value)}
            placeholder={t(local ? 'Local note' : 'Nickname')}
            style={{ width: '100%' }}
            onKeyDown={(e) => {
              if (busy) return
              if (e.key === 'Enter') onSave(nick.trim())
              if (e.key === 'Escape') onClose()
            }}
          />
        </label>
        <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
          <button className="btn btn-ghost" onClick={onClose} disabled={busy}>{t('Cancel')}</button>
          <button className="btn btn-primary u-update-action" style={{ minWidth: runningLine && !local ? 156 : undefined }}
            disabled={busy} onClick={() => onSave(nick.trim())}>
            {t(busy ? 'Saving…' : runningLine && !local ? 'Stop line and rename' : 'Update')}
          </button>
        </div>
      </div>
    </div>
  )
}

function ProgressBar({ step, done, error }) {
  const { t } = useI18n()
  const resolved = resolveDownloadStep(step)
  const idx = resolved ? DOWNLOAD_STEPS.findIndex(([k]) => k === resolved) : -1
  // Unknown steps (cancel_session, started) must NOT fall back to index 0 — that looked like a jump to step 1.
  const cur = done ? DOWNLOAD_STEPS.length : (idx >= 0 ? idx : (step === 'started' ? 0 : -1))
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      {DOWNLOAD_STEPS.map(([k, label], i) => {
        const finished = done || (cur >= 0 && i < cur)
        const active = !done && !error && cur >= 0 && i === cur
        const failed = !!error && cur >= 0 && i === cur
        const color = failed ? '#ef4444' : finished ? '#22c55e' : active ? '#eab308' : 'var(--border-strong)'
        return (
          <div key={k} style={{ display: 'flex', alignItems: 'center', gap: 10, fontSize: 13 }}>
            <span style={{
              width: 18, height: 18, borderRadius: 999, background: color,
              color: '#fff', display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
              fontSize: 11, fontWeight: 700, flexShrink: 0,
            }}>
              {finished ? '✓' : failed ? '!' : active ? '…' : i + 1}
            </span>
            <span style={{ color: finished || active || failed ? 'var(--text)' : 'var(--text-mute)', fontWeight: active || failed ? 700 : 500 }}>
              {t(label)}
            </span>
          </div>
        )
      })}
    </div>
  )
}

function formatBytes(bytes) {
  if (bytes == null || Number.isNaN(Number(bytes))) return '—'
  const n = Number(bytes)
  if (n === 0) return '0 B'
  const k = 1024
  const sizes = ['B', 'KiB', 'MiB', 'GiB']
  const i = Math.min(sizes.length - 1, Math.floor(Math.log(n) / Math.log(k)))
  return `${Math.round((n / k ** i) * 100) / 100} ${sizes[i]}`
}

function seTarget(reader, se) {
  return {
    reader,
    se_id: se?.id || se?.seId,
    aid: se?.aid || undefined,
  }
}

function DownloadModal({ reader, ses, imeiDefault, onClose, onStarted, showToast, active = true, runningLine, card }) {
  const { t } = useI18n()
  const dual = (ses || []).length > 1
  const [mode, setMode] = useState('code') // code | manual
  const [activation, setActivation] = useState('')
  const [smdp, setSmdp] = useState('')
  const [matchingId, setMatchingId] = useState('')
  const [confirmation, setConfirmation] = useState('')
  const [imei, setImei] = useState(imeiDefault || '')
  const [seId, setSeId] = useState(dual ? '' : (ses?.[0]?.id || 'default'))
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [qrBusy, setQrBusy] = useState(false)
  const fileInput = useRef(null)

  useEffect(() => {
    const parsed = parseActivationCode(activation)
    if (parsed) {
      setSmdp(parsed.smdp)
      setMatchingId(parsed.matching_id)
    }
  }, [activation])

  const readQr = async (file) => {
    if (!file || qrBusy) return
    setErr('')
    setQrBusy(true)
    try {
      const text = await decodeQrImage(file)
      if (!text) {
        setErr(t('No QR code found in the image.'))
        return
      }
      if (!parseActivationCode(text)) {
        setErr(t('The QR code is not an eSIM activation code: {text}', { text: text.slice(0, 80) }))
        return
      }
      setMode('code')
      setActivation(text)
      showToast?.(t('Activation code recognized'))
    } catch {
      setErr(t('Could not read that image.'))
    } finally {
      setQrBusy(false)
    }
  }
  const readQrRef = useRef(readQr)
  readQrRef.current = readQr

  useEffect(() => { // a pasted screenshot anywhere in the dialog counts as a QR upload
    if (!active) return undefined
    const onPaste = (e) => {
      const item = Array.from(e.clipboardData?.items || []).find((i) => i.type.startsWith('image/'))
      if (item) {
        e.preventDefault()
        readQrRef.current(item.getAsFile())
      }
    }
    window.addEventListener('paste', onPaste)
    return () => window.removeEventListener('paste', onPaste)
  }, [active])

  const submit = async () => {
    setErr('')
    if (dual && !seId) return setErr(t('Select which eUICC (SE) to install onto.'))
    const body = {
      reader,
      se_id: seId || ses?.[0]?.id || 'default',
      imei: imei.trim() || undefined,
      confirmation_code: confirmation.trim() || undefined,
    }
    if (mode === 'code') {
      if (!activation.trim()) return setErr(t('Paste an activation code (LPA:1$…).'))
      body.activation_code = activation.trim()
    } else {
      if (!smdp.trim()) return setErr(t('SM-DP+ address is required.'))
      body.smdp = smdp.trim()
      body.matching_id = matchingId.trim() || undefined
    }
    if (runningLine) {
      Object.assign(body, { resume_line_id: String(runningLine.id), expected_iccid: card?.iccid,
        expected_generation: card?.generation })
    }
    setBusy(true)
    try {
      const result = await api.esimDownload(body)
      onStarted?.(result?.operation)
      onClose()
    } catch (e) {
      setErr([e.message, lineRecoveryFeedback(e.data?.detail?.line_recovery, t)].filter(Boolean).join(' '))
    }
    setBusy(false)
  }

  return (
    <div style={{ position: 'fixed', inset: 0, background: '#0008', display: 'flex', alignItems: 'center', justifyContent: 'center', zIndex: 50 }}
      onClick={onClose}>
      <div className="card u-esim-dialog" style={{ width: 480, maxWidth: '92vw', padding: 20 }} onClick={(e) => e.stopPropagation()}
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => { e.preventDefault(); const f = e.dataTransfer?.files?.[0]; if (f?.type?.startsWith('image/')) readQr(f) }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
          <h2 style={{ margin: 0, fontSize: 18 }}>{t('Download eSIM')}</h2>
          <button className="btn btn-ghost" onClick={onClose}>✕</button>
        </div>
        {dual && (
          <div style={{ marginBottom: 14 }}>
            <div style={{ fontSize: 12, color: 'var(--text-mute)', marginBottom: 6 }}>eUICC</div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {(ses || []).map((se, i) => {
                const selected = seId === se.id
                return (
                  <button
                    key={se.id}
                    type="button"
                    onClick={() => setSeId(se.id)}
                    style={{
                      display: 'block', width: '100%', textAlign: 'left', cursor: 'pointer',
                      border: `1px solid ${selected ? 'var(--primary)' : 'var(--border)'}`,
                      borderRadius: 10, padding: '8px 10px',
                      background: selected ? 'color-mix(in srgb, var(--primary) 8%, var(--panel))' : 'transparent',
                      color: 'inherit', font: 'inherit',
                    }}
                  >
                    <span style={{ display: 'block', fontFamily: 'ui-monospace, monospace', fontSize: 12, wordBreak: 'break-all' }}>
                      {se.eid || `SE${i + 1} (${t('no EID')})`}
                    </span>
                    <span style={{ display: 'block', fontSize: 12, color: 'var(--text-mute)', marginTop: 2 }}>
                      {se.label || `SE${i + 1}`} · {t('Storage remaining')} {formatBytes(se.freeSpace)}
                    </span>
                  </button>
                )
              })}
            </div>
          </div>
        )}
        <div style={{ display: 'flex', gap: 8, marginBottom: 12 }}>
          {[['code', 'Activation code'], ['manual', 'Manual']].map(([k, label]) => (
            <button key={k} className="btn" onClick={() => setMode(k)}
              style={{ background: mode === k ? 'var(--primary)' : 'var(--hover)', color: mode === k ? '#fff' : 'var(--text-soft)' }}>
              {t(label)}
            </button>
          ))}
        </div>
        {mode === 'code' ? (
          <>
            <label className="u-field-stack u-esim-modal-field">
              <div>{t('LPA activation code')}</div>
              <textarea value={activation} onChange={(e) => setActivation(e.target.value)} rows={3}
                placeholder="LPA:1$smdp.example.com$MATCHING-ID"
                style={{ width: '100%', resize: 'vertical' }} />
            </label>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 12, flexWrap: 'wrap' }}>
              <input ref={fileInput} type="file" accept="image/*" style={{ display: 'none' }}
                onChange={(e) => { readQr(e.target.files?.[0]); e.target.value = '' }} />
              <button type="button" className="btn btn-ghost u-upload-action" disabled={qrBusy} onClick={() => fileInput.current?.click()}>
                {t(qrBusy ? 'Reading QR…' : 'Upload QR image')}
              </button>
              <span style={{ fontSize: 12, color: 'var(--text-mute)' }}>{t('or paste / drop a QR screenshot into this dialog')}</span>
            </div>
          </>
        ) : (
          <>
            <label className="u-field-stack u-esim-modal-field">
              <div>SM-DP+</div>
              <input value={smdp} onChange={(e) => setSmdp(e.target.value)} placeholder="smdp.example.com" style={{ width: '100%' }} />
            </label>
            <label className="u-field-stack u-esim-modal-field">
              <div>{t('Matching ID')}</div>
              <input value={matchingId} onChange={(e) => setMatchingId(e.target.value)} style={{ width: '100%' }} />
            </label>
          </>
        )}
        <label className="u-field-stack u-esim-modal-field">
          <div>{t('Confirmation code (optional)')}</div>
          <input value={confirmation} onChange={(e) => setConfirmation(e.target.value)} style={{ width: '100%' }} />
        </label>
        <label className="u-field-stack u-esim-modal-field">
          <div>
            IMEI {t(imeiDefault ? '(from matched line — editable)' : '(optional)')}
          </div>
          <input value={imei} onChange={(e) => setImei(e.target.value)} placeholder={t('15-digit IMEI')} style={{ width: '100%' }} />
        </label>
        {err && <div style={{ color: '#ef4444', fontSize: 13, marginBottom: 10 }}>{err}</div>}
        <div style={{ display: 'flex', gap: 8, justifyContent: 'flex-end' }}>
          <button className="btn btn-ghost" onClick={onClose}>{t('Cancel')}</button>
          <button className="btn btn-primary u-download-action" disabled={busy || (dual && !seId)} onClick={submit}>
            {t(busy ? 'Starting…' : 'Download')}
          </button>
        </div>
      </div>
    </div>
  )
}

function instanceForCard(card, instances) {
  if (!card) return null
  if (card.matched != null) {
    const byId = instances.find((i) => String(i.id) === String(card.matched))
    if (byId) return byId
  }
  if (card.iccid) {
    return instances.find((i) => i.iccid && i.iccid === card.iccid) || null
  }
  return null
}

function isLineRunning(inst) {
  const st = inst?.status?.state
  return !!(st && st !== 'STOPPED')
}

class EsimViewBoundary extends React.Component {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }
  render() {
    if (!this.state.failed) return this.props.children
    const { t } = this.props
    return <div className="card" style={{ padding: 20 }} role="alert">
      <p>{t('The eSIM view could not be displayed. Reloading this view will not repeat a download or profile switch.')}</p>
      <button className="btn btn-primary" onClick={() => this.setState({ failed: false })}>{t('Reload view')}</button>
    </div>
  }
}

export default function Esim(props) {
  const { t } = useI18n()
  return <EsimViewBoundary t={t}><EsimView {...props}/></EsimViewBoundary>
}

function EsimView({ cards, devices = [], instances, refresh, subscribe, showToast, initialLoading, loadErrors, pageVisible = true }) {
  const { t } = useI18n()
  const present = useMemo(
    () => collapseEsimReaders(cards),
    [cards],
  )
  const [reader, setReader] = useState('')
  const [status, setStatus] = useState(null)
  const [statusLoading, setStatusLoading] = useState(true)
  const [statusError, setStatusError] = useState(false)
  const [ses, setSes] = useState([])
  const [meta, setMeta] = useState({ imei: '' })
  const [loaded, setLoaded] = useState(false)
  const [emptyReason, setEmptyReason] = useState('not-euicc') // why no chip was found
  const [cachedAt, setCachedAt] = useState(0)
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState('')
  const [showDl, setShowDl] = useState(false)
  const [dl, setDl] = useState(null) // {step, event, metadata, error, done}
  const [renameTarget, setRenameTarget] = useState(null) // { se, profile }
  const [readFeedback, setReadFeedback] = useState('')
  const [renameStatus, setRenameStatus] = useState(null)
  const renameBusy = useRef(false)
  const nicknameRequest = useRef(null)
  const [busyOp, setBusyOp] = useState('')
  const [profileSwitch, setProfileSwitch] = useState(null) // { iccid, phase }
  const viewOwner = useRef(null)
  const readRequest = useRef(null)
  const liveReadOwner = useRef(null)
  const switchRequest = useRef(null)
  const [cachePending, setCachePending] = useState(false)
  const [cacheRevision, setCacheRevision] = useState(0)
  const liveCard = present.find(c => c.name === reader)
  const retainedView = canRetainEsimView(viewOwner.current, reader, liveCard, devices)
  const readerOptions = !liveCard && retainedView
    ? [...present, { ...viewOwner.current.card, present: false, iccid: '', identity_state: 'pending' }]
    : present

  // Background downloads and profile switches are server-owned and remain visible after
  // returning. A not-yet-submitted modal is only a local draft, so leaving the page closes it
  // instead of retaining an eUICC choice or activation data in a hidden view.
  useEffect(() => {
    if (!pageVisible) {
      setShowDl(false)
      if (!renameBusy.current) setRenameTarget(null)
    }
  }, [pageVisible])

  useEffect(() => {
    if (!reader && present[0]) setReader(present[0].name)
    if (reader && !present.find((c) => c.name === reader) && !retainedView && present[0]) setReader(present[0].name)
  }, [present, reader, retainedView])

  const selectedCard = liveCard
  const selectedDevice = devices.find((device) => (
    String(device.id || '') === String(selectedCard?.hardware_id || (retainedView && viewOwner.current?.hardwareId) || '')
  ))
  const viewNow = useRef(null)
  viewNow.current = { reader, card: selectedCard, devices }
  const rememberView = useCallback((list) => {
    const current = viewNow.current
    const device = current.devices.find(item => item.id === current.card?.hardware_id)
    if (list.length && current.card) viewOwner.current = {
      reader: current.reader, card: current.card, hardwareId: device?.id,
      hardwareGeneration: device?.hardware_generation,
      profileIds: list.flatMap(se => (se.profiles || []).map(p => p.iccid)),
    }
  }, [])
  const identityKey = JSON.stringify([reader, selectedCard?.iccid, selectedCard?.generation,
    selectedCard?.hardware_id, selectedDevice?.hardware_generation, selectedDevice?.present === false])
  const session = useRef({ key: identityKey, serial: 0, mounted: true })
  if (session.current.key !== identityKey) {
    session.current = { key: identityKey, serial: session.current.serial + 1, mounted: true }
  }
  const requestSerial = useRef(0)
  useEffect(() => {
    session.current.mounted = true
    return () => { session.current.mounted = false; requestSerial.current += 1 }
  }, [])
  const matchedInst = useMemo(
    () => instanceForCard(selectedCard, instances),
    [selectedCard, instances],
  )
  const lineRunning = isLineRunning(matchedInst)
  useEffect(() => { setReadFeedback('') }, [reader, selectedCard?.iccid])
  const imeiDefault = meta.imei || matchedInst?.imei || ''
  const dual = ses.length > 1

  // The 409 guard is authoritative about which line holds the reader; the local
  // lineRunning view can be stale (e.g. right after a profile switch auto-started a
  // line). On 409 offer to stop the blocking line, wait for the engine to actually
  // exit, then retry once.
  const waitLineStopped = async (id, timeoutMs = 30000) => {
    const deadline = Date.now() + timeoutMs
    for (;;) {
      const list = await api.instances()
      const inst = (list || []).find((x) => String(x.id) === String(id))
      if (!inst || !isLineRunning(inst)) return
      if (Date.now() > deadline) {
        throw new Error(t('Line {id} did not stop in time', { id }))
      }
      await new Promise((resolve) => setTimeout(resolve, 1000))
    }
  }
  const withEngineGuardRetry = async (fn, alreadyStoppedId) => {
    try {
      return await fn()
    } catch (e) {
      const d = e?.data?.detail
      if (!(e?.status === 409 && d && typeof d === 'object'
            && d.code === 'engine_running' && d.instance_id)) {
        throw e
      }
      if (String(alreadyStoppedId || '') !== String(d.instance_id)) {
        const ok = confirm(t('Line {id} is running on this reader and blocks this eUICC operation. Stop the line and continue?', { id: d.instance_id }))
        if (!ok) throw e
        await api.stop(d.instance_id)
      }
      await waitLineStopped(d.instance_id)
      return fn()
    }
  }
  const profiles = useMemo(
    () => ses.flatMap((se) => se.profiles || []),
    [ses],
  )
  const notifications = useMemo(
    () => ses.flatMap((se) => se.notifications || []),
    [ses],
  )
  const notificationReadFailed = loaded && ses.some(se => se.notifications_loaded === false)
  const deferredNotification = profiles.some(profile =>
    notificationReaderFailureRecovered(profile, selectedDevice, selectedCard))
  const hasEuicc = ses.some((se) => se.eid || se.chip || (se.profiles || []).length)
  const downloadActive = !!dl && !dl.done && !dl.error
  const switchActive = ['switching', 'recovering', 'notifying', 'starting', 'retrying'].includes(profileSwitch?.phase)
    || dl?.lineRecovery === 'recovering'
  const profileActionsBlocked = !liveCard || cachePending || loading || downloadActive
    || ((cachedAt > 0 || !loaded) && ['pending', 'reading', 'failed'].includes(selectedCard?.identity_state))
  const notificationActionsBlocked = !!busyOp || switchActive || profileActionsBlocked
  const targetProfile = profiles.find(p => p.iccid === profileSwitch?.iccid)
  const targetLabel = targetProfile ? esimText(targetProfile.local_label) || profileDisplayName(targetProfile) : ''

  useEffect(() => {
    if (switchActive && lineRunning && selectedCard?.iccid === profileSwitch?.iccid) {
      setProfileSwitch((current) => ({ ...current, phase: 'started' }))
    }
  }, [switchActive, lineRunning, selectedCard?.iccid, profileSwitch?.iccid])

  // Lightweight: lpac presence only — never touch the card on page enter / reader switch.
  useEffect(() => {
    let cancelled = false
    api.esimStatus().then((st) => {
      if (!cancelled) { setStatus(st); setStatusError(false) }
    }).catch(() => {
      if (!cancelled) setStatusError(true)
    }).finally(() => { if (!cancelled) setStatusLoading(false) })
    return () => { cancelled = true }
  }, [])

  useEffect(() => {
    const retainedRead = canRetainEsimRead(readRequest.current, viewNow.current)
    const matchedLiveRead = matchesLiveEsimRead(liveReadOwner.current, viewNow.current)
    if (retainedRead || matchedLiveRead) return
    if (readRequest.current) setBusyOp('')
    readRequest.current = null
    liveReadOwner.current = null
    const retainedNickname = canRetainEsimView(
      nicknameRequest.current, reader, selectedCard, devices)
    if (nicknameRequest.current && !retainedNickname) {
      nicknameRequest.current = null
      renameBusy.current = false
      setBusyOp('')
    }
    setLoading(false)
    if (!retainedView) {
      setBusyOp('')
      setSes([])
      setMeta({ imei: '' })
      setDl(null)
      setProfileSwitch(null)
      switchRequest.current = null
      viewOwner.current = null
    } else {
      setSes(list => list.map(se => ({ ...se, notifications: [], notifications_loaded: false })))
    }
    setLoaded(false)
    setCachedAt(0)
    setErr('')
    if (!retainedNickname) {
      setRenameTarget(null)
      setRenameStatus(null)
    }
    setCachePending(true)
  }, [identityKey])

  // Download jobs are owned by Control, not this page or WebSocket connection. Rehydrate the
  // safe snapshot after navigation/reload and poll while active so a missed WS completion is
  // still visible. Generation fencing prevents an old card's result landing on a replacement.
  useEffect(() => {
    if (!reader) return undefined
    let cancelled = false, timer
    const owner = session.current
    const poll = async () => {
      try {
        const result = await api.esimDownloadOperation(reader)
        if (cancelled || owner !== session.current || !owner.mounted) return
        const operation = result?.operation
        if (operation?.generation != null && selectedCard?.generation != null
            && operation.generation !== selectedCard.generation) {
          // Channel recovery can publish the refreshed card before its final job snapshot.
          // Keep polling without showing the previous generation's result.
          timer = setTimeout(poll, 1000)
          return
        }
        const restored = downloadFromOperation(operation, t)
        if (restored && !isDownloadDismissed(restored.operationId)) setDl(restored)
        if (['running', 'cancelling'].includes(operation?.state) || operation?.line_recovery === 'recovering'
            || (restored?.done && !operation.line_recovery)) {
          timer = setTimeout(poll, 1000)
        }
      } catch {
        if (!cancelled) timer = setTimeout(poll, 2000)
      }
    }
    void poll()
    return () => { cancelled = true; clearTimeout(timer) }
  }, [reader, identityKey, selectedCard?.generation, dl?.operationId, t])

  const closeDownload = useCallback(() => {
    setDl(current => dismissDownload(current) ? null : current)
  }, [])
  const autoDismissDownload = shouldAutoDismissDownload(dl)
  useEffect(() => {
    if (!pageVisible || !autoDismissDownload) return undefined
    const timer = setTimeout(() => setDl(current => (
      shouldAutoDismissDownload(current) && dismissDownload(current) ? null : current
    )), 5000)
    return () => clearTimeout(timer)
  }, [pageVisible, autoDismissDownload, dl?.operationId])

  // Without a fresh read, show the gateway's persisted last read for this card (matched
  // server-side by the inserted card's ICCID) so switching profiles does not force a
  // stop-line read first — and the cache works from any browser.
  useEffect(() => {
    if (!pageVisible || loading || !reader || (loaded && !cachePending) || readRequest.current) return
    let cancelled = false, timer
    const owner = session.current
    const serial = requestSerial.current
    const poll = async () => {
      try {
        const r = await boundedRead(signal => api.esimChipCached(reader, undefined, signal))
        if (cancelled || owner !== session.current || !owner.mounted || serial !== requestSerial.current
            || readRequest.current || liveReadOwner.current) return
        if (r?.cached && (r.generation == null || r.generation === viewNow.current.card?.generation)) {
          const list = r.ses || []
          rememberView(list)
          setSes(list)
          setMeta({ imei: r.imei || '' })
          setCachedAt((r.ts || 0) * 1000)
          setCachePending(false)
          return
        }
      } catch { /* Reader recovery can temporarily make this cache unavailable. */ }
      if (!cancelled && owner === session.current && owner.mounted && serial === requestSerial.current) {
        timer = setTimeout(poll, 2000)
      }
    }
    void poll()
    return () => { cancelled = true; clearTimeout(timer) }
  }, [pageVisible, loaded, loading, reader, identityKey, cacheRevision, rememberView])

  // A missed completion event must not preserve an old warning until navigation.
  // This endpoint reads only the server cache, never the reader or its ownership.
  useEffect(() => {
    if (!reader || !pageVisible) return undefined
    let cancelled = false, timer
    const owner = session.current
    const poll = async () => {
      const serial = requestSerial.current
      try {
        const result = await boundedRead(signal => api.esimChipCached(reader, undefined, signal))
        if (cancelled || owner !== session.current || !owner.mounted || serial !== requestSerial.current
            || readRequest.current) return
        // This is a profile-scoped cache merge.  A reader generation can advance during
        // bridge recovery or a service restart while the physical card remains inserted;
        // discard only mismatched profiles in mergeNotificationSnapshot, rather than
        // dropping the whole snapshot and leaving an old operation warning on screen.
        setSes(list => mergeNotificationSnapshot(list, result))
      } catch { /* Keep the last outcome until a successful, same-card snapshot arrives. */ }
      finally {
        if (!cancelled && owner === session.current && owner.mounted) timer = setTimeout(poll, 10000)
      }
    }
    timer = setTimeout(poll, 10000)
    return () => { cancelled = true; clearTimeout(timer) }
  }, [reader, identityKey, selectedCard?.generation, pageVisible])

  const loadAll = useCallback(async (readBody = null) => {
    if (!reader || session.current.key !== identityKey) return
    const owner = session.current
    const serial = ++requestSerial.current
    const request = readBody ? esimReadOwner(viewNow.current) : null
    const current = generation => session.current.mounted && serial === requestSerial.current
      && (owner === session.current || (request && readRequest.current === request
        && acceptsEsimReadResult(request, generation, viewNow.current)))
    liveReadOwner.current = null
    setLoading(true)
    setErr('')
    setSes([])
    setMeta({ imei: '' })
    try {
      const st = await api.esimStatus()
      if (!current()) return
      setStatus(st)
      setStatusError(false)
      setStatusLoading(false)
      if (!st.available) {
        setErr(t('lpac is not installed. Run "sudo ./install.sh build-lpac" on the host.'))
        setLoaded(false)
        return
      }
      // One call loads every SE (chip + profiles + notifications).
      readRequest.current = request
      const c = readBody ? await api.esimRead(readBody) : await api.esimChip(reader)
      if (!current(c.generation)) return
      if (readBody) {
        liveReadOwner.current = { ...request, generation: c.generation }
        setReadFeedback(lineRecoveryFeedback(c.line_recovery, t))
      }
      const list = c.ses || []
      rememberView(list)
      setSes(list)
      setCachePending(false)
      setMeta({ imei: c.imei || '' })
      const seErr = list.map((s) => s.error).filter(Boolean)
      setEmptyReason(seErr.some((m) => isNoCardError(m)) ? 'no-card' : 'not-euicc')
      if (!list.length) {
        setErr('')
      } else if (list.every((s) => s.error) && seErr.every((m) => isNonEuiccError(m))) {
        setErr('')
      } else if (list.every((s) => s.error)) {
        setErr(seErr[0] || t('eUICC load failed'))
      } else {
        setErr('')
      }
      setLoaded(true)
      setCachedAt(0)
    } catch (e) {
      if (!current(e.data?.detail?.generation)) return
      if (readBody) setReadFeedback(lineRecoveryFeedback(e.data?.detail?.line_recovery, t))
      // Non-eUICC cards surface as a calm empty state, not a red error banner.
      setEmptyReason(isNoCardError(e.message) ? 'no-card' : 'not-euicc')
      setErr(isNonEuiccError(e.message) || isNoCardError(e.message) ? '' : e.message)
      setSes([])
      setMeta({ imei: '' })
      setLoaded(true)
    } finally {
      if (serial === requestSerial.current && session.current.mounted) {
        if (request && readRequest.current === request && owner !== session.current
            && !liveReadOwner.current) {
          setLoaded(false)
          setCachePending(true)
        }
        if (readRequest.current === request) readRequest.current = null
        setLoading(false)
      }
    }
  }, [reader, identityKey, t])

  /** One-click profile switch: stops the running line first when needed; the line matching
   * the newly enabled profile is started again by auto-provisioning. Works from the cached
   * view, so no fresh exclusive read is required. */
  const switchProfile = async (p, se) => {
    const owner = session.current
    const request = { reader, iccid: p.iccid }
    switchRequest.current = request
    const current = () => owner.mounted && session.current.mounted && switchRequest.current === request
      && viewNow.current.reader === reader
      && (owner === session.current || canRetainEsimView(viewOwner.current, reader, viewNow.current.card, viewNow.current.devices))
    const title = profileDisplayName(p, t('Profile'))
    const target = seTarget(reader, se)
    setBusyOp('Enable')
    setProfileSwitch({ iccid: p.iccid, phase: 'switching' })
    setErr('')
    try {
      if (lineRunning && matchedInst) {
        await api.stop(matchedInst.id)
      }
      if (owner !== session.current) return
      const res = await api.esimEnable(p.iccid, target)
      if (!current()) return
      // The confirmed WebSocket event normally updates this as soon as lpac succeeds. Keep
      // the response path as a fallback for a reconnecting browser.
      if (res?.card?.identity_state === 'confirmed' && res.card.iccid === p.iccid) {
        setSes((list) => withEnabledProfile(list, p.iccid))
      }
      if (res?.notification_status) {
        setSes((list) => withNotificationStatus(list, p.iccid, res.notification_status))
      }
      if (res?.cellular_recovery) {
        setSes((list) => withRecoveryStatus(list, p.iccid, res.cellular_recovery))
      }
      if (res?.subscription_pending) {
        setProfileSwitch({ iccid: p.iccid, phase: 'deferred' })
        setErr('')
      } else if (res?.recovery_error) {
        // The eUICC switched but the line did not come back on its own — say exactly
        // that, so the user starts the line instead of retrying an already-done switch.
        setErr(t('Switched to {name}, but its line could not start automatically: {error}', { name: title, error: res.recovery_error }))
        setProfileSwitch({ iccid: p.iccid, phase: 'error' })
        showToast?.(t('Profile switched — check the line for {name}', { name: title }))
      } else if (res?.recovery_skipped === 'vowifi_disabled') {
        setProfileSwitch({ iccid: p.iccid, phase: 'disabled' })
      } else if (res?.recovery_pending) {
        setProfileSwitch((current) => (
          current?.iccid === p.iccid && ['retrying', 'started', 'error'].includes(current.phase)
            ? current : { iccid: p.iccid, phase: 'starting' }
        ))
        showToast?.(t('Profile switched — its line is starting automatically'))
      } else {
        setProfileSwitch({ iccid: p.iccid, phase: 'started' })
        showToast?.(t('Switched to {name} — its line starts automatically', { name: title }))
      }
    } catch (e) {
      if (!current()) return
      const message = esimErrorMessage(e, t)
      showToast?.(message)
      setErr(e.data?.detail?.diagnostic ? '' : message)
      if (e.data?.detail?.diagnostic) {
        setSes(list => list.map(item => ({ ...item, profiles: (item.profiles || []).map(profile =>
          item.id === se.id && profile.iccid === p.iccid
            ? { ...profile, operation_status: { state: 'failed', error: e.data.detail, updated_at: Date.now() / 1000 } }
            : profile) })))
      }
      setProfileSwitch({ iccid: p.iccid, phase: 'error' })
      // The request can fail after the card already switched; resync from the gateway's
      // persisted view instead of leaving the stale optimistic-free state on screen.
      const serial = requestSerial.current
      api.esimChipCached(reader).then((r) => {
        if (current() && serial === requestSerial.current && r?.cached) {
          liveReadOwner.current = null
          setSes(r.ses || [])
          setCachedAt((r.ts || 0) * 1000)
          setLoaded(false)
        }
      }).catch(() => {})
    }
    if (current()) {
      setBusyOp('')
      setCacheRevision(value => value + 1)
    }
    await refresh?.()
  }

  const requestLoad = useCallback(async () => {
    if (!reader || loading || busyOp || switchActive || downloadActive) return
    const body = { reader, expected_iccid: selectedCard?.iccid, expected_generation: selectedCard?.generation }
    if (lineRunning && matchedInst) body.resume_line_id = String(matchedInst.id)
    setReadFeedback('')
    await loadAll(body)
    await refresh?.()
  }, [reader, loading, busyOp, switchActive, downloadActive, lineRunning, matchedInst, selectedCard, loadAll, refresh])

  const requestDownload = useCallback(async () => {
    if (!reader || busyOp || switchActive) return
    setShowDl(true)
  }, [reader, busyOp, switchActive])

  useEffect(() => {
    if (!subscribe) return undefined
    const owner = session.current
    return subscribe((msg) => {
      if (owner !== session.current || !owner.mounted) return
      if (msg.generation != null && msg.generation !== selectedCard?.generation) return
      if (msg.type === 'esim_notification_status') {
        if (msg.reader !== reader) return
        setSes((list) => withNotificationStatus(list, msg.iccid, msg.notification_status))
        return
      }
      if (msg.type === 'esim_recovery_status') {
        if (msg.reader && msg.reader !== reader) return
        setSes((list) => withRecoveryStatus(list, msg.iccid, msg.recovery_status))
        return
      }
      if (msg.type === 'esim_notifications') {
        if (reader && msg.reader && msg.reader !== reader) return
        setSes(list => applyNotificationChange(list, msg))
        return
      }
      if (msg.type === 'esim_profile') {
        if (reader && msg.reader && msg.reader !== reader) return
        if (msg.profile_state === 'enabled' && msg.iccid === selectedCard?.iccid) {
          setSes((list) => withEnabledProfile(list, msg.iccid))
        }
        if (msg.event === 'switching') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'switching' })
        } else if (msg.event === 'enabled') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'recovering' })
        } else if (msg.event === 'notifying') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'notifying' })
        } else if (msg.event === 'recovery_retry') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'retrying' })
        } else if (msg.event === 'line_started') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'started' })
          refresh?.()
        } else if (msg.event === 'line_disabled') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'disabled' })
          refresh?.()
        } else if (msg.event === 'initialization_pending') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'deferred' })
          setErr('')
          refresh?.()
        } else if (msg.event === 'recovery_error') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'error' })
          setErr(t('The profile is enabled, but automatic line recovery failed. Start the line from Devices.'))
          refresh?.()
        } else if (msg.event === 'switch_failed' || msg.event === 'recovery_cancelled') {
          setProfileSwitch({ iccid: msg.iccid, phase: 'error' })
        }
        return
      }
      if (msg.type !== 'esim_download') return
      if (reader && msg.reader && msg.reader !== reader) return
      if (isDownloadDismissed(msg.operation_id)) return
      const updateDownload = update => setDl(current => {
        if (!acceptDownloadEvent(current, msg)) return current
        const sameJob = current?.operationId === msg.operation_id ? current : null
        return { ...update(sameJob), operationId: msg.operation_id }
      })
      if (msg.event === 'started') {
        updateDownload((current) => ({ ...(current || {}), operationId: msg.operation_id
          || current?.operationId, step: 'started', event: 'started', done: false }))
      } else if (msg.event === 'progress' || msg.event === 'preview') {
        // lpac emits cancel_session progress on failure — ignore non-pipeline steps so the bar
        // does not jump back to step 1 before the error event arrives.
        const known = resolveDownloadStep(msg.step)
        updateDownload((d) => ({
          ...(d || {}),
          step: known || d?.step || 'started',
          event: msg.event,
          metadata: msg.metadata || msg.data || d?.metadata,
          done: false,
        }))
      } else if (msg.event === 'completed') {
        updateDownload((d) => ({ ...(d || {}), step: 'completed', event: 'completed', done: true, result: msg.result }))
        showToast?.(t('Profile downloaded'))
        // The backend still owns reader recovery. Refresh only its cache here.
        const serial = requestSerial.current
        api.esimChipCached(reader).then(r => {
          if (owner === session.current && owner.mounted && serial === requestSerial.current && r?.cached) {
            liveReadOwner.current = null
            setSes(r.ses || []); setCachedAt((r.ts || 0) * 1000)
          }
        }).catch(() => {})
        refresh?.()
      } else if (msg.event === 'error') {
        // Prefer lpac failing function name when it maps to a pipeline step; else keep last progress.
        const known = resolveDownloadStep(msg.step)
        updateDownload((d) => ({
          ...(d || {}),
          step: known || resolveDownloadStep(d?.step) || d?.step || 'started',
          event: 'error',
          error: msg.error,
          done: false,
        }))
        showToast?.(msg.error || t('Download failed'))
      } else if (msg.event === 'cancelling') {
        updateDownload((d) => ({ ...(d || {}), event: 'cancelling' }))
      }
    })
  }, [subscribe, reader, identityKey, selectedCard?.iccid, selectedCard?.generation, loadAll, refresh, showToast, t])

  const stopLine = async () => {
    const owner = session.current
    const current = () => owner === session.current && owner.mounted
    if (!matchedInst) return
    setBusyOp('stop')
    try {
      await api.stop(matchedInst.id)
      if (!current()) return
      showToast?.(t('Line {id} stopped', { id: matchedInst.id }))
      await refresh?.()
    } catch (e) {
      if (!current()) return
      showToast?.(e.message)
    }
    if (current()) setBusyOp('')
  }

  const runProfileOp = async (label, fn) => {
    const owner = session.current
    const current = () => owner === session.current && owner.mounted
    if (switchActive) return
    setBusyOp(label)
    setErr('')
    try {
      await fn()
      if (!current()) return
      showToast?.(t('{action} OK', { action: t(label) }))
      await loadAll()
      await refresh?.()
    } catch (e) {
      if (!current()) return
      const message = esimErrorMessage(e, t)
      showToast?.(message)
      setErr(e.data?.detail?.diagnostic ? '' : message)
      // The cache contains the last safe card result even if monitor re-detection
      // changes the reader generation before the browser receives this response.
      api.esimChipCached(reader).then(r => {
        if (current()) setSes(list => mergeNotificationSnapshot(list, r))
      }).catch(() => {})
    }
    if (current()) setBusyOp('')
  }

  const runNotificationOp = async (label, targets, seq) => {
    if (notificationActionsBlocked || readRequest.current) return
    const owner = session.current
    const request = esimReadOwner(viewNow.current)
    readRequest.current = request
    requestSerial.current += 1
    let generation = request.generation
    const accept = result => {
      if (!session.current.mounted || readRequest.current !== request) return false
      if (owner !== session.current
          && !acceptsEsimReadResult({ ...request, generation }, result?.generation, viewNow.current)) {
        liveReadOwner.current = null
        setSes([])
        setLoaded(false)
        setCachePending(true)
        return false
      }
      // Each SE may restart the bridge before the next SE is processed.
      generation = result?.generation ?? generation
      liveReadOwner.current = { ...request, generation }
      setReadFeedback(lineRecoveryFeedback(result?.line_recovery, t))
      return true
    }
    setBusyOp(label)
    setReadFeedback('')
    setErr('')
    try {
      for (const se of targets) {
        const target = seTarget(reader, se)
        if (lineRunning && matchedInst) {
          Object.assign(target, { resume_line_id: String(matchedInst.id),
            expected_iccid: request.iccid, expected_generation: generation })
        }
        const res = label === 'Remove'
          ? await api.esimNotificationRemove(seq, target)
          : await api.esimNotificationsProcess({ ...target, seq })
        if (!accept(res)) return
        const change = { se_id: se.id, seq, updated_at: res.updated_at ?? Date.now() / 1000 }
        setSes(list => applyNotificationChange(list, change))
        if (['failed', 'cancelled'].includes(res.line_recovery)) return
      }
      showToast?.(t('{action} OK', { action: t(label) }))
    } catch (e) {
      if (accept(e.data?.detail)) setErr(esimErrorMessage(e, t))
    } finally {
      if (readRequest.current === request) {
        readRequest.current = null
        setBusyOp('')
        await refresh?.()
      }
    }
  }

  const saveNickname = async (nick) => {
    if (!renameTarget || renameBusy.current || busyOp || switchActive || loading) return
    const owner = session.current
    // Channel recovery advances the reader generation, while the physical eUICC and
    // inserted profile remain the same. Only this transaction may follow that recovery;
    // another profile or USB generation must still fence off its result and line restart.
    const request = {
      reader, hardwareId: selectedCard?.hardware_id,
      hardwareGeneration: selectedDevice?.hardware_generation,
      profileIds: [selectedCard?.iccid],
    }
    nicknameRequest.current = request
    const sameCard = () => nicknameRequest.current === request && viewNow.current.reader === reader
      && (request.hardwareId && request.hardwareGeneration
        ? canRetainEsimView(request, reader, viewNow.current.card, viewNow.current.devices)
        : owner === session.current)
    const current = () => sameCard() && owner.mounted && session.current.mounted
    renameBusy.current = true
    const { se, profile, runningLine } = renameTarget
    const target = seTarget(reader, se)
    const runningId = lineRunning && matchedInst && String(matchedInst.id) === String(runningLine?.id)
      ? matchedInst.id : null
    const feedback = (message, error = '') => current() && setRenameStatus({ iccid: profile.iccid, seId: se.id, message, error })
    let stopped = false, renamed = false, readerReady = true, failure = '', resumeFailure = ''
    setBusyOp('Nickname')
    setErr('')
    try {
      if (renameTarget.local) {
        const result = await api.esimLocalLabel(profile.iccid, nick, se)
        if (current()) setSes(list => list.map(item => item.id !== se.id || item.eid !== se.eid ? item : {
          ...item, profiles: (item.profiles || []).map(p => p.iccid !== profile.iccid ? p
            : { ...p, local_label: result.local_label }),
        }))
        renamed = true
        return
      }
      if (runningId != null) {
        feedback(t('Stopping the line to rename…'))
        await api.stop(runningId)
        stopped = true
      }
      if (!sameCard()) return
      feedback(t('Saving…'))
      const result = await api.esimNickname(profile.iccid, nick, target)
      renamed = true
      if (result.reader_ready === false || result.recovery_error) {
        readerReady = false
        resumeFailure = t('The nickname was saved, but the SIM channels could not recover. Keep the line stopped and retry recovery from Devices.')
      }
      // The nickname API updates the gateway cache. A fresh exclusive read is unnecessary,
      // and would fail once the original line owns the reader again.
      if (current()) setSes(list => list.map(item => item.id !== se.id || item.eid !== se.eid ? item : {
        ...item, profiles: (item.profiles || []).map(p => p.iccid !== profile.iccid ? p
          : { ...p, profileNickname: result.nickname ?? nick }),
      }))
    } catch (e) {
      failure = e.message
      if (e.data?.detail?.reader_recovery_failed) readerReady = false
    } finally {
      // Once stopped for this transaction, the original line still needs its matching
      // recovery even if its page disappeared. A real card replacement remains a fence.
      if (stopped && readerReady && sameCard()) {
        if (!viewNow.current.card?.iccid || viewNow.current.card.iccid !== request.profileIds[0]
            || ['pending', 'reading', 'failed'].includes(viewNow.current.card.identity_state)) {
          resumeFailure = t('The original SIM identity is not confirmed. Keep the line stopped and check its status in Devices.')
        } else {
          feedback(t('Restarting the original line…'))
          try {
            await api.start(runningId)
            if (!await waitForEsimLine(api, runningId)) {
              resumeFailure = t('Line {id} did not become ready within 90 seconds. Check its SIM and registration status in Devices.', { id: runningId })
            }
          }
          catch (e) { resumeFailure = t('Line {id} could not restart: {error}', { id: runningId, error: e.message }) }
        }
      }
      if (current()) {
        const message = [renamed ? t(renameTarget.local ? 'Local note saved.' : 'Profile renamed.') : failure, resumeFailure].filter(Boolean).join(' ')
        feedback(message, [failure, resumeFailure].filter(Boolean).join(' '))
        if (renamed) setRenameTarget(null)
        showToast?.(message)
        try { await refresh?.() } catch { /* The operation result stays in its profile row. */ }
      }
      if (nicknameRequest.current === request) {
        if (current()) setBusyOp('')
        nicknameRequest.current = null
        renameBusy.current = false
      }
    }
  }

  if (initialLoading && !present.length) return <p role="status">{t('Loading')}…</p>
  if (loadErrors?.cards && !present.length) return <p className="u-error">{t('Loading failed')}</p>
  if (!readerOptions.length) {
    return (
      <div className="card" style={{ padding: 24, color: 'var(--text-dim)' }}>
        {t('No SIM present. Insert an eUICC into a PC/SC reader to manage profiles.')}
      </div>
    )
  }

  return (
    <div className="u-page u-esim-page">
      <div className="u-esim-toolbar">
        <label className="u-inline-field u-esim-reader-field">
          <span>{t('Reader')}</span>
          <select value={reader} disabled={!!busyOp || loading || switchActive || !!renameTarget}
            onChange={(e) => setReader(e.target.value)} style={{ minWidth: 220 }}>
            {readerOptions.map((c) => (
              <option key={c.name} value={c.name}>
                #{c.index} · {deviceTitle(c, c.index || 0, t)}{c.iccid ? ` · ${c.iccid}` : ''}
              </option>
            ))}
          </select>
        </label>
        <button className="btn btn-ghost u-load-action" onClick={requestLoad} disabled={!liveCard || loading || !!busyOp || switchActive || downloadActive}>
          {t(loading ? 'Loading…' : 'Load')}
        </button>
        <button className="btn btn-primary" onClick={requestDownload}
          disabled={!liveCard || cachePending || !status?.available || !hasEuicc || !!busyOp || switchActive
            || ((cachedAt > 0 || !loaded) && ['pending', 'reading', 'failed'].includes(selectedCard?.identity_state))
            || !!dl && !dl.done && !dl.error}
          title={!hasEuicc ? t('Read this eSIM once before downloading a new one.') : ''}>
          {t('Download eSIM')}
        </button>
        {status?.available && !hasEuicc && <span style={{ fontSize: 12, color: 'var(--text-mute)' }}>{t('Read this eSIM once before downloading a new one.')}</span>}
      </div>

      {cachePending && <div role="status" className="u-esim-cache-feedback">
        {t(profiles.length ? 'Refreshing SIM access; the previous profile list is shown until verification completes.'
          : 'Profile list is temporarily unavailable. Retrying…')}
      </div>}

      {lineRunning && (
        <div className="card" style={{ padding: 14, borderColor: '#f59e0b', background: 'color-mix(in srgb, #f59e0b 12%, var(--panel))' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
            <div>
              <div style={{ fontWeight: 700 }}>{t('VoWiFi running on this reader')}</div>
              <div style={{ fontSize: 13, color: 'var(--text-dim)' }}>
                {t('Local notes and cached profiles do not interrupt WiFi Calling. Card operations briefly stop the line and end current calls; afterward the gateway restores the original line or starts the selected profile.')}
                {matchedInst ? ` (${t('line')} ${matchedInst.id}${matchedInst.name ? ` · ${matchedInst.name}` : ''})` : ''}
              </div>
            </div>
            <button className="btn btn-primary u-stop-action" onClick={stopLine} disabled={busyOp === 'stop' || !matchedInst}>
              {t(busyOp === 'stop' ? 'Stopping…' : 'Stop line')}
            </button>
          </div>
        </div>
      )}

      <div role="status" title={readFeedback || undefined} style={{ height: 24, minHeight: 24, minWidth: 0, overflow: 'hidden', whiteSpace: 'nowrap', textOverflow: 'ellipsis' }}>
        {loading ? t('Loading…') : readFeedback || (selectedCard?.identity_state === 'failed' ? t('Card read timed out; waiting for the reader session to finish')
          : selectedCard?.identity_state === 'pending'
          ? t(selectedCard?.iccid ? (cachedAt > 0 || !loaded
            ? 'Card number detected; SIM subscription is not readable yet. Cached profile states are historical.'
            : 'Profile states were read successfully; the SIM subscription is still unavailable for service.')
            : 'Card identity not confirmed') : cachedAt > 0 ? t('Cached profile list') : '')}
      </div>
      {err && (
        <div className="card" style={{ padding: 14, color: '#b91c1c', borderColor: '#fecaca' }}>
          {err}
        </div>
      )}

      {dl && (
        <div className="card" style={{ padding: 16 }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 12 }}>
            <div style={{ fontWeight: 700 }}>
              {t(dl.done ? 'Download complete' : dl.error ? 'Download failed' : dl.event === 'cancelling' ? 'Cancelling…' : 'Downloading…')}
            </div>
            <div style={{ display: 'flex', gap: 8 }}>
              {!dl.done && !dl.error && (
                <button className="btn btn-ghost" onClick={() => api.esimDownloadCancel({ reader }).catch((e) => showToast?.(e.message))}>
                  {t('Cancel')}
                </button>
              )}
              {canDismissDownload(dl) && (
                <button className="btn btn-ghost" onClick={closeDownload}>{t('Dismiss')}</button>
              )}
            </div>
          </div>
          <ProgressBar step={dl.step} done={dl.done} error={dl.error} />
          {dl.metadata && (
            <div style={{ marginTop: 12, fontSize: 13, color: 'var(--text-soft)' }}>
              {t('Preview')}: {esimText(dl.metadata.profileName) || esimText(dl.metadata.serviceProviderName) || t('profile')}
              {esimText(dl.metadata.iccid) ? ` · ${dl.metadata.iccid}` : ''}
            </div>
          )}
          {dl.error && <div style={{ marginTop: 10, color: '#ef4444', fontSize: 13 }}>{dl.error}</div>}
          {(dl.done || dl.error) && dl.lineRecovery && dl.lineRecovery !== 'not_needed' && <div role="status" style={{ marginTop: 10, fontSize: 13 }}>
            {lineRecoveryFeedback(dl.lineRecovery, t)}
          </div>}
        </div>
      )}

      <div className="card" style={{ padding: 16 }}>
        <div style={{ fontWeight: 700, marginBottom: 10 }}>{t('Chip')}</div>
        {!hasEuicc ? (
          <div style={{ color: 'var(--text-mute)', fontSize: 13, lineHeight: 1.5 }}>
            {statusLoading
              ? `${t('Loading')}…`
              : statusError
                ? t('Loading failed')
                : status && !status.available
              ? t('lpac is not installed. Run "sudo ./install.sh build-lpac" on the host.')
              : loading
                ? t('Reading…')
                : !loaded
                  ? t('Click Load to read chip info from this card (uses lpac / PC/SC).')
                  : emptyReason === 'no-card'
                    ? t('This reader holds no card, so nothing could be read. For a cellular module the card arrives over its SIM bridge — check that the module is still connected.')
                    : t('This card is not an eUICC / eSIM. Ordinary USIM cards cannot be managed here.')}
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12, fontSize: 13 }}>
            {dual ? (
              <>
                {ses.map((se, i) => (
                  <div key={se.id} style={{ display: 'flex', justifyContent: 'space-between', gap: 12, alignItems: 'flex-start' }}>
                    <div style={{ color: 'var(--text-mute)', fontSize: 11, flexShrink: 0, paddingTop: 2 }}>EID{i + 1}</div>
                    <div style={{ fontFamily: 'ui-monospace, monospace', wordBreak: 'break-all', textAlign: 'right' }}>
                      {se.eid || '—'}
                      {se.eid && (
                        <button className="btn btn-ghost" style={{ marginLeft: 6, padding: '2px 8px', fontSize: 11 }}
                          onClick={() => copyText(se.eid, showToast, t)}>{t('Copy')}</button>
                      )}
                    </div>
                  </div>
                ))}
                <div style={{ display: 'flex', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
                  <div style={{ color: 'var(--text-mute)', fontSize: 11 }}>{t('Storage remaining')}</div>
                  <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', fontWeight: 600 }}>
                    {ses.map((se, i) => (
                      <span key={se.id}>SE{i + 1}: {formatBytes(se.freeSpace)}</span>
                    ))}
                  </div>
                </div>
              </>
            ) : (
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: 12 }}>
                <div>
                  <div style={{ color: 'var(--text-mute)', fontSize: 11 }}>EID</div>
                  <div style={{ fontFamily: 'ui-monospace, monospace', wordBreak: 'break-all' }}>
                    {ses[0]?.eid || '—'}
                    {ses[0]?.eid && (
                      <button className="btn btn-ghost" style={{ marginLeft: 6, padding: '2px 8px', fontSize: 11 }}
                        onClick={() => copyText(ses[0].eid, showToast, t)}>{t('Copy')}</button>
                    )}
                  </div>
                </div>
                <div>
                  <div style={{ color: 'var(--text-mute)', fontSize: 11 }}>{t('Default SM-DP+')}</div>
                  <div>{ses[0]?.defaultDpAddress || ses[0]?.chip?.defaultDpAddress || '—'}</div>
                </div>
                <div>
                  <div style={{ color: 'var(--text-mute)', fontSize: 11 }}>{t('Free NVM')}</div>
                  <div>{formatBytes(ses[0]?.freeSpace ?? ses[0]?.chip?.freeNonVolatileMemory)}</div>
                </div>
              </div>
            )}
            <div>
              <div style={{ color: 'var(--text-mute)', fontSize: 11 }}>{t('IMEI for download')}</div>
              <div>{imeiDefault || t('— (lpac default TAC)')}</div>
            </div>
          </div>
        )}
      </div>

      <div className="card" style={{ padding: 16 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
          <div style={{ fontWeight: 700 }}>{t('Profiles')}</div>
          <div style={{ fontSize: 12, color: 'var(--text-mute)' }}>{t('{count} profile(s)', { count: profiles.length })}</div>
        </div>
        {cachedAt > 0 && !loaded && (
          <div style={{ fontSize: 12, color: 'var(--text-mute)', marginBottom: 10 }}>
            {t('Cached view from {time}; click Load to verify current profile states.', { time: new Date(cachedAt).toLocaleString() })}
          </div>
        )}
        <div className="u-esim-switch-feedback" role="status" aria-live="polite">
          {targetLabel && <strong>{t(switchActive ? 'Switching to {name}' : 'Selected profile: {name}', { name: targetLabel })} · </strong>}
          <span>{profileSwitch?.phase === 'switching'
            ? t('Enabling the eSIM profile…')
            : profileSwitch?.phase === 'recovering'
              ? t('Profile enabled; rebuilding the modem SIM bridge…')
              : profileSwitch?.phase === 'notifying'
                ? t('SIM bridge ready; processing the eSIM notification…')
              : profileSwitch?.phase === 'starting'
                ? t('SIM bridge ready; starting the VoWiFi line…')
                : profileSwitch?.phase === 'retrying'
                  ? t('Profile enabled; waiting for the country exit, then retrying automatically…')
                  : profileSwitch?.phase === 'started'
                    ? t('Profile switched; the VoWiFi line has started.')
                    : profileSwitch?.phase === 'disabled'
                      ? t('Profile enabled. VoWiFi is off for this device; enable it from Devices when needed.')
                      : profileSwitch?.phase === 'deferred'
                        ? t('Profile enabled; completing SIM and baseband initialization…')
                      : profileSwitch?.phase === 'error'
                        ? t('Profile switching needs attention; check its operation result.')
                        : '\u00a0'}</span>
        </div>
        {!profiles.length ? (
          <div style={{ color: 'var(--text-mute)', fontSize: 13 }}>
            {loading
              ? t('Reading…')
              : !loaded
                ? t('Click Load to list profiles.')
                : hasEuicc
                  ? t('No profiles on this eUICC.')
                  : t('No profiles to show.')}
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
            {(dual ? ses : [{ ...ses[0], profiles }]).map((se) => {
              const seProfiles = se.profiles || []
              if (dual && !seProfiles.length && !se.eid) return null
              return (
                <div key={se.id || 'default'}>
                  {dual && (
                    <div style={{
                      display: 'flex', justifyContent: 'space-between', alignItems: 'baseline',
                      marginBottom: 10, fontSize: 13, fontWeight: 700,
                    }}>
                      <span>{se.label || se.id}: <span style={{ fontFamily: 'ui-monospace, monospace', fontWeight: 500, fontSize: 12 }}>{se.eid || '—'}</span></span>
                      <span style={{ fontSize: 12, color: 'var(--text-mute)', fontWeight: 500 }}>{seProfiles.length}</span>
                    </div>
                  )}
                  {!seProfiles.length ? (
                    <div style={{ color: 'var(--text-mute)', fontSize: 13, marginBottom: dual ? 8 : 0 }}>{t('No profiles on this SE.')}</div>
                  ) : (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                      {seProfiles.map((p) => {
                        const profileEnabled = String(p.profileState || '').toLowerCase() === 'enabled'
                        const enabled = profileEnabled
                        const blocked = profileActionsBlocked
                          || !['enabled', 'disabled'].includes(String(p.profileState || '').toLowerCase())
                        const target = seTarget(reader, se)
                        const title = profileDisplayName(p, t('Profile'))
                        const switchingTarget = switchActive && profileSwitch?.iccid === p.iccid
                        const renameFeedback = renameStatus?.iccid === p.iccid && renameStatus?.seId === se.id
                          ? renameStatus : null
                        const notification = notificationReaderFailureRecovered(p, selectedDevice, selectedCard)
                          ? '' : notificationFeedback(p.notification_status, t)
                        // Recovery results are durable audit records, not permanent row alerts.
                        // A disabled profile cannot be the modem's current recovery target; for
                        // the enabled profile, newer end-to-end health supersedes an old failure.
                        const recoveryStatus = profileRecoveryStatus(p, selectedDevice, selectedCard)
                        const recoverySuperseded = isEsimRecoverySuperseded(
                          recoveryStatus, selectedDevice, p, selectedCard)
                        const recovery = recoverySuperseded ? '' : recoveryFeedback(recoveryStatus, t)
                        const operationError = profileOperationFeedback(p.operation_status, t)
                        const feedback = (switchingTarget ? t('Switching to {name}', { name: p.local_label || title }) : '')
                          || renameFeedback?.message || operationError || recovery || notification
                        return (
                          <div key={`${se.id}:${p.iccid}`} aria-busy={switchingTarget} data-switch-target={switchingTarget || undefined} style={{
                            border: `1px solid ${switchingTarget ? 'var(--primary)' : enabled ? 'color-mix(in srgb, var(--primary) 35%, var(--border))' : 'var(--border)'}`,
                            borderRadius: 12, padding: '12px 14px',
                            background: switchingTarget ? 'color-mix(in srgb, var(--primary) 14%, var(--panel))' : enabled ? 'color-mix(in srgb, var(--primary) 6%, var(--panel))' : 'transparent',
                            display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 12,
                          }}>
                            <div style={{ minWidth: 0, flex: '1 1 140px' }}>
                              <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                                <span title={p.local_label ? `${p.local_label} · ${title}` : title} style={{
                                  fontWeight: 700, fontSize: 14, overflow: 'hidden',
                                  textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                                }}>
                                  {p.local_label || title}
                                </span>
                                {p.local_label && <span style={{ flexShrink: 0, color: 'var(--text-mute)', fontSize: 11 }}>{t('Local note')}</span>}
                                <StatePill state={p.profileState} cached={cachedAt > 0}
                                  pending={switchingTarget} />
                              </div>
                              <div role={feedback ? 'status' : undefined} title={feedback || undefined} style={{
                                marginTop: 4, fontSize: 12, color: !renameFeedback && (operationError || (recovery && ['failed', 'network_rejected'].includes(recoveryStatus?.state)) || (notification && p.notification_status?.state === 'failed')) ? 'var(--warning, #b45309)' : 'var(--text-mute)',
                                height: 18, lineHeight: '18px',
                                fontFamily: feedback ? 'inherit' : 'ui-monospace, monospace', overflow: 'hidden',
                                textOverflow: 'ellipsis', whiteSpace: 'nowrap',
                              }}>
                                {feedback || p.iccid}
                              </div>
                            </div>
                            <div style={{ display: 'flex', gap: 6, minWidth: 0, maxWidth: '100%', flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                              {!enabled && (
                                <button className="btn btn-primary" disabled={!!busyOp || switchActive || blocked}
                                  onClick={() => switchProfile(p, se)}>
                                  {t(switchingTarget ? 'Switching…' : 'Enable')}
                                </button>
                              )}
                              {enabled && (
                                <button className="btn btn-ghost" disabled={!!busyOp || switchActive || lineRunning || blocked}
                                  onClick={() => runProfileOp('Disable', () => api.esimDisable(p.iccid, target))}>
                                  {t('Disable')}
                                </button>
                              )}
                              <button className="btn btn-ghost" disabled={!!busyOp || !se.eid}
                                onClick={() => {
                                  setRenameStatus(null)
                                  setRenameTarget({ se, profile: p, local: true })
                                }}>
                                {t('Local note')}
                              </button>
                              <button className="btn btn-ghost" disabled={!!busyOp || switchActive || blocked}
                                onClick={() => {
                                  setRenameStatus(null)
                                  setRenameTarget({ se, profile: p, runningLine: lineRunning ? matchedInst : null })
                                }}>
                                {t('Rename')}
                              </button>
                              <button className="btn btn-ghost" disabled={!!busyOp || switchActive || lineRunning || blocked}
                                onClick={() => {
                                  if (!confirm(t('Delete profile {iccid}?', { iccid: p.iccid }))) return
                                  runProfileOp('Delete', () => api.esimDelete(p.iccid, target))
                                }}>
                                {t('Delete')}
                              </button>
                            </div>
                          </div>
                        )
                      })}
                    </div>
                  )}
                </div>
              )
            })}
          </div>
        )}
      </div>

      <div className="card" style={{ padding: 16 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
          <div style={{ fontWeight: 700 }}>{t('Notifications')}</div>
          <button className="btn btn-ghost" disabled={notificationActionsBlocked || !notifications.length}
            onClick={() => runNotificationOp('Process notifications', ses.filter(se => se.notifications?.length))}>
            {t('Process all')}
          </button>
        </div>
        {!notifications.length ? (
          <div style={{ color: 'var(--text-mute)', fontSize: 13 }}>
            {loading
              ? t('Reading…')
              : deferredNotification
                ? t('The reader has recovered. Click Load to check whether eSIM notifications still need processing.')
                : notificationReadFailed
                  ? t('Could not read eSIM notifications. Click Load to retry.')
              : !loaded
                ? t('Click Load to list notifications.')
                : hasEuicc
                  ? t('No pending notifications.')
                  : t('No notifications to show.')}
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            {(dual ? ses : [{ ...ses[0], notifications }]).map((se) => {
              const notes = se.notifications || []
              if (dual && !notes.length) return null
              return (
                <div key={`n-${se.id || 'default'}`}>
                  {dual && (
                    <div style={{ marginBottom: 8, fontSize: 13, fontWeight: 700 }}>
                      {se.label || se.id}: <span style={{ fontFamily: 'ui-monospace, monospace', fontWeight: 500, fontSize: 12 }}>{se.eid || '—'}</span>
                    </div>
                  )}
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    {notes.map((n) => {
                      const seq = n.seqNumber ?? n.seq
                      return (
                        <div key={`${se.id}:${n.seqNumber ?? n.seq}`} style={{
                          display: 'flex', justifyContent: 'space-between', gap: 8, alignItems: 'center',
                          border: '1px solid var(--border)', borderRadius: 10, padding: '8px 10px', fontSize: 13,
                        }}>
                          <div>
                            <div style={{ fontWeight: 600 }}>#{n.seqNumber ?? n.seq} · {n.profileManagementOperation || n.operation || 'notify'}</div>
                            <div style={{ color: 'var(--text-dim)', fontSize: 12 }}>
                              {n.iccid || '—'} · {n.notificationAddress || n.address || ''}
                            </div>
                          </div>
                          <div style={{ display: 'flex', gap: 6 }}>
                            <button className="btn btn-ghost" disabled={notificationActionsBlocked || seq == null}
                              onClick={() => runNotificationOp('Process', [se], seq)}>
                              {t('Send')}
                            </button>
                            <button className="btn btn-ghost" disabled={notificationActionsBlocked || seq == null}
                              onClick={() => runNotificationOp('Remove', [se], seq)}>
                              {t('Remove')}
                            </button>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {showDl && (
        <DownloadModal
          reader={reader}
          runningLine={lineRunning ? matchedInst : null}
          card={selectedCard}
          ses={ses}
          imeiDefault={imeiDefault}
          showToast={showToast}
          active={pageVisible}
          onClose={() => setShowDl(false)}
          onStarted={operation => {
            setDl(downloadFromOperation(operation, t)
              || { step: 'started', event: 'started', done: false })
          }}
        />
      )}

      {renameTarget && (
        <RenameModal
          profile={renameTarget.profile}
          runningLine={renameTarget.runningLine}
          local={renameTarget.local}
          busy={busyOp === 'Nickname'}
          error={renameStatus?.error}
          onClose={() => { if (!renameBusy.current) setRenameTarget(null) }}
          onSave={saveNickname}
        />
      )}
    </div>
  )
}
