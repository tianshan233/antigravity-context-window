/**
 * Antigravity Context Window Meter Sidecar Backend.
 *
 * 只读扫描本地 brain/<conversation-id>/.system_generated/logs/transcript.jsonl
 * 与插件运行时 active_state.json，提供毫秒级缓存的上下文窗口实时统计与会话列表。
 */
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp } from 'sidecar_sdk';
import {
  createHudController,
  createTitleFetcher,
  listBrainTranscripts,
  loadPluginConfig,
  parseTranscript,
  readActiveState,
  resolveModelLimit,
  resolveTargetConversation,
} from './core.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PLUGIN_ROOT = dirname(dirname(__dirname));
const HUD_SCRIPT_PATH = join(PLUGIN_ROOT, 'hud', 'context_hud.pyw');

const transcriptCache = new Map();
const titleFetcher = createTitleFetcher();
const hudController = createHudController({ hudScriptPath: HUD_SCRIPT_PATH });

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

app.api('/api/context', async (data) => {
  const cfg = loadPluginConfig(PLUGIN_ROOT);
  const followActive = data.followActive === '1' || data.followActive === 'true';
  const reqId = followActive ? '' : (data.conversationId || app.config.conversationId || '');
  const target = resolveTargetConversation(reqId, { pluginRoot: PLUGIN_ROOT });

  if (!target) {
    return { exists: false, error: 'no-transcript', config: cfg };
  }

  if (target.source === 'active_hook_pending') {
    return {
      exists: false,
      pending: true,
      conversationId: target.conversationId,
      source: target.source,
      config: cfg,
    };
  }

  const parsed = parseTranscript(target.transcriptPath, transcriptCache);
  if (!parsed) {
    return {
      exists: false,
      conversationId: target.conversationId,
      source: target.source,
      error: 'unreadable',
      config: cfg,
    };
  }

  const titles = titleFetcher.getTitles();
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
  const cfg = loadPluginConfig(PLUGIN_ROOT);
  const titles = titleFetcher.getTitles();
  const transcripts = listBrainTranscripts().slice(0, 25);
  const active = readActiveState(PLUGIN_ROOT);

  const items = [];
  for (const item of transcripts) {
    const parsed = parseTranscript(item.transcriptPath, transcriptCache);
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

app.api('/api/hud', async () => {
  return hudController.probeHud(false);
}, 'GET');

app.api('/api/hud', async (data) => {
  const action = String(data?.action || 'toggle');
  if (action === 'start') {
    return hudController.startHud();
  }
  if (action === 'stop') {
    return hudController.stopHud();
  }
  const current = await hudController.probeHud(true);
  if (!current.supported) {
    return { supported: false, ok: false, running: false, error: 'unsupported-platform' };
  }
  if (!current.ok) {
    return { supported: true, ok: false, running: current.running, error: current.error || 'probe-failed' };
  }
  if (action === 'toggle') {
    return current.running ? hudController.stopHud() : hudController.startHud();
  }
  return current;
}, 'POST');

app.run();
