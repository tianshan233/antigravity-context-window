/**
 * Antigravity Context Window Meter Sidecar Core Logic.
 *
 * 与 SidecarApp 框架解耦的核心逻辑模块：
 * 1. 非阻塞单飞 + 指数退避的 Language Server 会话标题拉取（根治 ListConversations 本地 DDoS 雪崩）。
 * 2. 头尾分块读取 transcript.jsonl，避免超大日志占满内存。
 * 3. Hook 显式 transcriptPath 校验与无日志新会话 pending 状态识别。
 * 4. 语法正确的 Windows PowerShell HUD 进程探测与失败/已退出状态区分。
 */
import { execFile, spawn } from 'node:child_process';
import { closeSync, existsSync, openSync, readFileSync, readSync, readdirSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, extname, join } from 'node:path';

export const ID_RE = /^[0-9a-f-]{8,}$/i;

const HEAD_CHUNK_BYTES = 16 * 1024;
const TAIL_CHUNK_BYTES = 512 * 1024;

export function getAppDataDir(env = process.env) {
  const envDir = env.ANTIGRAVITY_APP_DATA_DIR || env.AGENT_APP_DATA_DIR;
  if (envDir) return envDir;
  const sidecarData = env.ANTIGRAVITY_EXECUTABLE_DATA_DIR;
  if (sidecarData) {
    for (let d = sidecarData; d !== dirname(d); d = dirname(d)) {
      if (basename(d) === 'sidecar_data') return dirname(d);
    }
  }
  const home = env.USERPROFILE || env.HOME || homedir();
  return join(home, '.gemini', 'antigravity');
}

export function getBrainDir(env = process.env) {
  return join(getAppDataDir(env), 'brain');
}

export function loadPluginConfig(pluginRoot) {
  const defaults = {
    inline_mode: 'every_turn',
    warn_ratio: 0.75,
    comfort_tokens: 300000,
    model_limits: { claude: 200000, gemini: 1000000, deepseek: 1000000, default: 1000000 },
  };
  try {
    const raw = readFileSync(join(pluginRoot, 'config.json'), 'utf-8');
    const parsed = JSON.parse(raw);
    return {
      ...defaults,
      ...parsed,
      model_limits: { ...defaults.model_limits, ...(parsed?.model_limits || {}) },
    };
  } catch {
    return defaults;
  }
}

export function resolveModelLimit(modelName, cfg, overrideLimit) {
  const ov = Number(overrideLimit);
  if (Number.isFinite(ov) && ov > 0) return Math.round(ov);
  const lower = String(modelName || '').toLowerCase();
  const limits = cfg.model_limits || {};
  for (const [k, v] of Object.entries(limits)) {
    if (k !== 'default' && lower.includes(k.toLowerCase())) {
      const n = Number(v);
      if (Number.isFinite(n) && n > 0) return Math.round(n);
    }
  }
  const def = Number(limits.default);
  return Number.isFinite(def) && def > 0 ? Math.round(def) : 1000000;
}

export function readActiveState(pluginRoot, env = process.env) {
  const candidates = [];
  if (env.PLUGIN_DATA) {
    candidates.push(join(env.PLUGIN_DATA, 'active_state.json'));
  }
  if (pluginRoot) {
    candidates.push(join(pluginRoot, '.runtime', 'active_state.json'));
  }
  candidates.push(join(getAppDataDir(env), 'plugin_data', 'context-window', 'active_state.json'));

  let best = null;
  for (const p of candidates) {
    try {
      if (!existsSync(p)) continue;
      const data = JSON.parse(readFileSync(p, 'utf-8'));
      if (data && typeof data === 'object') {
        if (!best || (data.updatedTs || 0) > (best.updatedTs || 0)) {
          best = data;
        }
      }
    } catch {
      // 忽略损坏或并发写入瞬间
    }
  }
  return best;
}

/**
 * 创建带并发单飞锁 + 非阻塞 SWR 缓存 + 失败指数退避的会话标题拉取器。
 *
 * 根治问题：
 * - 永远不阻塞 /api/context 与 /api/conversations 轮询；
 * - 同一时刻最多 1 个 in-flight ListConversations 请求；
 * - 放宽超时至 8s（避免服务端大查询未完成就被 1.5s 强行掐断导致 FinWait2 堆积）；
 * - 无论超时、网络异常还是非 200，立即进入 30s -> 60s -> 120s -> 300s 指数退避冷却；
 * - 仅拉取最近 30 条活跃会话（includeArchived: false），大幅降低 language_server 内存开销。
 */
