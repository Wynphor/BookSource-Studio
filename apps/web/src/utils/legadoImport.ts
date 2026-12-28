import { sha256Hex } from './communityCatalog';

export async function verifyLegadoNetworkFile(
  address: string,
  sha256: string,
  byteSize: number,
  signal: AbortSignal,
): Promise<string> {
  let url: URL;
  try {
    url = new URL(address.trim());
  } catch {
    throw new Error('请输入完整的 HTTPS 文件地址。');
  }
  if (url.protocol !== 'https:' || url.username || url.password || url.hash) {
    throw new Error('请使用可直接访问的 HTTPS 文件地址，地址中不要带用户名、密码或片段。');
  }

  let response: Response;
  try {
    response = await fetch(url, {
      credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error', cache: 'no-store', signal,
    });
  } catch {
    throw new Error('浏览器无法读取该地址。请检查 HTTPS、跨站读取权限和是否使用了最终文件地址。');
  }
  if (!response.ok || !response.body) {
    throw new Error(`读取书源文件失败（HTTP ${response.status}）。`);
  }

  const reader = response.body.getReader();
  const bytes = new Uint8Array(byteSize);
  let position = 0;
  const mismatch = '托管文件和生成的书源不一致，请重新上传刚下载的 JSON。';
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (value.byteLength > byteSize - position) {
        await reader.cancel();
        throw new Error(mismatch);
      }
      bytes.set(value, position);
      position += value.byteLength;
    }
  } finally {
    reader.releaseLock();
  }
  if (position !== byteSize || await sha256Hex(bytes) !== sha256.toLowerCase()) {
    throw new Error(mismatch);
  }
  return url.href;
}
