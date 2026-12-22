/**
 * 版本更新检测与更新日志推送模块。
 *
 * 原理：
 * - 读取本插件 package.json 中的当前版本号；
 * - 对比用户本地状态文件 `~/.dsh/dsh-courseskip/last-seen-version.json`；
 * - 若检测到版本号变化，自动从 `CHANGELOG.md` 提取对应版本的更新内容，
 *   并在用户首次调用工具时推送一次（随后写入新版本号，确保每个版本只提醒一次）。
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

/**
 * 从 CHANGELOG.md 中提取指定版本的更新内容；若未找到精确匹配则回退到最新一节。
 */
export function extractChangelogSection(version, markdownText) {
  const text = String(markdownText || '');
  if (!text.trim()) return '';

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
  if (!sections.length) return '';

  const exact = sections.find((s) => s.version === version) || sections[0];
  return exact.body.join('\n').trim();
}

export function readChangelogForVersion(version) {
  try {
    if (!existsSync(CHANGELOG_PATH)) return '';
    return extractChangelogSection(version, readFileSync(CHANGELOG_PATH, 'utf8'));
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
  const notes = previousVersion !== currentVersion ? (options.changelogText ?? readChangelogForVersion(currentVersion)) : '';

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
      const body = (notes || '已完成新版本更新，重启后即可体验最新修复与优化。').slice(0, 1600);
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
      // 主动弹窗已送达，立即记录版本号避免下次重启重复弹窗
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