export function createTitleFetcher({
  fetchImpl = globalThis.fetch,
  nowFn = () => Date.now(),
  env = process.env,
  successTtlMs = 60_000,
  timeoutMs = 8_000,
  baseBackoffMs = 30_000,
  maxBackoffMs = 300_000,
  pageSize = 30,
} = {}) {
  let titleMap = new Map();
  let nextAllowedAt = 0;
  let consecutiveFailures = 0;
  let inFlight = null;

  function scheduleBackoff() {
    consecutiveFailures += 1;
    const delay = Math.min(maxBackoffMs, baseBackoffMs * (2 ** (consecutiveFailures - 1)));
    nextAllowedAt = nowFn() + delay;
  }

  function triggerRefreshIfNeeded() {
    if (inFlight) return inFlight;
    const now = nowFn();
    if (now < nextAllowedAt) return null;

    const addr = env.ANTIGRAVITY_LS_ADDRESS;
    const csrf = env.ANTIGRAVITY_CSRF_TOKEN;
    if (!addr || !csrf || typeof fetchImpl !== 'function') return null;

    // 启动瞬间即设定临时冷却，避免极端重入
    const task = (async () => {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), timeoutMs);
      try {
        const resp = await fetchImpl(`http://${addr}/product.v1.ConversationService/ListConversations`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Connect-Protocol-Version': '1',
            'x-antigravity-csrf-token': csrf,
          },
          body: JSON.stringify({ pageSize, includeArchived: false }),
          signal: controller.signal,
        });
        if (!resp.ok) {
          try {
            await resp.body?.cancel?.();
          } catch {
            // ignore
          }
          scheduleBackoff();
          return titleMap;
        }
        const json = await resp.json();
        const nextMap = new Map();
        for (const c of json?.conversations || []) {
          const title = c?.annotations?.title || c?.state?.summary || '';
          if (c?.id && title) nextMap.set(c.id, title);
        }
        titleMap = nextMap;
        consecutiveFailures = 0;
        nextAllowedAt = nowFn() + successTtlMs;
      } catch {
        // 超时或不可用时静默降级为本地首条消息摘要，并进入指数退避冷却
        scheduleBackoff();
      } finally {
        clearTimeout(timer);
        inFlight = null;
      }
      return titleMap;
    })();

    inFlight = task;
    return task;
  }

  return {
    /** 同步返回当前已缓存的标题映射，按需在后台触发单飞刷新（绝不阻塞主请求）。 */
    getTitles() {
      triggerRefreshIfNeeded();
      return titleMap;
    },
    /** 供测试或按需等待后台刷新结束。 */
    getInFlight() {
      return inFlight;
    },
    getState() {
      return {
        size: titleMap.size,
        nextAllowedAt,
        consecutiveFailures,
        hasInFlight: Boolean(inFlight),
      };
    },
  };
}

export function extractFallbackTitle(firstUserContent) {
  if (!firstUserContent) return '';
  let text = String(firstUserContent);
  const m = text.match(/<USER_REQUEST>\s*([\s\S]*?)\s*<\/USER_REQUEST>/i);
  if (m) text = m[1];
  text = text.replace(/\s+/g, ' ').trim();
  return text.length > 42 ? `${text.slice(0, 42)}…` : text;
}

function parseNonNegInt(val) {
  if (val === undefined || val === null || val === '') return 0;
  if (typeof val === 'boolean') return null;
  const n = Number(val);
  if (!Number.isFinite(n) || n < 0) return null;
  return Math.round(n);
}

function readTranscriptChunks(filePath, size) {
  if (size <= TAIL_CHUNK_BYTES) {
    return { headText: '', tailText: readFileSync(filePath, 'utf-8'), chunked: false };
  }
  const fd = openSync(filePath, 'r');
  try {
    const headLen = Math.min(HEAD_CHUNK_BYTES, size);
    const headBuf = Buffer.allocUnsafe(headLen);
    const headRead = readSync(fd, headBuf, 0, headLen, 0);

    const tailOffset = Math.max(0, size - TAIL_CHUNK_BYTES);
    const tailLen = size - tailOffset;
    const tailBuf = Buffer.allocUnsafe(tailLen);
    const tailRead = readSync(fd, tailBuf, 0, tailLen, tailOffset);

    return {
      headText: headBuf.subarray(0, headRead).toString('utf-8'),
      tailText: tailBuf.subarray(0, tailRead).toString('utf-8'),
      chunked: true,
    };
  } finally {
    closeSync(fd);
  }
}

