export type ExecutionStatus = 'planning' | 'running' | 'pausing' | 'paused' | 'awaiting_approval' | 'validating' | 'completed' | 'partial' | 'failed' | 'cancelled' | 'interrupted'
export type ExecutionTaskStatus = 'pending' | 'ready' | 'running' | 'awaiting_approval' | 'validating' | 'completed' | 'failed' | 'blocked' | 'paused' | 'interrupted' | 'cancelled'
export type ExecutionResultReviewStatus = 'pending' | 'verified' | 'needs_review' | 'unavailable' | 'skipped'

export interface ExecutionTask {
  id: string
  title: string
  description: string
  dependencies: string[]
  capability_ids: string[]
  agent_profile_id: string | null
  agent_profile_snapshot?: Record<string, unknown> | null
  connector_ids: string[]
  expected_output: string
  approval_required: boolean
  approval_id?: string | null
  status: ExecutionTaskStatus
  attempts: number
  result: string | null
  error: string | null
  tools_used?: string[]
}

export interface Execution {
  id: string
  conversation_id: string
  status: ExecutionStatus
  summary: string
  tasks: ExecutionTask[]
  result_review_status: ExecutionResultReviewStatus
  result_review_feedback: string | null
  created_at: string
  updated_at: string
}

export interface ExecutionEvent {
  id: number
  task_id: string | null
  agent_id: string | null
  event_type: string
  status: string
  message: string
  created_at: string
}

export interface ExecutionArtifact {
  id: string
  task_id: string
  name: string
  media_type: string
  created_at: string
}

export interface ExecutionArtifactContent extends ExecutionArtifact {
  content: string
}
