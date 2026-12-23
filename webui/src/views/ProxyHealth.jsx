import React, { useState } from 'react'
import { api } from '../api.js'
import { useI18n } from '../i18n.jsx'

const MESSAGES = {
  unknown: 'Proxy status awaiting check',
  checking: 'Checking proxy UDP connectivity…',
  suspect: 'Proxy UDP check failed; confirming…',
  passed: 'Proxy UDP check passed',
  failed: 'Proxy UDP connectivity problem',
}
// A registered line is carrying IKE and SIP over this exit right now, which outranks a
// public DNS/STUN probe that some proxies simply block (issue #275).
const REGISTERED_FAILED = 'DNS/STUN check got no answer, but the line is registered. Some proxies block STUN; this is not a fault.'
const REGISTERED_RELAY_ERROR = 'Proxy relay check failed, but the line is currently registered. Check the local proxy listener.'

export default function ProxyHealth({ device, onChanged, showToast }) {
  const { t, language } = useI18n()
  const [busy, setBusy] = useState(false)
  const health = device?.status?.proxy_health
  if (!health || !device.instance_id) return null
  const registered = device.status?.state === 'OK'
  const message = result => {
    const { state, cause } = result || {}
    if (registered && ['failed', 'suspect'].includes(state)) {
      if (cause === 'unanswered') return REGISTERED_FAILED
      if (cause === 'relay_error') return REGISTERED_RELAY_ERROR
    }
    return MESSAGES[state] || MESSAGES.unknown
  }
  const check = async () => {
    setBusy(true)
    try {
      const result = await api.checkProxyHealth(device.instance_id)
      showToast?.(t(message(result.proxy_health)))
      await onChanged?.()
    } catch (error) { showToast?.(t('Proxy check could not be completed. Try again shortly.')) }
    finally { setBusy(false) }
  }
  const checked = health.checked_at && new Date(health.checked_at * 1000).toLocaleString(
    language === 'zh' ? 'zh-CN' : 'en-GB', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
  return <div className={`u-proxy-health ${health.state === 'failed' && !registered ? 'warning' : ''}`} role="status">
    <span>{t(message(health))}
      {checked && <small>{t('Last checked: {time}', { time: checked })}</small>}
    </span>
    <button className="btn btn-ghost" disabled={busy || health.checking}
      onClick={check}>{t(busy || health.checking ? 'Checking…' : 'Check again')}</button>
  </div>
}
