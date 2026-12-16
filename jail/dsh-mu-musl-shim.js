// dsh-mu musl 兼容垫片：在 jail 里用 NODE_OPTIONS=--require 预加载。
//
// 为什么需要它：DSH 运行时内置的 koffi 3.1.1 在 Linux 上（@koromix/koffi-linux-x64）
// 总是先 require glibc 版 linux_x64/koffi.node。musl（Alpine）环境里这个 glibc
// 预编译模块在 Node 加载时（napi_module_register_by_symbol）抛出 C++ 的
// std::system_error，没人接住 → std::terminate / SIGABRT，整个进程直接退出。
// koffi 自己的 JS 代码本来会在 try/catch 里回退到同包的 musl_x64/koffi.node，
// 但进程已经在 dlopen 里 abort 了，回退根本轮不到。
//
// 后果：DSH 的工具执行（dsh-subprocess-local 的 Linux execve 引导）第一次加载
// koffi 时进程就崩，平台 watchdog 把实例重启 → 表现成“一执行命令/一发送就重启”。
//
// 这个垫片只做一件事：把对 linux_x64/koffi.node 的加载改到同目录的
// musl_x64/koffi.node（存在才改）。不碰任何其它模块；加载失败时按原路径走。
// 上游 koffi 较新版本（≥3.3）已经会自己检测 libc，届时可移除本垫片。
'use strict'

if (!global.__dshMuKoffiMuslShim) {
  global.__dshMuKoffiMuslShim = true

  try {
    if (process.platform === 'linux') {
      const fs = require('node:fs')
      const original = process.dlopen
      process.dlopen = function (mod, filename, flags) {
        try {
          if (typeof filename === 'string'
              && filename.includes('/@koromix/koffi-linux-x64/linux_x64/koffi.node')) {
            const musl = filename.replace('/linux_x64/koffi.node', '/musl_x64/koffi.node')
            if (fs.existsSync(musl)) filename = musl
          }
        } catch { /* 不影响原始加载 */ }
        return original.call(this, mod, filename, flags)
      }
    }
  } catch { /* 垫片自己绝不能影响宿主 */ }
}
