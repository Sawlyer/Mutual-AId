import { memo, useMemo, useState } from 'react'
import { motion, useReducedMotion } from 'motion/react'
import { Check, X } from 'lucide-react'
import {
  Background, BackgroundVariant, Controls, Handle, Position, ReactFlow,
  type Edge, type Node, type NodeProps,
} from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { Execution, ExecutionTask } from '@/types/execution'

type TaskNodeData = { task: ExecutionTask }
type TaskNodeType = Node<TaskNodeData, 'task'>

const statusStyles: Record<string, string> = {
  pending: 'border-border bg-card text-muted-foreground', ready: 'border-blue-500/30 bg-blue-500/5 text-blue-700 dark:text-blue-300',
  running: 'border-violet-500/40 bg-violet-500/8 text-violet-700 dark:text-violet-300', completed: 'border-emerald-500/30 bg-emerald-500/5 text-emerald-700 dark:text-emerald-300',
  failed: 'border-destructive/30 bg-destructive/5 text-destructive', blocked: 'border-orange-500/30 bg-orange-500/5 text-orange-700 dark:text-orange-300',
  awaiting_approval: 'border-amber-500/30 bg-amber-500/5 text-amber-700 dark:text-amber-300', validating: 'border-amber-500/30 bg-amber-500/5 text-amber-700 dark:text-amber-300',
}

const TaskNodeView = memo(function TaskNodeView({ data }: NodeProps<TaskNodeType>) {
  const { task } = data
  const agent = task.agent_profile_snapshot?.name
  return <div className={`w-[232px] rounded-xl border p-3 shadow-sm ${statusStyles[task.status] ?? statusStyles.pending} ${task.status === 'running' ? 'ring-2 ring-violet-500/15' : ''}`}>
    <Handle type="target" position={Position.Left} className="!size-2 !border-0 !bg-muted-foreground/60" />
    <div className="flex items-start justify-between gap-2"><p className="line-clamp-2 min-h-10 text-xs font-semibold leading-5 text-foreground">{task.title}</p><Badge variant="outline" className="h-5 shrink-0 px-1.5 text-[9px] capitalize">{task.status.replaceAll('_', ' ')}</Badge></div>
    <p className="mt-2 truncate text-[10px] text-muted-foreground">{typeof agent === 'string' ? agent : task.capability_ids.join(' · ') || 'Assistant'}</p>
    <ToolBadges tools={task.tools_used} />
    {task.result && <p className="mt-2 line-clamp-2 border-t border-border/60 pt-2 text-[10px] leading-4 text-muted-foreground">{task.result}</p>}
    <Handle type="source" position={Position.Right} className="!size-2 !border-0 !bg-primary/70" />
  </div>
})

const nodeTypes = { task: TaskNodeView }

function positionTasks(tasks: ExecutionTask[]): TaskNodeType[] {
  const byId = new Map(tasks.map((task) => [task.id, task]))
  const levels = new Map<string, number>()
  const resolveLevel = (id: string, visiting = new Set<string>()): number => {
    if (levels.has(id)) return levels.get(id) ?? 0
    if (visiting.has(id)) return 0
    visiting.add(id)
    const task = byId.get(id)
    const level = task?.dependencies.length
      ? 1 + Math.max(...task.dependencies.map((dependency) => byId.has(dependency) ? resolveLevel(dependency, new Set(visiting)) : -1))
      : 0
    levels.set(id, Math.max(0, level))
    return Math.max(0, level)
  }
  tasks.forEach((task) => resolveLevel(task.id))
  const rowsByLevel = new Map<number, number>()
  return tasks.map((task) => {
    const level = levels.get(task.id) ?? 0
    const row = rowsByLevel.get(level) ?? 0
    rowsByLevel.set(level, row + 1)
    return { id: task.id, type: 'task', position: { x: level * 300, y: row * 150 }, data: { task }, draggable: false, selectable: true } as TaskNodeType
  })
}

