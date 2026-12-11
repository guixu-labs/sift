// Python 环境(lib/python.mjs):解释器发现、就绪判定、互斥锁、两种准备方式、失败时的说明。
// 准备动作这里用假的解释器跑(不联网);真实建环境由 scripts/release/smoke-install.mjs 在真实安装里验。

import assert from 'node:assert/strict'
import { spawn, spawnSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import {
  MIN_PYTHON,
  PythonError,
  environmentPaths,
  findPython,
  isReady,
  isStale,
  meetsMinimum,
  probePython,
  provision,
  resolveRuntime,
  runSpec,
  wheelPath,
  withLock,
} from '../../lib/python.mjs'

async function withTemp(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sift-python-test-'))
  try {
    return await fn(dir)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
}

// 假的解释器表:命令名 → 版本(或 null = 跑不起来)。只回应探测脚本,其余调用原样交回
function fakeInterpreter(versions) {
  return (command, args) => {
    const version = versions[command]
    if (args.at(-2) === '-c' && args.at(-1).startsWith('import sys; print')) {
      return version ? { status: 0, stdout: `${version.replace('.', ' ')}\n` } : { status: 1, stdout: '', stderr: 'not usable' }
    }
    throw new Error(`unexpected call: ${command} ${args.join(' ')}`)
  }
}

test('meetsMinimum compares major then minor (3.10 is the floor, 3.9 is not, 4.0 is)', () => {
  assert.equal(MIN_PYTHON.join('.'), '3.10')
  assert.equal(meetsMinimum({ major: 3, minor: 10 }), true)
  assert.equal(meetsMinimum({ major: 3, minor: 9 }), false)
  assert.equal(meetsMinimum({ major: 4, minor: 0 }), true)
  assert.equal(meetsMinimum({ major: 2, minor: 13 }), false)
})

test('findPython prefers python3, skips candidates that cannot run, and honours SIFT_PYTHON', () => {
  const linux = { platform: 'linux', env: {} }
  assert.equal(findPython({ ...linux, run: fakeInterpreter({ python3: '3.12', python: '3.11' }) }).command, 'python3')
  assert.equal(findPython({ ...linux, run: fakeInterpreter({ python3: null, python: '3.11' }) }).command, 'python', 'a broken python3 must not stop the search')
  assert.equal(findPython({ ...linux, run: fakeInterpreter({ python3: '3.9', python: '3.11' }) }).command, 'python', 'an interpreter below the floor is skipped')
  assert.deepEqual(findPython({ ...linux, env: { SIFT_PYTHON: '/opt/py/bin/python3.12' }, run: fakeInterpreter({ '/opt/py/bin/python3.12': '3.12', python3: '3.13' }) }).command, '/opt/py/bin/python3.12')
  // Windows:没有 python3,先 python,再 py -3
  const windows = { platform: 'win32', env: {} }
  assert.deepEqual(findPython({ ...windows, run: fakeInterpreter({ python: null, py: '3.12' }) }), { command: 'py', args: ['-3'], major: 3, minor: 12, label: 'py -3' })
})

test('findPython explains what is missing and how to fix it', () => {
  assert.throws(() => findPython({ platform: 'linux', env: {}, run: fakeInterpreter({}) }), (error) => error instanceof PythonError && /needs Python 3\.10 or newer.*no python interpreter was found.*SIFT_PYTHON/s.test(error.message))
  assert.throws(() => findPython({ platform: 'linux', env: {}, run: fakeInterpreter({ python3: '3.9' }) }), (error) => /found python3 \(3\.9\)/.test(error.message))
  assert.throws(() => findPython({ platform: 'linux', env: { SIFT_PYTHON: '/old/python' }, run: fakeInterpreter({ '/old/python': '3.8' }) }), (error) => /SIFT_PYTHON points at an interpreter that is not Python 3\.10 or newer/.test(error.message))
})

test('probePython reports the version of a real interpreter and rejects non-interpreters', { skip: spawnSync('python3', ['--version']).status !== 0 && 'python3 not installed' }, () => {
  const expected = spawnSync('python3', ['--version'], { encoding: 'utf8' }).stdout.trim().split(' ')[1].split('.').map(Number)
  const real = probePython(spawnSync, 'python3')
  assert.deepEqual([real.major, real.minor], expected.slice(0, 2))
  assert.equal(probePython(spawnSync, 'definitely-not-a-command-xyz'), null)
  assert.equal(probePython(spawnSync, 'node'), null, 'a non-Python program cannot answer the probe')
})

test('wheelPath finds the single wheel in python/ regardless of its version string; environmentPaths derives from the version', async () => {
  await withTemp(async (dir) => {
    assert.equal(wheelPath(dir), null, 'no python/ directory')
    fs.mkdirSync(path.join(dir, 'python'))
    fs.writeFileSync(path.join(dir, 'python', 'sift-2.7.0b20261202.post12.dev1-py3-none-any.whl'), '')
    assert.equal(wheelPath(dir), path.join(dir, 'python', 'sift-2.7.0b20261202.post12.dev1-py3-none-any.whl'), 'beta wheels carry the PEP 440 version')
    fs.writeFileSync(path.join(dir, 'python', 'sift-2.7.1-py3-none-any.whl'), '')
    assert.equal(wheelPath(dir), null, 'two wheels is a broken package')
  })
  const paths = environmentPaths('/home/u/.cache/sift', '2.7.0')
  assert.equal(paths.dir, path.join('/home/u/.cache/sift', 'venv', '2.7.0'))
  assert.equal(paths.lock, `${paths.dir}.lock`)
})

// 一个「假地」准备环境:按调用参数在 envDir 下摆出 venv 的样子,不调任何 Python
const envDirOf = (args) => args[args.indexOf('venv') + 1]

function fakeInstallRun(log, { venvFails = false, pipFails = false, configIndexUrl = null } = {}) {
  return (command, args, options = {}) => {
    log.push([command, ...args].join(' '))
    const fail = (message) => ({ status: 1, stdout: '', stderr: message })
    if (args.includes('venv')) {
      if (venvFails) return fail('ensurepip is not available')
      fs.mkdirSync(path.join(envDirOf(args), 'bin'), { recursive: true })
      fs.writeFileSync(path.join(envDirOf(args), 'bin', 'python'), '')
      return { status: 0, stdout: '', stderr: '' }
    }
    // 下载源探测:config list 能列出 [install] 段的 index-url(config get global.index-url 只认 [global],会漏);
    // 给了 configIndexUrl 表示用户把它写进 pip.conf 的 [install] 段——list 看得见,get global.index-url 查不到。
    if (args.includes('config') && args.at(-1) === 'list') {
      return configIndexUrl ? { status: 0, stdout: `install.index-url='${configIndexUrl}'\n`, stderr: '' } : { status: 0, stdout: '', stderr: '' }
    }
    if (args.includes('config') && args.at(-1) === 'global.index-url') {
      return { status: 1, stdout: '', stderr: 'ERROR: No such key - global.index-url' }
    }
    if (args.includes('pip')) {
      // pipFails 可以是「看这一次的下载源决定装不装得上」的函数
      if (typeof pipFails === 'function' ? pipFails(options.env) : pipFails) return fail('Read timed out.')
      const sitePackages = args.includes('--target') ? args[args.indexOf('--target') + 1] : path.join(command, '..', '..', 'lib', 'python3.12', 'site-packages')
      fs.mkdirSync(path.join(sitePackages, 'sift'), { recursive: true })
      fs.writeFileSync(path.join(sitePackages, 'sift', '__init__.py'), '')
      if (!args.includes('--target')) fs.writeFileSync(path.join(command, '..', 'sift'), '')
      return { status: 0, stdout: '', stderr: '' }
    }
    if (args.at(-1).includes('sysconfig')) return { status: 0, stdout: path.join(command, '..', '..', 'lib', 'python3.12', 'site-packages'), stderr: '' }
    if (args.at(-1).includes('sys.executable')) return { status: 0, stdout: process.execPath, stderr: '' }
    throw new Error(`unexpected call: ${command} ${args.join(' ')}`)
  }
}

test('provision builds a venv once, releases the lock, and is a no-op afterwards', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const log = []
    const warnings = []
    const python = { command: 'python3', args: [], major: 3, minor: 12, label: 'python3' }
    const options = { python, wheel: '/pkg/sift-2.7.0-py3-none-any.whl', version: '2.7.0', envDir, env: {}, run: fakeInstallRun(log), warn: (message) => warnings.push(message) }

    const runtime = provision(options)
    assert.equal(runtime.command, path.join(envDir, 'bin', 'sift'), 'venv mode runs the console script of the isolated environment')
    assert.deepEqual(runtime.extraEnv, {})
    assert.equal(isReady(envDir, '2.7.0'), true)
    assert.equal(fs.existsSync(`${envDir}.lock`), false, 'lock must be released')
    assert.ok(log.some((line) => line.includes('pip install') && line.includes('/pkg/sift-2.7.0-py3-none-any.whl')), 'pip must install the shipped wheel')
    assert.ok(log.every((line) => !line.includes('--target')), 'venv mode must not use --target')
    assert.equal(warnings.length, 1)
    assert.match(warnings[0], /first run/)

    log.length = 0
    const again = provision(options)
    assert.deepEqual(again, runtime)
    assert.equal(log.length, 0, 'a ready environment must not call Python again')
    assert.equal(warnings.length, 1, 'no second first-run notice')
  })
})

