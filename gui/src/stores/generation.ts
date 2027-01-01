import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { invoke } from '@tauri-apps/api/core'
import { useSettingsStore } from './settings'
import {
  cancelPending,
  createQueueItems,
  markItem,
  nextPendingItem,
  summarize,
  type BatchQueueItem,
} from '../utils/batchQueue'

export type LLMProvider = 'ollama' | 'gemini' | 'openrouter' | 'nim'
export type TTSProvider = 'piper' | 'edge' | 'kokoro'

interface GenerationResult {
  session_id: string
  output_path: string
}

interface GenerationProgress {
  stage: string
  percent: number
  message: string
}

interface GenerateAudiobookArgs {
  fileBase64: string
  fileName: string
  locale: string
  ttsProvider: TTSProvider
  llmProvider: LLMProvider
  llmModel: string
  sessionId: string
  outputFolder?: string
  openrouterApiKey?: string
  geminiApiKey?: string
  nimApiKey?: string
}

function toInvokeArgs(args: GenerateAudiobookArgs): Record<string, unknown> {
  return {
    ...args,
    output_folder: args.outputFolder,
  }
}

const PROGRESS_POLL_INTERVAL_MS = 1000

function generateSessionId(): string {
  // crypto.randomUUID is available in the Tauri webview (Chromium).
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID().replace(/-/g, '')
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

export const useGenerationStore = defineStore('generation', () => {
  const settingsStore = useSettingsStore()

  const isGenerating = ref(false)
  const progress = ref(0)
  const stage = ref('idle')
  const message = ref('')
  const bookFile = ref<File | null>(null)
  const bookTitle = ref('')
  const error = ref<string | null>(null)
  const outputPath = ref<string | null>(null)
  const sessionId = ref<string | null>(null)

  // Batch queue (issue #66): books are generated one after another.
  const queue = ref<BatchQueueItem[]>([])
  const queueRunning = ref(false)
  const queueSummary = computed(() => summarize(queue.value))

  let progressInterval: number | null = null
  let cancelledSession: string | null = null

  function isCurrentSession(sid: string): boolean {
    return sessionId.value === sid && cancelledSession !== sid
  }

  async function cancelGeneration(): Promise<void> {
    if (sessionId.value === null || !isGenerating.value || cancelledSession === sessionId.value) {
      return
    }

    const sid = sessionId.value
    // Record the cancellation before awaiting IPC: generation may reject or a
    // progress poll may finish before the cancel command is acknowledged.
    cancelledSession = sid
    stopProgressPolling()
    stage.value = "cancelled"
    message.value = "Cancelled by user"
    error.value = null

    const running = queue.value.find((item) => item.status === "running")
    if (running) {
      queue.value = markItem(queue.value, running.id, "cancelled")
    }
    queue.value = cancelPending(queue.value)

    try {
      await invoke("cancel_audiobook", { sessionId: sid })
    } catch (e) {
      const err = e instanceof Error ? e : new Error(String(e))
      console.error("Cancel request failed:", err)
    } finally {
      // Keep a new generation disabled while cancellation is in flight, and
      // do not modify a different session after a reset.
      if (sessionId.value === sid) isGenerating.value = false
    }
  }

  function setBookFile(file: File | null): void {
    bookFile.value = file
    if (file) {
      bookTitle.value = file.name.replace(/\.[^/.]+$/, '')
    }
  }

  function reset(): void {
    stopProgressPolling()
    isGenerating.value = false
    progress.value = 0
    stage.value = 'idle'
    message.value = ''
    bookFile.value = null
    bookTitle.value = ''
    error.value = null
    outputPath.value = null
    sessionId.value = null
    cancelledSession = null
  }

  function stopProgressPolling(): void {
    if (progressInterval !== null) {
      clearInterval(progressInterval)
      progressInterval = null
    }
  }

  function startProgressPolling(): void {
    if (progressInterval !== null) return
    progressInterval = window.setInterval(() => {
      void pollOnce()
    }, PROGRESS_POLL_INTERVAL_MS)
  }

  async function pollOnce(): Promise<void> {
    const currentSession = sessionId.value
    if (currentSession === null || !isCurrentSession(currentSession)) return
    try {
      const update = await invoke<GenerationProgress>('get_generation_progress', {
        sessionId: currentSession,
      })
      if (!isCurrentSession(currentSession)) return
      stage.value = update.stage
      progress.value = update.percent
      message.value = update.message
      if (update.stage === 'complete' || update.stage === 'error' || update.stage === 'cancelled') {
        stopProgressPolling()
      }
    } catch (err) {
      console.debug('Transient error in progress poll:', err)
    }
  }

  async function fileToBase64(file: File): Promise<string> {
    return new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => {
        const result = reader.result
        if (typeof result !== 'string') {
          reject(new Error('Unexpected FileReader result'))
          return
        }
        resolve(result)
      }
      reader.onerror = () => reject(reader.error ?? new Error('FileReader failed'))
      reader.readAsDataURL(file)
    })
  }

  async function startGeneration(): Promise<void> {
    if (isGenerating.value) return
    if (bookFile.value === null) {
      throw new Error('No book file selected')
    }

    const sid = generateSessionId()
    let activeSid = sid
    const file = bookFile.value
    cancelledSession = null
    sessionId.value = sid
    isGenerating.value = true
    progress.value = 0
    stage.value = 'queued'
    message.value = 'Starting'
    error.value = null
    outputPath.value = null

    try {
      const base64 = await fileToBase64(file)
      // Cancellation can happen even while the browser is reading the file.
      if (!isCurrentSession(sid)) return

      const effectiveLlmProvider = settingsStore.settings.llmProvider
      const effectiveTtsProvider = settingsStore.settings.ttsProvider
      const effectiveLocale = settingsStore.settings.ttsLocale || 'en_US'
      const effectiveModel = settingsStore.getEffectiveModel()

      const args: GenerateAudiobookArgs = {
        fileBase64: base64,
        fileName: file.name,
        locale: effectiveLocale,
        ttsProvider: effectiveTtsProvider,
        llmProvider: effectiveLlmProvider as LLMProvider,
        llmModel: effectiveModel,
        sessionId: sid,
        outputFolder: settingsStore.settings.outputFolder || undefined,
        openrouterApiKey: settingsStore.settings.openrouterApiKey,
        geminiApiKey: settingsStore.settings.geminiApiKey,
        nimApiKey: settingsStore.settings.nimApiKey,
      }

      startProgressPolling()
      const result = await invoke<string>('generate_audiobook', toInvokeArgs(args))
      if (!isCurrentSession(sid)) return
      const parsed = JSON.parse(result) as GenerationResult
      outputPath.value = parsed.output_path
      activeSid = parsed.session_id || sid
      sessionId.value = activeSid
    } catch (e) {
      if (!isCurrentSession(sid)) return
      const err = e instanceof Error ? e : new Error(String(e))
      error.value = err.message
      stage.value = 'error'
      throw err
    } finally {
      if (isCurrentSession(activeSid)) isGenerating.value = false
    }
  }

  /** Add dropped files to the end of the queue, skipping ones already queued. */
  function enqueueFiles(files: File[]): void {
    const additions = createQueueItems(
      files.map((file) => ({ name: file.name, size: file.size, file })),
      queue.value,
    )
    if (additions.length === 0) return
    queue.value = [...queue.value, ...additions]
    if (bookFile.value === null) {
      setBookFile(additions[0].file)
    }
  }

  function clearQueue(): void {
    if (queueRunning.value) return
    queue.value = []
  }

  /**
   * Generate every queued book in order.
   *
   * A failing book is recorded and the queue moves on, so one broken file
   * never blocks the rest of a series.
   */
  async function startQueue(): Promise<void> {
    if (queueRunning.value) return
    queueRunning.value = true
    try {
      let item = nextPendingItem(queue.value)
      while (item !== null) {
        const itemId = item.id
        queue.value = markItem(queue.value, itemId, "running")
        setBookFile(item.file)
        try {
          await startGeneration()
          if (queue.value.some((entry) => entry.id === itemId && entry.status === "cancelled")) break
          queue.value = markItem(queue.value, itemId, "done")
        } catch (e) {
          const cancelled = queue.value.some(
            (entry) => entry.id === itemId && entry.status === "cancelled",
          )
          if (cancelled) break
          const failure = e instanceof Error ? e.message : String(e)
          queue.value = markItem(queue.value, itemId, "error", failure)
        }
        item = nextPendingItem(queue.value)
      }
    } finally {
      queueRunning.value = false
    }
  }

  return {
    isGenerating,
    progress,
    stage,
    message,
    bookFile,
    bookTitle,
    error,
    outputPath,
    sessionId,
    queue,
    queueRunning,
    queueSummary,
    enqueueFiles,
    startQueue,
    clearQueue,
    setBookFile,
    startGeneration,
    cancelGeneration,
    reset,
  }
})
