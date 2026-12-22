#!/usr/bin/env node
/**
 * dsh-courseskip 作者一键发版脚本：
 * 自动升级 package.json 版本号 -> 写入 CHANGELOG.md（触发所有用户更新后收到推送）
 * -> 运行自测 -> git commit -> 打 vX.Y.Z 标签 -> 推送到 GitHub。
 *
 * 用法：
 *   交互模式（双击 一键发版并推送GitHub.bat 或直接运行）：
 *     node release.mjs
 *   命令行一键模式：
 *     node release.mjs patch "修复桌面端切集问题"
 *     node release.mjs minor "新增某某功能"
 *     node release.mjs 1.2.0 "自定义版本说明"
 */
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import readline from 'node:readline/promises';
import { stdin as input, stdout as output } from 'node:process';
import { fileURLToPath } from 'node:url';

const PLUGIN_DIR = resolve(dirname(fileURLToPath(import.meta.url)));
const PKG_PATH = join(PLUGIN_DIR, 'package.json');
const CHANGELOG_PATH = join(PLUGIN_DIR, 'CHANGELOG.md');

function parseSemver(ver) {
  const m = String(ver || '').trim().match(/^(\d+)\.(\d+)\.(\d+)$/);
  if (!m) return null;
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}

function bumpSemver(current, modeOrVer) {
  const cur = parseSemver(current);
  if (!cur) throw new Error(`当前 package.json 版本号格式无效: ${current}`);
  const [maj, min, pat] = cur;
  const key = String(modeOrVer || '').trim().toLowerCase();
  if (key === '1' || key === 'patch' || key === '') return `${maj}.${min}.${pat + 1}`;
  if (key === '2' || key === 'minor') return `${maj}.${min + 1}.0`;
  if (key === '3' || key === 'major') return `${maj + 1}.0.0`;
  const custom = key.replace(/^v/i, '');
  if (!parseSemver(custom)) {
    throw new Error(`无效的版本号或升级类型: "${modeOrVer}"（请输入 patch / minor / major 或 X.Y.Z）`);
  }
  return custom;
}

function todayStr() {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
}

function runCmd(cmd, args, opts = {}) {
  return execFileSync(cmd, args, {
    cwd: PLUGIN_DIR,
    encoding: 'utf8',
    stdio: opts.inherit ? 'inherit' : ['ignore', 'pipe', 'pipe'],
  });
}

