/**
 * dsh-courseskip — DeepSeek Harness 自主刷课插件宿主入口。
 *
 * 架构说明：
 * - 以标准 Cordis 插件（`export const name / inject / apply`）运行在 DeepSeek Harness 中；
 * - 通过 `lib/bridge.js` 管理本地 Python 自动化与桌面悬浮窗守护进程；
 * - 通过 `ctx.get('attachments').saveImages(...)` 将网页/原生桌面端（含最小化窗口）
 *   捕获的题目画面直接作为 `{ type: 'image', attachment }` 图像块映射给当前会话的 DeepSeek 模型，
 *   无需单独配置或调用外部 DeepSeek API；
 * - 内置“检查模式（Check Mode）”二阶段复核闭环、视频时长记录与清除切集策略、以及弹窗音效提醒。
 */
import { admitImageAttachment } from './lib/attachments.js';
import { CourseSkipBridge } from './lib/bridge.js';
import { createUpdateNotifier } from './lib/whatsnew.js';

export const name = 'dsh-courseskip';
export const inject = ['tools'];

const OBJECT_SCHEMA = { type: 'object', additionalProperties: true };

function params(properties, required = []) {
  return {
    type: 'object',
    properties,
    required,
    additionalProperties: false,
  };
}

function str(description) {
  return { type: 'string', description };
}

function num(description) {
  return { type: 'number', description };
}

function bool(description) {
  return { type: 'boolean', description };
}

function arr(description, items) {
  return { type: 'array', description, items };
}

function textBlocks(lines) {
  return [{ type: 'text', text: lines.filter(Boolean).join('\n') }];
}

function renderWithOptionalImage(lines, value) {
  const blocks = textBlocks(lines);
  if (value && value.image) {
    blocks.push({ type: 'image', attachment: value.image });
  } else if (value && value.imageNote) {
    blocks.push({ type: 'text', text: value.imageNote });
  }
  return blocks;
}

