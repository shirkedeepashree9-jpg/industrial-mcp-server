import { useState } from "react"
import type { Capability, CapabilityKind, Registry as Discovery } from "./api.ts"
import { capabilityTitle, label, pretty } from "./model.ts"
import { Dialog, Icon, Notice, Refresh } from "./ui.tsx"

const sections: { kind: CapabilityKind; name: string; icon: string }[] = [
  { kind: "tool", name: "Tools", icon: "terminal" },
  { kind: "resource", name: "Resources", icon: "layers" },
  { kind: "prompt", name: "Prompts", icon: "bubble" },
]
const toolIcons: Record<string, string> = {
  query_operational_data: "database", search_documents: "file", get_sensor_data: "sensor", generate_quality_report: "quality",
}

export function RegistryHero() {
  return <section className="hero">
    <div className="hero-copy"><h1>Capability Registry</h1>
      <p>Discover the tools, resources, and prompts available through your DataBridge connection.</p>
    </div>
  </section>
}

function Details({ capability, dismiss }: { capability: Capability; dismiss: () => void }) {
  const [schema, setSchema] = useState<"input" | "output">("input")
  const data = schema === "input" ? capability.input_schema : capability.output_schema
  return <Dialog title={capabilityTitle(capability)} dismiss={dismiss}>
    <p className="dialog-description">{capability.description}</p>
    <div className="role-list" aria-label="Permitted roles">{capability.roles.map(role => <span className="role" key={role}>{label(role)}</span>)}</div>
    {capability.kind === "tool" && <>
      <div className="segmented" role="group" aria-label="Schema type">
        <button aria-pressed={schema === "input"} onClick={() => setSchema("input")}>Input schema</button>
        <button aria-pressed={schema === "output"} onClick={() => setSchema("output")}>Output schema</button>
      </div>
      {data ? <pre className="code" tabIndex={0} aria-label={`${schema} JSON schema`}>{pretty(data)}</pre>
        : <Notice title="Schema unavailable">The negotiated MCP session returned no {schema} schema.</Notice>}
      <a className="button primary dialog-action" href={`#playground?tool=${encodeURIComponent(capability.name)}`} onClick={dismiss}>
        Open in playground <Icon name="arrow" size={16} />
      </a>
    </>}
    {capability.kind === "resource" && <dl className="info-pairs">
      <div><dt>Resource URI</dt><dd><code>{capability.uri}</code></dd></div>
      {capability.mime_type && <div><dt>Media type</dt><dd>{capability.mime_type}</dd></div>}
    </dl>}
    {capability.kind === "prompt" && (capability.arguments?.length
      ? <dl className="info-pairs">{capability.arguments.map(argument => <div key={argument.name}>
        <dt>{argument.name} {argument.required && <span className="subtle">· Required</span>}</dt><dd>{argument.description || "—"}</dd>
      </div>)}</dl> : <Notice title="This prompt takes no arguments." />)}
  </Dialog>
}

export function Registry({ registry, pending, error, refresh }: {
  registry: Discovery | null; pending: boolean; error: string | null; refresh: () => void;
}) {
  const [section, setSection] = useState<CapabilityKind>("tool")
  const [details, setDetails] = useState<Capability | null>(null)
  const capabilities = registry?.capabilities ?? []
  const visible = capabilities.filter(capability => capability.kind === section)
  return <>
    <RegistryHero />
    <section aria-label="MCP capabilities">
      <div className="registry-toolbar">
        <div className="tabs" role="group" aria-label="Capability type">
          {sections.map(item => <button key={item.kind} aria-pressed={section === item.kind} onClick={() => setSection(item.kind)}>
            <Icon name={item.icon} size={16} /> {item.name}
            {registry && <span className="tab-count">{capabilities.filter(capability => capability.kind === item.kind).length}</span>}
          </button>)}
        </div>
        <Refresh refresh={refresh} pending={pending} />
      </div>
      {error && <Notice title="MCP discovery unavailable" tone="error">{error}</Notice>}
      {pending && !registry && <Notice title="Discovering capabilities…" />}
      {registry && !visible.length && <Notice title={`No ${sections.find(item => item.kind === section)?.name.toLowerCase()} available`}>
        Discovery is scoped to your assigned roles.
      </Notice>}
      {visible.length > 0 && <div className="capability-grid">{visible.map(capability => <article className="card capability-card" key={capability.name}>
        <div className="capability-heading">
          <span className="icon-tile"><Icon name={toolIcons[capability.name] ?? sections.find(item => item.kind === capability.kind)!.icon} /></span>
          <div className="capability-names"><h2>{capabilityTitle(capability)}</h2><code>{capability.uri ?? capability.name}</code></div>
        </div>
        <p>{capability.description}</p>
        <div className="capability-footer">
          <div className="role-list" aria-label="Permitted roles">{capability.roles.map(role => <span className="role" key={role}>{label(role)}</span>)}</div>
          <button className="text-button" onClick={() => setDetails(capability)} aria-label={`${section === "tool" ? "View schema for" : "View details for"} ${capabilityTitle(capability)}`}>
            {section === "tool" ? "View schema" : "Details"} <Icon name="arrowUp" size={14} />
          </button>
        </div>
      </article>)}</div>}
    </section>
    {details && <Details capability={details} dismiss={() => setDetails(null)} />}
  </>
}
