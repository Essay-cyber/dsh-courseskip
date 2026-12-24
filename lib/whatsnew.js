/**
 * 版本更新检测与更新日志推送模块。
 *
 * 特性：
 * - 读取 package.json 当前版本号，对比 `~/.dsh/dsh-courseskip/last-seen-version.json`；
 * - 支持跨多版本聚合：若用户从旧版本一次性跨越多个版本升级，自动收集
 *   `previousVersion < v <= currentVersion` 区间内的全部版本更新内容一起推送；
 * - 若为首次安装，仅推送当前最新版本摘要；
 * - DSH 启动加载插件时即主动弹出置顶更新日志窗，同时保留首次工具调用的对话内提醒，
 *   且每个版本仅推送一次，绝不重复打扰。
 */
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { resolvePythonBin, stateDir } from './bridge.js';

const PLUGIN_ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const PKG_PATH = join(PLUGIN_ROOT, 'package.json');
const CHANGELOG_PATH = join(PLUGIN_ROOT, 'CHANGELOG.md');
const REMOTE_PKG_URLS = [
  'https://raw.githubusercontent.com/Essay-cyber/dsh-courseskip/main/package.json',
  'https://cdn.jsdelivr.net/gh/Essay-cyber/dsh-courseskip@main/package.json',
];
const REMOTE_CHANGELOG_URLS = [
  'https://raw.githubusercontent.com/Essay-cyber/dsh-courseskip/main/CHANGELOG.md',
  'https://cdn.jsdelivr.net/gh/Essay-cyber/dsh-courseskip@main/CHANGELOG.md',
];
const REMOTE_REMIND_INTERVAL_MS = 24 * 60 * 60 * 1000;

async function fetchTextWithTimeout(url, timeoutMs = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      headers: { 'User-Agent': 'dsh-courseskip' },
      signal: controller.signal,
    });
    if (!res.ok) return null;
    return await res.text();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function showWindowsPopup(title, body) {
  if (process.env.DSH_COURSESKIP_HEADLESS_ALERTS === '1' || process.platform !== 'win32') return false;
  try {
    const py = resolvePythonBin();
    let text = String(body || '');
    if (text.length > 3200) {
      text = text.slice(0, 3200) + '\n\n...（完整更新记录请查看插件目录下的 CHANGELOG.md）';
    }
    const pyCode = [
      'import ctypes, sys',
      'flags = 0x00000000 | 0x00000040 | 0x00040000 | 0x00010000',
      'ctypes.windll.user32.MessageBoxW(0, sys.argv[2], sys.argv[1], flags)',
    ].join('; ');
    const child = spawn(py, ['-c', pyCode, String(title || 'dsh-courseskip'), text], {
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
    });
    child.unref();
    return true;
  } catch {
    return false;
  }
}

export function readCurrentVersion() {
  try {
    const pkg = JSON.parse(readFileSync(PKG_PATH, 'utf8'));
    return String(pkg.version || '0.0.0').trim();
  } catch {
    return '0.0.0';
  }
}

export function compareSemver(a, b) {
  const pa = String(a || '').replace(/^v/i, '').split('.').map((n) => parseInt(n, 10) || 0);
  const pb = String(b || '').replace(/^v/i, '').split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < 3; i++) {
    const da = pa[i] || 0;
    const db = pb[i] || 0;
    if (da !== db) return da > db ? 1 : -1;
  }
  return 0;
}