test('provision falls back to pip --target when venv cannot be created', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const log = []
    const run = fakeInstallRun(log, { venvFails: true })
    const runtime = provision({ python: { command: 'python3', args: [], major: 3, minor: 12 }, wheel: '/pkg/w.whl', version: '2.7.0', envDir, env: { PYTHONPATH: '/existing' }, run, warn: () => {} })

    assert.equal(runtime.command, process.execPath, 'target mode runs the base interpreter (by absolute path)')
    assert.match(runtime.args.at(-1), /from sift\.cli\.main import main/)
    assert.equal(runtime.extraEnv.PYTHONPATH, `${path.join(envDir, 'site-packages')}${path.delimiter}/existing`, 'target dir goes first; the user PYTHONPATH is kept after it')
    assert.equal(isReady(envDir, '2.7.0'), true)
    assert.ok(log.some((line) => line.includes('--target')))
  })
})

test('provision reports every attempted mode and leaves no half-built environment behind', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const run = fakeInstallRun([], { venvFails: true, pipFails: true })
    assert.throws(
      () => provision({ python: { command: 'python3', args: [], major: 3, minor: 12 }, wheel: '/pkg/w.whl', version: '2.7.0', envDir, env: {}, run, warn: () => {} }),
      (error) =>
        error instanceof PythonError &&
        /Tried:\n  venv: .*ensurepip is not available\n  target: .*Read timed out\..*Tsinghua PyPI mirror.*Read timed out\./s.test(error.message) &&
        /run sift again.*Both PyPI and the Tsinghua PyPI mirror were tried/.test(error.message),
    )
    assert.equal(fs.existsSync(envDir), false, 'half-built environment must be removed so the next run starts clean')
    assert.equal(fs.existsSync(`${envDir}.lock`), false, 'lock must be released even on failure')
  })
})

