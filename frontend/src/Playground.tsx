import { useEffect, useState, type FormEvent } from "react"
import { dashboard, type Capability, type ToolOutput } from "./api.ts"
import { asObject, capabilityTitle, evidenceFrom, exampleFor, number, parseArguments, pretty } from "./model.ts"
import { Icon, Notice, PageHeading } from "./ui.tsx"

export function Playground({ tools, initial, pending, discoveryError }: {
  tools: Capability[]; initial: string | null; pending: boolean; discoveryError: string | null;
}) {
  const [name, setName] = useState(initial ?? "")
  const [input, setInput] = useState(exampleFor(initial ?? ""))
  const [result, setResult] = useState<ToolOutput | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [running, setRunning] = useState(false)
  const active = tools.find(tool => tool.name === name)
  const evidence = result ? evidenceFrom(result.structured) : []
  const failure = result && asObject(result.structured.error)

  useEffect(() => {
    if (!active && tools.length) {
      setName(tools[0].name)
      setInput(exampleFor(tools[0].name))
    }
  }, [active, tools])

  function select(next: string) {
    setName(next)
    setInput(exampleFor(next))
    setError(null)
    setResult(null)
  }

  async function execute(event: FormEvent) {
    event.preventDefault()
    if (!active || running) return
    setError(null)
    setResult(null)
    try {
      const args = parseArguments(input)
      setRunning(true)
      setResult(await dashboard.execute(active.name, args))
    } catch (issue) {
      setError(issue instanceof Error ? issue.message : "The tool could not be executed.")
    } finally {
      setRunning(false)
    }
  }

  return <>
    <PageHeading title="Tool Playground" subtitle="Run an authorized MCP tool and inspect the response and its evidence." />
    {discoveryError && <Notice title="Tool discovery is unavailable" tone="error">{discoveryError}</Notice>}
    <div className="workspace-grid">
      <form className="card pane tool-form" onSubmit={execute}>
        <div className="pane-heading"><span className="icon-tile"><Icon name="terminal" /></span><div><h2>Tool request</h2><p>Arguments are sent to DataBridge over MCP.</p></div></div>
        <label className="field">Tool
          <select value={active?.name ?? ""} onChange={event => select(event.target.value)} disabled={running || !tools.length}>
            {!tools.length && <option value="">{pending ? "Discovering tools…" : "No tools available for this identity"}</option>}
            {tools.map(tool => <option key={tool.name} value={tool.name}>{capabilityTitle(tool)}</option>)}
          </select>
        </label>
        {active && <p className="field-description">{active.description}</p>}
        <label className="field">Arguments (JSON)
          <textarea spellCheck={false} rows={11} value={input} onChange={event => setInput(event.target.value)}
            aria-invalid={Boolean(error)} aria-describedby={error ? "tool-error" : undefined} disabled={!active || running} />
        </label>
        {error && <p className="input-error" id="tool-error" role="alert">{error}</p>}
        <div className="form-actions"><button className="button primary" disabled={!active || running}>
          <Icon name="play" size={16} /> {running ? "Running…" : "Run tool"}</button>
          <button type="button" className="button secondary" onClick={() => select(name)} disabled={!active || running}>Reset example</button></div>
      </form>
      <section className="card pane response-pane" aria-label="Tool response" aria-busy={running}>
        <div className="pane-heading"><span className="icon-tile"><Icon name="file" /></span><div><h2>Tool response</h2><p>Structured payload and source references.</p></div></div>
        {!result && <Notice title={running ? "Waiting for the MCP response…" : "No response yet"}>{!running && "Run a tool to inspect its results."}</Notice>}
        {result && <>
          <div className="result-summary" aria-live="polite">
            <span className={`pill ${result.is_error ? "failed" : "succeeded"}`}>{result.is_error ? "Failed" : "Succeeded"}</span>
            <span><Icon name="clock" size={16} /> {number(result.elapsed_ms)} ms MCP round trip</span>
            {typeof result.structured.duration_ms === "number" && <span>{number(result.structured.duration_ms)} ms server execution</span>}
          </div>
          {failure && <Notice title={typeof failure.code === "string" ? labelError(failure.code) : "Tool failed"} tone="error">
            {typeof failure.message === "string" ? failure.message : "The MCP service returned a failure."}
          </Notice>}
          {evidence.length > 0 && <div className="evidence">
            <h3>Evidence references</h3>
            <ul>{evidence.map(item => <li key={item.id}><Icon name="link" size={16} /><div>
              <strong>{item.label}</strong><code>{item.id}</code>{item.details && <small>{item.details}</small>}
            </div></li>)}</ul>
          </div>}
          <pre className="code" tabIndex={0} aria-label="Structured response">{pretty(result.structured)}</pre>
        </>}
      </section>
    </div>
  </>
}

function labelError(code: string) {
  return code.replaceAll("_", " ").replace(/^./, char => char.toUpperCase())
}
