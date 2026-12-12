const formats = new Map([
  ['txt', 'text/plain'], ['md', 'text/markdown'], ['markdown', 'text/plain'], ['pdf', 'application/pdf'],
  ['png', 'image/png'], ['jpg', 'image/jpeg'], ['jpeg', 'image/jpeg'], ['webp', 'image/webp'],
]);

export const botAttachmentAccept = '.txt,.md,.markdown,.pdf,.png,.jpg,.jpeg,.webp';
export const botAttachmentLimit = 10;
export type BotAttachment = { name: string; content: string; media_type: string };

export function readBotAttachments(files: File[]): Promise<BotAttachment[]> {
  return Promise.all(files.map(async file => {
    const media_type = formats.get(file.name.split('.').pop()!.toLowerCase());
    if (!file.name.includes('.') || !media_type || file.size > 2 * 1024 * 1024) {
      throw new Error('请选择不超过 2 MB 的文本、PDF 或静态图片。');
    }
    if (!file.size) throw new Error(`「${file.name}」是空文件，请选择有内容的附件。`);
    const content = media_type.startsWith('text/') ? await file.text() : await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(';base64,')[1]);
      reader.onerror = () => reject(new Error(`无法读取「${file.name}」，请重新添加。`));
      reader.readAsDataURL(file);
    });
    return { name: file.name, content, media_type };
  }));
}
