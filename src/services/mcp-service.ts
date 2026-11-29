const baseUrl = (import.meta.env.VITE_API_BASE_URL || '/api').replace(/\/$/, '')

export interface McpActiveTool {
  name: string
  description: string
}

export interface McpActiveResource {
  name: string
  description: string
  uri: string
}

export interface McpActiveServer {
  id: string
  name: string
  transport: 'stdio' | 'sse' | 'streamable-http'
  status: 'not_checked' | 'ready' | 'error'
  enabled: boolean
  tools: McpActiveTool[]
  resources: McpActiveResource[]
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(`${baseUrl}${path}`, {
    credentials: 'include',
    ...init,
    headers: {
      ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      ...init.headers,
    },
  })
  if (!response.ok) {
    const data = await response.json().catch(() => ({})) as { detail?: string }
    throw new Error(data.detail || 'La demande MCP a échoué.')
  }
  return await response.json() as T
}

export function listActiveMcpServers() {
  return request<McpActiveServer[]>('/mcp/servers')
}

export function refreshActiveMcpServers() {
  return request<McpActiveServer[]>('/mcp/refresh', { method: 'POST' })
}
