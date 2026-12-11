// npm 包里的 sift 怎么跑起来:找 Python、首次运行把 sift 装进独立环境、之后每次直接拉起。
//
// npm 包不自带 Python 运行时:包里放的是 sift 的 wheel(python/sift-<v>-py3-none-any.whl)与
// 依赖声明。第一次运行 `sift` 时启动器做三件事:
//   1. 找一个 Python >= 3.10(SIFT_PYTHON 可指定解释器)
//   2. 在 ~/.cache/sift/venv/<v>/ 建一个独立环境,把 wheel 连同依赖装进去(要能访问 PyPI 或镜像;
//      直连 PyPI 不通时自动改用清华镜像重试,见 FALLBACK_INDEX_URL)
//   3. 落一个就绪标记;之后每次运行只做文件存在性检查,直接拉起
// 这一步放在首次运行而不是 npm postinstall:npm 12 起依赖的安装脚本默认被拦截。
// 同一台机器装了两个品牌也只建一份环境:两个品牌的 Python 代码与版本完全相同。
//
// 没法建 venv 的机器(Debian / Ubuntu 未装 python3-venv,ensurepip 缺失)退一步用
// `pip install --target <dir>`:不碰系统 Python(PEP 668 也放行 --target),运行时经 PYTHONPATH 指过去。

import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

export const MIN_PYTHON = [3, 10]
export const STATE_FILE = 'sift-npm.json'
const RUN_SIFT = 'from sift.cli.main import main; main()'
const PIP_TIMEOUT_MS = 15 * 60_000
const VENV_TIMEOUT_MS = 5 * 60_000
// pip 默认读超时 15 秒、重试 5 次:到 PyPI 的网络不稳时,容易把「慢」判成「装不了」。放宽等待,让 pip 多等一会、多试几次。
const PIP_WAIT_ARGS = ['--timeout', '30', '--retries', '8']
// 直连 PyPI 失败后的兜底下载源。第一轮给默认来源的时间有上限:实测直连慢时装好也要 8 分钟往上,等它不如早点换源(镜像十几秒装好)。
export const FALLBACK_INDEX_URL = 'https://pypi.tuna.tsinghua.edu.cn/simple'
const FIRST_ATTEMPT_TIMEOUT_MS = 3 * 60_000
const PROBE = 'import sys; print("%d %d" % sys.version_info[:2])'

export class PythonError extends Error {}

// pip 装依赖时网络/下载失败:换 --target 走的仍是同一段网络,pip 版本新旧救不了网络。
// 上层据此跳过 venv → --target 的兜底;resolver / 依赖冲突 / 磁盘满这类与网络无关的失败不归此类。
export class PipError extends Error {}

// 包内 wheel 的路径。按「python/ 目录里唯一的 .whl」找,不按版本号拼文件名:wheel 的文件名用的是
// Python 侧的版本号,beta 版本号在 npm 与 Python 两侧写法不同(见 scripts/release/version.mjs)。
export function wheelPath(packageDir) {
  const dir = path.join(packageDir, 'python')
  let wheels = []
  try {
    wheels = fs.readdirSync(dir).filter((file) => file.endsWith('.whl'))
  } catch {
    // 目录不存在:按找不到处理
  }
  return wheels.length === 1 ? path.join(dir, wheels[0]) : null
}

// 就绪环境与锁的落点。HOME / XDG_CACHE_HOME 都可被测试沙箱改写。
export function environmentPaths(cacheRoot, version) {
  const dir = path.join(cacheRoot, 'venv', version)
  return { dir, lock: `${dir}.lock`, state: path.join(dir, STATE_FILE) }
}

function candidates(platform, env) {
  if (env.SIFT_PYTHON) return [[env.SIFT_PYTHON]]
  // Windows 上没有 python3,只有 python 或 py 启动器;顺序按常见程度排
  return platform === 'win32' ? [['python'], ['python3'], ['py', '-3']] : [['python3'], ['python']]
}

// 探测一个候选解释器:能运行且报出版本才算数(Windows 商店的 python 占位程序跑不出东西,自然落选)
export function probePython(run, command, args = []) {
  const result = run(command, [...args, '-c', PROBE], { encoding: 'utf8', timeout: 30_000 })
  if (result.error || result.status !== 0) return null
  const [major, minor] = result.stdout.trim().split(/\s+/).map(Number)
  if (!Number.isInteger(major) || !Number.isInteger(minor)) return null
  return { command, args, major, minor, label: [command, ...args].join(' ') }
}

// 逐段比较(先主版本后次版本),不能拿数组直接比大小
export function meetsMinimum(python, minimum = MIN_PYTHON) {
  const [major, minor] = minimum
  return python.major > major || (python.major === major && python.minor >= minor)
}

