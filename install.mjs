#!/usr/bin/env node
/**
 * dsh-courseskip 一键安装 / 卸载脚本（面向 DeepSeek Harness desktop profile）。
 *
 * 用法：
 *   node install.mjs install     # 安装并链接到 ~/.dsh/profiles/desktop
 *   node install.mjs uninstall   # 从 ~/.dsh/profiles/desktop 卸载
 */
import { copyFileSync, existsSync, lstatSync, mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const PLUGIN_DIR = resolve(dirname(fileURLToPath(import.meta.url)));
const PKG_NAME = 'dsh-courseskip';
const PROFILE_DIR = process.env.DSH_PROFILE_DIR || join(homedir(), '.dsh', 'profiles', 'desktop');
const PROFILE_PKG = join(PROFILE_DIR, 'package.json');
const NODE_MODULES_LINK = join(PROFILE_DIR, 'node_modules', PKG_NAME);

function toPosix(p) {
  return p.replace(/\\/g, '/');
}

function readProfilePkg() {
  if (!existsSync(PROFILE_PKG)) {
    throw new Error(`未找到 DeepSeek Harness profile 配置文件：${PROFILE_PKG}`);
  }
  return JSON.parse(readFileSync(PROFILE_PKG, 'utf8'));
}

function backupProfilePkg() {
  const bak = `${PROFILE_PKG}.bak-courseskip-${Date.now()}`;
  copyFileSync(PROFILE_PKG, bak);
  return bak;
}

function removeLinkIfExists(targetPath) {
  try {
    lstatSync(targetPath);
    rmSync(targetPath, { recursive: true, force: true });
  } catch {
    /* 不存在则跳过 */
  }
}

function install() {
  const pkg = readProfilePkg();
  const bak = backupProfilePkg();

  pkg.dependencies = pkg.dependencies || {};
  pkg.dependencies[PKG_NAME] = `link:${toPosix(PLUGIN_DIR)}`;

  pkg.dsh = pkg.dsh || {};
  pkg.dsh.profile = pkg.dsh.profile || {};
  pkg.dsh.profile.bundles = Array.isArray(pkg.dsh.profile.bundles) ? pkg.dsh.profile.bundles : [];
  if (!pkg.dsh.profile.bundles.includes(PKG_NAME)) {
    pkg.dsh.profile.bundles.push(PKG_NAME);
  }

  writeFileSync(PROFILE_PKG, JSON.stringify(pkg, null, 2) + '\n', 'utf8');

  removeLinkIfExists(NODE_MODULES_LINK);
  mkdirSync(dirname(NODE_MODULES_LINK), { recursive: true });
  symlinkSync(PLUGIN_DIR, NODE_MODULES_LINK, process.platform === 'win32' ? 'junction' : 'dir');

  console.log(`[dsh-courseskip] 安装成功！`);
  console.log(`  - 已备份原配置：${bak}`);
  console.log(`  - 已链接目录：${NODE_MODULES_LINK} -> ${PLUGIN_DIR}`);
  console.log(`  - 请重启 DeepSeek Harness 即可在对话中直接使用 courseskip_* 工具。`);
}

function uninstall() {
  const pkg = readProfilePkg();
  const bak = backupProfilePkg();

  if (pkg.dependencies && PKG_NAME in pkg.dependencies) {
    delete pkg.dependencies[PKG_NAME];
  }
  if (pkg.dsh?.profile?.bundles && Array.isArray(pkg.dsh.profile.bundles)) {
    pkg.dsh.profile.bundles = pkg.dsh.profile.bundles.filter((b) => b !== PKG_NAME);
  }

  writeFileSync(PROFILE_PKG, JSON.stringify(pkg, null, 2) + '\n', 'utf8');
  removeLinkIfExists(NODE_MODULES_LINK);

  console.log(`[dsh-courseskip] 卸载完成！`);
  console.log(`  - 已备份原配置：${bak}`);
  console.log(`  - 已移除链接：${NODE_MODULES_LINK}`);
}

const cmd = (process.argv[2] || 'install').toLowerCase();
if (cmd === 'install') {
  install();
} else if (cmd === 'uninstall') {
  uninstall();
} else {
  console.error(`未知命令: ${cmd}，请使用 install 或 uninstall`);
  process.exit(1);
}