const pipCalls = (log) => log.filter((entry) => entry.includes('pip install'))
const provisionOptions = (envDir, env, log, flags) => ({
  python: { command: 'python3', args: [], major: 3, minor: 12 },
  wheel: '/pkg/w.whl',
  version: '2.7.0',
  envDir,
  env,
  run: fakeInstallRun(log, flags),
  warn: () => {},
})

test('pip is told to wait longer and retry more often than its defaults', async () => {
  await withTemp(async (dir) => {
    const log = []
    provision(provisionOptions(path.join(dir, 'venv', '2.7.0'), {}, log))
    assert.match(pipCalls(log)[0], / \/pkg\/w\.whl --timeout 30 --retries 8$/)
  })
})

test('when PyPI cannot be reached, pip is retried against the Tsinghua mirror and the environment is ready afterwards', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const log = []
    const pipAttempts = []
    const warnings = []
    const base = fakeInstallRun(log, { pipFails: (pipEnv) => !pipEnv.PIP_INDEX_URL })
    const run = (command, args, options) => {
      if (args.includes('install')) pipAttempts.push({ index: options.env.PIP_INDEX_URL, timeout: options.timeout })
      return base(command, args, options)
    }
    const runtime = provision({ ...provisionOptions(envDir, {}, log), run, warn: (message) => warnings.push(message) })

    assert.equal(isReady(envDir, '2.7.0'), true)
    assert.equal(runtime.command, path.join(envDir, 'bin', 'sift'))
    assert.equal(pipAttempts.length, 2, 'one attempt per download source')
    assert.equal(pipAttempts[0].index, undefined, 'the first attempt uses whatever source the user already has')
    assert.equal(pipAttempts[0].timeout, 3 * 60_000, 'a source that is not answering is not given the full time budget')
    assert.equal(pipAttempts[1].index, 'https://pypi.tuna.tsinghua.edu.cn/simple')
    assert.equal(pipAttempts[1].timeout, 15 * 60_000)
    assert.ok(log.every((line) => !line.includes('--target')), 'a download problem must not send the launcher on to pip --target')
    assert.equal(warnings.length, 2)
    assert.match(warnings[1], /retrying with the Tsinghua PyPI mirror.*SIFT_PIP_FALLBACK=off/)
  })
})

