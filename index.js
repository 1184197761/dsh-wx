// dsh-wx —— 微信只读查询宿主插件
//
// 2026-11-19：把「查微信」从手搓脚本收成一个标准 DSH 插件，四个工具挂在
// ctx.inject(['tools'])，读写全走 bridge/wxreader 那套已验证的只读层
// （SQLCipher 密钥、分片发现、zstd 解压、消息渲染都由它负责，本插件不碰密钥）。
//
// 一切只读：不发送消息、不写回数据库、不改任何人的聊天记录。
// sidecar.py 常驻子进程，stdin/stdout 各一行 JSON。

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'dsh-wx';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SIDECAR = path.join(HERE, 'sidecar.py');

const OUTPUT_SHAPE = {
  schema: {
    type: 'object',
    properties: { ok: { type: 'boolean' }, message: { type: 'string' } },
    required: ['ok', 'message'],
    additionalProperties: false
  },
  render: (_args, value) => [{ type: 'text', text: String(value?.message ?? '') }]
};

function fmtTime(ms) {
  const n = Number(ms);
  if (!n) return '未知时间';
  return new Date(n).toISOString().replace('T', ' ').slice(0, 19);
}

// ---------- sidecar 子进程：一次只跑一个，按 id 配对请求与回包 ----------

export function createSidecar(options = {}) {
  const python = String(options.python || 'python');
  const script = options.script || SIDECAR;
  const env = { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUNBUFFERED: '1' };
  if (options.readerRoot) env.WX_READER_ROOT = String(options.readerRoot);

  let child = null;
  let buffer = '';
  let seq = 0;
  let disposed = false;
  const pending = new Map();
  let stderrTail = '';

  function failAll(reason) {
    for (const [, entry] of pending) {
      clearTimeout(entry.timer);
      entry.reject(new Error(reason));
    }
    pending.clear();
  }

  function start() {
    if (child || disposed) return child;
    if (!fs.existsSync(script)) {
      throw new Error(`sidecar 不存在：${script}`);
    }
    child = spawn(python, ['-u', script], {
      cwd: path.dirname(script),
      env,
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe']
    });

    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk) => {
      buffer += chunk;
      let idx = buffer.indexOf('\n');
      while (idx >= 0) {
        const line = buffer.slice(0, idx).trim();
        buffer = buffer.slice(idx + 1);
        idx = buffer.indexOf('\n');
        if (!line) continue;
        let reply;
        try {
          reply = JSON.parse(line);
        } catch {
          continue; // 非协议输出（python 警告之类）直接忽略
        }
        const entry = pending.get(reply?.id);
        if (!entry) continue;
        pending.delete(reply.id);
        clearTimeout(entry.timer);
        if (reply.ok) entry.resolve(reply.data);
        else entry.reject(new Error(reply?.error?.message || 'sidecar 报错'));
      }
    });

    child.stderr.setEncoding('utf8');
    child.stderr.on('data', (chunk) => {
      stderrTail = (stderrTail + chunk).slice(-2000);
    });

    child.on('exit', (code) => {
      child = null;
      buffer = '';
      if (!disposed) {
        failAll(`sidecar 退出（code=${code}）${stderrTail ? `：${stderrTail.slice(-300)}` : ''}`);
      }
    });
    child.on('error', (e) => {
      child = null;
      failAll(`sidecar 启动失败：${String(e).slice(0, 200)}`);
    });
    return child;
  }

  function call(cmd, args = {}, timeoutMs = 60_000) {
    return new Promise((resolve, reject) => {
      const proc = start();
      if (!proc) return reject(new Error('sidecar 未运行'));
      const id = ++seq;
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error(`sidecar 超时（${cmd}，${Math.round(timeoutMs / 1000)}s）`));
      }, timeoutMs);
      pending.set(id, { resolve, reject, timer });
      try {
        proc.stdin.write(`${JSON.stringify({ id, cmd, args })}\n`, 'utf8');
      } catch (e) {
        pending.delete(id);
        clearTimeout(timer);
        reject(new Error(`写入 sidecar 失败：${String(e).slice(0, 160)}`));
      }
    });
  }

  function dispose() {
    disposed = true;
    failAll('sidecar 已关闭');
    if (child) {
      try {
        child.stdin.end();
      } catch {
        /* 已退出 */
      }
      try {
        child.kill();
      } catch {
        /* 已退出 */
      }
      child = null;
    }
  }

  return { call, dispose, get running() { return Boolean(child); } };
}

