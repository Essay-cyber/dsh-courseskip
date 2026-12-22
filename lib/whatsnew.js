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
  const stateFile = () => join(getStateDir(), 'last-seen-version.json');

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

  let pendingNotice = null;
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
    if (process.env.DSH_COURSESKIP_HEADLESS_ALERTS === '1' || process.platform !== 'win32') return false;
    popupDispatched = true;
    try {
      const py = resolvePythonBin();
      const title = `dsh-courseskip 已更新 (${fromLabel})`;
      let body = notes || '已完成新版本更新，重启后即可体验最新修复与优化。';
      if (body.length > 3200) {
        body = body.slice(0, 3200) + '\n\n...（完整历史更新记录请查看插件目录下的 CHANGELOG.md）';
      }
      const pyCode = [
        'import ctypes, sys',
        'flags = 0x00000000 | 0x00000040 | 0x00040000 | 0x00010000',
        'ctypes.windll.user32.MessageBoxW(0, sys.argv[2], sys.argv[1], flags)',
      ].join('; ');
      const child = spawn(py, ['-c', pyCode, title, body], {
        detached: true,
        stdio: 'ignore',
        windowsHide: true,
      });
      child.unref();
      writeLastSeen(currentVersion);
      return true;
    } catch {
      return false;
    }
  }

  return {
    currentVersion,
    previousVersion,
    hasPendingNotice() {
      return Boolean(pendingNotice);
    },
    showStartupPopup,
    consumeNotice() {
      if (!pendingNotice) return null;
      const msg = pendingNotice;
      pendingNotice = null;
      writeLastSeen(currentVersion);
      return msg;
    },
  };
}