export function parseTranscript(filePath, transcriptCache = new Map()) {
  let st;
  try {
    st = statSync(filePath);
  } catch {
    return null;
  }
  const key = `${st.mtimeMs}:${st.size}`;
  const cached = transcriptCache.get(filePath);
  if (cached && cached.key === key) {
    return cached.parsed;
  }

  let headText = '';
  let tailText = '';
  let chunked = false;
  try {
    ({ headText, tailText, chunked } = readTranscriptChunks(filePath, st.size));
  } catch {
    return null;
  }

  let firstUserText = '';
  if (chunked && headText) {
    for (const line of headText.split('\n')) {
      if (!line || !line.includes('"USER_INPUT"')) continue;
      try {
        const obj = JSON.parse(line);
        if (obj?.type === 'USER_INPUT' && obj.content) {
          firstUserText = extractFallbackTitle(obj.content);
          break;
        }
      } catch {
        // 头部最后半行可能被截断，忽略
      }
    }
  }

  let turnCount = 0;
  let stepCount = 0;
  let checkpointCount = 0;
  let lastModel = '';
  let lastEntry = null;
  const cumulative = { uncachedInputTokens: 0, cacheReadTokens: 0, outputTokens: 0 };
  const allSteps = [];

  const tailLines = tailText.split('\n');
  const startIdx = chunked ? 1 : 0; // 分块尾部首行可能是不完整半行
  for (let i = startIdx; i < tailLines.length; i++) {
    const line = tailLines[i];
    if (!line) continue;
    const hasUser = line.includes('"USER_INPUT"');
    const hasTok = line.includes('"input_tokens"');
    if (!hasUser && !hasTok) continue;

    let obj;
    try {
      obj = JSON.parse(line);
    } catch {
      continue;
    }
    if (!obj || typeof obj !== 'object') continue;

    if (obj.type === 'USER_INPUT') {
      turnCount += 1;
      if (!firstUserText && obj.content) {
        firstUserText = extractFallbackTitle(obj.content);
      }
    }

    if ('input_tokens' in obj && (obj.type === 'PLANNER_RESPONSE' || obj.type === 'CHECKPOINT')) {
      const uncached = parseNonNegInt(obj.input_tokens);
      const cachedTok = parseNonNegInt(obj.cache_read_tokens);
      const outputTok = parseNonNegInt(obj.output_tokens);
      if (uncached === null || cachedTok === null || outputTok === null) {
        continue;
      }
      const promptTok = uncached + cachedTok;
      const usedTok = promptTok + outputTok;
      const cacheHitRate = promptTok > 0 ? cachedTok / promptTok : 0;

      stepCount += 1;
      if (obj.type === 'CHECKPOINT') checkpointCount += 1;
      if (obj.model) lastModel = obj.model;

      cumulative.uncachedInputTokens += uncached;
      cumulative.cacheReadTokens += cachedTok;
      cumulative.outputTokens += outputTok;

      const entry = {
        stepIndex: obj.step_index ?? stepCount,
        type: obj.type,
        model: obj.model || lastModel || 'auto',
        usedTokens: usedTok,
        promptTokens: promptTok,
        uncachedInputTokens: uncached,
        cacheReadTokens: cachedTok,
        outputTokens: outputTok,
        cacheHitRate,
        createdAt: obj.created_at || null,
      };
      lastEntry = entry;
      allSteps.push(entry);
    }
  }

  const parsed = {
    mtimeMs: st.mtimeMs,
    sizeBytes: st.size,
    turnCount,
    stepCount,
    checkpointCount,
    firstUserText,
    lastModel: lastModel || 'auto',
    lastEntry,
    cumulative,
    history: allSteps.slice(-30),
  };

  if (transcriptCache.size > 80) {
    transcriptCache.clear();
  }
  transcriptCache.set(filePath, { key, parsed });
  return parsed;
}