// ---------- 工具层 ----------

function buildStatusTool(bridge) {
  return {
    name: 'wx_status',
    description:
      '查本机微信只读库的连接状态：分片数、会话数、群数、读取层路径。' +
      '查任何微信记录之前先用它确认环境可用。',
    parameters: { type: 'object', properties: {}, required: [], additionalProperties: false },
    output: OUTPUT_SHAPE,
    timeoutMs: 30_000,
    isConcurrencySafe: () => true,
    async execute() {
      try {
        const data = await bridge.call('health', {}, 30_000);
        const h = data?.health ?? {};
        const base = `微信库可用：${h.shards ?? '?'} 个分片、${h.session_chats ?? '?'} 个会话、${h.groups ?? '?'} 个群`;
        const miss = Array.isArray(h.missing_files) && h.missing_files.length ? `；缺文件 ${h.missing_files.join(', ')}` : '';
        return { ok: true, message: `${base}；本人 ${data?.selfNickname || data?.selfUsername || '?'}${miss}` };
      } catch (e) {
        return { ok: false, message: `读状态失败：${String(e).slice(0, 300)}` };
      }
    }
  };
}

function buildChatsTool(bridge) {
  return {
    name: 'wx_chats',
    description:
      '列本机微信有消息的会话（单聊 + 群 + 企业微信互通），按最近活动倒序，带条数与 username。' +
      '不确定某人/某群的确切 username 时先用它找。keyword 按会话名或 username 过滤。',
    parameters: {
      type: 'object',
      properties: {
        keyword: { type: 'string', description: '按会话名/username 过滤，留空列全部' },
        limit: { type: 'number', description: '最多返回几个，缺省 40' }
      },
      required: [],
      additionalProperties: false
    },
    output: OUTPUT_SHAPE,
    timeoutMs: 120_000,
    isConcurrencySafe: () => true,
    async execute(args) {
      const a = args ?? {};
      try {
        const data = await bridge.call(
          'chats',
          { keyword: String(a.keyword || ''), limit: Number(a.limit) || 40 },
          120_000
        );
        const rows = Array.isArray(data?.chats) ? data.chats : [];
        if (!rows.length) return { ok: true, message: '没有匹配的会话' };
        const body = rows
          .map((r) => `${fmtTime(r.lastTime)} | ${r.label} <${r.username}> | ${r.messageCount} 条`)
          .join('\n');
        return { ok: true, message: `共 ${data?.total ?? rows.length} 个有消息的会话，前 ${rows.length} 个：\n${body}` };
      } catch (e) {
        return { ok: false, message: `列会话失败：${String(e).slice(0, 300)}` };
      }
    }
  };
}

function buildMessagesTool(bridge) {
  return {
    name: 'wx_messages',
    description:
      '读某个会话的消息，按时间倒序（ascending=true 则正序）。chat 用 wx_chats 给出的 username。' +
      '语音转写、图片、文件、引用都在 text 里给出可读形式。翻页用 offset。',
    parameters: {
      type: 'object',
      properties: {
        chat: { type: 'string', description: '会话 username（必填），如 lijx82 或 12345@chatroom / ww...@qy_u' },
        limit: { type: 'number', description: '本次取几条，缺省 40' },
        offset: { type: 'number', description: '跳过多少条，用于翻页' },
        since: { type: 'string', description: '起始日期 YYYY-MM-DD（含）' },
        before: { type: 'string', description: '截止日期 YYYY-MM-DD（含）' },
        ascending: { type: 'boolean', description: 'true 则按时间正序' }
      },
      required: ['chat'],
      additionalProperties: false
    },
    output: OUTPUT_SHAPE,
    timeoutMs: 120_000,
    isConcurrencySafe: () => true,
    async execute(args) {
      const a = args ?? {};
      const chat = String(a.chat || '').trim();
      if (!chat) return { ok: false, message: 'wx_messages 需要 chat' };
      try {
        const data = await bridge.call(
          'messages',
          {
            chat,
            limit: Number(a.limit) || 40,
            offset: Number(a.offset) || 0,
            since: String(a.since || ''),
            before: String(a.before || ''),
            ascending: Boolean(a.ascending)
          },
          120_000
        );
        const rows = Array.isArray(data?.messages) ? data.messages : [];
        if (!rows.length) return { ok: true, message: `${chat} 没有消息` };
        const body = rows
          .map((m) => {
            const who = m.fromMe ? '我' : m.senderName || m.sender || '?';
            const t = m.text ? m.text.replace(/\s*\n\s*/g, ' / ') : `[${m.kind}]`;
            return `${fmtTime(m.time)} ${who}：${t}`;
          })
          .join('\n');
        const more = data?.hasMore ? `；还有更多，下一页 offset=${data.nextOffset}` : '；已到底';
        return { ok: true, message: `${chat} 共 ${rows.length} 条${more}\n${body}` };
      } catch (e) {
        return { ok: false, message: `读消息失败：${String(e).slice(0, 300)}` };
      }
    }
  };
}

