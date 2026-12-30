/**
 * dsh-courseskip 宿主端集成与单元测试（Node.js built-in test runner）。
 */
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import { apply, name as pluginName } from '../index.js';
import { admitImageAttachment } from '../lib/attachments.js';
import { createUpdateNotifier } from '../lib/whatsnew.js';

// 测试期间禁止弹出真实系统消息框与悬浮窗
process.env.DSH_COURSESKIP_HEADLESS_ALERTS = '1';
process.env.DSH_COURSESKIP_NO_OVERLAY = '1';

test('包清单的 DSH 兼容声明一致并覆盖当前 0.4 系列', () => {
  const manifest = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));
  // 版本号由发版流程递增，测试只校验格式，不能写死某个版本。
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/);
  assert.equal(manifest.engines.node, '>=20.0.0');
  assert.equal(manifest.engines.dsh, '>=0.2.1-rc.2 <0.5.0');
  assert.equal(manifest.dsh.compatibility.dsh, manifest.engines.dsh);
  assert.equal(manifest.dsh.compatibility.node, '>=20');
});

function createMockCtx(mockAttachments) {
  const registered = new Map();
  const disposeCallbacks = [];
  return {
    registered,
    tools: {
      register(tool) {
        registered.set(tool.name, tool);
      },
    },
    get(key) {
      if (key === 'attachments') return mockAttachments;
      return undefined;
    },
    on(event, fn) {
      if (event === 'dispose') disposeCallbacks.push(fn);
    },
    async dispose() {
      for (const fn of disposeCallbacks) await fn();
    },
  };
}

test('插件元数据与 12 个工具完整注册', async () => {
  assert.equal(pluginName, 'dsh-courseskip');
  const ctx = createMockCtx(undefined);
  apply(ctx, { checkMode: true, postVideoDelaySec: 1.5 });

  const expected = [
    'courseskip_list_targets',
    'courseskip_start',
    'courseskip_status',
    'courseskip_wait_event',
    'courseskip_capture_frame',
    'courseskip_set_duration',
    'courseskip_answer_quiz',
    'courseskip_answer_paper',
    'courseskip_enter_quiz',
    'courseskip_control',
    'courseskip_doctor',
    'courseskip_alert',
  ];
  for (const toolName of expected) {
    assert.ok(ctx.registered.has(toolName), `缺少工具: ${toolName}`);
  }
  await ctx.dispose();
});