test('a download that fails on every source is not retried again through pip --target', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const log = []
    assert.throws(
      () => provision(provisionOptions(envDir, {}, log, { pipFails: true })),
      (error) => error instanceof PythonError && /^  venv: pip install failed[\s\S]*\n    pip install \(Tsinghua PyPI mirror\) failed/.test(error.message.split('Tried:\n')[1]) && !error.message.includes('target:'),
    )
    assert.equal(pipCalls(log).length, 2)
    assert.equal(fs.existsSync(envDir), false)
  })
})

test('a pip install killed by the outer timeout counts as a download failure and stops the launcher', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const log = []
    const run = (command, args, options = {}) => {
      log.push([command, ...args].join(' '))
      if (args.includes('venv')) {
        fs.mkdirSync(path.join(envDirOf(args), 'bin'), { recursive: true })
        fs.writeFileSync(path.join(envDirOf(args), 'bin', 'python'), '')
        return { status: 0, stdout: '', stderr: '' }
      }
      if (args.includes('config')) return { status: 0, stdout: '', stderr: '' }
      if (args.includes('pip')) {
        // 外层 timeout 到点:spawnSync 留下 error.code=ETIMEDOUT,message 形如「spawnSync python3 ETIMEDOUT」,
        // 小写后是 etimedout,不含带空格的 timed out。
        const error = new Error('spawnSync python3 ETIMEDOUT')
        error.code = 'ETIMEDOUT'
        return { error }
      }
      throw new Error(`unexpected call: ${command} ${args.join(' ')}`)
    }
    assert.throws(
      () => provision({ python: { command: 'python3', args: [], major: 3, minor: 12 }, wheel: '/pkg/w.whl', version: '2.7.0', envDir, env: {}, run, warn: () => {} }),
      (error) => error instanceof PythonError && /Both PyPI and the Tsinghua PyPI mirror were tried/.test(error.message),
    )
    assert.equal(pipCalls(log).length, 2, 'the spawn-level timeout is a download failure: the mirror is tried, then the launcher stops')
    assert.ok(log.every((line) => !line.includes('--target')), 'a spawn-level timeout must not send the launcher on to pip --target')
  })
})

test('the mirror retry is skipped when the user turned it off or chose a download source of their own', async () => {
  await withTemp(async (dir) => {
    for (const env of [{ SIFT_PIP_FALLBACK: 'off' }, { PIP_INDEX_URL: 'https://mirrors.example.com/simple' }]) {
      const log = []
      const pipAttempts = []
      const base = fakeInstallRun(log, { pipFails: true })
      const run = (command, args, options) => {
        if (args.includes('install')) pipAttempts.push(options)
        return base(command, args, options)
      }
      assert.throws(
        () => provision({ ...provisionOptions(path.join(dir, 'venv', '2.7.0'), env, log), run }),
        (error) => error instanceof PythonError && /Both PyPI and the Tsinghua/.test(error.message) === false && /PIP_INDEX_URL/.test(error.message),
        `${JSON.stringify(env)}: the failure message must point at PIP_INDEX_URL instead of claiming the mirror was tried`,
      )
      assert.equal(pipAttempts.length, 1, `${JSON.stringify(env)}: exactly one download source may be tried`)
      assert.equal(pipAttempts[0].timeout, 15 * 60_000, 'without a second source the only attempt gets the full time budget')
    }
  })
})

