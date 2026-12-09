import { useState } from "react"
import { dashboard, type Backend, type Metric, type PerformanceGroup } from "./api.ts"
import { number, sumMeasured } from "./model.ts"
import { Icon, Notice, PageHeading, Refresh, useLoad } from "./ui.tsx"

const backendNames: Record<Backend, string> = {
  database: "SQLite tools", standalone: "Standalone documents", live_rag: "Live DocIntel BM25",
}
const performanceLabels = {
  stdio: "stdio", "streamable-http": "Streamable HTTP",
}

const scorecards = [
  ["Tool execution success rate", "Tool success"],
  ["Functional correctness", "Functional correctness"],
  ["Output schema validity", "Schema validity"],
  ["Evidence reference correctness", "Evidence accuracy"],
] as const
const securityScores = [
  "Correct rejection rate", "Unauthorized execution rate", "Unauthorized disclosure rate", "Audit event completeness",
]

function score(metric: Metric) {
  return metric.denominator ? `${number(metric.numerator * 100 / metric.denominator, 1)}%` : "—"
}

function Chart({ rows }: { rows: PerformanceGroup[] }) {
  const max = Math.max(0, ...rows.map(row => row.p50_ms ?? 0))
  return <div className="benchmark-bars" role="img" aria-label={rows.map(row =>
    `${row.path === "direct" ? "Direct" : "MCP"} ${performanceLabels[row.transport]} median latency ${number(row.p50_ms)} milliseconds`).join(", ")}>
    {rows.map(row => <div className="bar-row" aria-hidden="true" key={`${row.path}-${row.transport}`}>
      <span>{row.path === "direct" ? `Direct · ${performanceLabels[row.transport]}` : `MCP · ${performanceLabels[row.transport]}`}</span>
      <div className="track"><div className={`bar bar-${row.path}`} style={{ width: `${max ? 100 * (row.p50_ms ?? 0) / max : 0}%` }} /></div>
      <strong>{number(row.p50_ms)}{row.p50_ms !== null && " ms"}</strong>
    </div>)}
  </div>
}

export function Evaluation() {
  const { data, error, pending, refresh } = useLoad(dashboard.evaluation)
  const [backend, setBackend] = useState<Backend>("database")
  const [state, setState] = useState<"warm" | "cold">("warm")
  const [concurrency, setConcurrency] = useState(1)
  const groups = data?.groups ?? []
  const levels = [...new Set(groups.map(row => row.concurrency))].sort((a, b) => a - b)
  const backendOptions = [...new Set(groups.map(row => row.backend))]
  const selectedBackend = backendOptions.includes(backend) ? backend : backendOptions[0]
  const selectedLevel = levels.includes(concurrency) ? concurrency : levels[0]
  const rows = groups.filter(row => row.backend === selectedBackend && row.temperature === state && row.concurrency === selectedLevel)
    .sort((a, b) => a.transport.localeCompare(b.transport) || a.path.localeCompare(b.path))
  const metrics = data?.metrics
  return <>
    <PageHeading title="Evaluation Dashboard" subtitle="Review recorded correctness, security, and performance runs on the synthetic Nova corpus."
      action={<Refresh refresh={refresh} pending={pending} />} />
    {error && <Notice title="Evaluation reports are unavailable" tone="error">{error}</Notice>}
    {pending && !data && <Notice title="Loading recorded results…" />}
    {data?.notes.map(note => <Notice key={note} title="Measurement unavailable">{note}</Notice>)}
    {metrics && <>
      <section className="metric-grid" aria-label="Evaluation correctness">
        {scorecards.flatMap(([key, title]) => {
          const metric = metrics[key]
          return metric ? [<article className="card metric" key={key}><h2>{title}</h2><strong>{score(metric)}</strong>
            <span>{metric.numerator} of {metric.denominator} observed{metric.missing > 0 && ` · ${metric.missing} missing`}</span>
          </article>] : []
        })}
      </section>
      <section className="card pane"><div className="pane-heading"><span className="icon-tile"><Icon name="shield" /></span>
        <div><h2>Security evaluation</h2><p>Intentional rejections and access checks.</p></div></div>
        <dl className="score-list">{securityScores.flatMap(key => {
          const metric = metrics[key]
          return metric ? [<div key={key}><dt>{key}</dt><dd>{metric.numerator} / {metric.denominator}{metric.missing > 0 && ` · ${metric.missing} missing`}</dd></div>] : []
        })}</dl>
      </section>
    </>}
    {groups.length > 0 && <section className="card pane benchmark">
      <div className="pane-heading"><span className="icon-tile"><Icon name="chart" /></span>
        <div><h2>Transport performance</h2><p>{number(sumMeasured(groups, "mcp"), 0)} MCP calls and {number(sumMeasured(groups, "direct"), 0)} matched direct calls.</p></div></div>
      <div className="filters">
        <label className="field">Backend<select value={selectedBackend} onChange={e => setBackend(e.target.value as Backend)}>
          {backendOptions.map(value => <option key={value} value={value}>{backendNames[value]}</option>)}
        </select></label>
        <label className="field">Execution state<select value={state} onChange={e => setState(e.target.value as typeof state)}>
          <option value="warm">Warm</option><option value="cold">Cold</option>
        </select></label>
        <label className="field">Concurrency<select value={selectedLevel} onChange={e => setConcurrency(Number(e.target.value))}>
          {levels.map(value => <option key={value} value={value}>{value}</option>)}
        </select></label>
      </div>
      {rows.length ? <>
        <h3>Median request latency</h3>
        <Chart rows={rows} />
        <div className="table-scroll" tabIndex={0} aria-label="Performance comparison">
          <table><caption className="sr-only">Latency, throughput, and paired MCP overhead</caption>
            <thead><tr><th scope="col">Transport</th><th scope="col">Path</th><th scope="col">p50 ms</th><th scope="col">p95 ms</th>
              <th scope="col">Requests/s</th><th scope="col">Paired overhead ms</th><th scope="col">Success / failed</th></tr></thead>
            <tbody>{rows.map(row => <tr key={`${row.path}-${row.transport}`}><td>{performanceLabels[row.transport]}</td>
              <th scope="row">{row.path === "direct" ? "Direct" : "MCP"}</th><td>{number(row.p50_ms)}</td>
              <td>{number(row.p95_ms)}</td><td>{number(row.requests_per_second)}</td>
              <td>{row.path === "mcp" ? number(row.paired_overhead_ms) : "—"}</td><td>{row.successful} / {row.failed}</td></tr>)}</tbody>
          </table>
        </div>
        <p className="subtle">Paired overhead is the median of MCP minus direct latency for matching successful requests.</p>
      </> : <Notice title="No measurements match this selection" />}
    </section>}
    {data && !metrics && !groups.length && !data.notes.length && <Notice title="No recorded evaluation results" />}
  </>
}