function insertChangelog(newVersion, notesLines) {
  const date = todayStr();
  const bullets = notesLines
    .map((l) => l.trim())
    .filter(Boolean)
    .map((l) => (l.startsWith('-') || l.startsWith('*') ? l : `- ${l}`));
  const section = `## [${newVersion}] - ${date}\n\n${bullets.join('\n')}\n`;

  if (!existsSync(CHANGELOG_PATH)) {
    writeFileSync(
      CHANGELOG_PATH,
      `# 更新日志（Changelog）\n\n本文件记录 \`dsh-courseskip\` 每个版本的更新内容。用户更新插件后，首次使用时会自动推送对应版本的更新摘要。\n\n${section}`,
      'utf8',
    );
    return;
  }

  const raw = readFileSync(CHANGELOG_PATH, 'utf8');
  const idx = raw.search(/^##\s+/m);
  if (idx >= 0) {
    const updated = raw.slice(0, idx) + section + '\n' + raw.slice(idx);
    writeFileSync(CHANGELOG_PATH, updated, 'utf8');
  } else {
    writeFileSync(CHANGELOG_PATH, raw.trimEnd() + '\n\n' + section, 'utf8');
  }
}

async function promptRelease(currentVersion) {
  const rl = readline.createInterface({ input, output });
  try {
    const pVer = bumpSemver(currentVersion, 'patch');
    const mVer = bumpSemver(currentVersion, 'minor');
    const MVer = bumpSemver(currentVersion, 'major');

    console.log('==============================================');
    console.log('     dsh-courseskip 一键发版并推送 GitHub');
    console.log('==============================================');
    console.log(`当前版本：v${currentVersion}`);
    console.log(`  [1] patch  → v${pVer}（修 Bug / 小优化，默认）`);
    console.log(`  [2] minor  → v${mVer}（新增功能）`);
    console.log(`  [3] major  → v${MVer}（重大更新）`);
    console.log('  或直接输入具体版本号（例如 1.0.5）\n');

    const choice = await rl.question('请选择升级类型 [默认 1]: ');
    const nextVersion = bumpSemver(currentVersion, choice);

    console.log(`\n即将发布：v${currentVersion} → v${nextVersion}`);
    console.log('请输入本次更新内容（支持多行，将自动写入 CHANGELOG.md 并推送给所有更新插件的用户；直接回车结束输入）：');
    const notes = [];
    while (true) {
      const line = await rl.question(`  更新条目 ${notes.length + 1}（留空结束）> `);
      if (!line.trim()) break;
      notes.push(line.trim());
    }

    if (!notes.length) {
      notes.push(`发布 v${nextVersion} 常规维护与稳定性优化。`);
    }
    return { nextVersion, notes };
  } finally {
    rl.close();
  }
}

async function main() {
  const pkg = JSON.parse(readFileSync(PKG_PATH, 'utf8'));
  const currentVersion = String(pkg.version || '1.0.0').trim();

  let nextVersion;
  let notes;

  if (process.argv.length >= 3) {
    nextVersion = bumpSemver(currentVersion, process.argv[2]);
    const cliNotes = process.argv.slice(3).join(' ').trim();
    notes = cliNotes ? cliNotes.split(/\s*;\s*|\r?\n/).filter(Boolean) : [`发布 v${nextVersion} 更新。`];
  } else {
    ({ nextVersion, notes } = await promptRelease(currentVersion));
  }

  if (nextVersion === currentVersion) {
    console.error(`[错误] 新版本号与当前版本号相同（v${currentVersion}），已取消。`);
    process.exit(1);
  }

  // 1. 更新 package.json
  pkg.version = nextVersion;
  writeFileSync(PKG_PATH, JSON.stringify(pkg, null, 2) + '\n', 'utf8');
  console.log(`\n[1/4] 已更新 package.json 版本号：v${currentVersion} → v${nextVersion}`);

  // 2. 更新 CHANGELOG.md
  insertChangelog(nextVersion, notes);
  console.log('[2/4] 已将本次更新内容写入 CHANGELOG.md（所有用户更新后将自动收到推送）');

  // 3. 运行 Node 自测兜底
  console.log('[3/4] 正在运行插件自测...');
  try {
    runCmd(process.execPath, ['--test', 'test/host.test.mjs'], { inherit: true });
  } catch {
    console.error('\n[已中止] 单元测试未通过，已停止推送！请修复后再重新发版。');
    process.exit(1);
  }

  // 4. 提交、打标签并推送到 GitHub
  const tagName = `v${nextVersion}`;
  console.log(`\n[4/4] 正在提交、打标签 ${tagName} 并推送到 GitHub...`);
  runCmd('git', ['add', '-A'], { inherit: true });
  runCmd('git', ['commit', '-m', `release: ${tagName}`], { inherit: true });
  runCmd('git', ['tag', '-f', tagName], { inherit: true });
  runCmd('git', ['push', 'origin', 'main'], { inherit: true });
  runCmd('git', ['push', 'origin', tagName, '--force'], { inherit: true });

  console.log('\n==============================================');
  console.log(`🎉 发版成功！${tagName} 已同步推送到 GitHub！`);
  console.log(`仓库地址：https://github.com/Essay-cyber/dsh-courseskip/releases/tag/${tagName}`);
  console.log('==============================================');
}

main().catch((err) => {
  console.error('[发版失败]', err?.message || err);
  process.exit(1);
});
