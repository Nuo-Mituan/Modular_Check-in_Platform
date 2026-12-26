import { expect, it } from 'vitest'
import http from '@/api/http'

it('keeps API calls on the configured origin even for an absolute request URL', () => {
  const baseURL = 'https://api.example.test/v1/'
  const uri = http.getUri({ baseURL, url: 'https://other.example.test/health' })
  const target = new URL(uri)
  expect(target.origin).toBe(new URL(baseURL).origin)
  expect(target.pathname.startsWith('/v1/')).toBe(true)
})

it('resolves a slash-only API base to the current site root', () => {
  const uri = http.getUri({ baseURL: '///', url: '/health' })
  expect(uri).toBe('/health')
})
