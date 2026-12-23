import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

const source = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8')
const merge = runInNewContext(source.slice(source.indexOf('function lineCapabilityState('),
  source.indexOf('function legacyDevices(')) + '\nmergeLiveLineStatus')

const support = { status: 'unsupported', reason: 'Carrier does not offer Wi-Fi Calling' }
const snapshot = { desired: false, actual: 'off', support, reason: 'Unsupported by this carrier' }
const stopped = { state: 'STOPPED', presentation: { actual: 'off', reason: 'Stopped' } }

test('idle unsupported lines keep the snapshot reason across repeated STOPPED events', () => {
  const device = { capabilities: { vowifi: snapshot } }
  const updated = merge(merge(device, stopped), stopped)
  assert.equal(updated.capabilities.vowifi.reason, snapshot.reason)
  assert.equal(updated.capabilities.vowifi.actual, 'off')
  assert.equal(updated.status, stopped)
  const noReason = { ...snapshot, reason: '' }
  assert.equal(merge({ capabilities: { vowifi: noReason } }, stopped).capabilities.vowifi.reason, support.reason)
})

test('enabled, supported and failed lines use live presentation while drafts keep setup details', () => {
  for (const capability of [{ ...snapshot, desired: true }, { ...snapshot, support: null }]) {
    assert.equal(merge({ capabilities: { vowifi: capability } }, stopped).capabilities.vowifi.reason, 'Stopped')
  }
  const device = { capabilities: { vowifi: snapshot } }
  assert.equal(merge(device, { state: 'ERROR', reason: 'Failed' }).capabilities.vowifi.reason, 'Failed')
  const draft = { provisioning: { state: 'draft' }, capabilities: { vowifi: { reason: 'Setup pending' } } }
  assert.equal(merge(draft, stopped).capabilities.vowifi.reason, 'Setup pending')
})