function buildSearchTool(bridge) {
  return {
    name: 'wx_search',
    description:
      '在本机全部微信分片（含企业微信互通库 biz_message）里按关键词做全库检索，命中按时间倒序。' +
      '这是回答「他有没有说过 X」这类问题的正确工具；一次扫描约 1-2 秒。' +
      'chat 可限定单个会话，since 可限定起始日期。',
    parameters: {
      type: 'object',
      properties: {
        keyword: { type: 'string', description: '要查的字串（必填），按子串匹配' },
        limit: { type: 'number', description: '最多返回几条，缺省 50，上限 500' },
        chat: { type: 'string', description: '只查这个会话的 username（可选）' },
        since: { type: 'string', description: '起始日期 YYYY-MM-DD（可选）' }
      },
      required: ['keyword'],
      additionalProperties: false
    },
    output: OUTPUT_SHAPE,
    timeoutMs: 300_000,
    isConcurrencySafe: () => true,
    async execute(args) {
      const a = args ?? {};
      const keyword = String(a.keyword || '').trim();
      if (!keyword) return { ok: false, message: 'wx_search 需要 keyword' };
      try {
        const data = await bridge.call(
          'search',
          {
            keyword,
            limit: Number(a.limit) || 50,
            chat: String(a.chat || ''),
            since: String(a.since || '')
          },
          300_000
        );
        const rows = Array.isArray(data?.hits) ? data.hits : [];
        if (!rows.length) {
          return { ok: true, message: `全库没有命中「${keyword}」（扫了 ${data?.scanSec ?? '?'} 秒）` };
        }
        const body = rows
          .map((h) => {
            const t = String(h.text || '').replace(/\s*\n\s*/g, ' / ').slice(0, 300);
            return `${fmtTime(h.time)} [${h.chatLabel || h.chat}] ${h.senderName || '?'}：${t}`;
          })
          .join('\n');
        const cut = data?.truncated ? '（已截断，可加 limit 或 chat 缩小范围）' : '';
        return { ok: true, message: `命中 ${data?.total ?? rows.length} 条，${data?.scanSec ?? '?'} 秒${cut}\n${body}` };
      } catch (e) {
        return { ok: false, message: `检索失败：${String(e).slice(0, 300)}` };
      }
    }
  };
}