export function findPython({ env = process.env, platform = process.platform, run = spawnSync } = {}) {
  const found = []
  for (const [command, ...args] of candidates(platform, env)) {
    const probe = probePython(run, command, args)
    if (probe) found.push(probe)
  }
  const usable = found.find((python) => meetsMinimum(python))
  if (usable) return usable
  const need = MIN_PYTHON.join('.')
  if (env.SIFT_PYTHON) {
    throw new PythonError(`SIFT_PYTHON points at an interpreter that is not Python ${need} or newer: ${env.SIFT_PYTHON}`)
  }
  const detail = found.length > 0 ? `found ${found.map((python) => `${python.label} (${python.major}.${python.minor})`).join(', ')}` : 'no python interpreter was found'
  throw new PythonError(
    `sift needs Python ${need} or newer, but ${detail}. Install Python ${need}+ or set SIFT_PYTHON to a usable interpreter, then run sift again.`,
  )
}

export function readState(envDir) {
  try {
    return JSON.parse(fs.readFileSync(path.join(envDir, STATE_FILE), 'utf8'))
  } catch {
    return null
  }
}

// 就绪 = 标记里的版本对得上,且解释器、入口脚本、装进去的 sift 都还在(用户清过缓存就重装)
export function isReady(envDir, version) {
  const state = readState(envDir)
  if (!state || state.version !== version) return false
  const files = [state.python, path.join(state.purelib, 'sift', '__init__.py')]
  if (state.script) files.push(state.script)
  return files.every((file) => fs.existsSync(file))
}

// 启动 sift 真身的命令。venv 形态直接跑环境里的入口脚本;--target 形态没有可用的脚本
// (pip 写进去的脚本不认 --target 目录),改为用基础解释器执行入口函数,并把目录放到 PYTHONPATH 最前。
export function runSpec(envDir, env = process.env) {
  return runSpecFrom(readState(envDir), env)
}

export function runSpecFrom(state, env = process.env) {
  if (state.script) return { command: state.script, args: [], extraEnv: {} }
  const spec = { command: state.python, args: state.pythonArgs ?? [], extraEnv: {} }
  const existing = env.PYTHONPATH ? `${path.delimiter}${env.PYTHONPATH}` : ''
  return { ...spec, args: [...spec.args, '-c', RUN_SIFT], extraEnv: { PYTHONPATH: `${state.purelib}${existing}` } }
}

export function isStale(lockDir, { now = Date.now(), maxAgeMs = 30 * 60_000 } = {}) {
  let pid
  try {
    pid = Number(fs.readFileSync(path.join(lockDir, 'pid'), 'utf8'))
  } catch {
    pid = NaN
  }
  if (Number.isInteger(pid) && pid > 0) {
    try {
      process.kill(pid, 0)
      return false
    } catch (error) {
      // EPERM:进程存在但属于别的用户,同样视为在用
      return error.code !== 'EPERM'
    }
  }
  // 没写出 pid 就死了:按锁目录的年龄兜底。锁可能恰在此刻被持锁方释放删除,ENOENT 视为锁已消失,回去重抢。
  let mtimeMs
  try {
    mtimeMs = fs.statSync(lockDir).mtimeMs
  } catch (error) {
    if (error.code === 'ENOENT') return true
    throw error
  }
  return now - mtimeMs > maxAgeMs
}

function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)
}

// 互斥:同一时刻只允许一个进程准备环境(insight 会并行拉起多个 sift)。mkdir 是原子的,抢到即持锁;
// 持锁进程死亡时 pid 已不存在,等待方直接清锁重抢。
export function withLock(lockDir, fn, { pollMs = 200, isStaleLock = isStale } = {}) {
  fs.mkdirSync(path.dirname(lockDir), { recursive: true })
  for (;;) {
    try {
      fs.mkdirSync(lockDir)
      fs.writeFileSync(path.join(lockDir, 'pid'), String(process.pid))
      break
    } catch (error) {
      if (error.code !== 'EEXIST') throw error
      if (isStaleLock(lockDir)) {
        fs.rmSync(lockDir, { recursive: true, force: true })
        continue
      }
      sleepSync(pollMs)
    }
  }
  try {
    return fn()
  } finally {
    fs.rmSync(lockDir, { recursive: true, force: true })
  }
}

function venvLayout(envDir, platform) {
  const bin = platform === 'win32' ? path.join(envDir, 'Scripts') : path.join(envDir, 'bin')
  return { python: path.join(bin, platform === 'win32' ? 'python.exe' : 'python'), script: path.join(bin, platform === 'win32' ? 'sift.exe' : 'sift') }
}