test('a pip failure that is not network-related still falls back to pip --target', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const log = []
    const run = (command, args, options = {}) => {
      log.push([command, ...args].join(' '))
      const fail = (message) => ({ status: 1, stdout: '', stderr: message })
      if (args.includes('venv')) {
        fs.mkdirSync(path.join(envDirOf(args), 'bin'), { recursive: true })
        fs.writeFileSync(path.join(envDirOf(args), 'bin', 'python'), '')
        return { status: 0, stdout: '', stderr: '' }
      }
      if (args.includes('config') && args.at(-1) === 'list') {
        return { status: 0, stdout: '', stderr: '' }
      }
      if (args.includes('pip')) {
        // venv 里 ensurepip 的旧 pip 解析不了依赖(resolver 报错,与网络无关);--target 用基础解释器更新的 pip 装上
        if (!args.includes('--target')) return fail('ERROR: No matching distribution found for sift')
        const sitePackages = args[args.indexOf('--target') + 1]
        fs.mkdirSync(path.join(sitePackages, 'sift'), { recursive: true })
        fs.writeFileSync(path.join(sitePackages, 'sift', '__init__.py'), '')
        return { status: 0, stdout: '', stderr: '' }
      }
      if (args.at(-1).includes('sys.executable')) return { status: 0, stdout: process.execPath, stderr: '' }
      throw new Error(`unexpected call: ${command} ${args.join(' ')}`)
    }
    const runtime = provision({ python: { command: 'python3', args: [], major: 3, minor: 12 }, wheel: '/pkg/w.whl', version: '2.7.0', envDir, env: {}, run, warn: () => {} })

    assert.equal(isReady(envDir, '2.7.0'), true)
    assert.match(runtime.args.at(-1), /from sift\.cli\.main import main/)
    assert.ok(log.some((line) => line.includes('--target')), 'a non-network pip failure must still let --target try')
  })
})

test('an index-url in pip.conf suppresses the mirror retry, including one in the [install] section', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    const log = []
    const pipAttempts = []
    // configIndexUrl 落在 [install] 段:`pip config list` 能看到 install.index-url,`pip config get global.index-url` 查不到。
    const base = fakeInstallRun(log, { pipFails: true, configIndexUrl: 'https://user.example.com/simple' })
    const run = (command, args, options) => {
      if (args.includes('install')) pipAttempts.push(options)
      return base(command, args, options)
    }
    assert.throws(
      () => provision({ python: { command: 'python3', args: [], major: 3, minor: 12 }, wheel: '/pkg/w.whl', version: '2.7.0', envDir, env: {}, run, warn: () => {} }),
      (error) => error instanceof PythonError && /Both PyPI and the Tsinghua/.test(error.message) === false && /pip\.conf/.test(error.message),
      'a pip.conf index-url must suppress the mirror retry and be named in the failure hint',
    )
    assert.equal(pipAttempts.length, 1, 'exactly one download source may be tried')
    assert.equal(pipAttempts[0].timeout, 15 * 60_000, 'without a second source the only attempt gets the full time budget')
  })
})

test('isReady requires the right version and the files that the state points at', async () => {
  await withTemp(async (dir) => {
    const envDir = path.join(dir, 'venv', '2.7.0')
    assert.equal(isReady(envDir, '2.7.0'), false, 'nothing provisioned yet')
    fs.mkdirSync(path.join(envDir, 'bin'), { recursive: true })
    fs.writeFileSync(path.join(envDir, 'bin', 'sift'), '')
    fs.writeFileSync(path.join(envDir, 'bin', 'python'), '')
    fs.mkdirSync(path.join(dir, 'site', 'sift'), { recursive: true })
    fs.writeFileSync(path.join(dir, 'site', 'sift', '__init__.py'), '')
    const state = { version: '2.7.0', mode: 'venv', python: path.join(envDir, 'bin', 'python'), script: path.join(envDir, 'bin', 'sift'), purelib: path.join(dir, 'site') }
    fs.writeFileSync(path.join(envDir, 'sift-npm.json'), JSON.stringify(state))

    assert.equal(isReady(envDir, '2.7.0'), true)
    assert.equal(isReady(envDir, '2.8.0'), false, 'a different npm version needs its own environment')
    assert.deepEqual(runSpec(envDir, {}), { command: state.script, args: [], extraEnv: {} })
    fs.rmSync(path.join(dir, 'site', 'sift'), { recursive: true })
    assert.equal(isReady(envDir, '2.7.0'), false, 'the installed sift is gone → provision again')
  })
})

