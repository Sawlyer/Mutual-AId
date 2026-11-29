import { afterEach, describe, expect, it, vi } from 'vitest'
import { listActiveMcpServers, refreshActiveMcpServers } from '@/services/mcp-service'

describe('mcp service', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('lists active tools and refreshes them with the session cookie', async () => {
    const servers = [{ id: 'docs', name: 'Docs', transport: 'streamable-http', status: 'ready', enabled: true, tools: [{ name: 'search', description: 'Search' }], resources: [] }]
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify(servers), { status: 200, headers: { 'Content-Type': 'application/json' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(servers), { status: 200, headers: { 'Content-Type': 'application/json' } }))
    vi.stubGlobal('fetch', fetchMock)

    await expect(listActiveMcpServers()).resolves.toEqual(servers)
    await expect(refreshActiveMcpServers()).resolves.toEqual(servers)
    expect(fetchMock).toHaveBeenNthCalledWith(1, '/api/mcp/servers', expect.objectContaining({ credentials: 'include' }))
    expect(fetchMock).toHaveBeenNthCalledWith(2, '/api/mcp/refresh', expect.objectContaining({ method: 'POST', credentials: 'include' }))
  })
})
