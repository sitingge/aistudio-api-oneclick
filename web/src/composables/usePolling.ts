import { onUnmounted } from 'vue'

export interface PollingOptions {
  /** 任务唯一标识（可选，用于跨组件去重） */
  key?: string
  /** 是否在挂载或恢复可见时立即执行一次（默认 true） */
  immediate?: boolean
  /** 最大错误退避间隔（毫秒，默认 60000ms） */
  maxBackoffMs?: number
}

export interface PollingHandle {
  /** 立即执行一次回调 */
  run: () => void
  /** 暂停轮询（可恢复） */
  pause: () => void
  /** 恢复轮询 */
  resume: () => void
  /** 彻底停止并释放轮询（中止在飞请求） */
  stop: () => void
}

interface ActiveTask {
  fn: (signal: AbortSignal) => void | Promise<void>
  intervalMs: number
  maxBackoffMs: number
  timer?: number
  controller: AbortController | null
  paused: boolean
  disposed: boolean
  running: boolean
  failureCount: number
}

const activeTasks = new Map<string, ActiveTask>()
let visibilityListenerRegistered = false

function setupGlobalVisibilityListener() {
  if (visibilityListenerRegistered || typeof window === 'undefined') return
  visibilityListenerRegistered = true

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      for (const task of activeTasks.values()) {
        stopTaskTimer(task)
      }
    } else {
      for (const task of activeTasks.values()) {
        if (!task.paused && !task.disposed) {
          task.failureCount = 0
          void runTask(task).then(() => {
            scheduleNext(task)
          })
        }
      }
    }
  })
}

async function runTask(task: ActiveTask) {
  if (task.disposed || task.running || (typeof document !== 'undefined' && document.hidden)) return
  task.running = true
  const controller = new AbortController()
  task.controller = controller
  try {
    await task.fn(controller.signal)
    if (!task.disposed && !controller.signal.aborted) {
      task.failureCount = 0
    }
  } catch (err) {
    if (task.disposed || controller.signal.aborted) return
    task.failureCount++
    console.debug('[usePolling] task execution error (consecutive failures: %d):', task.failureCount, err)
  } finally {
    if (task.controller === controller) {
      task.controller = null
    }
    task.running = false
  }
}

function scheduleNext(task: ActiveTask) {
  if (task.disposed || task.timer || task.paused || (typeof document !== 'undefined' && document.hidden)) return

  let delay = task.intervalMs
  if (task.failureCount > 1) {
    delay = Math.min(task.intervalMs * Math.pow(1.5, task.failureCount - 1), task.maxBackoffMs)
  }

  task.timer = window.setTimeout(() => {
    task.timer = undefined
    if (task.disposed || task.paused) return
    void runTask(task).then(() => {
      scheduleNext(task)
    })
  }, delay)
}

function stopTaskTimer(task: ActiveTask) {
  if (task.timer) {
    clearTimeout(task.timer)
    task.timer = undefined
  }
}

function disposeTask(taskId: string, task: ActiveTask) {
  if (task.disposed) return
  task.disposed = true
  task.paused = true
  stopTaskTimer(task)
  if (task.controller) {
    task.controller.abort()
    task.controller = null
  }
  if (activeTasks.get(taskId) === task) {
    activeTasks.delete(taskId)
  }
}

let autoKeyCounter = 0

/**
 * 页面可见时周期性调度的统一轮询管理。
 * 支持页面隐藏自动冻结、失败指数退避、AbortController 中止与销毁彻底释放。
 */
export function usePolling(
  fn: (signal: AbortSignal) => void | Promise<void>,
  intervalMs: number,
  options: PollingOptions = {},
): PollingHandle {
  setupGlobalVisibilityListener()

  const taskId = options.key || `poll_${++autoKeyCounter}`
  const immediate = options.immediate !== false
  const maxBackoffMs = options.maxBackoffMs || 60000

  // 同名 key 注册前先彻底停止旧实例，杜绝双实例泄漏与误删
  const existing = activeTasks.get(taskId)
  if (existing) {
    disposeTask(taskId, existing)
  }

  const task: ActiveTask = {
    fn,
    intervalMs,
    maxBackoffMs,
    controller: null,
    paused: false,
    disposed: false,
    running: false,
    failureCount: 0,
  }
  activeTasks.set(taskId, task)

  if (typeof window !== 'undefined' && window.location.protocol.startsWith('http')) {
    if (!document.hidden) {
      if (immediate) {
        void runTask(task).then(() => {
          scheduleNext(task)
        })
      } else {
        scheduleNext(task)
      }
    }
  }

  const stop = () => {
    disposeTask(taskId, task)
  }

  const handle: PollingHandle = {
    run: () => {
      if (task.disposed) return
      void runTask(task)
    },
    pause: () => {
      if (task.disposed) return
      task.paused = true
      stopTaskTimer(task)
    },
    resume: () => {
      if (task.disposed) return
      task.paused = false
      task.failureCount = 0
      scheduleNext(task)
    },
    stop,
  }

  onUnmounted(stop)

  return handle
}
