import test from 'node:test'
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

test('registered lines distinguish unanswered probes from relay errors', async t => {
  const server = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)),
    appType: 'custom',
    optimizeDeps: { noDiscovery: true },
    server: { middlewareMode: true, ws: false },
  })
  t.after(() => server.close())
  const { default: ProxyHealth } = await server.ssrLoadModule('/src/views/ProxyHealth.jsx')
  for (const state of ['suspect', 'failed']) {
    const render = cause => {
      const device = { instance_id: 'line', status: { state: 'OK', proxy_health: { state, cause } } }
      return renderToStaticMarkup(React.createElement(ProxyHealth, { device }))
    }
    assert.match(render('unanswered'), /DNS\/STUN check got no answer/)
    assert.match(render('relay_error'), /Check the local proxy listener/)
    assert.doesNotMatch(render('relay_error'), /warning|DNS\/STUN/)
    assert.doesNotMatch(render(undefined), /DNS\/STUN|local proxy listener/)
  }
})
