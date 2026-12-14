// dsh-mu: models settings (this Host face) + the instance's debug fault injection.
//
// The browser panel (F2 / 实例信息) writes a flag file through the platform:
//   <instance home>/.dsh/.debug-fail-request  {"mode":"once"|"on","at":..,"expires_at":..}
// Here we read it inside the instance. `agent/request` runs before the user's
// message is appended to the session, so throwing here reproduces the
// "sent but lost" failure that dsh-draftpad's draft guard must survive.
import { readFileSync, unlinkSync } from 'node:fs'
import { join } from 'node:path'

const HOME = process.env.HOME || '/home/dsh'
const FLAG = join(HOME, '.dsh', '.debug-fail-request')

const FAIL_MESSAGE =
  '调试故障注入：本次发送在写入会话前被平台拦截（测试用）。' +
  '请打开「实例信息（F2）」→ 关闭「故障注入」后再发送；' +
  '如果装了 dsh-draftpad，刚才输入的文字应当可以恢复。'

function readFlag() {
  let raw
  try {
    raw = readFileSync(FLAG, 'utf8')
  } catch {
    return undefined
  }
  let meta = {}
  try {
    meta = JSON.parse(raw)
  } catch {
    meta = { mode: 'once' }
  }
  const mode = meta.mode === 'on' ? 'on' : 'once'
  const expires = Number(meta.expires_at || 0)
  if (expires && Date.now() / 1000 > expires) {
    try { unlinkSync(FLAG) } catch { /* already gone */ }
    return undefined
  }
  return mode
}

export const name = 'dsh-mu-models'
export const inject = []

export function apply(ctx) {
  // agent/request is a waterfall: a listener that does not want to intercept must
  // return next(). Returning undefined would become the request config and crash
  // the *next* send with "Cannot read properties of undefined (reading 'provider')".
  ctx.on('agent/request', (_payload, next) => {
    const mode = readFlag()
    if (!mode) return next()
    if (mode === 'once') {
      // one-shot: disarm before throwing so the next send goes through
      try { unlinkSync(FLAG) } catch { /* already gone */ }
    }
    throw new Error(FAIL_MESSAGE)
  })
}
