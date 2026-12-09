import { useEffect, useRef, useState, type FormEvent } from "react"
import { createRoot } from "react-dom/client"
import { ApiError, dashboard, type Session } from "./api.ts"
import { Audit } from "./Audit.tsx"
import { Evaluation } from "./Evaluation.tsx"
import { label, pages, pagesById, route } from "./model.ts"
import { Playground } from "./Playground.tsx"
import { Registry, RegistryHero } from "./Registry.tsx"
import { Icon, Notice, PageHeading, useLoad } from "./ui.tsx"
import "./style.css"

function SignIn({ onSession }: { onSession: (value: Session) => void }) {
  const [token, setToken] = useState("")
  const [error, setError] = useState<string | null>(null)
  const [pending, setPending] = useState(false)
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (pending) return
    const credential = token.trim()
    setToken("")
    setPending(true)
    setError(null)
    try { onSession(await dashboard.signIn(credential)) }
    catch (issue) { setError(issue instanceof Error ? issue.message : "The dashboard could not sign you in.") }
    finally { setPending(false) }
  }
  return <section className="card signin-card" aria-labelledby="signin-title">
    <div className="signin-form">
      <span className="icon-tile signin-icon"><Icon name="lock" size={23} /></span>
      <h2 id="signin-title">Sign in to your workspace</h2>
      <p>Use a bearer credential configured on your local DataBridge server.</p>
      <form onSubmit={submit}>
        <label className="field" htmlFor="credential">DataBridge bearer token</label>
        <input id="credential" type="password" autoComplete="off" placeholder="Enter your local bearer token" required minLength={16}
          maxLength={512} value={token} onChange={event => setToken(event.target.value)} aria-invalid={Boolean(error)}
          aria-describedby={error ? "signin-error" : undefined} disabled={pending} />
        {error && <p className="input-error" id="signin-error" role="alert">{error}</p>}
        <button className="button primary" disabled={pending}>{pending ? "Signing in…" : "Sign in"} <Icon name="arrow" size={16} /></button>
      </form>
    </div>
    <aside className="signin-context" aria-label="Workspace access">
      <h3>Workspace access</h3>
      <div><Icon name="grid" size={18} /><p><strong>Scoped discovery</strong><span>See capabilities available to your assigned roles.</span></p></div>
      <div><Icon name="terminal" size={18} /><p><strong>Live MCP execution</strong><span>Run tools through your local Streamable HTTP server.</span></p></div>
      <div><Icon name="shield" size={18} /><p><strong>Restricted audit</strong><span>Audit records require an admin credential.</span></p></div>
    </aside>
  </section>
}

function App() {
  const [location, setLocation] = useState(() => route(window.location.hash))
  const [session, setSession] = useState<Session | null>(null)
  const [loadingSession, setLoadingSession] = useState(true)
  const [sessionError, setSessionError] = useState<string | null>(null)
  const main = useRef<HTMLElement>(null)
  const discovery = useLoad(dashboard.registry, session !== null)
  const tools = discovery.data?.capabilities.filter(item => item.kind === "tool") ?? []
  const pageTitle = pagesById[location.page]

  useEffect(() => {
    const update = () => setLocation(route(window.location.hash))
    const expired = () => { setSession(null); setSessionError("Your session expired. Sign in again to continue.") }
    window.addEventListener("hashchange", update)
    window.addEventListener("nova:expired", expired)
    const controller = new AbortController()
    dashboard.session(controller.signal).then(setSession).catch(error => {
      if (!(error instanceof ApiError && error.status === 401) && !controller.signal.aborted) setSessionError(error.message)
    }).finally(() => { if (!controller.signal.aborted) setLoadingSession(false) })
    return () => {
      controller.abort()
      window.removeEventListener("hashchange", update)
      window.removeEventListener("nova:expired", expired)
    }
  }, [])

  useEffect(() => { document.title = `${pageTitle} · Nova DataBridge` }, [pageTitle])

  async function leave() {
    try {
      await dashboard.signOut()
      setSession(null)
      setSessionError(null)
    } catch (issue) {
      setSessionError(issue instanceof Error ? issue.message : "Sign out failed.")
    }
  }

  const online = Boolean(discovery.data && session)
  const connection = loadingSession ? "Checking session" : online ? "MCP connected" : !session ? "Sign-in required"
    : discovery.pending ? "Connecting to MCP" : "MCP unavailable"
  const roleNames = session?.roles.map(label).join(" · ")

  return <div className="shell">
    <a className="skip" href="#main-content" onClick={event => { event.preventDefault(); main.current?.focus() }}>Skip to content</a>
    <aside className="sidebar">
      <a className="brand" href="#registry" aria-label="Nova DataBridge home">
        <span className="brand-icon"><Icon name="brand" size={26} /></span>
        <span><strong>Nova DataBridge</strong><small>Nova Manufacturing</small></span>
      </a>
      <nav aria-label="Workspace" className="nav">
        {pages.map(page => <a key={page.id} href={`#${page.id}`} aria-current={page.id === location.page ? "page" : undefined}>
          <Icon name={page.icon} size={19} /><span>{page.label}</span>
        </a>)}
      </nav>
      <div className="environment"><span className="env-icon"><Icon name="chip" size={17} /></span>
        <div><strong>Local workspace</strong><small>Synthetic industrial data</small></div>
      </div>
    </aside>
    <div className="frame">
      <header className="topbar">
        <div className="breadcrumb"><span>Developer Console</span><Icon name="chevron" size={13} /><strong>{pageTitle}</strong></div>
        <div className="header-account">
          <span className={`connection ${online ? "online" : ""}`} role="status"><i />{connection}</span>
          {session && <div className="account">
            <div className="account-label"><strong>{session.identity}</strong><small>{roleNames}</small></div>
            <button type="button" className="icon-btn signout" onClick={leave} aria-label="Sign out" title="Sign out"><Icon name="logout" size={20} /></button>
          </div>}
        </div>
      </header>
      <main id="main-content" ref={main} tabIndex={-1} className="main">
        {sessionError && <Notice title="Local session" tone="error">{sessionError}</Notice>}
        {!session && <>
          {location.page === "registry" ? <RegistryHero /> : <PageHeading title={pageTitle} subtitle="Sign in to access your local DataBridge workspace." />}
          {loadingSession ? <Notice title="Checking your session…" /> : <SignIn onSession={value => { setSession(value); setSessionError(null) }} />}
        </>}
        {session && location.page === "registry" && <Registry registry={discovery.data} pending={discovery.pending} error={discovery.error} refresh={discovery.refresh} />}
        {session && location.page === "playground" && <Playground key={location.tool} tools={tools} initial={location.tool}
          pending={discovery.pending} discoveryError={discovery.error} />}
        {session && location.page === "audit" && <Audit authorized={session.can_read_audit} />}
        {session && location.page === "evaluation" && <Evaluation />}
        <footer className="footer"><span>Nova Manufacturing · Fictional industrial environment</span>
          {online && <span>MCP {discovery.data?.protocol}</span>}</footer>
      </main>
    </div>
  </div>
}

createRoot(document.getElementById("root")!).render(<App />)
