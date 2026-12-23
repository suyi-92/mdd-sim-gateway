import test from 'node:test'
import assert from 'node:assert/strict'
import { applyNotificationChange, mergeNotificationSnapshot, newerNotificationStatus, notificationReaderFailureRecovered } from '../src/esimNotifications.js'
import { api } from '../src/api.js'

const failed = { state: 'failed', reason_code: 'reader_unavailable', attempts: 0, elapsed_ms: 0, updated_at: 101 }
const profile = { iccid: 'fixture-card', profileState: 'enabled', notification_status: failed,
  recovery_status: { id: 'task', device_id: 'modem', state: 'failed', finished_at: 100 } }
const card = { present: true, iccid: 'fixture-card', hardware_id: 'modem' }
const device = { id: 'modem', present: true, esim_recovery: { id: 'task' },
  logical_channels: { status: 'ready', capacity: 3, allocated: 3 },
  sim: { present: true }, cellular_recovery: { state: 'ready' },
  cellular: { registration: 'roaming', operator_code: '00101', observed_at: 120 } }

test('only an unattempted reader error superseded by same-card recovery loses its row alert', () => {
  assert.equal(notificationReaderFailureRecovered(profile, device, card), true)
  for (const status of [{ ...failed, attempts: 1 }, { ...failed, elapsed_ms: 5 },
    { ...failed, reason_code: 'network_transport' }, { ...failed, updated_at: 121 }]) {
    assert.equal(notificationReaderFailureRecovered({ ...profile, notification_status: status }, device, card), false)
  }
  assert.equal(notificationReaderFailureRecovered(profile, device, { ...card, iccid: 'replacement' }), false)
  assert.equal(notificationReaderFailureRecovered(profile, { ...device, id: 'other' }, card), false)
  assert.equal(notificationReaderFailureRecovered({ ...profile, profileState: 'disabled' }, device, card), false)
  assert.equal(profile.notification_status.state, 'failed', 'audit remains unchanged')
})

test('passive cache refresh repairs missed completion without replacing current profile or notification data', () => {
  const ses = [{ id: 'one', eid: 'fixture-euicc', profiles: [profile], notifications: [{ seq: 1 }] }]
  const snapshot = { cached: true, ts: 130, ses: [{ id: 'one', eid: 'fixture-euicc',
    profiles: [{ iccid: 'fixture-card', profileState: 'disabled' }] }] }
  const merged = mergeNotificationSnapshot(ses, snapshot)
  assert.equal(merged[0].profiles[0].notification_status.state, 'empty')
  assert.equal(merged[0].profiles[0].profileState, 'enabled')
  assert.deepEqual(merged[0].notifications, [{ seq: 1 }])
  assert.equal(newerNotificationStatus(merged[0].profiles[0].notification_status, failed).state, 'empty')
  for (const other of [
    { ...snapshot, cached: false }, { ...snapshot, ts: 90 },
    { ...snapshot, ses: [{ ...snapshot.ses[0], eid: 'other-euicc' }] },
    { ...snapshot, ses: [{ ...snapshot.ses[0], id: 'two' }] },
  ]) assert.equal(mergeNotificationSnapshot(ses, other)[0].profiles[0].notification_status, failed)
})

const otherProfile = { ...profile, iccid: 'other-card' }
const first = { id: 'one', profiles: [profile, otherProfile], notifications_checked_at: 110,
  notifications: [{ seqNumber: 0, iccid: profile.iccid }, { seq: 2, iccid: ' other-card ' }] }
const second = { ...first, id: 'two' }
const event = { se_id: 'one', updated_at: 120 }

test('single send or remove reconciles remaining ICCIDs only on the affected SE', () => {
  const ses = applyNotificationChange([first, second], { ...event, seq: '0' })
  assert.deepEqual(ses[0].notifications, [first.notifications[1]])
  assert.equal(ses[0].profiles[0].notification_status.state, 'empty')
  assert.equal(ses[0].profiles[1].notification_status, failed)
  assert.equal(ses[1], second)
  assert.equal(first.notifications.length, 2)
  assert.equal(applyNotificationChange(ses, { ...event, seq: 0 })[0], ses[0])
  const done = applyNotificationChange(ses, { ...event, seq: 2 })
  assert.deepEqual(done[0].notifications, [])
  assert.equal(done[0].profiles[1].notification_status.state, 'empty')
  const cached = { ...first, eid: 'fixture-euicc' }
  const merged = mergeNotificationSnapshot([{ ...done[0], eid: cached.eid }],
    { cached: true, ts: 121, ses: [cached] })
  assert.equal(merged[0].profiles[1].notification_status.state, 'empty')
})

test('a remaining unattributed or same-profile notification keeps the old warning', () => {
  for (const note of [{ seq: 3 }, { seq: 3, iccid: ' ' }, { seq: 3, iccid: profile.iccid }]) {
    const se = { ...first, notifications: [...first.notifications, note] }
    const [changed] = applyNotificationChange([se], { ...event, seq: 0 })
    assert.equal(changed.notifications.length, 2)
    assert.equal(changed.profiles[0].notification_status, failed)
  }
})

test('process all clears a single SE and respects newer reads and attempts', () => {
  const [done, unchanged] = applyNotificationChange([first, second], event)
  assert.deepEqual(done.notifications, [])
  assert.ok(done.profiles.every(p => p.notification_status.state === 'empty'))
  assert.equal(unchanged, second)
  assert.equal(applyNotificationChange([first], { ...event, updated_at: 109 })[0], first)
  const newer = { ...failed, updated_at: 121 }
  const se = { ...first, profiles: [{ ...profile, notification_status: newer }] }
  assert.equal(applyNotificationChange([se], event)[0].profiles[0].notification_status, newer)
})

test('notification DELETE forwards optional maintenance parameters without changing legacy targets', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push([path, options.method])
    return new Response('{}')
  })
  const target = { reader: 'fixture-reader', se_id: 'one', aid: 'fixture-aid',
    resume_line_id: '7', expected_iccid: 'fixture-card', expected_generation: 0 }
  await api.esimNotificationRemove(0, target)
  await api.esimRemoveNotification(2, 'fixture-reader')
  const url = new URL(calls[0][0], 'http://localhost')
  assert.equal(url.pathname, '/api/esim/notifications/0')
  assert.equal(calls[0][1], 'DELETE')
  assert.deepEqual(Object.fromEntries(url.searchParams), { ...target, expected_generation: '0' })
  assert.deepEqual(calls[1], ['/api/esim/notifications/2?reader=fixture-reader', 'DELETE'])
})
