/**
 * Antigravity Context Window Meter Sidecar Backend.
 *
 * 只读扫描本地 brain/<conversation-id>/.system_generated/logs/transcript.jsonl
 * 与插件运行时 active_state.json，提供毫秒级缓存的上下文窗口实时统计与会话列表。
 */
import { execFile, spawn } from 'node:child_process';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp } from 'sidecar_sdk';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = dirname(dirname(__dirname));
const ID_RE = /^[0-9a-f-]{8,}$/i;

const transcriptCache = new Map(); // path -> { key, parsed }
let lsTitleCache = { fetchedAt: 0, map: new Map() };

function getAppDataDir() {
  const envDir = process.env.ANTIGRAVITY_APP_DATA_DIR || process.env.AGENT_APP_DATA_DIR;
  if (envDir) return envDir;
  const sidecarData = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR;
  if (sidecarData) {
    for (let d = sidecarData; d !== dirname(d); d = dirname(d)) {
      if (basename(d) === 'sidecar_data') return dirname(d);
    }
  }
  const home = process.env.USERPROFILE || process.env.HOME || homedir();
  return join(home, '.gemini', 'antigravity');
}

function getBrainDir() {
  return join(getAppDataDir(), 'brain');
}

function loadPluginConfig() {
  const defaults = {
    inline_mode: 'every_turn',
    warn_ratio: 0.75,
    comfort_tokens: 300000,
    model_limits: { claude: 200000, gemini: 1000000, deepseek: 1000000, default: 1000000 },
  };
  try {
    const raw = readFileSync(join(PLUGIN_ROOT, 'config.json'), 'utf-8');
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

function resolveModelLimit(modelName, cfg, overrideLimit) {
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

function readActiveState() {
  const candidates = [];
  if (process.env.PLUGIN_DATA) {
    candidates.push(join(process.env.PLUGIN_DATA, 'active_state.json'));
  }
  candidates.push(join(PLUGIN_ROOT, '.runtime', 'active_state.json'));
  candidates.push(join(getAppDataDir(), 'plugin_data', 'context-window', 'active_state.json'));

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

async function fetchConversationTitles() {
  const now = Date.now();
  if (now - lsTitleCache.fetchedAt < 5000) {
    return lsTitleCache.map;
  }
  const addr = process.env.ANTIGRAVITY_LS_ADDRESS;
  const csrf = process.env.ANTIGRAVITY_CSRF_TOKEN;
  if (!addr || !csrf) return lsTitleCache.map;

  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 1500);
    const resp = await fetch(`http://${addr}/product.v1.ConversationService/ListConversations`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Connect-Protocol-Version': '1',
        'x-antigravity-csrf-token': csrf,
      },
      body: JSON.stringify({ pageSize: 60, includeArchived: true }),
      signal: controller.signal,
    });
    clearTimeout(timer);
    if (resp.ok) {
      const json = await resp.json();
      const map = new Map();
      for (const c of json.conversations || []) {
        const title = c?.annotations?.title || c?.state?.summary || '';
        if (c?.id && title) map.set(c.id, title);
      }
      lsTitleCache = { fetchedAt: now, map };
    }
  } catch {
    // Language Server 不可用时静默降级为本地首条消息摘要
  }
  return lsTitleCache.map;
}

function extractFallbackTitle(firstUserContent) {
  if (!firstUserContent) return '';
  let text = String(firstUserContent);
  const m = text.match(/<USER_REQUEST>\s*([\s\S]*?)\s*<\/USER_REQUEST>/i);
  if (m) text = m[1];
  text = text.replace(/\s+/g, ' ').trim();
  return text.length > 42 ? `${text.slice(0, 42)}…` : text;
}

