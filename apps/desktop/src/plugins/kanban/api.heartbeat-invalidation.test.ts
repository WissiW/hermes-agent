import { type PluginStorage, queryClient } from '@hermes/plugin-sdk'
import { afterEach, expect, it, vi } from 'vitest'

import { $boardSlug, bindApi, boardKey, boardKeyPrefix, boardsKey, taskKey } from './api'

// Regression for #160281: worker liveness must not refetch the whole board.
const storage: PluginStorage = {
  get: <T>(key: string, fallback: T) => (key === 'boardSlug' ? ('ops' as T) : fallback),
  remove: vi.fn(),
  set: vi.fn()
}

let dispose: (() => void) | undefined

function connect(): { frames: Array<(data: unknown) => void>; paths: string[] } {
  queryClient.setQueryData(boardKey('local', 'ops', false), { latest_event_id: 10 })
  queryClient.setQueryData(boardKey('local', 'other', false), { latest_event_id: 1 })
  const frames: Array<(data: unknown) => void> = []
  const paths: string[] = []

  dispose = bindApi(
    async () => {
      throw new Error('cached snapshots must not refetch')
    },
    storage,
    (path, onMessage) => {
      paths.push(path)
      frames.push(onMessage)

      return vi.fn()
    }
  )

  return { frames, paths }
}

afterEach(() => {
  dispose?.()
  dispose = undefined
  $boardSlug.set('')
  vi.restoreAllMocks()
  queryClient.clear()
})

it('advances past heartbeat-only frames without invalidating board or task queries', () => {
  const { frames, paths } = connect()
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries')

  for (let id = 11; id <= 110; id += 1) {
    frames[0]({ cursor: id, events: [{ id, kind: 'heartbeat', task_id: 'running' }] })
  }

  expect(invalidate).not.toHaveBeenCalled()
  $boardSlug.set('other')
  $boardSlug.set('ops')
  expect(paths.at(-1)).toBe('/events?board=ops&since=110')
})

it('still invalidates structural changes immediately in a mixed heartbeat frame', () => {
  const { frames } = connect()
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries')

  frames[0]({
    cursor: 12,
    events: [
      { id: 11, kind: 'heartbeat', task_id: 'running' },
      { id: 12, kind: 'spawned', task_id: 'new-worker' }
    ]
  })

  expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([
    boardKeyPrefix('local'),
    boardsKey('local'),
    taskKey('local', 'ops', 'new-worker')
  ])
})

it('invalidates board and task (not boards count) when a heartbeat carries a note', () => {
  const { frames } = connect()
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries')

  frames[0]({
    cursor: 13,
    events: [
      { id: 11, kind: 'heartbeat', task_id: 'silent', payload: null },
      { id: 12, kind: 'heartbeat', task_id: 'blank', payload: { note: '   ' } },
      { id: 13, kind: 'heartbeat', task_id: 'running', payload: { note: '12/35 · Running tests' } }
    ]
  })

  expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([
    boardKeyPrefix('local'),
    taskKey('local', 'ops', 'running')
  ])
})
