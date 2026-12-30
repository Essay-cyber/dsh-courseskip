/**
 * DSH 宿主图像附件透传辅助模块。
 *
 * 严格遵循 DeepSeek Harness `dsh-attachment-local` 契约：
 * `mediaType`、`bytes`、`width`、`height` 等字段必须完整透传自 `attachments.saveImages`
 * 返回的 `ref`，避免宿主有损重编码后出现 `ATTACHMENT_CORRUPT`。
 */
import { readFile } from 'node:fs/promises';
import { extname } from 'node:path';

function inferMediaType(filePath, raw) {
  if (raw && raw.byteLength >= 12) {
    // 优先通过文件头魔数识别真实图像格式，防止扩展名与实际字节不符导致 DSH 0.4.0 IMAGE_TYPE_MISMATCH
    if (raw[0] === 0x89 && raw[1] === 0x50 && raw[2] === 0x4e && raw[3] === 0x47) {
      return 'image/png';
    }
    if (raw[0] === 0xff && raw[1] === 0xd8 && raw[2] === 0xff) {
      return 'image/jpeg';
    }
    if (
      raw[0] === 0x52 && raw[1] === 0x49 && raw[2] === 0x46 && raw[3] === 0x46 &&
      raw[8] === 0x57 && raw[9] === 0x45 && raw[10] === 0x42 && raw[11] === 0x50
    ) {
      return 'image/webp';
    }
  }
  const ext = extname(String(filePath || '')).toLowerCase();
  if (ext === '.jpg' || ext === '.jpeg') return 'image/jpeg';
  if (ext === '.webp') return 'image/webp';
  return 'image/png';
}

/**
 * 将本地截图文件注入 DSH 会话附件层，供工具 `output.render` 直接以
 * `{ type: 'image', attachment }` 形式映射给 DeepSeek 模型。
 */
export async function admitImageAttachment(ctx, filePath, displayName = 'courseskip-frame.png') {
  if (!filePath) {
    return { note: '未生成截图文件路径。' };
  }
  const attachments = ctx && typeof ctx.get === 'function' ? ctx.get('attachments') : undefined;
  if (!attachments || typeof attachments.saveImages !== 'function') {
    return {
      note: `当前 DSH 宿主未挂载 attachments 服务，无法直传图像块。请直接查看或读取截图文件：${filePath}`,
    };
  }
  try {
    const raw = await readFile(filePath);
    const mediaType = inferMediaType(filePath, raw);
    const [ref] = await attachments.saveImages([
      {
        data: new Uint8Array(raw),
        mediaType,
        name: displayName,
      },
    ]);
    if (!ref) {
      return {
        note: `宿主附件层未返回图像引用，请直接读取截图文件：${filePath}`,
      };
    }
    // 完整透传 ref 并清洗 undefined / 非有限数值，满足 DSH 0.4.0 lossless JSON 校验
    const cleanRef = {};
    for (const [k, v] of Object.entries(ref)) {
      if (v === undefined) continue;
      if (typeof v === 'number' && (!Number.isFinite(v) || Object.is(v, -0))) continue;
      cleanRef[k] = v;
    }
    const bytesNum = Number(ref.bytes ?? raw.byteLength);
    const widthNum = Number(ref.width ?? 0);
    const heightNum = Number(ref.height ?? 0);
    const image = {
      ...cleanRef,
      attachmentId: String(ref.attachmentId),
      mediaType: String(ref.mediaType ?? mediaType),
      bytes: Number.isFinite(bytesNum) ? bytesNum : raw.byteLength,
      width: Number.isFinite(widthNum) ? widthNum : 0,
      height: Number.isFinite(heightNum) ? heightNum : 0,
      name: displayName,
    };
    return { image };
  } catch (error) {
    return {
      note: `图像注入失败（${error instanceof Error ? error.message : String(error)}），请读取本地文件：${filePath}`,
    };
  }
}
