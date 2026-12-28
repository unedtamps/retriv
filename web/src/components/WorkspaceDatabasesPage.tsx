import { useEffect, useState, type FormEvent } from 'react'
import {
  CheckCircle2,
  Database,
  Play,
  Plus,
  RefreshCw,
  ShieldAlert,
  Trash2,
} from 'lucide-react'
import { getErrorMessage, isUnauthorized, workspaceDatabases } from '../api'
import type {
  DatabasePreviewResult,
  DatabaseTableDoc,
  Workspace,
  WorkspaceDatabaseConnection,
} from '../types'

interface WorkspaceDatabasesPageProps {
  workspace: Workspace
  onUnauthorized: () => void
  onNotice: (message: string, tone?: 'success' | 'error') => void
}

export function WorkspaceDatabasesPage({
  workspace,
  onUnauthorized,
  onNotice,
}: WorkspaceDatabasesPageProps) {
  const isOwner = workspace.membership_role === 'owner'
  const canCurate = workspace.membership_role === 'owner' || workspace.membership_role === 'editor'

  const [connections, setConnections] = useState<WorkspaceDatabaseConnection[]>([])
  const [loading, setLoading] = useState(true)
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [tables, setTables] = useState<DatabaseTableDoc[]>([])
  const [tablesLoading, setTablesLoading] = useState(false)
  const [busyAction, setBusyAction] = useState<string | null>(null)

  // New connection form
  const [showCreate, setShowCreate] = useState(false)
  const [newName, setNewName] = useState('')
  const [newDsn, setNewDsn] = useState('')
  const [newDesc, setNewDesc] = useState('')
  const [newDeniedCols, setNewDeniedCols] = useState('')
  const [newRules, setNewRules] = useState('')

  // Selected connection global rules editor
  const [rulesDraft, setRulesDraft] = useState('')
  // Selected table doc editor
  const [editingTableId, setEditingTableId] = useState<string | null>(null)
  const [summaryDraft, setSummaryDraft] = useState('')
  const [grainDraft, setGrainDraft] = useState('')
  const [caveatsDraft, setCaveatsDraft] = useState('')

  // Read-only SQL preview
  const [sqlInput, setSqlInput] = useState('SELECT 1 AS ok')
  const [preview, setPreview] = useState<DatabasePreviewResult | null>(null)

  const selected = connections.find((c) => c.id === selectedId) ?? connections[0] ?? null
  const activeConnectionId = selected?.id ?? null

  useEffect(() => {
    const controller = new AbortController()
    workspaceDatabases
      .list(workspace.id, controller.signal)
      .then((items) => {
        setConnections(items)
        setSelectedId((prev) =>
          prev !== null && items.some((c) => c.id === prev) ? prev : (items[0]?.id ?? null),
        )
        const first = items[0] ?? null
        setRulesDraft(first?.default_rules ?? '')
        setPreview(null)
        setEditingTableId(null)
      })
      .catch((caught: unknown) => {
        if (controller.signal.aborted) return
        if (isUnauthorized(caught)) onUnauthorized()
        else onNotice(getErrorMessage(caught), 'error')
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [workspace.id, onUnauthorized, onNotice])

  useEffect(() => {
    if (activeConnectionId === null) return
    const controller = new AbortController()
    workspaceDatabases
      .listTables(workspace.id, activeConnectionId, controller.signal)
      .then((items) => setTables(items))
      .catch((caught: unknown) => {
        if (controller.signal.aborted) return
        if (isUnauthorized(caught)) onUnauthorized()
      })
      .finally(() => {
        if (!controller.signal.aborted) setTablesLoading(false)
      })
    return () => controller.abort()
  }, [workspace.id, activeConnectionId, onUnauthorized])

  function selectConnection(conn: WorkspaceDatabaseConnection) {
    setSelectedId(conn.id)
    setRulesDraft(conn.default_rules)
    setEditingTableId(null)
    setPreview(null)
    setTablesLoading(true)
  }

  async function handleCreate(event: FormEvent) {
    event.preventDefault()
    if (!newName.trim() || !newDsn.trim()) return
    setBusyAction('create')
    try {
      const denied = newDeniedCols
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean)
      const created = await workspaceDatabases.create(workspace.id, {
        name: newName.trim(),
        dsn: newDsn.trim(),
        description: newDesc.trim(),
        denied_columns: denied,
        default_rules: newRules.trim(),
      })
      setConnections((prev) => [...prev, created])
      setSelectedId(created.id)
      setShowCreate(false)
      setNewName('')
      setNewDsn('')
      setNewDesc('')
      setNewDeniedCols('')
      setNewRules('')
      onNotice(`Connected ${created.name}. Run Test & Introspect to load its schema.`)
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else onNotice(getErrorMessage(caught), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  async function handleTest(conn: WorkspaceDatabaseConnection) {
    setBusyAction(`test:${conn.id}`)
    try {
      const res = await workspaceDatabases.test(workspace.id, conn.id)
      setConnections((prev) =>
        prev.map((c) =>
          c.id === conn.id
            ? { ...c, last_test_ok: res.ok, last_test_error: res.error }
            : c,
        ),
      )
      onNotice(
        res.ok
          ? `Connection verified (${res.elapsed_ms.toFixed(0)} ms).`
          : res.error || 'Connection test failed.',
        res.ok ? 'success' : 'error',
      )
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else onNotice(getErrorMessage(caught), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  async function handleIntrospect(conn: WorkspaceDatabaseConnection) {
    setBusyAction(`introspect:${conn.id}`)
    try {
      const docs = await workspaceDatabases.introspect(workspace.id, conn.id)
      setTables(docs)
      setConnections((prev) =>
        prev.map((c) => (c.id === conn.id ? { ...c, table_count: docs.length } : c)),
      )
      onNotice(`Introspected ${docs.length} table(s). Existing curated annotations were preserved.`)
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else onNotice(getErrorMessage(caught), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  async function handleSaveRules(conn: WorkspaceDatabaseConnection) {
    setBusyAction(`rules:${conn.id}`)
    try {
      const updated = await workspaceDatabases.update(workspace.id, conn.id, {
        default_rules: rulesDraft,
      })
      setConnections((prev) => prev.map((c) => (c.id === conn.id ? updated : c)))
      onNotice('Global query rules saved.')
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else onNotice(getErrorMessage(caught), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  async function handleSaveTableDoc(conn: WorkspaceDatabaseConnection, doc: DatabaseTableDoc) {
    setBusyAction(`table:${doc.id}`)
    try {
      const updated = await workspaceDatabases.updateTableDoc(workspace.id, conn.id, doc.id, {
        business_summary: summaryDraft,
        grain: grainDraft,
        caveats: caveatsDraft,
      })
      setTables((prev) => prev.map((t) => (t.id === doc.id ? updated : t)))
      setEditingTableId(null)
      onNotice(`Updated schema docs for ${doc.table_name}.`)
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else onNotice(getErrorMessage(caught), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  async function handleDelete(conn: WorkspaceDatabaseConnection) {
    setBusyAction(`delete:${conn.id}`)
    try {
      await workspaceDatabases.remove(workspace.id, conn.id)
      const remaining = connections.filter((c) => c.id !== conn.id)
      setConnections(remaining)
      setSelectedId(remaining[0]?.id ?? null)
      onNotice(`Removed ${conn.name}.`)
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else onNotice(getErrorMessage(caught), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  async function handlePreviewSql(conn: WorkspaceDatabaseConnection) {
    setBusyAction('query')
    try {
      const result = await workspaceDatabases.previewQuery(workspace.id, conn.id, sqlInput, 50)
      setPreview(result)
    } catch (caught) {
      if (isUnauthorized(caught)) onUnauthorized()
      else onNotice(getErrorMessage(caught), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  return (
    <div className="mx-auto flex w-full max-w-6xl flex-col gap-6 px-4 py-6 sm:px-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <p className="text-xs font-medium uppercase tracking-wider text-ink-soft">
            {workspace.name} · Read-only SQL connectors
          </p>
          <h1 className="mt-1 text-xl font-semibold tracking-[-0.02em] text-ink">
            Connected databases &amp; schema docs
          </h1>
          <p className="mt-1 text-sm text-ink-soft">
            Connect external read-only SQL databases and curate business rules, column units,
            enum mappings, and caveats so the agent writes accurate SQL on the first try.
          </p>
        </div>
        {isOwner ? (
          <button
            type="button"
            className="btn-primary inline-flex items-center gap-1.5"
            onClick={() => setShowCreate((v) => !v)}
          >
            <Plus size={15} />
            Connect database
          </button>
        ) : null}
      </div>

      {showCreate && isOwner ? (
        <form
          onSubmit={(e) => void handleCreate(e)}
          className="grid gap-3 rounded-xl border border-line bg-surface p-4"
        >
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="grid gap-1 text-xs font-medium text-ink">
              Connection name
              <input
                className="input"
                placeholder="Enterprise Analytics Warehouse"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                required
              />
            </label>
            <label className="grid gap-1 text-xs font-medium text-ink">
              Read-only DSN (encrypted at rest)
              <input
                className="input font-mono text-xs"
                type="password"
                placeholder="postgresql://readonly_user:pass@host:5432/analytics"
                value={newDsn}
                onChange={(e) => setNewDsn(e.target.value)}
                required
              />
            </label>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="grid gap-1 text-xs font-medium text-ink">
              Description
              <input
                className="input"
                placeholder="Billing, CRM accounts, orders, invoices, and usage metrics"
                value={newDesc}
                onChange={(e) => setNewDesc(e.target.value)}
              />
            </label>
            <label className="grid gap-1 text-xs font-medium text-ink">
              Denied columns (comma-separated, never exposed to SQL)
              <input
                className="input font-mono text-xs"
                placeholder="users.password_hash, users.api_secret, ssn"
                value={newDeniedCols}
                onChange={(e) => setNewDeniedCols(e.target.value)}
              />
            </label>
          </div>
          <label className="grid gap-1 text-xs font-medium text-ink">
            Global query rules (soft deletes, currency units, fiscal calendar)
            <textarea
              className="input min-h-[76px] text-xs"
              placeholder="1. Always filter deleted_at IS NULL. 2. *_cents columns are in cents (divide by 100.0)."
              value={newRules}
              onChange={(e) => setNewRules(e.target.value)}
            />
          </label>
          <div className="flex justify-end gap-2">
            <button type="button" className="btn-ghost" onClick={() => setShowCreate(false)}>
              Cancel
            </button>
            <button type="submit" className="btn-primary" disabled={busyAction === 'create'}>
              {busyAction === 'create' ? 'Saving...' : 'Save connection'}
            </button>
          </div>
        </form>
      ) : null}

      {loading ? (
        <p className="text-sm text-ink-soft">Loading database connections...</p>
      ) : connections.length === 0 ? (
        <div className="rounded-xl border border-dashed border-line bg-surface/50 p-8 text-center">
          <Database className="mx-auto mb-2 text-ink-soft" size={24} />
          <p className="text-sm font-medium text-ink">No external databases connected yet</p>
          <p className="mt-1 text-xs text-ink-soft">
            {isOwner
              ? 'Click "Connect database" to attach a read-only PostgreSQL database to this workspace.'
              : 'Ask a workspace owner to connect a read-only SQL database.'}
          </p>
        </div>
      ) : (
        <div className="grid gap-6 lg:grid-cols-[260px_1fr]">
          <div className="flex flex-col gap-2">
            {connections.map((conn) => (
              <button
                key={conn.id}
                type="button"
                onClick={() => selectConnection(conn)}
                className={`flex flex-col items-start gap-1 rounded-xl border p-3 text-left transition ${
                  selected?.id === conn.id
                    ? 'border-accent bg-surface shadow-xs'
                    : 'border-line bg-surface/50 hover:bg-surface'
                }`}
              >
                <div className="flex w-full items-center justify-between gap-2">
                  <span className="truncate text-sm font-medium text-ink">{conn.name}</span>
                  <span className="stamp text-[10px] uppercase">{conn.engine}</span>
                </div>
                <span className="truncate font-mono text-[11px] text-ink-soft">
                  {conn.host_summary}
                </span>
                <span className="text-[11px] text-ink-soft">
                  {conn.table_count} table(s) ·{' '}
                  {conn.last_test_ok === true
                    ? 'Healthy'
                    : conn.last_test_ok === false
                      ? 'Test failed'
                      : 'Untested'}
                </span>
              </button>
            ))}
          </div>

          {selected !== null ? (
            <div className="flex min-w-0 flex-col gap-5">
              <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-line bg-surface p-4">
                <div className="min-w-0">
                  <h2 className="text-base font-semibold text-ink">{selected.name}</h2>
                  <p className="font-mono text-xs text-ink-soft">{selected.host_summary}</p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  {isOwner ? (
                    <button
                      type="button"
                      className="btn-ghost inline-flex items-center gap-1.5 text-xs"
                      disabled={busyAction === `test:${selected.id}`}
                      onClick={() => void handleTest(selected)}
                    >
                      <CheckCircle2 size={14} />
                      Test
                    </button>
                  ) : null}
                  {canCurate ? (
                    <button
                      type="button"
                      className="btn-ghost inline-flex items-center gap-1.5 text-xs"
                      disabled={busyAction === `introspect:${selected.id}`}
                      onClick={() => void handleIntrospect(selected)}
                    >
                      <RefreshCw size={14} />
                      Introspect schema
                    </button>
                  ) : null}
                  {isOwner ? (
                    <button
                      type="button"
                      className="btn-ghost inline-flex items-center gap-1.5 text-xs text-danger"
                      disabled={busyAction === `delete:${selected.id}`}
                      onClick={() => void handleDelete(selected)}
                    >
                      <Trash2 size={14} />
                      Remove
                    </button>
                  ) : null}
                </div>
              </div>

              <div className="rounded-xl border border-line bg-surface p-4">
                <div className="mb-2 flex items-center justify-between">
                  <h3 className="text-sm font-semibold text-ink">Global query rules</h3>
                  {canCurate ? (
                    <button
                      type="button"
                      className="btn-primary text-xs"
                      disabled={busyAction === `rules:${selected.id}`}
                      onClick={() => void handleSaveRules(selected)}
                    >
                      Save rules
                    </button>
                  ) : null}
                </div>
                <textarea
                  className="input min-h-[84px] w-full text-xs"
                  readOnly={!canCurate}
                  value={rulesDraft}
                  onChange={(e) => setRulesDraft(e.target.value)}
                  placeholder="Document soft deletes, currency units, fiscal year rules, and join pitfalls..."
                />
              </div>

              <div className="rounded-xl border border-line bg-surface p-4">
                <h3 className="mb-3 text-sm font-semibold text-ink">
                  Tables &amp; curated schema docs ({tables.length})
                </h3>
                {tablesLoading ? (
                  <p className="text-xs text-ink-soft">Loading tables...</p>
                ) : tables.length === 0 ? (
                  <p className="text-xs text-ink-soft">
                    No tables introspected yet. Click &ldquo;Introspect schema&rdquo; above.
                  </p>
                ) : (
                  <div className="flex flex-col gap-3">
                    {tables.map((doc) => {
                      const isEditing = editingTableId === doc.id
                      return (
                        <div key={doc.id} className="rounded-lg border border-line p-3">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-2">
                              <span className="font-mono text-xs font-semibold text-ink">
                                {doc.table_name}
                              </span>
                              <span className="stamp text-[10px]">
                                {doc.columns_meta.length} cols
                              </span>
                              {doc.row_estimate !== null ? (
                                <span className="text-[11px] text-ink-soft">
                                  ~{doc.row_estimate.toLocaleString()} rows
                                </span>
                              ) : null}
                            </div>
                            {canCurate && !isEditing ? (
                              <button
                                type="button"
                                className="btn-ghost text-xs"
                                onClick={() => {
                                  setEditingTableId(doc.id)
                                  setSummaryDraft(doc.business_summary)
                                  setGrainDraft(doc.grain)
                                  setCaveatsDraft(doc.caveats)
                                }}
                              >
                                Edit docs
                              </button>
                            ) : null}
                          </div>

                          {isEditing ? (
                            <div className="mt-3 grid gap-2">
                              <input
                                className="input text-xs"
                                placeholder="Business summary"
                                value={summaryDraft}
                                onChange={(e) => setSummaryDraft(e.target.value)}
                              />
                              <input
                                className="input text-xs"
                                placeholder="Grain (e.g. One row per order line item)"
                                value={grainDraft}
                                onChange={(e) => setGrainDraft(e.target.value)}
                              />
                              <textarea
                                className="input min-h-[60px] text-xs"
                                placeholder="Caveats (soft-delete filters, fan-out join warnings, enum mappings)"
                                value={caveatsDraft}
                                onChange={(e) => setCaveatsDraft(e.target.value)}
                              />
                              <div className="flex justify-end gap-2">
                                <button
                                  type="button"
                                  className="btn-ghost text-xs"
                                  onClick={() => setEditingTableId(null)}
                                >
                                  Cancel
                                </button>
                                <button
                                  type="button"
                                  className="btn-primary text-xs"
                                  disabled={busyAction === `table:${doc.id}`}
                                  onClick={() => void handleSaveTableDoc(selected, doc)}
                                >
                                  Save table docs
                                </button>
                              </div>
                            </div>
                          ) : (
                            <div className="mt-1.5 grid gap-1 text-xs text-ink-soft">
                              {doc.business_summary ? <p>{doc.business_summary}</p> : null}
                              {doc.grain ? (
                                <p>
                                  <strong className="text-ink">Grain:</strong> {doc.grain}
                                </p>
                              ) : null}
                              {doc.caveats ? (
                                <p className="inline-flex items-start gap-1 text-amber-600 dark:text-amber-400">
                                  <ShieldAlert size={13} className="mt-0.5 shrink-0" />
                                  <span>{doc.caveats}</span>
                                </p>
                              ) : null}
                            </div>
                          )}
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>

              <div className="rounded-xl border border-line bg-surface p-4">
                <div className="mb-2 flex items-center justify-between">
                  <h3 className="text-sm font-semibold text-ink">Read-only SQL preview</h3>
                  <button
                    type="button"
                    className="btn-primary inline-flex items-center gap-1.5 text-xs"
                    disabled={busyAction === 'query'}
                    onClick={() => void handlePreviewSql(selected)}
                  >
                    <Play size={13} />
                    Run SELECT
                  </button>
                </div>
                <textarea
                  className="input min-h-[72px] w-full font-mono text-xs"
                  value={sqlInput}
                  onChange={(e) => setSqlInput(e.target.value)}
                />
                {preview !== null ? (
                  <div className="mt-3 overflow-x-auto">
                    <p className="mb-1 text-[11px] text-ink-soft">
                      {preview.row_count} row(s) in {preview.elapsed_ms.toFixed(1)} ms
                      {preview.truncated ? ' (truncated)' : ''}
                    </p>
                    <table className="w-full border-collapse text-left text-xs">
                      <thead>
                        <tr className="border-b border-line">
                          {preview.columns.map((c) => (
                            <th key={c} className="px-2 py-1 font-mono font-medium text-ink">
                              {c}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {preview.rows.map((row, idx) => (
                          <tr key={idx} className="border-b border-line/50">
                            {preview.columns.map((c) => (
                              <td key={c} className="px-2 py-1 font-mono text-ink-soft">
                                {row[c] === null || row[c] === undefined
                                  ? 'NULL'
                                  : String(row[c])}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>
      )}
    </div>
  )
}
