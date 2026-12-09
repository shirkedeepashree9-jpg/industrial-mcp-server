import { useEffect, useRef, useState, type ReactNode } from "react"

const glyphs: Record<string, ReactNode> = {
  brand: <><path d="M3 16 8.5 5.5l4.8 8.6L18.6 5H22l-7.3 14h-3.1L8.4 13l-2 3z" fill="currentColor" stroke="none"/><circle cx="4.3" cy="19" r="1.45" fill="currentColor" stroke="none"/></>,
  grid: <><rect x="3.5" y="3.5" width="6" height="6" rx="1"/><rect x="14.5" y="3.5" width="6" height="6" rx="1"/><rect x="3.5" y="14.5" width="6" height="6" rx="1"/><rect x="14.5" y="14.5" width="6" height="6" rx="1"/></>,
  terminal: <><rect x="3" y="5" width="18" height="14" rx="2"/><path d="m7 9 3 3-3 3m6 0h4"/></>,
  shield: <><path d="M12 22S4.5 18.4 4.5 11V5.8L12 3l7.5 2.8V11c0 7.4-7.5 11-7.5 11Z"/><path d="m8.6 12 2.4 2.4 4.5-4.5"/></>,
  chart: <><path d="M4 4v16h16M8 16v-3m4 3V9m4 7v-4m4 4V6"/></>,
  database: <><ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/></>,
  file: <><path d="M6 3h7l5 5v13H6zM13 3v6h5M9 13h6m-6 4h6"/></>,
  sensor: <path d="M2 12h4l3-7 5 14 3-7h5"/>,
  quality: <><path d="M8 5H5v16h14V5h-3m-6-2h4l2 4H8zM8 13l3 3 5-6"/></>,
  layers: <><path d="m12 3 9 5-9 5-9-5zm-9 9 9 5 9-5M3 16l9 5 9-5"/></>,
  bubble: <path d="M20 5H4v12h4v4l5-4h7zM8 9h8m-8 4h5"/>,
  arrow: <path d="M5 12h14m-5-5 5 5-5 5"/>,
  arrowUp: <path d="M7 17 17 7M7 7h10v10"/>,
  refresh: <path d="M20 7v6h-6m6 0a8 8 0 1 1-2.5-5.8"/>,
  lock: <><rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 1 1 8 0v3m-4 5v2"/></>,
  close: <path d="m6 6 12 12M6 18 18 6"/>,
  chevron: <path d="m10 6 6 6-6 6"/>,
  play: <path d="m7 5 13 7-13 7z"/>,
  clock: <><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></>,
  logout: <><path d="M11 5H5v14h6m2-3 4-4-4-4m4 4H9"/></>,
  link: <><path d="m10 14 4-4m-6 6-1 1a3 3 0 0 1-4-4l4-4a3 3 0 0 1 4 0m2 6a3 3 0 0 0 4 0l4-4a3 3 0 0 0-4-4l-1 1"/></>,
  chip: <><rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 3v3m6-3v3M9 18v3m6-3v3M3 9h3m-3 6h3m12-6h3m-3 6h3"/><rect x="10" y="10" width="4" height="4" rx=".5"/></>,
}

export function Icon({ name, size = 20 }: { name: string; size?: number }) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round">{glyphs[name] ?? glyphs.grid}</svg>
}

export function Notice({ title, children, tone = "neutral" }: { title: string; children?: ReactNode; tone?: "neutral" | "error" }) {
  return <div className={`notice notice-${tone}`} role={tone === "error" ? "alert" : "status"}>
    <Icon name={tone === "error" ? "shield" : "chip"} /><div><strong>{title}</strong>{children && <div>{children}</div>}</div>
  </div>
}

export function useLoad<T>(loader: (signal: AbortSignal) => Promise<T>, active = true) {
  const [state, setState] = useState<{ data: T | null; error: string | null; pending: boolean }>({
    data: null, error: null, pending: active,
  })
  const [version, setVersion] = useState(0)
  useEffect(() => {
    if (!active) {
      setState({ data: null, error: null, pending: false })
      return
    }
    const controller = new AbortController()
    setState(current => ({ ...current, pending: true, error: null }))
    loader(controller.signal).then(data => {
      if (!controller.signal.aborted) setState({ data, pending: false, error: null })
    }).catch(error => {
      if (!controller.signal.aborted) setState({ data: null, pending: false, error: error.message })
    })
    return () => controller.abort()
  }, [loader, active, version])
  return { ...state, refresh: () => setVersion(value => value + 1) }
}

export function Dialog({ title, children, dismiss }: { title: string; children: ReactNode; dismiss: () => void }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => { ref.current?.showModal() }, [])
  return <dialog ref={ref} aria-labelledby="modal-heading" onClose={dismiss} onCancel={dismiss}>
    <div className="dialog-head"><h2 id="modal-heading">{title}</h2><button className="icon-btn" onClick={dismiss} aria-label="Close"><Icon name="close" /></button></div>
    {children}
  </dialog>
}

export function PageHeading({ title, subtitle, action }: { title: string; subtitle: string; action?: ReactNode }) {
  return <div className="page-heading"><div><h1>{title}</h1><p>{subtitle}</p></div>{action}</div>
}

export function Refresh({ refresh, pending }: { refresh: () => void; pending: boolean }) {
  return <button type="button" className="button secondary" onClick={refresh} disabled={pending}>
    <Icon name="refresh" size={16} /> {pending ? "Refreshing…" : "Refresh"}
  </button>
}