test('resolveRuntime returns the ready run spec without probing for Python', async () => {
  await withTemp(async (dir) => {
    const pkg = path.join(dir, 'pkg')
    fs.mkdirSync(path.join(pkg, 'python'), { recursive: true })
    fs.writeFileSync(path.join(pkg, 'python', 'sift-2.7.0-py3-none-any.whl'), '')
    const cache = path.join(dir, 'cache')
    const envDir = path.join(cache, 'sift', 'venv', '2.7.0')
    fs.mkdirSync(path.join(envDir, 'bin'), { recursive: true })
    fs.writeFileSync(path.join(envDir, 'bin', 'sift'), '')
    fs.writeFileSync(path.join(envDir, 'bin', 'python'), '')
    const purelib = path.join(dir, 'site')
    fs.mkdirSync(path.join(purelib, 'sift'), { recursive: true })
    fs.writeFileSync(path.join(purelib, 'sift', '__init__.py'), '')
    const state = { version: '2.7.0', mode: 'venv', python: path.join(envDir, 'bin', 'python'), script: path.join(envDir, 'bin', 'sift'), purelib }
    fs.writeFileSync(path.join(envDir, 'sift-npm.json'), JSON.stringify(state))

    // 已就绪时不走探测:run 被调用即证明在找解释器(一个健康的 sift 不该因 PATH 上没有 Python 而被拒)
    const run = () => { throw new Error('a ready environment must not probe for Python') }
    const spec = resolveRuntime({ packageDir: pkg, version: '2.7.0', env: { HOME: path.join(dir, 'home'), XDG_CACHE_HOME: cache }, platform: 'linux', run })
    assert.deepEqual(spec, { command: path.join(envDir, 'bin', 'sift'), args: [], extraEnv: {} })
  })
})

test('isStale treats a lock dir that vanished mid-check as stale', async () => {
  await withTemp(async (dir) => {
    const lock = path.join(dir, 'gone.lock')
    // 锁目录不存在(readFileSync 与 statSync 都 ENOENT):视为锁已消失,返回 stale 让等待方回去重抢,而不是把 ENOENT 抛给调用方
    assert.equal(isStale(lock), true)
  })
})

test('withLock lets one holder in at a time and releases on throw', async () => {
  await withTemp(async (dir) => {
    const lock = path.join(dir, 'x.lock')
    assert.equal(withLock(lock, () => { assert.equal(isStale(lock), false, 'a lock held by a live process is not stale'); return 'done' }), 'done')
    assert.equal(fs.existsSync(lock), false)
    assert.throws(() => withLock(lock, () => { throw new Error('boom') }), /boom/)
    assert.equal(fs.existsSync(lock), false, 'lock released after a throw')
  })
})

test('a lock left behind by a dead process is broken; one held by a live process is waited for', async () => {
  await withTemp(async (dir) => {
    const lock = path.join(dir, 'dead.lock')
    fs.mkdirSync(lock)
    fs.writeFileSync(path.join(lock, 'pid'), String(spawnSync(process.execPath, ['-e', 'console.log(process.pid)'], { encoding: 'utf8' }).stdout.trim()))
    assert.equal(isStale(lock), true)

    const live = path.join(dir, 'live.lock')
    withLock(live, () => {
      assert.equal(isStale(live), false)
      // 持锁期间另一个 withLock 必须等。等待是同步的(事件循环停着),所以由一个子进程在 300ms 后替持锁者释放锁
      const started = Date.now()
      const releaser = spawn(process.execPath, ['-e', `setTimeout(() => require('node:fs').rmSync(process.argv[1], { recursive: true, force: true }), 300)`, live], { stdio: 'ignore' })
      assert.equal(withLock(live, () => 'waited', { pollMs: 20 }), 'waited')
      assert.ok(Date.now() - started >= 250, 'the second acquirer must have waited')
      releaser.ref()
    })
    assert.equal(fs.existsSync(live), false, 'released by the outer holder')
  })
})