function output(result) {
  return [result.stdout, result.stderr].filter((part) => typeof part === 'string' && part.trim()).join('\n').trim()
}

function checked(result, what) {
  if (result.error) throw new Error(`${what}: ${result.error.message}`)
  if (result.status !== 0) throw new Error(`${what} failed (exit ${result.status})\n${output(result).split('\n').slice(-25).join('\n')}`)
  return result.stdout.trim()
}

// pip 是否已在配置文件里配了 index-url。`pip config list` 列出所有来源(global 与 install 段都算),用 `config get global.index-url`
// 会漏掉写进 [install] 段的源。用户可能不是用 PIP_INDEX_URL、而是写进 pip.conf 指定镜像:那种源也要尊重,
// 不能靠「注入 PIP_INDEX_URL」顶掉(环境变量优先于配置文件)。
function configuredIndexUrl(command, pip, run) {
  const result = run(command, [...pip, 'config', 'list'], { encoding: 'utf8', timeout: 30_000 })
  if (result.error || result.status !== 0) return null
  return result.stdout.toLowerCase().includes('index-url') ? result.stdout.trim() : null
}

// 失败后用哪个镜像重试。用户自己指定了下载源(环境变量 PIP_INDEX_URL 或 pip.conf 的 index-url)就尊重它,
// 不替用户换;SIFT_PIP_FALLBACK=off 关掉这一步。
export function fallbackIndex(env, configured = null) {
  if (['off', '0', 'false', 'no'].includes(String(env.SIFT_PIP_FALLBACK ?? '').trim().toLowerCase())) return null
  if (env.PIP_INDEX_URL) return null
  if (configured) return null
  return FALLBACK_INDEX_URL
}

// 网络/下载类的失败迹象。resolver 报错(依赖冲突、版本不满足、找不到发行版)不算:那种失败换 --target
// 用基础解释器更新的 pip 可能解析得动(venv 里是 ensurepip 自带的旧 pip)。只有网络本身出问题才值得跳过后面的安装方式。
// etimedout 是外层 timeout 掐掉 pip 时 spawnSync 留下的码(错误消息拼成「spawnSync <cmd> ETIMEDOUT」,
// 小写后是 etimedout,不含带空格的 timed out),须单列。
const DOWNLOAD_MARKERS = [
  'etimedout',
  'timed out',
  'connection',
  'name or service not known',
  'temporary failure in name resolution',
  'could not resolve host',
  'getaddrinfo',
  'network is unreachable',
  'no route to host',
  'max retries exceeded with url',
  'could not fetch url',
  'eof occurred in violation of protocol',
]

function looksLikeDownloadFailure(failures) {
  const text = failures.join('\n').toLowerCase()
  return DOWNLOAD_MARKERS.some((marker) => text.includes(marker))
}

function pipInstall({ command, pip, pipArgs, env, run, warn, attempt }) {
  const mirror = fallbackIndex(env, configuredIndexUrl(command, pip, run))
  const attempts = [{ what: 'pip install', env, timeout: mirror ? FIRST_ATTEMPT_TIMEOUT_MS : PIP_TIMEOUT_MS }]
  if (mirror) {
    attempts.push({ what: 'pip install (Tsinghua PyPI mirror)', env: { ...env, PIP_INDEX_URL: mirror }, timeout: PIP_TIMEOUT_MS })
    if (attempt) attempt.mirrorTried = true
  }
  const failures = []
  for (const [index, source] of attempts.entries()) {
    if (index > 0) warn('sift: downloading from PyPI did not work — retrying with the Tsinghua PyPI mirror (SIFT_PIP_FALLBACK=off disables this)...')
    try {
      return checked(run(command, [...pip, 'install', ...pipArgs, ...PIP_WAIT_ARGS], { env: source.env, encoding: 'utf8', timeout: source.timeout }), source.what)
    } catch (error) {
      failures.push(error.message)
    }
  }
  // 只有网络/下载失败才以 PipError 中断 venv → --target 的兜底(共用一段网络,换了也没用);其余失败
  // 按普通错误抛出让上层继续试 --target(那里是基础解释器更新的 pip)。
  throw looksLikeDownloadFailure(failures) ? new PipError(failures.join('\n')) : new Error(failures.join('\n'))
}

const PIP_INSTALL_ARGS = ['--disable-pip-version-check', '--no-input', '--progress-bar', 'off']