function formatSeconds(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return '未知';
  const total = Math.max(0, Math.round(Number(sec)));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function summarizeStatus(st) {
  if (!st) return ['暂无状态。'];
  const dur = st.duration_tracker || {};
  const lines = [
    `状态=${st.state || 'IDLE'} | 模式=${st.mode || '-'} | 视频=${st.current_video_title || '未识别'} | 剩余=${dur.active ? formatSeconds(dur.remaining_sec) : '-'} | 已看=${st.videos_completed ?? 0} | 已答=${st.quizzes_answered ?? 0}(纠错${st.quizzes_corrected ?? 0}${st.cache_hits ? `/缓存${st.cache_hits}` : ''})${st.speech_skipped_count ? ` | 跳过语音=${st.speech_skipped_count}` : ''}`,
    `选项：检查=${st.check_mode ? '开' : '关'} 延迟=${st.post_video_delay_sec ?? 1.5}s 静音=${st.auto_mute ? '开' : '关'} 免打扰=${st.quiet_mode ? '开' : '关'} 倍速=${st.playback_rate ?? 1}x 纯文本省流=${st.text_first_quiz ? '开' : '关'} 防睡眠=${st.prevent_sleep ? '开' : '关'}${st.retry_with_correct_answer ? ' 试做纠错=开' : ''}`,
  ];
  if (st.latest_version) lines.push(`新版本可用：v${st.latest_version}（当前 v${st.current_version}）`);
  if (st.last_report_path) lines.push(`复盘报告：${st.last_report_path}`);
  if (st.last_error) lines.push(`异常：${st.last_error}`);
  if (st.pending_quiz) {
    lines.push(`待答题：${st.pending_quiz.summary || '请看图作答'}`);
    if (st.pending_quiz.draft_answer) {
      lines.push(`待复核初答：${JSON.stringify(st.pending_quiz.draft_answer)}`);
    }
  }
  return lines;
}

function summarizeTick(st) {
  if (!st) return 'tick';
  const dur = st.duration_tracker || {};
  return `tick | 状态=${st.state || 'IDLE'} | 视频=${st.current_video_title || '-'} | 剩余=${dur.active ? formatSeconds(dur.remaining_sec) : '-'} | 已看=${st.videos_completed ?? 0} | 已答=${st.quizzes_answered ?? 0}`;
}

function buildTools(ctx, bridge) {
  async function attachScreenshotIfPresent(res, label) {
    if (!res || !res.screenshot_path) return res;
    const admitted = await admitImageAttachment(ctx, res.screenshot_path, label);
    if (admitted.image) {
      return { ...res, image: admitted.image };
    }
    return { ...res, imageNote: admitted.note };
  }

  return [
    {
      name: 'courseskip_list_targets',
      description: '列出可绑定的网页标签页（CDP 9222）与桌面窗口（含最小化）。若已有目标网页请直接复用其 target_tab_id，严禁重复打开新网页或重开浏览器。',
      parameters: params({
        cdp_port: num('CDP 端口，默认 9222'),
        keyword: str('标题/URL 过滤关键字'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`获取目标列表失败：${v.error}`]);
          const lines = [];
          const tabs = v.web_targets || [];
          const wins = v.desktop_targets || [];
          lines.push(`【网页端标签页（CDP 端口 ${v.cdp_port}）】共 ${tabs.length} 个：`);
          if (!tabs.length) {
            lines.push('  （未检测到 CDP 浏览器。如需网页端最小化刷课，请以 --remote-debugging-port=9222 启动 Edge/Chrome）');
          } else {
            for (const t of tabs.slice(0, 15)) {
              lines.push(`  - id=${t.id} | ${t.title || '(无标题)'} | ${t.url}`);
            }
          }
          lines.push(`【原生桌面端窗口】共 ${wins.length} 个：`);
          for (const w of wins.slice(0, 20)) {
            const minTag = w.minimized ? '[已最小化]' : '[可见]';
            lines.push(`  - hwnd=${w.hwnd} ${minTag} ${w.title} (${w.width}x${w.height})`);
          }
          return textBlocks(lines);
        },
      },
      presentCall: () => ({ card: 'generic', title: '扫描刷课目标窗口/网页' }),
      timeoutMs: 20000,
      execute: async (args, exec) => {
        try {
          return await bridge.request('/api/targets', args || {}, { signal: exec?.signal, timeoutMs: 15000 });
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_start',
      description:
        '启动自主刷课（支持 web/desktop，最小化可运行，默认弹悬浮窗）。请直接绑定用户已打开的标签页，切勿自行新开浏览器窗口或重复打开课程网页。',
      parameters: params(
        {
          mode: str('"web"（CDP 网页端）或 "desktop"（Win32 桌面端）'),
          target_title: str('目标标题/URL 关键字'),
          target_hwnd: num('桌面端窗口 HWND'),
          target_tab_id: str('网页端 CDP 标签页 ID'),
          cdp_port: num('CDP 端口，默认 9222'),
          check_mode: bool('检查模式（答完复核再提交），默认 true'),
          post_video_delay_sec: num('播完切集延迟秒数，默认 1.5'),
          show_overlay: bool('显示桌面调试悬浮窗，默认 true'),
          enable_alerts: bool('异常/完成弹窗与音效，默认 true'),
          max_videos: num('最多观看视频数，0=不限'),
          next_button_selector: str('网页端自定义下一集 CSS 选择器'),
          next_button_point: arr('桌面端下一集相对坐标 [x, y]', { type: 'number' }),
          next_shortcut: str('桌面端切集快捷键，如 PageDown'),
          initial_duration_sec: num('已知当前视频时长（秒）'),
          skip_speech_tasks: bool('遇到语音输入/口语录音任务时自动跳过并记入日志，默认 true'),
          retry_with_correct_answer: bool('试做提交后自动读取系统正确答案并重做修正（U 校园自动开启）'),
          text_first_quiz: bool('纯文本题目不截屏直传题干省 Token，默认 true'),
          playback_rate: num('网页视频倍速（0.5~2.0，默认 1.0）'),
          prevent_sleep: bool('刷课期间防电脑自动睡眠，默认 true'),
          after_finish_action: str('刷完后动作："none"|"lock"|"sleep"'),
        },
        ['mode'],
      ),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`启动刷课失败：${v.error}`]);
          const lines = [
            '已启动 dsh-courseskip。',
            ...summarizeStatus(v.status),
            '省 Token 提示：后台会自动播完并切集；请调用 courseskip_wait_event(timeout_sec=300) 长等待事件，勿短间隔频繁轮询。',
          ];
          return renderWithOptionalImage(lines, v);
        },
      },
      presentCall: (a) => ({
        card: 'generic',
        title: `启动刷课（${a.mode === 'desktop' ? '桌面端' : '网页端'}）`,
      }),
      timeoutMs: 30000,
      execute: async (args, exec) => {
        try {
          const res = await bridge.request('/api/start', args || {}, { signal: exec?.signal, timeoutMs: 25000 });
          return await attachScreenshotIfPresent(res, 'courseskip-start.jpg');
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_status',
      description: '查看刷课进度、时长计时与最近日志（仅需排查时调用，正常等待请用 courseskip_wait_event）。',
      parameters: params({
        log_limit: num('日志条数，默认 10'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`查询状态失败：${v.error}`]);
          const lines = summarizeStatus(v.status);
          const logs = v.logs || [];
          if (logs.length) {
            lines.push('--- 最近调试日志 ---');
            for (const item of logs) lines.push(`  ${item}`);
          }
          return textBlocks(lines);
        },
      },
      presentCall: () => ({ card: 'generic', title: '查看刷课进度与状态' }),
      timeoutMs: 15000,
      execute: async (args, exec) => {
        try {
          return await bridge.request('/api/status', args || {}, { signal: exec?.signal, timeoutMs: 10000 });
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_wait_event',
      description:
        '阻塞等待刷课事件（quiz_detected / need_duration / exception / completed / tick），遇题自动附带截图。为节省 Token，等待播视频时建议传 timeout_sec=300（最大 600）。',
      parameters: params({
        timeout_sec: num('单次阻塞等待秒数，默认 120，最大 600（推荐 300）'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`监听事件失败：${v.error}`]);
          if (v.event === 'tick') {
            return textBlocks([summarizeTick(v.status)]);
          }
          const lines = [`事件：${v.event}`, ...summarizeStatus(v.status)];
          if (v.event === 'quiz_detected') {
            lines.push(
              v.status?.check_mode
                ? '【检测到习题｜检查模式】请看图先调 courseskip_answer_quiz(stage="draft")，复核后再以 stage="verified" 提交；无法作答设 unanswerable=true。'
                : '【检测到习题】请看图调 courseskip_answer_quiz 提交答案；无法作答设 unanswerable=true。',
            );
            if (v.quiz_context) {
              const limit = v.image ? 600 : 1400;
              lines.push(`题目文本与选项：${JSON.stringify(v.quiz_context).slice(0, limit)}`);
            }
          } else if (v.event === 'need_duration') {
            lines.push('【需确认时长】请从下图读出视频时长（秒）并调 courseskip_set_duration。');
          } else if (v.event === 'completed') {
            lines.push('【刷课完成】已弹窗响铃提醒，可向用户汇报。');
          } else if (v.event === 'exception') {
            lines.push(`【异常暂停】${v.message || '需人工介入'}（已弹窗提醒）。`);
          }
          return renderWithOptionalImage(lines, v);
        },
      },
      presentCall: () => ({ card: 'generic', title: '监听刷课进度与习题事件' }),
      timeoutMs: 630000,
      execute: async (args, exec) => {
        try {
          const timeoutSec = Math.max(2, Math.min(600, Number(args?.timeout_sec ?? 120)));
          const res = await bridge.request(
            '/api/wait_event',
            { timeout_sec: timeoutSec },
            { signal: exec?.signal, timeoutMs: (timeoutSec + 20) * 1000 },
          );
          return await attachScreenshotIfPresent(res, `courseskip-${res.event || 'frame'}.jpg`);
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_capture_frame',
      description: '立即截取课程画面（支持最小化后台捕获），仅在排查异常或手动看题时调用。',
      parameters: params({
        reason: str('截屏用途说明'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`捕获画面失败：${v.error}`]);
          const lines = [`已截屏（${v.mode} ${v.width || '?'}x${v.height || '?'}）`];
          if (v.quiz_context) {
            lines.push(`辅助文本：${JSON.stringify(v.quiz_context).slice(0, 600)}`);
          }
          return renderWithOptionalImage(lines, v);
        },
      },
      presentCall: (a) => ({ card: 'generic', title: `捕获课程画面${a.reason ? `（${a.reason}）` : ''}` }),
      timeoutMs: 25000,
      execute: async (args, exec) => {
        try {
          const res = await bridge.request('/api/capture', args || {}, { signal: exec?.signal, timeoutMs: 20000 });
          return await attachScreenshotIfPresent(res, 'courseskip-capture.jpg');
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_set_duration',
      description: '手动写入当前视频时长（秒）并启动倒计时。',
      parameters: params(
        {
          duration_sec: num('视频时长（秒），> 0'),
          video_title: str('视频标题'),
        },
        ['duration_sec'],
      ),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`设置视频时长失败：${v.error}`]);
          return textBlocks([
            `已记录视频时长：${formatSeconds(v.duration_sec)}，计时器已启动（结束后延迟 ${v.status?.post_video_delay_sec ?? 1.5} 秒清除记录并切下一集）。`,
            ...summarizeStatus(v.status),
          ]);
        },
      },
      presentCall: (a) => ({ card: 'generic', title: `记录视频时长 ${formatSeconds(a.duration_sec)}` }),
      timeoutMs: 15000,
      execute: async (args, exec) => {
        try {
          return await bridge.request('/api/set_duration', args || {}, { signal: exec?.signal, timeoutMs: 10000 });
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_answer_quiz',
      description:
        '提交题目解答。检查模式开启时先传 stage="draft" 暂存初答，二次复核无误/纠错后再传 stage="verified" 正式提交；无法回答设 unanswerable=true 弹窗呼叫用户。',
      parameters: params({
        stage: str('"draft"（初答）或 "verified"（复核后提交）'),
        selected_options: arr('选项标签或文本，如 ["A"]', { type: 'string' }),
        text_answer: str('填空/简答文本（多空用 || 分隔）'),
        click_points: arr('桌面端选项坐标 [[x,y], ...]', {
          type: 'array',
          items: { type: 'number' },
        }),
        submit_point: arr('桌面端提交按钮坐标 [x, y]', { type: 'number' }),
        reasoning: str('简明思路'),
        self_check_notes: str('复核结论'),
        corrected: bool('是否修正了初答'),
        unanswerable: bool('无法回答时设为 true'),
        unanswerable_reason: str('无法回答原因'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`答题失败：${v.error}`]);
          if (v.needs_check) {
            return textBlocks([
              `【检查模式待复核】初答=${JSON.stringify(v.draft_answer)}`,
              '请结合上方原题目图复查否定词、计算与多选漏选，确认后以 stage="verified" 提交（如有改动设 corrected=true）。',
            ]);
          }
          if (v.needs_retry_from_screenshot) {
            return renderWithOptionalImage(
              [
                '【试做纠错｜请照抄系统正确答案】已点击“重做”，请直接读取下方截图中系统给出的正确答案，再次调用 courseskip_answer_quiz(stage="verified", ...) 提交。',
              ],
              v,
            );
          }
          if (v.unanswerable) {
            return textBlocks([`【已呼叫用户】无法作答：${v.reason || '未知'}，已弹窗提醒并暂停。`]);
          }
          return textBlocks([
            `已提交答案：${JSON.stringify(v.submitted_options || [])}${v.corrected ? '（已纠错）' : ''}`,
            ...summarizeStatus(v.status),
          ]);
        },
      },
      presentCall: (a) => ({
        card: 'generic',
        title: a.unanswerable
          ? '无法答题：呼叫用户介入'
          : a.stage === 'verified'
            ? '复核通过并提交答案'
            : '提交题目解答',
      }),
      timeoutMs: 30000,
      execute: async (args, exec) => {
        try {
          const res = await bridge.request('/api/answer_quiz', args || {}, { signal: exec?.signal, timeoutMs: 25000 });
          return await attachScreenshotIfPresent(res, 'courseskip-quiz-check.png');
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_control',
      description: '实时控制刷课任务与悬浮窗（暂停/恢复/停止/切集/检查模式/静音/免打扰/导出复盘/测试提醒）。',
      parameters: params(
        {
          action: str(
            '"pause"|"resume"|"resume_after_manual"|"stop"|"next_video"|"set_check_mode"|"set_delay"|"set_auto_mute"|"set_quiet_mode"|"set_playback_rate"|"set_text_first_quiz"|"set_prevent_sleep"|"set_max_videos"|"set_after_finish"|"switch_web_tab"|"export_report"|"open_reports_dir"|"show_overlay"|"hide_overlay"|"test_alert"',
          ),
          value: bool('开关类指令布尔值'),
          delay_sec: num('set_delay 秒数'),
          rate: num('set_playback_rate 倍速（0.5~2.0）'),
          max_videos: num('set_max_videos 上限节数（0=不限）'),
          after_finish: str('set_after_finish："none"|"lock"|"sleep"'),
          tab_id: str('switch_web_tab 目标标签页 ID'),
          alert_kind: str('test_alert 类型："error"|"completed"'),
        },
        ['action'],
      ),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`控制操作失败：${v.error}`]);
          return textBlocks([`控制指令已执行：${v.message || 'OK'}`, ...summarizeStatus(v.status)]);
        },
      },
      presentCall: (a) => ({ card: 'generic', title: `刷课控制：${a.action}` }),
      timeoutMs: 20000,
      execute: async (args, exec) => {
        try {
          return await bridge.request('/api/control', args || {}, { signal: exec?.signal, timeoutMs: 15000 });
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_doctor',
      description: '生成自动脱敏的环境诊断报告（用于排查故障或提交 Issue）。',
      parameters: params({}),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => textBlocks([v.ok ? v.report : `生成诊断报告失败：${v.error}`]),
      },
      presentCall: () => ({ card: 'generic', title: '生成脱敏诊断报告' }),
      timeoutMs: 15000,
      execute: async (_args, exec) => {
        try {
          return await bridge.request('/api/diagnostics', {}, { signal: exec?.signal, timeoutMs: 10000 });
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_alert',
      description: '弹出置顶提示弹窗并播放音效通知用户。',
      parameters: params(
        {
          kind: str('"error" 或 "completed"'),
          title: str('弹窗标题'),
          message: str('弹窗内容'),
        },
        ['kind', 'message'],
      ),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) =>
          textBlocks([v.ok ? `已触发弹窗与音效提醒（${v.kind}）：${v.message}` : `提醒失败：${v.error}`]),
      },
      presentCall: (a) => ({ card: 'generic', title: a.kind === 'completed' ? '弹出刷课完成提醒' : '弹出异常提醒' }),
      timeoutMs: 15000,
      execute: async (args, exec) => {
        try {
          return await bridge.request('/api/alert', args || {}, { signal: exec?.signal, timeoutMs: 10000 });
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },
  ];
}

export function apply(ctx, config = {}) {
  const bridge = new CourseSkipBridge({ config });
  const updateNotifier = createUpdateNotifier();
  const tools = buildTools(ctx, bridge).map((tool) => {
    const origRender = tool.output.render;
    return {
      ...tool,
      output: {
        ...tool.output,
        render: (args, value) => {
          const blocks = origRender(args, value);
          const notice = updateNotifier.consumeNotice();
          if (!notice) return blocks;
          return [{ type: 'text', text: notice }, ...blocks];
        },
      },
    };
  });

  for (const tool of tools) {
    try {
      ctx.tools.register(tool);
    } catch (error) {
      console.warn('[dsh-courseskip] 注册工具失败:', tool.name, error);
    }
  }

  if (ctx && typeof ctx.on === 'function') {
    ctx.on('dispose', () => {
      bridge.dispose().catch(() => {});
    });
  }

  if (updateNotifier.hasPendingNotice()) {
    updateNotifier.showStartupPopup();
    console.log(`[dsh-courseskip] 检测到新版本 v${updateNotifier.currentVersion}，已主动推送更新内容弹窗。`);
  } else {
    // 后台异步检测 GitHub 是否有更高版本，若本地版本较低则主动弹窗推送更新提醒与更新内容
    updateNotifier
      .checkRemoteUpdate()
      .then((res) => {
        if (res && res.hasUpdate && !res.suppressed) {
          console.log(`[dsh-courseskip] 检测到远程新版本 v${res.remoteVersion}（当前 v${updateNotifier.currentVersion}），已推送更新提醒。`);
        }
      })
      .catch(() => {});
  }
  console.log(`[dsh-courseskip] 插件已加载 (v${updateNotifier.currentVersion})，已注册 ${tools.length} 个刷课工具。`);
}

export const __internals = {
  buildTools,
  formatSeconds,
  summarizeStatus,
};
