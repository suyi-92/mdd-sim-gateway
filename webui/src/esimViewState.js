// A retained list is presentation only. Its write controls stay blocked until a
// fresh same-card cache/read is available. Physical replacement clears the view.
export function canRetainEsimView(owner, reader, card, devices) {
  if (!owner || owner.reader !== reader || !owner.hardwareId || !owner.hardwareGeneration) return false
  if (card?.hardware_id && card.hardware_id !== owner.hardwareId) return false
  const device = devices.find(item => item.id === owner.hardwareId)
  if (!device || device.present === false || device.hardware_generation !== owner.hardwareGeneration) return false
  return !card?.iccid || owner.profileIds.includes(card.iccid)
}

export function esimReadOwner({ reader, card, devices }) {
  const device = devices.find(item => item.id === card?.hardware_id)
  return { reader, iccid: card?.iccid, generation: card?.generation,
    hardwareId: card?.hardware_id, hardwareGeneration: device?.hardware_generation }
}

export function canRetainEsimRead(owner, { reader, card, devices }) {
  if (!owner?.iccid || owner.reader !== reader || card?.present === false) return false
  if (owner.hardwareGeneration) {
    return canRetainEsimView({ ...owner, profileIds: [owner.iccid] }, reader, card, devices)
  }
  // Native readers may have no USB generation. Require the inserted identity throughout.
  return card?.iccid === owner.iccid && card.hardware_id === owner.hardwareId
    && !devices.some(item => item.id === owner.hardwareId && (item.present === false || item.hardware_generation))
}

export function matchesLiveEsimRead(owner, view) {
  return owner?.generation != null && owner.generation === view.card?.generation
    && owner.iccid === view.card.iccid && canRetainEsimRead(owner, view)
}

// The cards broadcast can land on either side of the HTTP response.
export function acceptsEsimReadResult(request, generation, view) {
  return matchesLiveEsimRead(request, view) || matchesLiveEsimRead({ ...request, generation }, view)
}

export function esimText(value, fallback = '') {
  return typeof value === 'string' ? value : fallback
}
