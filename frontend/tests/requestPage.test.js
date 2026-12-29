import assert from 'node:assert/strict'
import test from 'node:test'
import { requestPage } from '../src/api/requestPage.js'

test('only fixed page names are forwarded to the API', () => {
  assert.equal(requestPage('/'), 'landing')
  assert.equal(requestPage('/dashboard'), 'dashboard')
  assert.equal(requestPage('/projects/secret-id'), 'overview')
  assert.equal(requestPage('/projects/secret-id/reports/'), 'reports')
  assert.equal(requestPage('/projects/secret-id/unknown'), 'other')
  assert.equal(requestPage('/unknown'), 'other')
})