interface WorkflowGraphProps {
  execution: Execution
  busy?: boolean
  onDecide?: (approvalId: string, decision: 'approve' | 'reject') => void
}

export function WorkflowGraph({ execution, busy = false, onDecide }: WorkflowGraphProps) {
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const reduceMotion = useReducedMotion()
  const nodes = useMemo(() => positionTasks(execution.tasks), [execution.tasks])
  const edges: Edge[] = useMemo(() => {
    const validIds = new Set(execution.tasks.map((task) => task.id))
    return execution.tasks.flatMap((task) => task.dependencies
      .filter((dependency) => validIds.has(dependency))
      .map((dependency) => ({ id: `${dependency}-${task.id}`, source: dependency, target: task.id, animated: task.status === 'running', style: { stroke: 'var(--color-border)', strokeWidth: 1.5 } })))
  }, [execution.tasks])
  const selected = execution.tasks.find((task) => task.id === selectedId) ?? null
  if (execution.tasks.length === 0) return <div className="rounded-xl border border-dashed p-8 text-center text-sm text-muted-foreground">Cette exécution ne contient aucune tâche.</div>

  return <div className="space-y-4">
    <McpUsage tasks={execution.tasks} />
    <div className={`grid gap-4 ${selected ? 'xl:grid-cols-[minmax(0,1fr)_300px]' : 'grid-cols-1'}`}>
    <section className="space-y-2 sm:hidden" aria-label="Liste du workflow">
      {execution.tasks.map((task, index) => <button type="button" key={task.id} onClick={() => setSelectedId((current) => current === task.id ? null : task.id)} aria-pressed={selectedId === task.id} className="w-full rounded-xl border bg-card p-4 text-left shadow-sm transition-colors aria-pressed:border-primary/50 aria-pressed:ring-2 aria-pressed:ring-primary/10">
        <span className="flex items-start justify-between gap-3"><span className="flex items-start gap-3"><span className="grid size-6 shrink-0 place-items-center rounded-md bg-muted text-xs">{index + 1}</span><span className="font-medium">{task.title}</span></span><Badge variant="outline" className="shrink-0 capitalize">{task.status.replaceAll('_', ' ')}</Badge></span>
        {task.dependencies.length > 0 && <span className="mt-2 block pl-9 text-xs text-muted-foreground">Dépend de : {task.dependencies.join(', ')}</span>}
        <span className="mt-2 block pl-9"><ToolBadges tools={task.tools_used} /></span>
      </button>)}
    </section>
    <div className="hidden h-[540px] overflow-hidden rounded-xl border bg-muted/15 sm:block xl:h-[620px]" aria-label="Graphe des dépendances">
      <ReactFlow<TaskNodeType, Edge> nodes={nodes} edges={edges} nodeTypes={nodeTypes} fitView fitViewOptions={{ padding: 0.2 }} minZoom={0.2} maxZoom={1.5} nodesConnectable={false} nodesDraggable={false} onNodeClick={(_, node) => setSelectedId((current) => current === node.id ? null : node.id)}>
        <Background variant={BackgroundVariant.Dots} gap={20} size={1} color="var(--color-border)" />
        <Controls position="bottom-left" />
      </ReactFlow>
    </div>
    {selected && <motion.aside
      key={selected.id}
      aria-label={`Détails de la tâche : ${selected.title}`}
      initial={reduceMotion ? false : { opacity: 0, x: 12, scale: 0.98 }}
      animate={{ opacity: 1, x: 0, scale: 1 }}
      exit={{ opacity: 0, x: 8 }}
      transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
      className="rounded-xl border bg-card p-4"
    >
      <div className="mb-4 flex justify-end">
        <Button type="button" variant="ghost" size="icon" aria-label="Fermer les détails de la tâche" onClick={() => setSelectedId(null)}>
          <X className="size-4" />
        </Button>
      </div>
      <TaskDetails task={selected} busy={busy} onDecide={onDecide} />
    </motion.aside>}
    </div>
  </div>
}

