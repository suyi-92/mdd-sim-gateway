import test from 'node:test'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'
import { liveSourceForLine, partitionSelectableLines } from '../src/simSelectorState.js'

const LIVE_INST = { id: '6', name: '001-01-1111', carrier: 'Test Live', msisdn: '+447700900111', iccid: '8900010000000000001' }
const OFFLINE_UNREAD = { id: '33', name: '001-02-2222', carrier: 'Test Offline', msisdn: '+447700900222', mcc: '001', mnc: '02', iccid: '8900010000000000002' }
const OFFLINE_CLEAN = { id: '34', name: '001-03-3333', carrier: 'Test Clean', iccid: '8900010000000000003' }
const DEVICES = [{ id: 'dev-1', present: true, device_type: 'reader', instance_id: '6', name: 'SCR Prime' }]
const CARDS = [{ name: 'SCR Prime 00 00', present: true, matched: '6', iccid: LIVE_INST.iccid, hardware_id: 'dev-1' }]

test('default selector omits offline SIMs even with unread messages', () => {
  const { live, offline, all } = partitionSelectableLines(
    [LIVE_INST, OFFLINE_UNREAD, OFFLINE_CLEAN], CARDS, DEVICES,
    { includeOfflineUnread: false, unreadLines: { 33: 1 } },
  )
  assert.deepEqual(live.map(i => i.id), ['6'])
  assert.deepEqual(offline, [])
  assert.deepEqual(all.map(i => i.id), ['6'])
})

test('messages selector includes offline SIMs with unread messages and preserves active read selection', () => {
  const initial = partitionSelectableLines(
    [LIVE_INST, OFFLINE_UNREAD, OFFLINE_CLEAN], CARDS, DEVICES,
    { includeOfflineUnread: true, unreadLines: { 33: 1 } },
  )
  assert.deepEqual(initial.live.map(i => i.id), ['6'])
  assert.deepEqual(initial.offline.map(i => i.id), ['33'])
  assert.equal(Boolean(liveSourceForLine(OFFLINE_UNREAD, CARDS, DEVICES)), false)

  // After reading the last unread message on 33, keepOfflineId prevents abrupt jump-away.
  const kept = partitionSelectableLines(
    [LIVE_INST, OFFLINE_UNREAD, OFFLINE_CLEAN], CARDS, DEVICES,
    { includeOfflineUnread: true, unreadLines: { 33: 0 }, keepOfflineId: '33' },
  )
  assert.deepEqual(kept.offline.map(i => i.id), ['33'])

  // Once switched away (keepOfflineId cleared), read offline SIM leaves the list.
  const switched = partitionSelectableLines(
    [LIVE_INST, OFFLINE_UNREAD, OFFLINE_CLEAN], CARDS, DEVICES,
    { includeOfflineUnread: true, unreadLines: { 33: 0 }, keepOfflineId: '' },
  )
  assert.deepEqual(switched.offline, [])
})

test('SimSelector renders offline unread optgroup and offline line details safely', async t => {
  const server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)),
    appType: 'custom',
    optimizeDeps: { noDiscovery: true },
    server: { middlewareMode: true, ws: false },
  })
  t.after(() => server.close())
  const { default: SimSelector } = await server.ssrLoadModule('/src/views/SimSelector.jsx')

  const html = renderToStaticMarkup(React.createElement(SimSelector, {
    instances: [LIVE_INST, OFFLINE_UNREAD, OFFLINE_CLEAN],
    cards: CARDS,
    devices: DEVICES,
    selected: OFFLINE_UNREAD,
    setSelected: () => {},
    showDetails: true,
    unreadLines: { 33: 1 },
    includeOfflineUnread: true,
  }))
  assert.match(html, /Offline SIMs with unread messages/)
  assert.match(html, /Offline SIM · Test Offline · ••••0222 · 1 unread/)
  assert.doesNotMatch(html, /001-03-3333/)
  assert.match(html, /Not connected/)

  // Even with zero live readers connected, an offline SIM with unread stays selectable.
  const offlineOnlyHtml = renderToStaticMarkup(React.createElement(SimSelector, {
    instances: [OFFLINE_UNREAD],
    cards: [],
    devices: [],
    selected: OFFLINE_UNREAD,
    setSelected: () => {},
    unreadLines: { 33: 1 },
    includeOfflineUnread: true,
  }))
  assert.match(offlineOnlyHtml, /Offline SIM · Test Offline/)
})