test('图像附件注入严格透传宿主 ref（防止 ATTACHMENT_CORRUPT）', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-cs-att-'));
  const imgPath = join(dir, 'sample.png');
  writeFileSync(imgPath, Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]));

  try {
    // 模拟宿主有损重编码为 webp 并修改尺寸，同时夹带 undefined 与非有限数值字段
    const mockCtx = createMockCtx({
      async saveImages(items) {
        assert.equal(items.length, 1);
        assert.equal(items[0].mediaType, 'image/png');
        return [
          {
            attachmentId: 'sha256:abc123',
            mediaType: 'image/webp',
            bytes: 4321,
            width: 800,
            height: 600,
            optionalMeta: undefined,
            badNum: Number.NaN,
            negZero: -0,
          },
        ];
      },
    });
    const admitted = await admitImageAttachment(mockCtx, imgPath, 'quiz.png');
    assert.ok(admitted.image);
    assert.equal(admitted.image.attachmentId, 'sha256:abc123');
    assert.equal(admitted.image.mediaType, 'image/webp');
    assert.equal(admitted.image.bytes, 4321);
    assert.equal(admitted.image.width, 800);
    assert.equal(admitted.image.height, 600);
    assert.equal(Object.hasOwn(admitted.image, 'optionalMeta'), false);
    assert.equal(Object.hasOwn(admitted.image, 'badNum'), false);
    assert.equal(Object.hasOwn(admitted.image, 'negZero'), false);

    // 扩展名为 .png 但文件头实际为 JPEG 魔数时，按真实格式上报 image/jpeg
    const fakePngPath = join(dir, 'actually-jpeg.png');
    writeFileSync(
      fakePngPath,
      Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46, 0x00, 0x01]),
    );
    const jpegCtx = createMockCtx({
      async saveImages(items) {
        assert.equal(items[0].mediaType, 'image/jpeg');
        return [
          {
            attachmentId: 'sha256:def456',
            mediaType: 'image/jpeg',
            bytes: 12,
            width: 1,
            height: 1,
          },
        ];
      },
    });
    const jpegAdmitted = await admitImageAttachment(jpegCtx, fakePngPath, 'actually-jpeg.png');
    assert.ok(jpegAdmitted.image);
    assert.equal(jpegAdmitted.image.mediaType, 'image/jpeg');

    // 未挂载 attachments 时降级为文本提示
    const fallbackCtx = createMockCtx(undefined);
    const degraded = await admitImageAttachment(fallbackCtx, imgPath, 'quiz.png');
    assert.equal(degraded.image, undefined);
    assert.match(degraded.note, /sample\.png/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('Node <-> Python 守护进程端到端通信：状态、目标列表、控制与提醒', async () => {
  const stateDir = mkdtempSync(join(tmpdir(), 'dsh-cs-state-'));
  process.env.DSH_COURSESKIP_STATE = stateDir;
  const ctx = createMockCtx(undefined);
  apply(ctx, { checkMode: true, postVideoDelaySec: 1.5 });

  try {
    const statusTool = ctx.registered.get('courseskip_status');
    const stRes = await statusTool.execute({}, {});
    assert.equal(stRes.ok, true);
    assert.equal(stRes.status.state, 'IDLE');
    assert.equal(stRes.status.check_mode, true);

    const ctrlTool = ctx.registered.get('courseskip_control');
    const toggleRes = await ctrlTool.execute({ action: 'set_check_mode', value: false }, {});
    assert.equal(toggleRes.ok, true);
    assert.equal(toggleRes.status.check_mode, false);

    const delayRes = await ctrlTool.execute({ action: 'set_delay', delay_sec: 2.0 }, {});
    assert.equal(delayRes.ok, true);
    assert.equal(delayRes.status.post_video_delay_sec, 2.0);

    const alertTool = ctx.registered.get('courseskip_alert');
    const alertRes = await alertTool.execute({ kind: 'completed', title: '测试完成', message: '全部刷完' }, {});
    assert.equal(alertRes.ok, true);

    const targetsTool = ctx.registered.get('courseskip_list_targets');
    const tRes = await targetsTool.execute({}, {});
    assert.equal(tRes.ok, true);
    assert.ok(Array.isArray(tRes.desktop_targets));
    assert.ok(Array.isArray(tRes.web_targets));

    const doctorTool = ctx.registered.get('courseskip_doctor');
    const docRes = await doctorTool.execute({}, {});
    assert.equal(docRes.ok, true);
    assert.match(docRes.report, /dsh-courseskip 诊断信息/);
    assert.match(docRes.report, /issues\/new/);
  } finally {
    await ctx.dispose();
    rmSync(stateDir, { recursive: true, force: true });
  }
});

test('版本升级与跨多版本聚合推送更新内容，且每个版本只推送一次', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-cs-whatsnew-'));
  process.env.DSH_COURSESKIP_STATE = dir;
  try {
    // 模拟用户从 1.0.0 一次性跨越多个版本升级到 1.1.0（中间包含 1.0.1 与 1.1.0）
    writeFileSync(join(dir, 'last-seen-version.json'), JSON.stringify({ version: '1.0.0' }), 'utf8');

    const notifier = createUpdateNotifier({ getStateDir: () => dir, currentVersion: '1.1.0' });
    assert.equal(notifier.hasPendingNotice(), true);
    const first = notifier.consumeNotice();
    assert.ok(first && first.includes('v1.0.0 → v1.1.0'));
    assert.ok(first.includes('【v1.1.0】'), '应包含 v1.1.0 更新节');
    assert.ok(first.includes('【v1.0.1】'), '应包含中间跨越的 v1.0.1 更新节');
    assert.ok(!first.includes('【v1.0.0】'), '不应重复包含旧版本 v1.0.0');
    // 第二次消费应为 null（绝不重复打扰）
    assert.equal(notifier.consumeNotice(), null);

    // 模拟再次重启插件（同版本 1.1.0）：不再推送
    const notifier2 = createUpdateNotifier({ getStateDir: () => dir, currentVersion: '1.1.0' });
    assert.equal(notifier2.hasPendingNotice(), false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('本地版本低于远程版本时自动推送更新提醒与跨版本更新内容，24小时内不重复', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-cs-remote-upd-'));
  try {
    writeFileSync(join(dir, 'last-seen-version.json'), JSON.stringify({ version: '1.1.2' }), 'utf8');
    const mockChangelog = [
      '# 更新日志',
      '## [1.1.5] - 2026-12-25',
      '- 新增 U 校园适配与低版本更新推送',
      '## [1.1.4] - 2026-12-23',
      '- 强制网页静音切断',
      '## [1.1.2] - 2026-12-22',
      '- 旧版本内容',
    ].join('\n');

    let remoteVer = '1.1.5';
    const mockFetch = async (url) => {
      if (url.endsWith('package.json')) return JSON.stringify({ version: remoteVer });
      return mockChangelog;
    };

    const notifier = createUpdateNotifier({
      getStateDir: () => dir,
      currentVersion: '1.1.2',
      fetchText: mockFetch,
    });
    const res1 = await notifier.checkRemoteUpdate();
    assert.equal(res1.hasUpdate, true);
    assert.equal(res1.remoteVersion, '1.1.5');
    assert.ok(res1.notes.includes('【v1.1.5】'));
    assert.ok(res1.notes.includes('【v1.1.4】'));
    assert.ok(!res1.notes.includes('旧版本内容'));

    const notice = notifier.consumeNotice();
    assert.ok(notice && notice.includes('发现新版本 v1.1.5'));

    // 同一远程版本 24 小时内再次检查：静默抑制不重复打扰
    const res2 = await notifier.checkRemoteUpdate();
    assert.equal(res2.hasUpdate, true);
    assert.equal(res2.suppressed, true);

    // 远程发布更高版本 1.1.6：立刻再次推送
    remoteVer = '1.1.6';
    const res3 = await notifier.checkRemoteUpdate();
    assert.equal(res3.hasUpdate, true);
    assert.equal(res3.remoteVersion, '1.1.6');
    assert.notEqual(res3.suppressed, true);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