function parseTranscript(filePath) {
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

  let raw = '';
  try {
    raw = readFileSync(filePath, 'utf-8');
  } catch {
    return null;
  }

  let turnCount = 0;
  let stepCount = 0;
  let checkpointCount = 0;
  let firstUserText = '';
  let lastModel = '';
  let lastEntry = null;
  const cumulative = { uncachedInputTokens: 0, cacheReadTokens: 0, outputTokens: 0 };
  const allSteps = [];

  for (const line of raw.split('\n')) {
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
      const uncached = Number(obj.input_tokens || 0);
      const cachedTok = Number(obj.cache_read_tokens || 0);
      const outputTok = Number(obj.output_tokens || 0);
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

function listBrainTranscripts() {
  const brainDir = getBrainDir();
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

function resolveTargetConversation(requestedId) {
  const brainDir = getBrainDir();
  if (requestedId && ID_RE.test(requestedId)) {
    const tp = join(brainDir, requestedId, '.system_generated', 'logs', 'transcript.jsonl');
    if (existsSync(tp)) {
      return { conversationId: requestedId, transcriptPath: tp, source: 'param' };
    }
  }

  const transcripts = listBrainTranscripts();
  const latestFile = transcripts[0] || null;
  const active = readActiveState();

  if (active?.activeConversationId && ID_RE.test(active.activeConversationId)) {
    const cid = active.activeConversationId;
    const activePath =
      typeof active.activeTranscriptPath === 'string' &&
      active.activeTranscriptPath.includes(cid) &&
      existsSync(active.activeTranscriptPath)
        ? active.activeTranscriptPath
        : join(brainDir, cid, '.system_generated', 'logs', 'transcript.jsonl');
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

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

app.api('/api/context', async (data) => {
  const cfg = loadPluginConfig();
  const followActive = data.followActive === '1' || data.followActive === 'true';
  const reqId = followActive ? '' : (data.conversationId || app.config.conversationId || '');
  const target = resolveTargetConversation(reqId);

  if (!target) {
    return { exists: false, error: 'no-transcript', config: cfg };
  }

  const parsed = parseTranscript(target.transcriptPath);
  if (!parsed) {
    return { exists: false, conversationId: target.conversationId, error: 'unreadable' };
  }

  const titles = await fetchConversationTitles();
  const title = titles.get(target.conversationId) || parsed.firstUserText || target.conversationId.slice(0, 8);
  const last = parsed.lastEntry;
  const model = last?.model || parsed.lastModel || 'auto';
  const limitTokens = resolveModelLimit(model, cfg, data.limitOverride);
  const usedTokens = last?.usedTokens || 0;
  const usageRatio = limitTokens > 0 ? usedTokens / limitTokens : 0;

  return {
    exists: true,
    conversationId: target.conversationId,
    source: target.source,
    title,
    model,
    usedTokens,
    limitTokens,
    usageRatio,
    promptTokens: last?.promptTokens || 0,
    uncachedInputTokens: last?.uncachedInputTokens || 0,
    cacheReadTokens: last?.cacheReadTokens || 0,
    outputTokens: last?.outputTokens || 0,
    cacheHitRate: last?.cacheHitRate || 0,
    isPostCheckpoint: last?.type === 'CHECKPOINT',
    turnCount: parsed.turnCount,
    stepCount: parsed.stepCount,
    checkpointCount: parsed.checkpointCount,
    cumulative: parsed.cumulative,
    history: parsed.history,
    updatedAt: new Date(parsed.mtimeMs).toISOString(),
    comfortTokens: Number(cfg.comfort_tokens || 300000),
    warnRatio: Number(cfg.warn_ratio || 0.75),
  };
}, 'GET');

app.api('/api/conversations', async () => {
  const cfg = loadPluginConfig();
  const titles = await fetchConversationTitles();
  const transcripts = listBrainTranscripts().slice(0, 25);
  const active = readActiveState();

  const items = [];
  for (const item of transcripts) {
    const parsed = parseTranscript(item.transcriptPath);
    if (!parsed || !parsed.lastEntry) continue;
    const model = parsed.lastEntry.model || parsed.lastModel || 'auto';
    const limitTokens = resolveModelLimit(model, cfg, 0);
    const usedTokens = parsed.lastEntry.usedTokens;
    items.push({
      conversationId: item.conversationId,
      title: titles.get(item.conversationId) || parsed.firstUserText || item.conversationId.slice(0, 8),
      model,
      usedTokens,
      limitTokens,
      usageRatio: limitTokens > 0 ? usedTokens / limitTokens : 0,
      cacheHitRate: parsed.lastEntry.cacheHitRate,
      turnCount: parsed.turnCount,
      stepCount: parsed.stepCount,
      isActive: active?.activeConversationId === item.conversationId,
      updatedAt: new Date(item.mtimeMs).toISOString(),
    });
  }
  return { conversations: items, activeConversationId: active?.activeConversationId || '' };
}, 'GET');

const HUD_SCRIPT_PATH = join(PLUGIN_ROOT, 'hud', 'context_hud.pyw');
const HUD_SUPPORTED = process.platform === 'win32';
let hudStatusCache = { checkedAt: 0, running: false };

// 精准匹配运行当前插件 HUD 脚本的 Python 解释器进程（排除探测进程自身、编辑器与 --self-test）
const PS_FIND_HUD_PROCS = [
  "$target = [System.IO.Path]::GetFullPath($env:AGY_HUD_SCRIPT).ToLowerInvariant()",
  "$procs = Get-CimInstance Win32_Process | Where-Object {",
  "  $_.ProcessId -ne $PID -and",
  "  $_.Name -match '^(pythonw?|pyw?)\\.exe$' -and",
  "  $_.CommandLine -and",
  "  $_.CommandLine -notmatch '(^|\\s)--self-test(\\s|$)' -and",
  "  $_.CommandLine.ToLowerInvariant().Replace('/', '\\').Contains($target)",
  "}",
].join('; ');

function execPs(command) {
  if (!HUD_SUPPORTED) return Promise.resolve('');
  return new Promise((resolve) => {
    execFile(
      'powershell.exe',
      ['-NoProfile', '-WindowStyle', 'Hidden', '-Command', command],
      {
        timeout: 4000,
        windowsHide: true,
        env: { ...process.env, AGY_HUD_SCRIPT: HUD_SCRIPT_PATH },
      },
      (err, stdout) => {
        if (err) return resolve('');
        resolve(String(stdout || '').trim());
      },
    );
  });
}

async function isHudRunning(force = false) {
  if (!HUD_SUPPORTED) return false;
  const now = Date.now();
  if (!force && now - hudStatusCache.checkedAt < 2000) {
    return hudStatusCache.running;
  }
  const out = await execPs(`${PS_FIND_HUD_PROCS}; if ($procs) { '1' } else { '0' }`);
  const running = out === '1';
  hudStatusCache = { checkedAt: now, running };
  return running;
}

function spawnHudExecutable(exe) {
  return new Promise((resolve) => {
    try {
      const child = spawn(exe, [HUD_SCRIPT_PATH], {
        detached: true,
        stdio: 'ignore',
        windowsHide: true,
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

async function startHud() {
  if (!HUD_SUPPORTED) {
    return { supported: false, running: false, error: 'unsupported-platform' };
  }
  if (!existsSync(HUD_SCRIPT_PATH)) {
    return { supported: true, running: false, error: 'hud-script-missing' };
  }
  if (await isHudRunning(true)) {
    return { supported: true, running: true };
  }
  const ok = (await spawnHudExecutable('pythonw')) || (await spawnHudExecutable('python'));
  if (!ok) return { supported: true, running: false, error: 'spawn-failed' };
  for (let i = 0; i < 6; i++) {
    await new Promise((r) => setTimeout(r, 250));
    if (await isHudRunning(true)) {
      return { supported: true, running: true };
    }
  }
  return { supported: true, running: false, error: 'start-unconfirmed' };
}

async function stopHud() {
  if (!HUD_SUPPORTED) {
    return { supported: false, running: false, error: 'unsupported-platform' };
  }
  await execPs(
    `${PS_FIND_HUD_PROCS}; $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }`,
  );
  for (let i = 0; i < 6; i++) {
    await new Promise((r) => setTimeout(r, 200));
    const stillRunning = await isHudRunning(true);
    if (!stillRunning) {
      return { supported: true, running: false };
    }
  }
  return { supported: true, running: true, error: 'stop-unconfirmed' };
}

app.api('/api/hud', async () => {
  if (!HUD_SUPPORTED) {
    return { supported: false, running: false, reason: 'windows-only' };
  }
  return { supported: true, running: await isHudRunning(false) };
}, 'GET');

app.api('/api/hud', async (data) => {
  if (!HUD_SUPPORTED) {
    return { supported: false, running: false, error: 'unsupported-platform' };
  }
  const action = String(data?.action || 'toggle');
  const current = await isHudRunning(true);
  if (action === 'start' || (action === 'toggle' && !current)) {
    return startHud();
  }
  if (action === 'stop' || (action === 'toggle' && current)) {
    return stopHud();
  }
  return { supported: true, running: current };
}, 'POST');

app.run();