export function listBrainTranscripts(env = process.env) {
  const brainDir = getBrainDir(env);
  if (!existsSync(brainDir)) return [];
  let entries = [];
  try {
    entries = readdirSync(brainDir, { withFileTypes: true });
  } catch {
    return [];
  }
  const list = [];
  for (const ent of entries) {
    if (!ent.isDirectory() || !ID_RE.test(ent.name)) continue;
    const tp = join(brainDir, ent.name, '.system_generated', 'logs', 'transcript.jsonl');
    try {
      const st = statSync(tp);
      list.push({ conversationId: ent.name, transcriptPath: tp, mtimeMs: st.mtimeMs });
    } catch {
      // 无日志目录跳过
    }
  }
  list.sort((a, b) => b.mtimeMs - a.mtimeMs);
  return list;
}

function isUsableExplicitTranscriptPath(p) {
  if (typeof p !== 'string') return false;
  const trimmed = p.trim();
  if (!trimmed) return false;
  if (extname(trimmed).toLowerCase() !== '.jsonl') return false;
  try {
    return statSync(trimmed).isFile();
  } catch {
    return false;
  }
}

export function resolveTargetConversation(requestedId, { pluginRoot, env = process.env } = {}) {
  const brainDir = getBrainDir(env);
  const active = readActiveState(pluginRoot, env);

  if (requestedId && ID_RE.test(requestedId)) {
    // 优先查 Hook 记录中该会话的显式路径（不依赖路径命名或大小写），其次默认 brain 路径
    const hookExplicit =
      active?.activeConversationId === requestedId
        ? active?.activeTranscriptPath
        : active?.sessions?.[requestedId]?.transcriptPath;
    if (isUsableExplicitTranscriptPath(hookExplicit)) {
      return { conversationId: requestedId, transcriptPath: hookExplicit.trim(), source: 'param' };
    }
    const tp = join(brainDir, requestedId, '.system_generated', 'logs', 'transcript.jsonl');
    if (existsSync(tp)) {
      return { conversationId: requestedId, transcriptPath: tp, source: 'param' };
    }
  }

  const transcripts = listBrainTranscripts(env);
  const latestFile = transcripts[0] || null;

  if (active?.activeConversationId && ID_RE.test(active.activeConversationId)) {
    const cid = active.activeConversationId;
    const explicitPath = isUsableExplicitTranscriptPath(active.activeTranscriptPath)
      ? active.activeTranscriptPath.trim()
      : '';
    const defaultPath = join(brainDir, cid, '.system_generated', 'logs', 'transcript.jsonl');
    const activePath = explicitPath || defaultPath;
    const activeTsMs = (active.updatedTs || 0) * 1000;

    if (existsSync(activePath)) {
      if (!latestFile || activeTsMs >= latestFile.mtimeMs - 2000) {
        return { conversationId: cid, transcriptPath: activePath, source: 'active_hook' };
      }
    } else if (!latestFile || activeTsMs >= latestFile.mtimeMs - 2000) {
      // 刚切换到尚无 transcript 的新会话时，不回退错配成旧会话日志
      return { conversationId: cid, transcriptPath: activePath, source: 'active_hook_pending' };
    }
  }

  if (latestFile) {
    return {
      conversationId: latestFile.conversationId,
      transcriptPath: latestFile.transcriptPath,
      source: 'latest_mtime',
    };
  }
  return null;
}

// 精准匹配运行当前插件 HUD 脚本的 Python 解释器进程（排除探测进程自身、编辑器与 --self-test）
// 使用换行符分隔完整语句，绝不在 -and 后插入分号导致 PowerShell 语法报错。
export const PS_FIND_HUD_PROCS = [
  '$target = [System.IO.Path]::GetFullPath($env:AGY_HUD_SCRIPT).ToLowerInvariant()',
  '$procs = Get-CimInstance Win32_Process | Where-Object {',
  '  $_.ProcessId -ne $PID -and',
  "  $_.Name -match '^(pythonw?|pyw?)\\.exe$' -and",
  '  $_.CommandLine -and',
  "  $_.CommandLine -notmatch '(^|\\s)--self-test(\\s|$)' -and",
  "  $_.CommandLine.ToLowerInvariant().Replace('/', '\\').Contains($target)",
  '}',
].join('\n');

export function buildHudProbeCommand() {
  return `${PS_FIND_HUD_PROCS}\nif ($procs) { '1' } else { '0' }`;
}

export function buildHudStopCommand() {
  return `${PS_FIND_HUD_PROCS}\n$procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }`;
}

