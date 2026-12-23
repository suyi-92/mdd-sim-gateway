import test from 'node:test'
import assert from 'node:assert/strict'
import { acceptsEsimReadResult, canRetainEsimRead, canRetainEsimView, esimReadOwner, esimText, matchesLiveEsimRead } from '../src/esimViewState.js'

test('only the same physical eUICC can retain its historical view during recovery', () => {
  const owner = { reader: 'fixture-reader', hardwareId: 'fixture-device', hardwareGeneration: 'usb-1', profileIds: ['old-card', 'new-card'] }
  const devices = [{ id: 'fixture-device', present: true, hardware_generation: 'usb-1' }]
  for (const card of [undefined, { iccid: '' }, { iccid: 'new-card' }]) {
    assert.equal(canRetainEsimView(owner, owner.reader, card, devices), true)
  }
  assert.equal(canRetainEsimView(owner, owner.reader, { iccid: 'different-card' }, devices), false)
  assert.equal(canRetainEsimView(owner, owner.reader, { iccid: 'new-card', hardware_id: 'another-device' }, devices), false)
  assert.equal(canRetainEsimView(owner, 'other-reader', undefined, devices), false)
  assert.equal(canRetainEsimView(owner, owner.reader, undefined, [{ ...devices[0], hardware_generation: 'usb-2' }]), false)
  assert.equal(canRetainEsimView(owner, owner.reader, undefined, [{ ...devices[0], present: false }]), false)
  assert.equal(canRetainEsimView(owner, owner.reader, undefined, []), false)
  assert.equal(esimText({ unexpected: 'object' }, 'profile'), 'profile')
})

const card = { iccid: 'fixture-card', hardware_id: 'fixture-modem', generation: 4, present: true }
const device = { id: card.hardware_id, hardware_generation: 'fixture-plug', present: true }
const view = { reader: 'fixture-reader', card, devices: [device] }
const request = esimReadOwner(view)
const refreshed = { ...view, card: { ...card, generation: 5 } }
const result = { ...request, generation: 5 }

test('live reads and notification recovery accept either HTTP or cards arriving first', () => {
  assert.equal(canRetainEsimRead(request, refreshed), true)
  assert.equal(acceptsEsimReadResult(request, 5, view), true)
  assert.equal(acceptsEsimReadResult(request, 5, refreshed), true)
  assert.equal(matchesLiveEsimRead(result, view), false)
  assert.equal(matchesLiveEsimRead(result, refreshed), true)
  const later = { ...view, card: { ...card, generation: 6 } }
  assert.equal(acceptsEsimReadResult(request, 5, later), false)
  assert.equal(matchesLiveEsimRead(result, later), false)
  assert.equal(matchesLiveEsimRead(null, refreshed), false)
  assert.equal(matchesLiveEsimRead({ ...result, generation: undefined }, refreshed), false)
})

test('a temporary reader gap may retain a request but cannot confirm a live result', () => {
  for (const missing of [undefined, { ...refreshed.card, iccid: '' }]) {
    const gap = { ...view, card: missing }
    assert.equal(canRetainEsimRead(request, gap), true)
    assert.equal(acceptsEsimReadResult(request, 5, gap), false)
    assert.equal(matchesLiveEsimRead(result, gap), false)
  }
})

test('reader, active profile, modem or USB changes fence both outstanding and completed reads', () => {
  for (const change of [
    { reader: 'other-reader' }, { card: { ...refreshed.card, iccid: 'other-profile' } },
    { card: { ...refreshed.card, hardware_id: 'other-device' } },
    { card: { ...refreshed.card, present: false } },
    { devices: [{ ...device, hardware_generation: 'other-plug' }] },
    { devices: [{ ...device, present: false }] }, { devices: [] },
  ]) {
    const changed = { ...refreshed, ...change }
    assert.equal(canRetainEsimRead(request, changed), false)
    assert.equal(acceptsEsimReadResult(request, 5, changed), false)
    assert.equal(matchesLiveEsimRead(result, changed), false)
  }
})

test('a native reader without USB metadata must continuously report the same card', () => {
  const native = { ...view, card: { iccid: 'fixture-card', generation: 4 }, devices: [] }
  const owner = esimReadOwner(native)
  assert.equal(acceptsEsimReadResult(owner, 5, { ...native, card: { ...native.card, generation: 5 } }), true)
  assert.equal(canRetainEsimRead(owner, { ...native, card: undefined }), false)
  assert.equal(canRetainEsimRead(owner, { ...native, card: { iccid: 'other-card' } }), false)
})
