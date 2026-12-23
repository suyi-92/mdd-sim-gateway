import { isEsimRecoverySuperseded } from './cellularPresentation.js'

export function newerNotificationStatus(current, incoming) {
  if (!incoming) return current
  return Number(current?.updated_at || 0) > Number(incoming.updated_at || 0) ? current : incoming
}

export function applyNotificationChange(ses, { se_id, seq, updated_at }) {
  return ses.map(se => {
    if (se_id && String(se.id) !== String(se_id)) return se
    if (updated_at && updated_at < se.notifications_checked_at) return se
    const current = se.notifications || []
    const notifications = seq == null ? [] : current.filter(
      item => String(item.seqNumber ?? item.seq) !== String(seq))
    if (seq != null && current.length === notifications.length) return se
    const pending = new Set(notifications.map(item => String(item?.iccid || '').trim()))
    if (pending.has('')) return { ...se, notifications }
    const empty = { state: 'empty', stage: 'notification_list', updated_at }
    return { ...se, notifications, profiles: (se.profiles || []).map(profile =>
      pending.has(String(profile.iccid || '').trim()) ? profile : {
        ...profile, notification_status: newerNotificationStatus(profile.notification_status, empty),
      }) }
  })
}

// Cache reads never touch the eUICC. Merge only outcomes for an already displayed
// eUICC/SE/profile; keep the live notification list and local operation drafts.
export function mergeNotificationSnapshot(ses, snapshot) {
  if (!snapshot?.cached) return ses
  return ses.map(se => {
    const fresh = snapshot.ses?.find(item => item.id === se.id && item.eid && item.eid === se.eid)
    if (!fresh) return se
    return { ...se, profiles: (se.profiles || []).map(profile => {
      const incoming = fresh.profiles?.find(item => item.iccid === profile.iccid)
      if (!incoming) return profile
      const current = profile.notification_status
      let status = incoming.notification_status
      if (!status && Number(current?.updated_at) > 0
          && Number(snapshot.ts) >= Number(current.updated_at)) {
        status = { state: 'empty', updated_at: snapshot.ts }
      }
      return { ...profile, local_label: incoming.local_label ?? profile.local_label,
        notification_status: newerNotificationStatus(current, status),
        operation_status: newerNotificationStatus(profile.operation_status, incoming.operation_status) }
    }) }
  })
}

export function notificationReaderFailureRecovered(profile, device, card) {
  const status = profile.notification_status
  const recovery = profile.recovery_status
  // No notification attempt ran: the failure was inherited from bridge recovery.
  // Stop calling a now-proven reader unavailable, but retain the unverified pending
  // work in the Notifications panel. Actual delivery failures stay visible.
  return status?.state === 'failed' && status.reason_code === 'reader_unavailable'
    && status.attempts === 0 && status.elapsed_ms === 0
    && Number(status.updated_at) >= Number(recovery?.finished_at)
    && Number(status.updated_at) < Number(device?.cellular?.observed_at)
    && isEsimRecoverySuperseded(recovery, device, profile, card)
}
