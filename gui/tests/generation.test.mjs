import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { after, afterEach, test } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { build } from 'esbuild'
import { createPinia, setActivePinia } from 'pinia'
import { clearMocks, mockIPC } from '@tauri-apps/api/mocks'

// Compile the real TypeScript store (including its utility imports) using an
// existing dev dependency. External packages resolve from the GUI's lockfile.
const testDir = dirname(fileURLToPath(import.meta.url))
const buildDir = await mkdtemp(join(testDir, '.generation-test-'))
const entry = join(buildDir, 'generation.mjs')
const originalClearInterval = globalThis.clearInterval
const timers = new Map()
let timerId = 0
let readGate = null
let store

await build({
  entryPoints: [join(testDir, '../src/stores/generation.ts')],
  outfile: entry,
  bundle: true,
  packages: 'external',
  platform: 'node',
  format: 'esm',
})
const { useGenerationStore } = await import(pathToFileURL(entry))

globalThis.window = {
  crypto: globalThis.crypto,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  setInterval: (callback) => { timers.set(++timerId, callback); return timerId },
}
globalThis.clearInterval = (id) => timers.delete(id)
Object.defineProperty(globalThis, 'localStorage', {
  configurable: true,
  value: { getItem: () => null, setItem() {} },
})
globalThis.document = { documentElement: { classList: { add() {}, remove() {} } } }
globalThis.FileReader = class {
  async readAsDataURL(file) {
    if (readGate) await readGate.promise
    this.result = `data:text/plain;base64,${Buffer.from(await file.arrayBuffer()).toString('base64')}`
    this.onload()
  }
}

afterEach(() => {
  store?.reset()
  clearMocks()
  timers.clear()
  readGate = null
})
after(async () => {
  globalThis.clearInterval = originalClearInterval
  await rm(buildDir, { recursive: true, force: true })
})

function deferred() {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
function result(args) {
  return JSON.stringify({ session_id: args.sessionId, output_path: 'fixture-output.m4b' })
}
function fixture(handlers = {}) {
  const calls = []
  mockIPC((command, args) => {
    calls.push({ command, args })
    if (handlers[command]) return handlers[command](args)
    if (command === 'cancel_audiobook') return 'cancelled'
    if (command === 'generate_audiobook') return result(args)
    if (command === 'get_generation_progress') return { stage: 'synthesis', percent: 20, message: 'fixture' }
    throw new Error(`Unexpected fixture IPC call: ${command}`)
  })
  setActivePinia(createPinia())
  store = useGenerationStore()
  store.setBookFile(new File(['Original synthetic text.'], 'fixture.txt', { type: 'text/plain' }))
  return { calls, store }
}
const settled = (promise) => promise.then(() => null, (err) => err)
const tick = () => new Promise((resolve) => setImmediate(resolve))
const cancelError = 'Generation failed: {"detail":"cancelled by user"}'

test('cancel acknowledged first: the later generation rejection is not an error', { timeout: 3000 }, async () => {
  const job = deferred(), started = deferred()
  const { store } = fixture({ generate_audiobook: (args) => { started.resolve(args); return job.promise } })
  const complete = settled(store.startGeneration())
  await started.promise
  await store.cancelGeneration()
  job.reject(cancelError)
  assert.equal(await complete, null)
  assert.equal(store.stage, 'cancelled')
  assert.equal(store.error, null)
  assert.equal(store.isGenerating, false)
  assert.equal(store.outputPath, null)
})

test('generation rejection before cancel acknowledgement stops the entire batch', { timeout: 3000 }, async () => {
  const job = deferred(), started = deferred(), ack = deferred()
  let invocations = 0
  const { store } = fixture({
    generate_audiobook: (args) => {
      if (++invocations === 1) { started.resolve(args); return job.promise }
      return result(args)
    },
    cancel_audiobook: () => ack.promise,
  })
  store.enqueueFiles([new File(['A'], 'first.txt'), new File(['B'], 'second.txt')])
  const batch = store.startQueue()
  await started.promise
  const cancel = store.cancelGeneration()
  job.reject(cancelError)
  await batch
  ack.resolve('cancelled')
  await cancel
  assert.equal(invocations, 1, 'cancelled queue must not start another book')
  assert.deepEqual(store.queue.map((item) => item.status), ['cancelled', 'cancelled'])
  assert.equal(store.stage, 'cancelled')
  assert.equal(store.error, null)
  assert.equal(store.isGenerating, false)
})

test('cancel during file preparation never starts generation afterwards', { timeout: 3000 }, async () => {
  const { store, calls } = fixture()
  readGate = deferred()
  const complete = store.startGeneration()
  await store.cancelGeneration()
  readGate.resolve()
  await complete
  assert.equal(calls.filter(({ command }) => command === 'generate_audiobook').length, 0)
  assert.equal(store.stage, 'cancelled')
  assert.equal(store.error, null)
})

test('late poll and successful reply from a cancelled job cannot overwrite a new session', { timeout: 3000 }, async () => {
  const oldJob = deferred(), newJob = deferred(), oldStarted = deferred(), newStarted = deferred()
  const poll = deferred(), pollStarted = deferred()
  let invocations = 0
  const { store } = fixture({
    generate_audiobook: (args) => {
      if (++invocations === 1) { oldStarted.resolve(args); return oldJob.promise }
      newStarted.resolve(args); return newJob.promise
    },
    get_generation_progress: () => { pollStarted.resolve(); return poll.promise },
  })
  const old = store.startGeneration()
  const oldArgs = await oldStarted.promise
  for (const callback of timers.values()) callback()
  await pollStarted.promise
  await store.cancelGeneration()
  const fresh = store.startGeneration()
  const newArgs = await newStarted.promise
  poll.resolve({ stage: 'error', percent: 90, message: 'late old progress' })
  oldJob.resolve(result(oldArgs))
  await old
  await tick()
  const state = { stage: store.stage, outputPath: store.outputPath, sessionId: store.sessionId, isGenerating: store.isGenerating }
  newJob.resolve(result(newArgs))
  await fresh
  assert.deepEqual(state, { stage: 'queued', outputPath: null, sessionId: newArgs.sessionId, isGenerating: true })
})

test('a genuine generation failure that was not cancelled remains an error', { timeout: 3000 }, async () => {
  const { store } = fixture({ generate_audiobook: () => Promise.reject('fixture failure') })
  const failure = await settled(store.startGeneration())
  assert.match(failure.message, /fixture failure/)
  assert.equal(store.stage, 'error')
  assert.equal(store.error, 'fixture failure')
  assert.equal(store.isGenerating, false)
})