function buildScanTool(bridge) {
  return {
    name: 'wx_scan',
    description:
      '按时间窗跨会话批量取新消息（给意图抽取用），一条时间线按时间正序返回，已做噪声过滤与自己发的消息剔除。' +
      '与 wx_search 的区别：wx_search 按关键词在全库找命中，wx_scan 按时间把这段时间所有会话的新消息倒出来。' +
      '游标由调用方持有并回传：把上次返回的 cursor 原样传回即可接着取；exhausted=true 表示本轮没有新数据，可以停。',
    parameters: {
      type: 'object',
      properties: {
        since: { type: 'string', description: '起始时间（含）。支持 YYYY-MM-DD、YYYY-MM-DD HH:MM:SS 或 epoch 秒' },
        before: { type: 'string', description: '截止时间（含）。只给日期时补到当天 23:59:59' },
        cursor: {
          type: 'object',
          description: '上一轮返回的 cursor 原样回传（形状 {shards:{<shard>:[createTime,localId]}}）。首次不传',
          additionalProperties: true
        },
        limit: { type: 'number', description: '本轮最多返回几条，缺省 200，上限 2000' },
        groupMode: {
          type: 'string',
          description: "群聊过滤：unmuted=只留未免打扰群（缺省，实测挡掉约 89.9% 的群消息量）、none=不要群、all=全要",
          enum: ['unmuted', 'none', 'all']
        },
        chat: { type: 'string', description: '只取这个会话的 username（可选）' },
        noise: { type: 'boolean', description: '是否过滤 [图片]/[表情]/「好」「收到」这类噪声，缺省 true' },
        skipSelf: { type: 'boolean', description: '是否剔除自己发的消息，缺省 true' },
        minChars: { type: 'number', description: '正文短于多少字就丢，缺省 4' },
        dedupe: { type: 'number', description: '相似度去重阈值（bigram Dice），缺省 0.85；传 0 关闭' }
      },
      additionalProperties: false
    },
    output: OUTPUT_SHAPE,
    timeoutMs: 300_000,
    isConcurrencySafe: () => true,
    async execute(args) {
      const a = args ?? {};
      try {
        const data = await bridge.call(
          'scan',
          {
            since: String(a.since || ''),
            before: String(a.before || ''),
            cursor: a.cursor && typeof a.cursor === 'object' ? a.cursor : {},
            limit: Number(a.limit) || 200,
            groupMode: String(a.groupMode || 'unmuted'),
            chat: String(a.chat || ''),
            noise: a.noise !== false,
            skipSelf: a.skipSelf !== false,
            minChars: Number(a.minChars ?? 4),
            dedupe: Number(a.dedupe ?? 0.85)
          },
          300_000
        );
        const rows = Array.isArray(data?.messages) ? data.messages : [];
        const cursorNote = `cursor=${JSON.stringify(data?.cursor || {})}`;
        if (!rows.length) {
          return {
            ok: true,
            message: data?.exhausted
              ? `时间窗内没有新数据（本轮可停）。${cursorNote}`
              : `没有可用消息（候选 ${data?.candidates ?? 0} 条全被过滤）。${cursorNote}`
          };
        }
        const body = rows
          .map((m) => {
            const t = String(m.text || '').replace(/\s*\n\s*/g, ' / ').slice(0, 200);
            const who = m.senderName || '?';
            return `${fmtTime(m.time)} [${m.chatLabel || m.chat}] ${who}：${t}`;
          })
          .join('\n');
        const tail = data?.exhausted
          ? '；已到时间窗末尾'
          : data?.hasMore
            ? '；还有更多被 limit 截住，用返回的 cursor 接着取'
            : '；本轮取完，用返回的 cursor 接着取';
        return {
          ok: true,
          message:
            `取到 ${data?.count ?? rows.length} 条（候选 ${data?.candidates ?? 0}，去重丢 ${data?.duplicates ?? 0}）${tail}\n` +
            `${body}\n${cursorNote}`
        };
      } catch (e) {
        return { ok: false, message: `批量取数失败：${String(e).slice(0, 300)}` };
      }
    }
  };
}

// ---------- 插件入口 ----------

export function apply(ctx, config = {}) {
  let bridge;
  try {
    bridge = createSidecar({
      python: config.python,
      script: config.sidecar,
      readerRoot: config.readerRoot
    });
  } catch (e) {
    ctx.logger?.warn?.(`wx: sidecar 初始化失败：${String(e).slice(0, 200)}`);
    bridge = createSidecar({ python: config.python, readerRoot: config.readerRoot });
  }

  ctx.effect(() => () => bridge.dispose());

  const registerTool = (toolName, build) => {
    ctx.inject(['tools'], (scoped) => {
      try {
        const tools = scoped?.tools;
        if (!tools || typeof tools.register !== 'function') {
          throw new Error('ToolRuntime.register unavailable on this host');
        }
        tools.register(build(bridge));
      } catch (e) {
        ctx.logger?.warn?.(`wx: 工具 ${toolName} 注册失败：${String(e).slice(0, 160)}`);
      }
    });
  };

  if (config.statusTool !== false) registerTool('wx_status', buildStatusTool);
  if (config.chatsTool !== false) registerTool('wx_chats', buildChatsTool);
  if (config.messagesTool !== false) registerTool('wx_messages', buildMessagesTool);
  if (config.searchTool !== false) registerTool('wx_search', buildSearchTool);
  if (config.scanTool !== false) registerTool('wx_scan', buildScanTool);
}