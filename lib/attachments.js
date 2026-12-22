/**
 * DSH 宿主图像附件透传辅助模块。
 *
 * 严格遵循 DeepSeek Harness `dsh-attachment-local` 契约：
 * `mediaType`、`bytes`、`width`、`height` 等字段必须完整透传自 `attachments.saveImages`
 * 返回的 `ref`，避免宿主有损重编码后出现 `ATTACHMENT_CORRUPT`。
 */
import { readFile } from 'node:fs/promises';
import { extname } from 'node:path';

function inferMediaType(filePath) {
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
    const mediaType = inferMediaType(filePath);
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
    // 完整透传 ref，切勿用入参 mediaType/bytes 覆盖重编码后的真实元数据
    const image = {
      ...ref,
      attachmentId: String(ref.attachmentId),
      mediaType: String(ref.mediaType ?? mediaType),
      bytes: Number(ref.bytes ?? raw.byteLength),
      width: Number(ref.width ?? 0),
      height: Number(ref.height ?? 0),
      name: displayName,
    };
    return { image };
  } catch (error) {
    return {
      note: `图像注入失败（${error instanceof Error ? error.message : String(error)}），请读取本地文件：${filePath}`,
    };
  }
}
