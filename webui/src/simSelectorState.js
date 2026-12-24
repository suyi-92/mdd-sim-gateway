// Shared presence and offline-unread selection rules for SimSelector and Messages.
// A modem can expose its physical SIM through ModemManager while its optional VoWiFi
// PC/SC bridge has no card. Treat either source as live so 4G-only calls/SMS history
// remains selectable.
export function readerForLine(inst, cards = [], devices = []) {
  if (!inst) return undefined
  return cards.find((c) => {
    if (!c.present) return false
    const owner = devices.find((d) => d.id === c.hardware_id)
    if (owner && (!owner.present || String(owner.instance_id || '') !== String(inst.id))) return false
    return String(c.matched) === String(inst.id) || (c.iccid && c.iccid === inst.iccid)
  })
}

export function deviceForLine(inst, devices = []) {
  if (!inst) return undefined
  return devices.find((d) => d.present && String(d.instance_id || '') === String(inst.id))
}

export function liveSourceForLine(inst, cards = [], devices = []) {
  return readerForLine(inst, cards, devices) || deviceForLine(inst, devices)
}

export function partitionSelectableLines(
  instances = [],
  cards = [],
  devices = [],
  { includeOfflineUnread = false, unreadLines = {}, keepOfflineId = '' } = {},
) {
  const live = []
  const offline = []
  for (const inst of instances) {
    if (liveSourceForLine(inst, cards, devices)) {
      live.push(inst)
    } else if (
      includeOfflineUnread
      && (Number(unreadLines[inst.id]) > 0
        || (keepOfflineId && String(inst.id) === String(keepOfflineId)))
    ) {
      offline.push(inst)
    }
  }
  return { live, offline, all: [...live, ...offline] }
}
