import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { WorkflowGraph } from './workflow-graph'
import type { Execution } from '@/types/execution'

const execution: Execution = {
  id: 'execution-1',
  conversation_id: 'conversation-1',
  status: 'completed',
  summary: 'Test workflow',
  tasks: [{
    id: 'task-1', title: 'Analyse', description: '', dependencies: [], capability_ids: [],
    agent_profile_id: null, connector_ids: [], expected_output: '', approval_required: false,
    status: 'completed', attempts: 1, result: null, error: null,
  }],
  result_review_status: 'skipped', result_review_feedback: null,
  created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
}

describe('WorkflowGraph', () => {
  it('keeps graph controls while hiding the minimap', () => {
    const markup = renderToStaticMarkup(<WorkflowGraph execution={execution} />)

    expect(markup).toContain('react-flow__controls')
    expect(markup).not.toContain('react-flow__minimap')
  })

  it('shows the MCP tools used by a task', () => {
    const markup = renderToStaticMarkup(<WorkflowGraph execution={{
      ...execution,
      tasks: [{ ...execution.tasks[0], tools_used: ['Docs/search'] }],
    }} />)

    expect(markup).toContain('Docs/search')
  })

  it('explains when an execution did not use MCP', () => {
    const markup = renderToStaticMarkup(<WorkflowGraph execution={execution} />)

    expect(markup).toContain('Outils MCP')
    expect(markup).toContain('Aucun outil MCP n’a été utilisé.')
  })
})
