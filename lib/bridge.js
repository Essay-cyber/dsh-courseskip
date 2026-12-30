/**
 * Node.js <-> Python 后台守护进程桥接层。
 *
 * 负责自动定位可用的 Python 解释器（优先 DSH 内置 Python 运行时与专属 venv），
 * 拉起 `python/daemon.py` 本地 HTTP 控制服务，并在插件卸载时优雅释放子进程。
 */
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync } from 'node:fs';
import http from 'node:http';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const PLUGIN_ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
export const PYTHON_DIR = join(PLUGIN_ROOT, 'python');
export const DAEMON_SCRIPT = join(PYTHON_DIR, 'daemon.py');

export function stateDir() {
  const dir = process.env.DSH_COURSESKIP_STATE || join(homedir(), '.dsh', 'dsh-courseskip');
  mkdirSync(dir, { recursive: true });
  return dir;
}

export function resolvePythonBin() {
  const home = homedir();
  const appResourceDirs = [
    process.resourcesPath,
    process.execPath ? join(dirname(process.execPath), 'resources') : null,
  ].filter(Boolean);
  const bundledCandidates = appResourceDirs.flatMap((resDir) => [
    join(resDir, 'runtime', 'primary-runtime', 'dependencies', 'python', 'python.exe'),
    join(resDir, 'runtime', 'primary-runtime', 'dependencies', 'python', 'bin', 'python3'),
  ]);
  const candidates = [
    process.env.DSH_COURSESKIP_PYTHON,
    join(home, '.dsh', 'venvs', 'dsh-courseskip', 'Scripts', 'python.exe'),
    join(home, '.dsh', 'dsh-runtimes', 'dsh-primary-runtime', 'dependencies', 'python', 'python.exe'),
    join(home, '.dsh', 'dsh-runtimes', 'dsh-primary-runtime', 'dependencies', 'python', 'bin', 'python3'),
    ...bundledCandidates,
    'python.exe',
    'python',
    'python3',
  ].filter(Boolean);

  for (const candidate of candidates) {
    if ((candidate.includes('\\') || candidate.includes('/')) && !existsSync(candidate)) {
      continue;
    }
    return candidate;
  }
  return process.platform === 'win32' ? 'python.exe' : 'python3';
}

export class CourseSkipBridge {
  constructor(options = {}) {
    this.pluginConfig = options.config || {};
    this.child = null;
    this.port = null;
    this.token = null;
    this.starting = null;
    this.lastStderr = '';
  }

  get baseUrl() {
    if (!this.port) return null;
    return `http://127.0.0.1:${this.port}`;
  }

  async ensureStarted() {
    if (this.child && !this.child.killed && this.child.exitCode === null && this.port) {
      return { port: this.port, baseUrl: this.baseUrl };
    }
    if (this.starting) {
      return this.starting;
    }
    this.starting = this._spawnDaemon();
    try {
      return await this.starting;
    } finally {
      this.starting = null;
    }
  }

  _spawnDaemon() {
    return new Promise((resolve, reject) => {
      const py = resolvePythonBin();
      const env = {
        ...process.env,
        PYTHONIOENCODING: 'utf-8',
        PYTHONUTF8: '1',
        DSH_COURSESKIP_STATE: stateDir(),
        DSH_COURSESKIP_CONFIG: JSON.stringify(this.pluginConfig || {}),
      };
      const child = spawn(py, [DAEMON_SCRIPT, '--host', '127.0.0.1', '--port', '0'], {
        cwd: PYTHON_DIR,
        env,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      });

      this.child = child;
      this.lastStderr = '';
      let settled = false;
      let stdoutBuf = '';

      const timeout = setTimeout(() => {
        if (settled) return;
        settled = true;
        try {
          child.kill('SIGTERM');
        } catch {
          /* ignore */
        }
        reject(new Error(`Python 刷课守护进程启动超时。stderr: ${this.lastStderr.slice(0, 400)}`));
      }, 15000);

      child.stdout.on('data', (chunk) => {
        stdoutBuf += chunk.toString('utf8');
        const lines = stdoutBuf.split(/\r?\n/);
        stdoutBuf = lines.pop() || '';
        for (const line of lines) {
          const trimmed = line.trim();
          if (!trimmed.startsWith('{')) continue;
          try {
            const msg = JSON.parse(trimmed);
            if (msg.event === 'ready' && msg.port && !settled) {
              settled = true;
              clearTimeout(timeout);
              this.port = Number(msg.port);
              this.token = msg.token || null;
              resolve({ port: this.port, baseUrl: this.baseUrl });
            }
          } catch {
            /* ignore non-json log lines */
          }
        }
      });

      child.stderr.on('data', (chunk) => {
        this.lastStderr = (this.lastStderr + chunk.toString('utf8')).slice(-2000);
      });

      child.on('error', (err) => {
        if (this.child === child) {
          this.child = null;
          this.port = null;
          this.token = null;
        }
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        reject(new Error(`无法启动 Python (${py}): ${err.message}`));
      });

      child.on('exit', (code) => {
        if (this.child === child) {
          this.child = null;
          this.port = null;
          this.token = null;
        }
        if (!settled) {
          settled = true;
          clearTimeout(timeout);
          reject(new Error(`Python 刷课守护进程提前退出 (code=${code})。${this.lastStderr.slice(0, 400)}`));
        }
      });
    });
  }

  async request(path, body = undefined, options = {}) {
    await this.ensureStarted();
    const timeoutMs = options.timeoutMs ?? 30000;
    const payload = body === undefined ? null : Buffer.from(JSON.stringify(body), 'utf8');
    const headers = { 'Content-Type': 'application/json' };
    if (this.token) headers['X-CourseSkip-Token'] = this.token;
    if (payload) headers['Content-Length'] = String(payload.byteLength);

    // 使用 node:http 替代 undici fetch，避免其内置 300 秒 headersTimeout 导致长等待（如 300~600s）误报超时
    return await new Promise((resolve, reject) => {
      let settled = false;
      const done = (fn, val) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (options.signal) options.signal.removeEventListener('abort', onAbort);
        fn(val);
      };

      const req = http.request(
        {
          hostname: '127.0.0.1',
          port: this.port,
          path,
          method: payload ? 'POST' : 'GET',
          headers,
        },
        (res) => {
          const chunks = [];
          res.on('data', (chunk) => chunks.push(chunk));
          res.on('end', () => {
            try {
              const text = Buffer.concat(chunks).toString('utf8');
              done(resolve, JSON.parse(text));
            } catch (err) {
              done(reject, err);
            }
          });
          res.on('error', (err) => done(reject, err));
        },
      );

      const onAbort = () => {
        req.destroy(new Error('请求已取消'));
      };
      const timer = setTimeout(() => {
        req.destroy(new Error(`守护进程请求超时 (${timeoutMs}ms): ${path}`));
      }, timeoutMs);

      if (options.signal) {
        if (options.signal.aborted) {
          onAbort();
          return;
        }
        options.signal.addEventListener('abort', onAbort, { once: true });
      }

      req.on('error', (err) => done(reject, err));
      if (payload) req.write(payload);
      req.end();
    });
  }

  async dispose() {
    const proc = this.child;
    if (!proc) return;
    try {
      if (this.port) {
        await this.request('/api/shutdown', {}, { timeoutMs: 2500 }).catch(() => {});
      }
    } finally {
      try {
        if (!proc.killed && proc.exitCode === null) proc.kill('SIGTERM');
      } catch {
        /* ignore */
      }
      this.child = null;
      this.port = null;
      this.token = null;
    }
  }
}