function McpUsage({ tasks }: { tasks: ExecutionTask[] }) {
  const used = [...new Set(tasks.flatMap((task) => task.tools_used ?? []))]
  const planned = [...new Set(tasks.flatMap((task) => task.connector_ids.filter((id) => id.startsWith('mcp:'))))]
  return <section aria-label="Outils MCP" className="rounded-xl border bg-card p-4">
    <h2 className="text-sm font-semibold">Outils MCP</h2>
    {used.length > 0
      ? <div className="mt-2"><ToolBadges tools={used} /></div>
      : planned.length > 0
        ? <p className="mt-1 text-sm text-muted-foreground">{planned.length} serveur{planned.length > 1 ? 's' : ''} MCP prévu{planned.length > 1 ? 's' : ''} pour ces tâches.</p>
        : <p className="mt-1 text-sm text-muted-foreground">Aucun outil MCP n’a été utilisé. Les tâches ont répondu sans serveur externe.</p>}
  </section>
}

function ToolBadges({ tools }: { tools?: string[] }) {
  if (!tools || tools.length === 0) return null
  const visible = tools.slice(0, 3)
  return <span className="mt-2 flex flex-wrap gap-1">{visible.map((tool) => <Badge key={tool} variant="outline" className="h-5 max-w-full truncate px-1.5 text-[9px]">{tool}</Badge>)}{tools.length > visible.length && <Badge variant="outline" className="h-5 px-1.5 text-[9px]">+{tools.length - visible.length}</Badge>}</span>
}

function TaskDetails({ task, busy, onDecide }: { task: ExecutionTask; busy: boolean; onDecide?: WorkflowGraphProps['onDecide'] }) {
  const agent = task.agent_profile_snapshot?.name
  return <div className="space-y-4"><div><p className="text-xs text-muted-foreground">Tâche</p><h2 className="mt-1 font-semibold">{task.title}</h2><Badge className="mt-2 capitalize" variant="outline">{task.status.replaceAll('_', ' ')}</Badge></div>
    {task.description && <section><h3 className="text-xs font-medium">Description</h3><p className="mt-1 whitespace-pre-wrap text-sm text-muted-foreground">{task.description}</p></section>}
    <section><h3 className="text-xs font-medium">Agent</h3><p className="mt-1 text-sm text-muted-foreground">{typeof agent === 'string' ? agent : 'Assistant'}</p></section>
    {task.dependencies.length > 0 && <section><h3 className="text-xs font-medium">Dépendances</h3><ul className="mt-1 list-inside list-disc text-sm text-muted-foreground">{task.dependencies.map((item) => <li key={item}>{item}</li>)}</ul></section>}
    {task.tools_used && task.tools_used.length > 0 && <section><h3 className="text-xs font-medium">Outils MCP</h3><div className="mt-2"><ToolBadges tools={task.tools_used} /></div></section>}
    {task.expected_output && <section><h3 className="text-xs font-medium">Résultat attendu</h3><p className="mt-1 text-sm text-muted-foreground">{task.expected_output}</p></section>}
    {task.result && <section><h3 className="text-xs font-medium">Résultat</h3><p className="mt-1 max-h-56 overflow-y-auto whitespace-pre-wrap rounded-lg bg-muted/60 p-3 text-sm">{task.result}</p></section>}
    {task.error && <section><h3 className="text-xs font-medium text-destructive">Erreur</h3><p className="mt-1 text-sm text-destructive">{task.error}</p></section>}
    {task.status === 'awaiting_approval' && task.approval_id && onDecide && <section className="rounded-lg border border-amber-500/20 bg-amber-500/5 p-3">
      <h3 className="text-sm font-medium">Approbation requise</h3>
      <p className="mt-1 text-xs text-muted-foreground">Cette action attend votre décision avant de poursuivre.</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button size="sm" disabled={busy} onClick={() => onDecide(task.approval_id!, 'approve')}><Check />Approuver</Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => onDecide(task.approval_id!, 'reject')}>Refuser</Button>
      </div>
    </section>}
  </div>
}
