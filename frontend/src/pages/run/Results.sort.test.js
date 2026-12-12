import { describe, expect, it } from 'vitest'
import { sortByStatus } from './Results.jsx'

describe('sortByStatus', () => {
  it('puts failures first and keeps the order otherwise', () => {
    const list = [{ id: 'a' }, { id: 'b' }, { id: 'c', state: 'BLOCKED' }, { id: 'd' }, { id: 'e' }]
    const results = { a: { status: 'PASS' }, b: { status: 'FAIL' }, d: { status: 'PASS' }, e: { status: 'FAIL' } }
    expect(sortByStatus(list, results).map(t => t.id)).toEqual(['b', 'e', 'c', 'a', 'd'])
  })
})
