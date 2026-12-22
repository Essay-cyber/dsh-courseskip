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
  if (!st) return ['暂无状态数据。'];
  const dur = st.duration_tracker || {};
  const lines = [
    `状态：${st.state || 'IDLE'} | 模式：${st.mode || '-'} | 目标：${st.target_label || '-'}`,
    `检查模式：${st.check_mode ? '已开启（答题后强制二次复核）' : '已关闭'} | 结束切集延迟：${st.post_video_delay_sec ?? 1.5} 秒 | 网页静音：${st.auto_mute ? '开' : '关'} | 免打扰：${st.quiet_mode ? '开' : '关'}`,
    `当前视频：${st.current_video_title || '未识别'} | 已记录时长：${dur.active ? formatSeconds(dur.recorded_duration_sec) : '无（已清除/未开始）'} | 剩余计时：${dur.active ? formatSeconds(dur.remaining_sec) : '-'}`,
    `统计：已看完 ${st.videos_completed ?? 0} 个视频 | 已答 ${st.quizzes_answered ?? 0} 题（自检纠错 ${st.quizzes_corrected ?? 0} 次）`,
  ];
  if (st.latest_version) lines.push(`发现新版本：v${st.latest_version}（当前 v${st.current_version}），可双击插件目录下 一键更新插件.bat 升级。`);
  if (st.last_report_path) lines.push(`复盘报告：${st.last_report_path}`);
  if (st.last_error) lines.push(`最近异常：${st.last_error}`);
  if (st.pending_quiz) {
    lines.push(`待处理习题：${st.pending_quiz.summary || '已检测到题目画面，请看图作答'}`);
    if (st.pending_quiz.draft_answer) {
      lines.push(`【检查模式等待复核】初答记录：${JSON.stringify(st.pending_quiz.draft_answer)}，请仔细复查题目画面后以 stage="verified" 提交最终答案。`);
    }
  }
  return lines;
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
      description:
        '列出当前可供刷课绑定的目标：网页端（Chrome/Edge CDP 调试端口上的标签页）与原生桌面端（Windows 窗口列表，含最小化窗口）。开始刷课前可先调用此工具确认目标。',
      parameters: params({
        cdp_port: num('可选：浏览器远程调试端口，默认 9222'),
        keyword: str('可选：按窗口标题或网页标题关键字过滤'),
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
        '启动自主刷课任务，并默认在桌面上打开可调试的悬浮窗。支持网页端（mode="web"）与原生桌面端（mode="desktop"），窗口最小化后仍可正常运行。播放视频时会自动记录当前视频时长并倒计时，计时结束后延迟 1~2 秒删除上一个时长记录并自动切换下一集；检测到习题时会暂停计时并将画面映射给 DeepSeek 做题。',
      parameters: params(
        {
          mode: str('运行模式："web"（网页端，通过 CDP 连接）或 "desktop"（原生桌面端，通过 Win32/UIA 后台控制）'),
          target_title: str('可选：目标网页标题/URL 关键字，或桌面窗口标题关键字'),
          target_hwnd: num('可选（桌面端）：目标窗口句柄 HWND'),
          target_tab_id: str('可选（网页端）：CDP 标签页 ID'),
          cdp_port: num('可选（网页端）：Chrome/Edge 调试端口，默认 9222'),
          check_mode: bool('是否开启检查模式（DeepSeek 答完题后自主复核无误再提交），默认 true'),
          post_video_delay_sec: num('每个视频计时结束后延迟切下一集的秒数，默认 1.5（建议 1~2 秒）'),
          show_overlay: bool('是否在桌面弹出可调试悬浮窗，默认 true'),
          enable_alerts: bool('遇到异常、无法答题或刷课结束时是否弹出弹窗及播放音效，默认 true'),
          max_videos: num('可选：最多连续观看的视频数量，0 表示不限直到课程结束'),
          next_button_selector: str('可选（网页端）：自定义“下一节/下一个视频”按钮的 CSS 选择器'),
          next_button_point: arr('可选（桌面端）：自定义“下一节”按钮相对窗口客户区的 [x, y] 坐标', { type: 'number' }),
          next_shortcut: str('可选（桌面端）：切换下一个视频的快捷键，如 "Right" 或 "PageDown"'),
          initial_duration_sec: num('可选：如果已知当前视频时长（秒），可直接传入立即开始计时'),
        },
        ['mode'],
      ),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`启动刷课失败：${v.error}`]);
          const lines = [
            '已启动 dsh-courseskip 自主刷课！',
            ...summarizeStatus(v.status),
            '提示：请接着调用 courseskip_wait_event 监听习题、异常或完成事件；若桌面端未能自动识别视频时长，可先看附带截图并调用 courseskip_set_duration 写入当前视频时长。',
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
          return await attachScreenshotIfPresent(res, 'courseskip-start.png');
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_status',
      description: '查看当前刷课引擎状态、视频时长记录与剩余倒计时、检查模式开关、统计信息及最近调试日志。',
      parameters: params({
        log_limit: num('返回最近调试日志条数，默认 15'),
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
        '等待刷课过程中的重要事件（检测到习题 quiz_detected、需要读图确认视频时长 need_duration、异常需人工介入 exception、刷课全部结束 completed，或等待超时 tick）。' +
        '当遇到习题或需要识别时长时，会自动把目标窗口（即使处于最小化状态）的实时画面直接映射为图像块返回给 DeepSeek。',
      parameters: params({
        timeout_sec: num('单次阻塞等待秒数，默认 25，最大 120'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`监听事件失败：${v.error}`]);
          const lines = [`事件类型：${v.event}`, ...summarizeStatus(v.status)];
          if (v.event === 'quiz_detected') {
            lines.push(
              '【检测到习题】已将题目画面直接映射在下方图像中。请仔细阅读画面中的题目与选项：',
              v.status?.check_mode
                ? '当前已开启【检查模式】：请先调用 courseskip_answer_quiz(stage="draft", ...) 给出初答和思路，随后再次复核画面无误后再以 stage="verified" 正式提交；若题目无法回答，请设 unanswerable=true。'
                : '请直接调用 courseskip_answer_quiz 提交答案；若无法回答，请设 unanswerable=true 通知用户。',
            );
            if (v.quiz_context) {
              lines.push(`页面提取的题目辅助信息：${JSON.stringify(v.quiz_context).slice(0, 1200)}`);
            }
          } else if (v.event === 'need_duration') {
            lines.push(
              '【需要确认视频时长】桌面端未能自动读取播放进度条时长，已附带当前窗口画面。请从画面中读出当前视频剩余/总时长（秒），并调用 courseskip_set_duration 写入。',
            );
          } else if (v.event === 'completed') {
            lines.push('【刷课已完成】已弹出完成弹窗并播放提示音效，可以向用户汇报总结。');
          } else if (v.event === 'exception') {
            lines.push(`【发生异常】${v.message || '请查看异常信息'}。已弹出异常弹窗并播放警示音效提醒用户。`);
          }
          return renderWithOptionalImage(lines, v);
        },
      },
      presentCall: () => ({ card: 'generic', title: '监听刷课进度与习题事件' }),
      timeoutMs: 140000,
      execute: async (args, exec) => {
        try {
          const timeoutSec = Math.max(2, Math.min(120, Number(args?.timeout_sec ?? 25)));
          const res = await bridge.request(
            '/api/wait_event',
            { timeout_sec: timeoutSec },
            { signal: exec?.signal, timeoutMs: (timeoutSec + 15) * 1000 },
          );
          return await attachScreenshotIfPresent(res, `courseskip-${res.event || 'frame'}.png`);
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_capture_frame',
      description:
        '立即捕获当前绑定课程窗口/网页的画面（支持最小化后台捕获），并直接作为图像映射给 DeepSeek，用于识别题目、查看视频时长或排查界面异常。',
      parameters: params({
        reason: str('可选：截屏用途说明，例如 "识别习题" 或 "读取视频总时长"'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`捕获画面失败：${v.error}`]);
          const lines = [
            `已捕获当前画面（模式：${v.mode}，尺寸：${v.width || '?'}x${v.height || '?'}，最小化后台捕获：${v.was_minimized ? '是' : '否'}）`,
          ];
          if (v.quiz_context) {
            lines.push(`提取到的页面元素辅助信息：${JSON.stringify(v.quiz_context).slice(0, 1200)}`);
          }
          return renderWithOptionalImage(lines, v);
        },
      },
      presentCall: (a) => ({ card: 'generic', title: `捕获课程画面${a.reason ? `（${a.reason}）` : ''}` }),
      timeoutMs: 25000,
      execute: async (args, exec) => {
        try {
          const res = await bridge.request('/api/capture', args || {}, { signal: exec?.signal, timeoutMs: 20000 });
          return await attachScreenshotIfPresent(res, 'courseskip-capture.png');
        } catch (e) {
          return { ok: false, error: String(e?.message || e) };
        }
      },
    },

    {
      name: 'courseskip_set_duration',
      description:
        '手动记录或修正当前课程视频的时长（秒）并立即开始倒计时。计时结束后引擎会延迟 1~2 秒自动删除该时长记录，并切换到下一个视频。',
      parameters: params(
        {
          duration_sec: num('当前视频剩余时长或总时长（秒），必须大于 0'),
          video_title: str('可选：当前视频标题'),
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
        '提交 DeepSeek 对当前题目的解答并自动执行选项点击与提交。' +
        '【检查模式规则】当检查模式开启时，第一次调用必须传 stage="draft" 并附上推理过程，引擎会暂缓提交并要求 DeepSeek 自主二次检查；复查确认无误（或修正答案）后，再次调用并传 stage="verified" 才会真正提交！' +
        '如果题目信息缺失或无法回答，请将 unanswerable 设为 true，引擎将立即弹出弹窗与警示音效通知用户。',
      parameters: params({
        stage: str('答题阶段："draft"（初答，检查模式下先复核不提交）或 "verified"（复核后正式提交）'),
        selected_options: arr('选中的选项标签或文本，例如 ["A"] 或 ["B", "D"]', { type: 'string' }),
        text_answer: str('可选：填空题或简答题的文本答案'),
        click_points: arr('可选（桌面端）：需要依次点击的相对窗口坐标数组，如 [[320, 410], [500, 620]]', {
          type: 'array',
          items: { type: 'number' },
        }),
        submit_point: arr('可选（桌面端）：提交按钮相对窗口坐标 [x, y]', { type: 'number' }),
        reasoning: str('解题思路或简要分析'),
        self_check_notes: str('检查模式二次复核时的检查结论（说明是否发现错误以及修正原因）'),
        corrected: bool('本次复核是否修正了初答错误'),
        unanswerable: bool('若题目无法回答/图片模糊/超出能力范围，设为 true 以触发弹窗和音效呼叫用户'),
        unanswerable_reason: str('无法回答的原因说明'),
      }),
      output: {
        schema: OBJECT_SCHEMA,
        render: (_args, v) => {
          if (!v.ok) return textBlocks([`答题执行失败：${v.error}`]);
          if (v.needs_check) {
            return renderWithOptionalImage(
              [
                '【检查模式拦截：待二次复核】',
                `已记录初答：${JSON.stringify(v.draft_answer)}`,
                '请你现在严格执行自主检查：重新核对题目画面中的每一个字、否定词（如“不正确/不属于”）、计算步骤及多选题漏选风险。',
                '确认最终答案后，请再次调用 courseskip_answer_quiz，并设置 stage="verified"、self_check_notes="你的复核结论"（如有改动请设 corrected=true）。',
              ],
              v,
            );
          }
          if (v.unanswerable) {
            return textBlocks([
              `【已触发人工介入提醒】题目无法回答：${v.reason || '未知原因'}。`,
              '已弹出置顶弹窗并播放警示音效通知用户，刷课已暂停等待用户处理。',
            ]);
          }
          return renderWithOptionalImage(
            [
              `已完成自动作答并提交！选项：${JSON.stringify(v.submitted_options || [])}${v.corrected ? '（检查模式已自动纠错）' : ''}`,
              ...summarizeStatus(v.status),
            ],
            v,
          );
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
      description:
        '对正在运行的刷课任务及桌面调试悬浮窗进行实时控制：暂停、恢复、停止、强制切换下一集、开关检查模式、显示/隐藏悬浮窗、调整视频结束后延迟秒数、测试弹窗与音效。',
      parameters: params(
        {
          action: str(
            '控制指令："pause" | "resume" | "resume_after_manual" | "stop" | "next_video" | "set_check_mode" | "set_delay" | "set_auto_mute" | "set_quiet_mode" | "export_report" | "show_overlay" | "hide_overlay" | "test_alert"',
          ),
          value: bool('用于 set_check_mode 的布尔值'),
          delay_sec: num('用于 set_delay 的延迟秒数（如 1.5）'),
          alert_kind: str('用于 test_alert："error"（异常警示音）或 "completed"（完成提示音）'),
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
      description:
        '生成自动脱敏的环境诊断报告（含插件版本、系统信息、当前状态与最近 30 条日志，自动隐藏用户名与凭证），用于快速排查故障或向 GitHub 仓库提交 Issue 反馈。',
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
      description:
        '主动弹出置顶提示弹窗并播放提示音效通知用户（用于刷课异常无法继续、遇到无法回答的问题、或刷课任务完成）。',
      parameters: params(
        {
          kind: str('提醒类型："error"（异常/无法答题警示）或 "completed"（刷课完成通知）'),
          title: str('弹窗标题'),
          message: str('弹窗正文内容'),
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
  }
  console.log(`[dsh-courseskip] 插件已加载 (v${updateNotifier.currentVersion})，已注册 ${tools.length} 个刷课工具。`);
}

export const __internals = {
  buildTools,
  formatSeconds,
  summarizeStatus,
};