export function createHudController({
  hudScriptPath,
  supported = process.platform === 'win32',
  execPsImpl = null,
  spawnImpl = null,
  sleepFn = (ms) => new Promise((r) => setTimeout(r, ms)),
  nowFn = () => Date.now(),
} = {}) {
  let hudStatusCache = { checkedAt: 0, running: false, ok: true };

  function defaultExecPs(command) {
    if (!supported) return Promise.resolve({ ok: false, stdout: '', error: 'unsupported-platform' });
    return new Promise((resolve) => {
      execFile(
        'powershell.exe',
        ['-NoProfile', '-WindowStyle', 'Hidden', '-Command', command],
        {
          timeout: 4000,
          windowsHide: true,
          env: { ...process.env, AGY_HUD_SCRIPT: hudScriptPath },
        },
        (err, stdout, stderr) => {
          if (err) {
            return resolve({
              ok: false,
              stdout: String(stdout || '').trim(),
              error: err.killed ? 'ps-timeout' : (String(stderr || err.message || 'ps-error').trim()),
            });
          }
          resolve({ ok: true, stdout: String(stdout || '').trim() });
        },
      );
    });
  }

  function defaultSpawnHud(exe) {
    return new Promise((resolve) => {
      try {
        const child = spawn(exe, ['-B', hudScriptPath], {
          detached: true,
          stdio: 'ignore',
          windowsHide: true,
          env: { ...process.env, PYTHONDONTWRITEBYTECODE: '1' },
        });
        let settled = false;
        child.once('error', () => {
          if (!settled) {
            settled = true;
            resolve(false);
          }
        });
        setTimeout(() => {
          if (!settled) {
            settled = true;
            child.unref();
            resolve(true);
          }
        }, 250);
      } catch {
        resolve(false);
      }
    });
  }

  const runPs = execPsImpl || defaultExecPs;
  const runSpawn = spawnImpl || defaultSpawnHud;

  async function probeHud(force = false) {
    if (!supported) {
      return { supported: false, ok: false, running: false, reason: 'windows-only' };
    }
    const now = nowFn();
    if (!force && hudStatusCache.ok && now - hudStatusCache.checkedAt < 2000) {
      return { supported: true, ok: true, running: hudStatusCache.running };
    }
    const res = await runPs(buildHudProbeCommand());
    if (!res || !res.ok || (res.stdout !== '1' && res.stdout !== '0')) {
      return {
        supported: true,
        ok: false,
        running: hudStatusCache.running,
        error: res?.error || 'probe-failed',
      };
    }
    const running = res.stdout === '1';
    hudStatusCache = { checkedAt: now, running, ok: true };
    return { supported: true, ok: true, running };
  }

  async function startHud() {
    if (!supported) {
      return { supported: false, ok: false, running: false, error: 'unsupported-platform' };
    }
    if (!existsSync(hudScriptPath)) {
      return { supported: true, ok: false, running: false, error: 'hud-script-missing' };
    }
    const pre = await probeHud(true);
    if (pre.ok && pre.running) {
      return { supported: true, ok: true, running: true };
    }
    const spawned = (await runSpawn('pythonw')) || (await runSpawn('python'));
    if (!spawned) {
      return { supported: true, ok: false, running: false, error: 'spawn-failed' };
    }
    let lastProbe = null;
    for (let i = 0; i < 6; i++) {
      await sleepFn(250);
      lastProbe = await probeHud(true);
      if (lastProbe.ok && lastProbe.running) {
        return { supported: true, ok: true, running: true };
      }
    }
    return {
      supported: true,
      ok: false,
      running: false,
      error: lastProbe && !lastProbe.ok ? 'start-probe-failed' : 'start-unconfirmed',
    };
  }

  async function stopHud() {
    if (!supported) {
      return { supported: false, ok: false, running: false, error: 'unsupported-platform' };
    }
    const stopRes = await runPs(buildHudStopCommand());
    let lastProbe = null;
    for (let i = 0; i < 6; i++) {
      await sleepFn(200);
      lastProbe = await probeHud(true);
      // 仅当查询明确成功且结果为空 ('0') 时，才确认 HUD 已退出
      if (lastProbe.ok && !lastProbe.running) {
        return { supported: true, ok: true, running: false };
      }
    }
    if (!stopRes?.ok || (lastProbe && !lastProbe.ok)) {
      return {
        supported: true,
        ok: false,
        running: lastProbe ? lastProbe.running : hudStatusCache.running,
        error: 'stop-probe-failed',
      };
    }
    return { supported: true, ok: false, running: true, error: 'stop-unconfirmed' };
  }

  return { probeHud, startHud, stopHud };
}