// 两种准备方式,按顺序尝试:venv 不可用时退到 --target
const INSTALLERS = {
  venv: ({ python, wheel, envDir, env, platform, run, warn, attempt }) => {
    checked(run(python.command, [...python.args, '-m', 'venv', envDir], { env, encoding: 'utf8', timeout: VENV_TIMEOUT_MS }), 'python -m venv')
    const { python: envPython, script } = venvLayout(envDir, platform)
    pipInstall({ command: envPython, pip: ['-m', 'pip'], pipArgs: [...PIP_INSTALL_ARGS, wheel], env, run, warn, attempt })
    const purelib = checked(run(envPython, ['-c', 'import sysconfig; print(sysconfig.get_paths()["purelib"])'], { env, encoding: 'utf8', timeout: 30_000 }), 'locate site-packages')
    return { mode: 'venv', python: envPython, script, purelib }
  },
  target: ({ python, wheel, envDir, env, run, warn, attempt }) => {
    const purelib = path.join(envDir, 'site-packages')
    pipInstall({ command: python.command, pip: [...python.args, '-m', 'pip'], pipArgs: [...PIP_INSTALL_ARGS, '--target', purelib, wheel], env, run, warn, attempt })
    // 记绝对路径(sys.executable):就绪判定靠「解释器文件还在」,裸命令名查不了
    const executable = checked(run(python.command, [...python.args, '-c', 'import sys; print(sys.executable)'], { env, encoding: 'utf8', timeout: 30_000 }), 'locate the interpreter')
    return { mode: 'target', python: executable, script: null, purelib }
  },
}

// 准备好环境并返回启动命令。已就绪时不开锁、不调 Python,只有几次 stat。
export function provision({
  python,
  wheel,
  version,
  envDir,
  lockDir = `${envDir}.lock`,
  env = process.env,
  platform = process.platform,
  run = spawnSync,
  modes = ['venv', 'target'],
  warn = console.error,
}) {
  if (isReady(envDir, version)) return runSpec(envDir, env)
  warn(`sift: first run — preparing an isolated Python environment for sift ${version} (one-time; needs access to PyPI or a mirror)...`)
  const pipEnv = { ...env, PIP_DISABLE_PIP_VERSION_CHECK: '1' }
  const attempt = { mirrorTried: false }
  const install = (mode) => INSTALLERS[mode]({ python, wheel, envDir, env: pipEnv, platform, run, warn, attempt })
  return withLock(lockDir, () => {
    // 排队期间别的进程可能已经装好
    if (isReady(envDir, version)) return runSpec(envDir, env)
    fs.rmSync(envDir, { recursive: true, force: true })
    fs.mkdirSync(envDir, { recursive: true })
    const failures = []
    let downloadFailed = false
    for (const mode of modes) {
      try {
        const state = { version, created: new Date().toISOString(), ...install(mode) }
        fs.writeFileSync(path.join(envDir, STATE_FILE), `${JSON.stringify(state)}\n`)
        return runSpecFrom(state, env)
      } catch (error) {
        failures.push(`  ${mode}: ${error.message.trim().split('\n').join('\n    ')}`)
        // 下载依赖失败时换安装方式也没用(同一段网络),不再往下试
        if (error instanceof PipError) {
          downloadFailed = true
          break
        }
      }
    }
    fs.rmSync(envDir, { recursive: true, force: true })
    const sources = !downloadFailed
      ? ''
      : attempt.mirrorTried
        ? 'Both PyPI and the Tsinghua PyPI mirror were tried; check your network. '
        : 'Check your network, or point pip at a PyPI mirror you can reach (PIP_INDEX_URL or pip.conf). '
    throw new PythonError(
      `could not set up the Python environment for sift ${version} (${envDir}). Tried:\n${failures.join('\n')}\n` +
        `Fix the cause above and run sift again; the setup is retried on every run until it succeeds. ${sources}`,
    )
  })
}

// 启动器的入口:找解释器 → 准备环境 → 启动命令。错误统一成 PythonError,由 bin/sift.mjs 打一行原因。
export function resolveRuntime({ packageDir, version, env = process.env, platform = process.platform, run = spawnSync, warn = console.error } = {}) {
  const wheel = wheelPath(packageDir)
  if (!wheel) throw new PythonError(`the sift wheel is missing from this package (${path.join(packageDir, 'python')}); reinstall the npm package`)
  const home = env.HOME ?? env.USERPROFILE
  if (!home) throw new PythonError('cannot locate the home directory (HOME / USERPROFILE is unset)')
  const cacheRoot = path.join(env.XDG_CACHE_HOME ?? path.join(home, '.cache'), 'sift')
  const paths = environmentPaths(cacheRoot, version)
  // 环境已就绪就不需要基础解释器:先判就绪,免去每次运行都探测 Python 的开销,也避免 PATH 上没有 Python 时误拒一个健康的 sift
  if (isReady(paths.dir, version)) return runSpec(paths.dir, env)
  const python = findPython({ env, platform, run })
  return provision({ python, wheel, version, envDir: paths.dir, lockDir: paths.lock, env, platform, run, warn })
}
