import test from "node:test"
import assert from "node:assert/strict"
import { spawn } from "node:child_process"
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { setTimeout as pause } from "node:timers/promises"

const url = process.env.DASHBOARD_TEST_URL
const token = process.env.DASHBOARD_TEST_TOKEN
const chromePath = process.env.CHROME_BIN || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
const screenshots = process.env.DASHBOARD_SCREENSHOT_DIR

async function until(check, label) {
  const end = Date.now() + 8_000
  while (Date.now() < end) {
    try {
      const result = await check()
      if (result) return result
    } catch (error) {
      if (!(error instanceof Error && (error.code === "ENOENT" || error instanceof TypeError))) throw error
    }
    await pause(80)
  }
  throw new Error(`Timed out waiting for ${label}`)
}

async function connection(address) {
  const socket = new WebSocket(address)
  await new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true })
    socket.addEventListener("error", reject, { once: true })
  })
  let counter = 0
  const awaiting = new Map()
  socket.addEventListener("message", event => {
    const message = JSON.parse(event.data)
    const listener = awaiting.get(message.id)
    if (!listener) return
    awaiting.delete(message.id)
    if (message.error) listener[1](Error(message.error.message))
    else listener[0](message.result)
  })
  return {
    send(method, params = {}) {
      return new Promise((resolve, reject) => {
        const id = ++counter
        awaiting.set(id, [resolve, reject])
        socket.send(JSON.stringify({ id, method, params }))
      })
    },
    close() { socket.close() },
  }
}

test("production browser signs in, discovers schemas, runs MCP, and reviews audit and evaluation", { timeout: 40_000 }, async () => {
  assert.ok(url && token, "Set DASHBOARD_TEST_URL and DASHBOARD_TEST_TOKEN for a running local admin dashboard.")
  assert.equal(new URL(url).hostname, "127.0.0.1")
  const profile = await mkdtemp(join(tmpdir(), "nova-dashboard-chrome-"))
  const browser = spawn(chromePath, [
    "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
    "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "about:blank",
  ], { stdio: "ignore" })
  const finished = new Promise((resolve, reject) => { browser.once("exit", resolve); browser.once("error", reject) })
  let client
  try {
    const ready = await until(() => readFile(join(profile, "DevToolsActivePort"), "utf8"), "Chrome debugger")
    const port = ready.split("\n")[0]
    const tabs = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()
    client = await connection(tabs.find(tab => tab.type === "page").webSocketDebuggerUrl)
    const evaluate = async expression => {
      const value = await client.send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true })
      if (value.exceptionDetails) throw new Error("Browser expression failed.")
      return value.result.value
    }
    const contains = text => until(() => evaluate(`document.body.innerText.includes(${JSON.stringify(text)})`), text)
    const click = selector => evaluate(`Boolean(document.querySelector(${JSON.stringify(selector)})?.click() ?? document.querySelector(${JSON.stringify(selector)}))`)
    const button = text => evaluate(`Array.from(document.querySelectorAll("button")).find(el => el.textContent.trim() === ${JSON.stringify(text)})?.click()`)
    async function screenshot(name) {
      if (!screenshots) return
      await mkdir(screenshots, { recursive: true })
      const shot = await client.send("Page.captureScreenshot", { format: "png" })
      await writeFile(join(screenshots, name), Buffer.from(shot.data, "base64"))
    }

    await client.send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false })
    await client.send("Page.navigate", { url })
    await contains("Sign in to your workspace")
    assert.equal(await evaluate('document.querySelector("#credential").type'), "password")
    await screenshot("dashboard-sign-in.png")
    await evaluate('document.querySelector("#credential").focus()')
    await client.send("Input.insertText", { text: token })
    await button("Sign in")
    await contains("MCP connected")
    await contains("Search Documents")
    assert.equal(await evaluate("document.querySelectorAll('.capability-card').length"), 4)
    await screenshot("dashboard-registry.png")
    await evaluate('Array.from(document.querySelectorAll(".tabs button")).find(el => el.textContent.includes("Resources")).click()')
    await contains("nova://database/schema")
    await evaluate('Array.from(document.querySelectorAll(".tabs button")).find(el => el.textContent.includes("Prompts")).click()')
    await contains("Root cause analysis")
    await evaluate('document.querySelector(".tabs button").click()')
    await contains("Search Documents")

    assert.equal(await click('[aria-label="View schema for Search Documents"]'), true)
    await contains("Input schema")
    await button("Output schema")
    await until(() => evaluate("document.querySelector('dialog pre')?.textContent.includes('synthetic')"), "tool output schema")
    await click("dialog a")
    await contains("Tool Playground")
    await button("Run tool")
    await contains("Evidence references")
    await contains("NDB-MNT-NVM-101-v2.0-p2")
    await contains("MCP round trip")
    await screenshot("dashboard-playground.png")

    await click('nav a[href="#audit"]')
    await contains("Request activity")
    await until(() => evaluate("document.querySelectorAll('tbody tr').length > 0"), "live audit records")
    await evaluate(`const status = [...document.querySelectorAll('label')].find(el => el.textContent.includes('Execution status')).querySelector('select');
      status.value = 'succeeded'; status.dispatchEvent(new Event('change', { bubbles: true }));`)
    await until(() => evaluate(`[...document.querySelectorAll('tbody .pill')].every(el => el.textContent === 'Succeeded')`), "audit status filter")

    await click('nav a[href="#evaluation"]')
    await contains("Tool success")
    await contains("1,000 MCP calls")
    await contains("Paired overhead")
    await screenshot("dashboard-evaluation.png")
    const accessibility = await client.send("Accessibility.getFullAXTree")
    assert.ok(accessibility.nodes.some(node => node.role?.value === "navigation" && node.name?.value === "Workspace"))
    assert.ok(accessibility.nodes.some(node => node.role?.value === "main"))
    await client.send("Emulation.setDeviceMetricsOverride", { width: 390, height: 850, deviceScaleFactor: 1, mobile: true })
    await until(() => evaluate("window.innerWidth === 390"), "mobile viewport")
    assert.ok(await evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
    const axe = await readFile(new URL("../node_modules/axe-core/axe.min.js", import.meta.url), "utf8")
    await evaluate(axe)
    const violations = await evaluate(`axe.run(document, { runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"] } })
      .then(result => result.violations.map(item => ({id:item.id, targets:item.nodes.map(node => node.target)})))`)
    assert.deepEqual(violations, [])
    await screenshot("dashboard-mobile.png")
    await click('button[aria-label="Sign out"]')
    await contains("Sign in to your workspace")
  } finally {
    client?.close()
    browser.kill()
    await finished.catch(() => {})
    await rm(profile, { recursive: true, force: true, maxRetries: 3 })
  }
})
