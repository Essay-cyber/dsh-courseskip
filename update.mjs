#!/usr/bin/env node
/**
 * dsh-courseskip 一键更新脚本。
 *
 * 功能：
 * 1. 检查本地 Git 工作区是否干净（避免覆盖用户本地修改）；
 * 2. 从远程 GitHub 仓库拉取最新代码（git pull --ff-only）；
 * 3. 自动校验并补齐 ~/.dsh/profiles/desktop 的插件链接；
 * 4. 对比更新前后版本号，打印最新 CHANGELOG 更新内容并提示重启 DSH。
 */
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { readChangelogForVersion, readCurrentVersion } from './lib/whatsnew.js';

const PLUGIN_DIR = resolve(dirname(fileURLToPath(import.meta.url)));
const PROFILE_LINK = join(process.env.DSH_PROFILE_DIR || join(homedir(), '.dsh', 'profiles', 'desktop'), 'node_modules', 'dsh-courseskip');

function runGit(args, options = {}) {
  return execFileSync('git', args, {
    cwd: PLUGIN_DIR,
    encoding: 'utf8',
    stdio: options.inherit ? 'inherit' : ['ignore', 'pipe', 'pipe'],
  });
}

function main() {
  console.log('==============================================');
  console.log('       dsh-courseskip 一键更新工具');
  console.log('==============================================');

  if (!existsSync(join(PLUGIN_DIR, '.git'))) {
    console.error('[错误] 当前目录不是 Git 仓库，无法自动拉取更新。');
    console.error('请通过以下方式重新克隆安装：');
    console.error('  git clone https://github.com/Essay-cyber/dsh-courseskip.git');
    console.error('  cd dsh-courseskip && node install.mjs install');
    process.exit(1);
  }

  const beforeVersion = readCurrentVersion();
  const beforeCommit = runGit(['rev-parse', '--short', 'HEAD']).trim();
  console.log(`当前版本：v${beforeVersion} (${beforeCommit})`);

  // 检查本地未提交修改，防止误覆盖
  const dirty = runGit(['status', '--porcelain']).trim();
  if (dirty) {
    console.error('\n[已中止] 检测到本地存在未提交的修改，为防止覆盖你的代码已暂停自动更新：');
    console.error(dirty);
    console.error('\n请先提交或暂存本地修改（git stash），再重新运行一键更新。');
    process.exit(1);
  }

  console.log('\n正在检查 GitHub 远程更新...');
  try {
    runGit(['fetch', 'origin', 'main', '--tags']);
  } catch (err) {
    console.error('[失败] 连接 GitHub 失败，请检查网络或代理设置。');
    console.error(String(err?.stderr || err?.message || err).trim());
    process.exit(1);
  }

  const remoteCommit = runGit(['rev-parse', '--short', 'origin/main']).trim();
  if (beforeCommit === remoteCommit) {
    console.log(`✅ 已经是最新版本 v${beforeVersion} (${beforeCommit})，无需更新！`);
  } else {
    console.log(`发现新提交：${beforeCommit} → ${remoteCommit}，正在拉取更新...`);
    try {
      runGit(['pull', '--ff-only', 'origin', 'main'], { inherit: true });
    } catch (err) {
      console.error('[失败] 自动合并更新失败（可能本地分支与远程存在分叉）。');
      console.error(String(err?.stderr || err?.message || err).trim());
      process.exit(1);
    }

    const afterVersion = readCurrentVersion();
    const afterCommit = runGit(['rev-parse', '--short', 'HEAD']).trim();
    console.log(`\n🎉 更新成功：v${beforeVersion} (${beforeCommit}) → v${afterVersion} (${afterCommit})`);

    const notes = readChangelogForVersion(afterVersion, beforeVersion);
    if (notes) {
      console.log('\n---------------- 本次更新内容 ----------------');
      console.log(notes);
      console.log('----------------------------------------------');
    }
  }

  // 自动检查 DSH 链接状态
  const dshProfilePkg = join(
    process.env.DSH_PROFILE_DIR || join(homedir(), '.dsh', 'profiles', 'desktop'),
    'package.json',
  );
  if (existsSync(dshProfilePkg) && !existsSync(PROFILE_LINK)) {
    console.log('\n检测到 DeepSeek Harness 链接缺失，正在自动修复链接...');
    execFileSync(process.execPath, [join(PLUGIN_DIR, 'install.mjs'), 'install'], {
      cwd: PLUGIN_DIR,
      stdio: 'inherit',
    });
  } else if (existsSync(PROFILE_LINK)) {
    console.log('✅ DeepSeek Harness 本地插件链接正常。');
  }

  console.log('\n提示：如有更新，请重启 DeepSeek Harness 使新版本生效！');
}

main();
