import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// Test harness supplies the host's locale registration, as plugin loading does.
import { registerPluginLocales } from '@/i18n/plugin-i18n'

import { en, KANBAN_LOCALES } from './i18n'
import type { KanbanTask } from './types'
import { HeartbeatNote, RunClock } from './ui'

let disposeLocales: () => void

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-09-16T18:00:00Z'))
  disposeLocales = registerPluginLocales('kanban', KANBAN_LOCALES)
})

afterEach(() => {
  cleanup()
  disposeLocales()
  vi.useRealTimers()
})

// #99819: a retried task's first start is hours old while the fresh run is
// minutes old — the clock must tick from the current run, not task.started_at.
describe('RunClock', () => {
  it('ticks from the current run start instead of the task first start', () => {
    const now = Math.floor(Date.now() / 1000)

    const task: KanbanTask = {
      id: 't1',
      title: 'retried',
      status: 'running',
      started_at: now - 7200, // first start: 2h ago
      current_run_started_at: now - 90 // retry run: 90s ago
    }

    render(<RunClock task={task} />)

    expect(screen.getByText(`${en.working} · 1m`)).toBeTruthy()
  })

  it('falls back to started_at when the backend predates the field', () => {
    const now = Math.floor(Date.now() / 1000)

    const task: KanbanTask = {
      id: 't1',
      title: 'legacy',
      status: 'running',
      started_at: now - 7200
    }

    render(<RunClock task={task} />)

    expect(screen.getByText(`${en.working} · 2h`)).toBeTruthy()
  })

  it('renders nothing when neither timestamp is present', () => {
    const { container } = render(<RunClock task={{ id: 't1', title: 'bare', status: 'running' }} />)

    expect(container.textContent).toBe('')
  })
})

describe('HeartbeatNote', () => {
  it('renders the current run heartbeat note and its ticking age', () => {
    const now = Math.floor(Date.now() / 1000)

    const { container } = render(
      <HeartbeatNote
        task={{
          id: 't1',
          title: 'active',
          status: 'running',
          current_run_heartbeat_note: '24/35 verified · Running tests',
          current_run_heartbeat_note_at: now - 180
        }}
      />
    )

    expect(screen.getByText('24/35 verified · Running tests')).toBeTruthy()
    expect(screen.getByText('3m')).toBeTruthy()
    expect(container.querySelector('[data-slot="kanban-heartbeat-note"]')?.getAttribute('data-stale')).toBeNull()
  })

  it('marks the note stale after 15 minutes without a newer milestone', () => {
    const now = Math.floor(Date.now() / 1000)

    const { container } = render(
      <HeartbeatNote
        task={{
          id: 't1',
          title: 'looping',
          status: 'running',
          current_run_heartbeat_note: 'Sync tests failed · 3rd attempt',
          current_run_heartbeat_note_at: now - 1200
        }}
      />
    )

    expect(container.querySelector('[data-slot="kanban-heartbeat-note"]')?.getAttribute('data-stale')).toBe('true')
  })

  it('renders nothing when the note is absent or blank', () => {
    const { container } = render(
      <HeartbeatNote task={{ id: 't1', title: 'quiet', status: 'running', current_run_heartbeat_note: '   ' }} />
    )

    expect(container.textContent).toBe('')
  })
})
