import { useState } from "react"
import { dashboard, type AuditEvent } from "./api.ts"
import { filterAudit, label, number } from "./model.ts"
import { Icon, Notice, PageHeading, Refresh, useLoad } from "./ui.tsx"

const date = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "medium", timeZone: "UTC" })

export function Audit({ authorized }: { authorized: boolean }) {
  const { data, error, pending, refresh } = useLoad(dashboard.audit, authorized)
  const [status, setStatus] = useState<AuditEvent["status"] | "">("")
  const [authorization, setAuthorization] = useState<AuditEvent["authorization"] | "">("")
  const [event, setEvent] = useState("")
  const events = data?.events ?? []
  const filtered = filterAudit(events, status, authorization, event)

  return <>
    <PageHeading title="Audit & Security" subtitle="Review request outcomes and authorization decisions from the local audit store."
      action={authorized && <Refresh refresh={refresh} pending={pending} />} />
    {!authorized && <Notice title="Admin access required">Audit events are available to the admin role.</Notice>}
    {error && <Notice title="Audit events are unavailable" tone="error">{error}</Notice>}
    {pending && !data && authorized && <Notice title="Loading audit events…" />}
    {data && <section className="card audit-card">
      <div className="pane audit-heading"><div className="pane-heading"><span className="icon-tile"><Icon name="shield" /></span><div>
        <h2>Request activity</h2><p>Latest 100 stored events · timestamps in UTC</p>
      </div></div>
      <div className="filters">
        <label className="field">Execution status<select value={status} onChange={e => setStatus(e.target.value as typeof status)}>
          <option value="">All statuses</option><option value="succeeded">Succeeded</option>
          <option value="failed">Failed</option><option value="rejected">Rejected</option>
        </select></label>
        <label className="field">Authorization<select value={authorization} onChange={e => setAuthorization(e.target.value as typeof authorization)}>
          <option value="">All decisions</option><option value="allowed">Allowed</option>
          <option value="denied">Denied</option><option value="not_evaluated">Not evaluated</option>
        </select></label>
        <label className="field">Security event<select value={event} onChange={e => setEvent(e.target.value)}>
          <option value="">All events</option><option value="rate">Rate limits</option><option value="timeout">Timeouts</option>
        </select></label>
      </div></div>
      {filtered.length ? <div className="table-scroll" tabIndex={0} aria-label="Audit event table">
        <table><caption className="sr-only">Filtered audit events</caption>
          <thead><tr><th scope="col">Completed (UTC)</th><th scope="col">Operation</th><th scope="col">Identity</th><th scope="col">Status</th>
            <th scope="col">Authorization</th><th scope="col">Security event</th><th scope="col">Latency</th></tr></thead>
          <tbody>{filtered.map(row => <tr key={row.request_id}>
            <td><time dateTime={row.completed_at}>{date.format(new Date(row.completed_at))}</time></td>
            <td><strong>{row.operation}</strong><code className="table-detail" title={row.request_id}>{row.request_id}</code></td>
            <td>{row.identity ?? "Unverified"}<span className="table-detail">{label(row.transport)}</span></td>
            <td><span className={`pill ${row.status}`}>{label(row.status)}</span></td>
            <td>{label(row.authorization)}</td>
            <td>{row.error_class ? label(row.error_class) : "—"}</td>
            <td>{number(row.latency_ms)} ms</td>
          </tr>)}</tbody>
        </table>
      </div> : <div className="pane"><Notice title={events.length ? "No events match these filters" : "No audit events have been recorded yet"} /></div>}
      <div className="table-foot" aria-live="polite">{filtered.length} of {events.length} events</div>
    </section>}
  </>
}