function parseChangelogSections(markdownText) {
  const text = String(markdownText || '');
  if (!text.trim()) return [];
  const lines = text.split(/\r?\n/);
  const sections = [];
  let current = null;

  for (const line of lines) {
    const match = line.match(/^##\s+\[?v?([0-9]+\.[0-9]+\.[0-9]+[^\s\]]*)\]?(.*)$/i);
    if (match) {
      if (current) sections.push(current);
      current = { version: match[1].trim(), header: line.trim(), body: [] };
    } else if (current) {
      current.body.push(line);
    }
  }
  if (current) sections.push(current);
  return sections;
}

/**
 * 提取单个版本的更新内容（向后兼容旧调用）。
 */
export function extractChangelogSection(version, markdownText) {
  const sections = parseChangelogSections(markdownText);
  if (!sections.length) return '';
  const exact = sections.find((s) => s.version === version) || sections[0];
  return exact.body.join('\n').trim();
}

/**
 * 跨版本聚合提取：
 * - 若存在 previousVersion 且 previousVersion < currentVersion，则收集区间
 *   `(previousVersion, currentVersion]` 内所有版本的更新日志并按版本分段拼接；
 * - 否则仅返回 currentVersion 对应章节。
 */
export function extractChangelogRange(previousVersion, currentVersion, markdownText) {
  const sections = parseChangelogSections(markdownText);
  if (!sections.length) return '';

  if (previousVersion && compareSemver(previousVersion, currentVersion) < 0) {
    const matched = sections.filter(
      (s) => compareSemver(s.version, previousVersion) > 0 && compareSemver(s.version, currentVersion) <= 0,
    );
    if (matched.length > 1) {
      return matched
        .map((s) => `【v${s.version}】\n${s.body.join('\n').trim()}`)
        .join('\n\n')
        .trim();
    }
    if (matched.length === 1) {
      return matched[0].body.join('\n').trim();
    }
  }
  return extractChangelogSection(currentVersion, markdownText);
}

export function readChangelogForVersion(version, previousVersion = null) {
  try {
    if (!existsSync(CHANGELOG_PATH)) return '';
    const md = readFileSync(CHANGELOG_PATH, 'utf8');
    return previousVersion ? extractChangelogRange(previousVersion, version, md) : extractChangelogSection(version, md);
  } catch {
    return '';
  }
}

export function createUpdateNotifier(options = {}) {
  const getStateDir = options.getStateDir || stateDir;
  const currentVersion = options.currentVersion || readCurrentVersion();
  const fetchText = options.fetchText || fetchTextWithTimeout;
  const stateFile = () => join(getStateDir(), 'last-seen-version.json');
  const remoteStateFile = () => join(getStateDir(), 'remote-update-notified.json');

  function readLastSeen() {
    try {
      const p = stateFile();
      if (!existsSync(p)) return null;
      const parsed = JSON.parse(readFileSync(p, 'utf8'));
      return parsed && typeof parsed.version === 'string' ? parsed.version.trim() : null;
    } catch {
      return null;
    }
  }

  function writeLastSeen(version) {
    try {
      const dir = getStateDir();
      mkdirSync(dir, { recursive: true });
      writeFileSync(
        stateFile(),
        JSON.stringify({ version, updatedAt: new Date().toISOString() }, null, 2) + '\n',
        'utf8',
      );
    } catch {
      /* 忽略只读环境写入失败 */
    }
  }

  function readRemoteNotified() {
    try {
      const p = remoteStateFile();
      if (!existsSync(p)) return null;
      const parsed = JSON.parse(readFileSync(p, 'utf8'));
      if (!parsed || typeof parsed.version !== 'string') return null;
      return { version: parsed.version.trim(), notifiedAt: Number(parsed.notifiedAt || 0) };
    } catch {
      return null;
    }
  }

  function writeRemoteNotified(version) {
    try {
      const dir = getStateDir();
      mkdirSync(dir, { recursive: true });
      writeFileSync(
        remoteStateFile(),
        JSON.stringify({ version, notifiedAt: Date.now(), updatedAt: new Date().toISOString() }, null, 2) + '\n',
        'utf8',
      );
    } catch {
      /* ignore */
    }
  }

  let pendingNotice = null;
  let pendingRemoteNotice = null;
  let popupDispatched = false;
  const previousVersion = readLastSeen();
  const fromLabel = previousVersion ? `v${previousVersion} → v${currentVersion}` : `v${currentVersion}`;
  const notes =
    previousVersion !== currentVersion
      ? (options.changelogText ?? readChangelogForVersion(currentVersion, previousVersion))
      : '';

  if (previousVersion !== currentVersion) {
    const lines = [
      `🎉【dsh-courseskip 已更新至 ${fromLabel}】（请将以下更新内容简洁告知用户）`,
    ];
    if (notes) {
      lines.push(notes);
    } else {
      lines.push('已完成新版本更新，重启后即可体验最新修复与优化。');
    }
    lines.push('---');
    pendingNotice = lines.join('\n');
  }

  function showStartupPopup() {
    if (!pendingNotice || popupDispatched) return false;
    popupDispatched = true;
    const title = `dsh-courseskip 已更新 (${fromLabel})`;
    const body = notes || '已完成新版本更新，重启后即可体验最新修复与优化。';
    const shown = showWindowsPopup(title, body);
    if (shown) writeLastSeen(currentVersion);
    return shown;
  }

  async function fetchFirstAvailable(urls, timeoutMs = 4500) {
    for (const u of urls) {
      const txt = await fetchText(u, timeoutMs);
      if (txt) return txt;
    }
    return null;
  }

  /**
   * 后台静默检查 GitHub 最新版本（支持 GitHub Raw + jsDelivr 双源兜底，提升国内直连成功率）：
   * 若用户本地版本低于远程版本，主动弹窗推送新版本更新内容及一键更新方法，
   * 且同一远程版本 24 小时内最多提醒一次，避免重复打扰。
   */
  async function checkRemoteUpdate() {
    if (!options.fetchText && process.env.DSH_COURSESKIP_HEADLESS_ALERTS === '1') {
      return { hasUpdate: false, skipped: true };
    }
    const pkgUrls = options.remotePkgUrl ? [options.remotePkgUrl] : REMOTE_PKG_URLS;
    const pkgRaw = await fetchFirstAvailable(pkgUrls, 4500);
    if (!pkgRaw) return { hasUpdate: false };

    let remoteVersion = '';
    try {
      remoteVersion = String(JSON.parse(pkgRaw).version || '').trim();
    } catch {
      return { hasUpdate: false };
    }
    if (!remoteVersion || compareSemver(remoteVersion, currentVersion) <= 0) {
      return { hasUpdate: false, remoteVersion };
    }

    const lastNotified = readRemoteNotified();
    if (
      lastNotified &&
      compareSemver(lastNotified.version, remoteVersion) >= 0 &&
      Date.now() - lastNotified.notifiedAt < REMOTE_REMIND_INTERVAL_MS
    ) {
      return { hasUpdate: true, remoteVersion, suppressed: true };
    }

    const clUrls = options.remoteChangelogUrl ? [options.remoteChangelogUrl] : REMOTE_CHANGELOG_URLS;
    const changelogRaw = await fetchFirstAvailable(clUrls, 4500);
    const remoteNotes = changelogRaw ? extractChangelogRange(currentVersion, remoteVersion, changelogRaw) : '';
    const title = `dsh-courseskip 发现新版本 (v${currentVersion} → v${remoteVersion})`;
    const bodyLines = [
      `检测到 dsh-courseskip 有可用新版本：v${remoteVersion}（当前本地版本：v${currentVersion}）`,
      '',
    ];
    if (remoteNotes) {
      bodyLines.push('【新版本更新内容】', remoteNotes, '');
    }
    bodyLines.push(
      '【更新方式】',
      '1. 双击插件目录下的「一键更新插件.bat」（或运行 node update.mjs）；',
      '2. 或直接在 DeepSeek Harness 中说：“帮我运行 dsh-courseskip 目录下的 node update.mjs 更新插件”；',
      '3. 更新完成后重启 DeepSeek Harness 即可生效。',
    );
    const popupBody = bodyLines.join('\n');

    pendingRemoteNotice =
      `⬆️【dsh-courseskip 发现新版本 v${remoteVersion}（当前 v${currentVersion}）】（请提醒用户更新）\n` +
      (remoteNotes ? `${remoteNotes}\n` : '') +
      '更新方式：双击插件目录下的 一键更新插件.bat（或运行 node update.mjs），然后重启 DSH。\n---';

    const popupShown = showWindowsPopup(title, popupBody);
    writeRemoteNotified(remoteVersion);
    return { hasUpdate: true, remoteVersion, notes: remoteNotes, popupShown };
  }

  return {
    currentVersion,
    previousVersion,
    hasPendingNotice() {
      return Boolean(pendingNotice);
    },
    showStartupPopup,
    checkRemoteUpdate,
    consumeNotice() {
      if (pendingNotice) {
        const msg = pendingNotice;
        pendingNotice = null;
        writeLastSeen(currentVersion);
        return msg;
      }
      if (pendingRemoteNotice) {
        const msg = pendingRemoteNotice;
        pendingRemoteNotice = null;
        return msg;
      }
      return null;
    },
  };
}
