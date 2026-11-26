'use strict';

const $ = (selector, root) => (root || document).querySelector(selector);
const $$ = (selector, root) => Array.from((root || document).querySelectorAll(selector));

const state = {
  data: null,
  activeId: null,
  recipient: 'all',
  work: false,
  ws: null,
  connected: false,
  reconnectTimer: null,
  refreshTimer: null,
  eventsByConv: {},
  notified: new Set(),
  inspectorHidden: false,
  sidebarOpen: false,
  addNewToConv: null,
  memory: null,
  memoryTab: 'summary',
  memoryPersonaId: '',
  memoryPreview: null,
  mentionOpen: false,
  mentionStart: null,
  mentionEnd: null,
  mentionIndex: 0,
  approvalQueue: [],
  approvalActive: null,
  approvalSeen: new Set(),
  usageOpen: false,
  usageView: {
    conversationId: null,
    personaId: 'all',
    round: 'all',
    entryPage: 1,
    entryPageSize: 10,
  },
};

const SUGGESTIONS = [
  { title: '技术方案评审', text: '请评审这个技术方案：目标、约束、风险和最小可行实现分别是什么？' },
  { title: '把想法拆成任务', text: '把这个想法拆成 5 个可执行任务，标注优先级、依赖和验收标准。' },
  { title: '找漏洞', text: '请从失败场景出发，找出这个方案最可能翻车的 5 个地方，并给出替代方案。' },
];

function escapeHtml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function safeColor(value) {
  return /^#[0-9a-fA-F]{3,8}$/.test(String(value || '')) ? value : '#7c9cff';
}

function fmtTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

function fmtDuration(seconds) {
  const value = Number(seconds || 0);
  if (!value) return '';
  if (value < 10) return value.toFixed(1) + 's';
  return Math.round(value) + 's';
}

function usageTotalTokens(usage) {
  if (!usage) return 0;
  const explicitTotal = Number(usage.total_tokens || 0);
  const input = Number(usage.input_tokens || 0);
  const output = Number(usage.output_tokens || 0);
  return Math.max(0, explicitTotal || (input + output));
}

function fmtTokenCount(value) {
  const n = Math.max(0, Number(value || 0));
  return n.toLocaleString('zh-CN');
}

function fmtCompactTokens(value) {
  const n = Math.max(0, Number(value || 0));
  if (n >= 1000000) return (n / 1000000).toFixed(n >= 2000000 ? 0 : 1) + 'M';
  if (n >= 10000) return (n / 1000).toFixed(n >= 100000 ? 0 : 1) + 'K';
  return fmtTokenCount(n);
}

function usageCurrencyMeta() {
  const currency = String((state.data && state.data.settings && state.data.settings.usage_currency) || 'CNY').toUpperCase();
  return currency === 'USD'
    ? { code: 'USD', symbol: '$' }
    : { code: 'CNY', symbol: '¥' };
}

function fmtMoney(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return '';
  const currency = usageCurrencyMeta();
  const digits = Math.abs(number) < 0.01 && number !== 0 ? 4 : 2;
  return currency.symbol + number.toFixed(digits);
}

function resolvedUsageModel(model) {
  const value = String(model || '').trim();
  if (value && value !== 'inherit' && value !== 'codex') return value;
  return String((state.data && state.data.models && state.data.models.default_model) || value || '');
}

function estimateUsageCost(model, usage) {
  if (!usage || !state.data) return { cost: null, price: null, model: resolvedUsageModel(model) };
  const resolvedModel = resolvedUsageModel(model);
  const prices = (state.data.settings && state.data.settings.model_prices) || {};
  const price = prices[resolvedModel];
  if (!price) return { cost: null, price: null, model: resolvedModel };
  const input = Number(usage.input_tokens || 0);
  const cached = Math.min(Number(usage.cached_input_tokens || 0), input);
  const cacheWrite = Number(usage.cache_write_input_tokens || 0);
  const output = Number(usage.output_tokens || 0);
  const inputRate = Number(price.input || 0);
  const cachedRate = price.cached_input === '' || price.cached_input == null
    ? inputRate
    : Number(price.cached_input || 0);
  const outputRate = Number(price.output || 0);
  const cost = ((input - cached) / 1000000) * inputRate
    + (cached / 1000000) * cachedRate
    + (cacheWrite / 1000000) * inputRate
    + (output / 1000000) * outputRate;
  return { cost, price, model: resolvedModel };
}

function shortModel(model) {
  const value = String(model || 'inherit');
  if (value.length <= 24) return value;
  return value.slice(0, 21) + '…';
}

function toast(text, level) {
  const stack = $('#toast-stack');
  if (!stack) return;
  const el = document.createElement('div');
  el.className = 'toast ' + (level || 'info');
  el.textContent = text;
  stack.appendChild(el);
  setTimeout(() => {
    el.style.opacity = '0';
    el.style.transform = 'translateY(6px)';
    el.style.transition = 'opacity .2s, transform .2s';
    setTimeout(() => el.remove(), 240);
  }, 4400);
}

async function api(path, options) {
  const opts = Object.assign({ method: 'GET' }, options || {});
  opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
  const response = await fetch(path, opts);
  if (!response.ok) {
    let detail = '';
    try {
      const body = await response.json();
      detail = body.detail || body.message || '';
    } catch (_) {
      detail = await response.text();
    }
    throw new Error(detail || ('HTTP ' + response.status));
  }
  if (response.status === 204) return null;
  return response.json();
}

function getConv() {
  if (!state.data || !state.data.conversations) return null;
  return state.data.conversations.find((conv) => conv.id === state.activeId) || null;
}

function getPersona(id) {
  if (id === '__codex__') {
    return {
      id: '__codex__',
      name: 'Codex 执行者',
      emoji: '⚡',
      color: '#8ef0c0',
      role: '接手圆桌讨论并把共识落成实际改动',
      model: '',
      max_chars: 800,
      can_delegate: true,
    };
  }
  if (!state.data) return null;
  return state.data.personas.find((persona) => persona.id === id) || null;
}

function personaRuntimeLabel(persona) {
  if (!persona) return '';
  if ((persona.provider || 'codex') === 'gemini_web') {
    const mode = findGeminiMode(persona.gemini_model);
    let label = mode ? (mode.sublabel || mode.label || 'Gemini') : 'Gemini 网页';
    const level = geminiModes().levels.find((item) => item.id === persona.gemini_thinking);
    if (level) label += ' · ' + level.label;
    return label;
  }
  return shortModel(persona.model || (state.data && state.data.settings.default_model) || 'inherit');
}

function participants(conv) {
  if (!conv || !state.data) return [];
  return conv.participant_ids.map(getPersona).filter(Boolean);
}

function usagePersonaForMessage(message, conv) {
  const meta = message.meta || {};
  const personaId = meta.parent_persona_id || message.persona_id || '__unknown__';
  const persona = getPersona(personaId);
  if (persona) {
    return {
      id: persona.id,
      name: persona.name || message.name || 'AI',
      emoji: persona.emoji || '🤖',
      color: safeColor(persona.color),
      provider: meta.provider || persona.provider || 'codex',
    };
  }
  const snapshot = meta.persona_snapshot || {};
  if (snapshot.id && (!personaId || personaId === snapshot.id)) {
    return {
      id: snapshot.id,
      name: snapshot.name || message.name || 'AI',
      emoji: snapshot.emoji || '🤖',
      color: safeColor(snapshot.color),
      provider: meta.provider || snapshot.provider || 'codex',
    };
  }
  const fallbackName = meta.parent_persona_id
    ? String(message.name || 'AI').replace(/\s*·\s*子代理\s*$/, '')
    : (message.name || 'AI');
  return {
    id: personaId,
    name: fallbackName,
    emoji: '🤖',
    color: '#7c9cff',
    provider: meta.provider || 'codex',
  };
}

function messageUsageInfo(message, conv) {
  if (!message || message.role !== 'assistant') return null;
  const meta = message.meta || {};
  const usage = meta.usage || {};
  const total = usageTotalTokens(usage);
  if (!total) return null;
  const role = usagePersonaForMessage(message, conv);
  const provider = String(meta.provider || role.provider || 'codex').toLowerCase();
  if (provider === 'gemini_web') return null;
  const costInfo = estimateUsageCost(meta.model, usage);
  return {
    id: message.id,
    role,
    usage,
    total,
    input: Number(usage.input_tokens || 0),
    output: Number(usage.output_tokens || 0),
    cached: Number(usage.cached_input_tokens || 0),
    cacheWrite: Number(usage.cache_write_input_tokens || 0),
    reasoning: Number(usage.reasoning_output_tokens || 0),
    model: costInfo.model || meta.model || '',
    cost: costInfo.cost,
    provider,
    created_at: message.created_at,
    subagent: Boolean(meta.parent_persona_id || meta.kind === 'subagent'),
  };
}

function conversationUsageSnapshot(conv) {
  const result = {
    entries: [],
    roleTotals: {},
    rounds: [],
    roundCount: 0,
    total: 0,
    input: 0,
    output: 0,
    cached: 0,
    cost: 0,
    pricedCalls: 0,
    unpricedCalls: 0,
  };
  if (!conv) return result;
  let round = 0;
  let roundPrompt = '';
  const roundMap = new Map();
  for (const message of conv.messages || []) {
    const meta = message.meta || {};
    if (message.role === 'user') {
      round += 1;
      roundPrompt = String(message.content || '').replace(/\s+/g, ' ').trim();
      if (!roundMap.has(round)) {
        roundMap.set(round, {
          index: round,
          prompt: roundPrompt,
          created_at: message.created_at,
          total: 0,
          input: 0,
          output: 0,
          cost: 0,
          pricedCalls: 0,
          unpricedCalls: 0,
          roles: {},
        });
      }
      continue;
    }
    if (message.role !== 'assistant' || !meta.usage) continue;
    const info = messageUsageInfo(message, conv);
    if (!info) continue;
    const effectiveRound = Math.max(1, round);
    if (!roundMap.has(effectiveRound)) {
      roundMap.set(effectiveRound, {
        index: effectiveRound,
        prompt: roundPrompt,
        created_at: message.created_at,
        total: 0,
        input: 0,
        output: 0,
        cost: 0,
        pricedCalls: 0,
        unpricedCalls: 0,
        roles: {},
      });
    }
    const roundInfo = roundMap.get(effectiveRound);
    const entry = { ...info, round: effectiveRound, roundPrompt };
    result.entries.push(entry);
    result.total += entry.total;
    result.input += entry.input;
    result.output += entry.output;
    result.cached += entry.cached;
    const roleKey = entry.role.id;
    if (!result.roleTotals[roleKey]) {
      result.roleTotals[roleKey] = {
        role: entry.role,
        calls: 0,
        total: 0,
        input: 0,
        output: 0,
        cached: 0,
        cost: 0,
        pricedCalls: 0,
        unpricedCalls: 0,
      };
    }
    const roleTotal = result.roleTotals[roleKey];
    roleTotal.calls += 1;
    roleTotal.total += entry.total;
    roleTotal.input += entry.input;
    roleTotal.output += entry.output;
    roleTotal.cached += entry.cached;
    roundInfo.total += entry.total;
    roundInfo.input += entry.input;
    roundInfo.output += entry.output;
    if (!roundInfo.roles[roleKey]) {
      roundInfo.roles[roleKey] = { role: entry.role, total: 0, calls: 0 };
    }
    roundInfo.roles[roleKey].total += entry.total;
    roundInfo.roles[roleKey].calls += 1;
    if (entry.cost == null) {
      result.unpricedCalls += 1;
      roleTotal.unpricedCalls += 1;
      roundInfo.unpricedCalls += 1;
    } else {
      result.pricedCalls += 1;
      result.cost += entry.cost;
      roleTotal.pricedCalls += 1;
      roleTotal.cost += entry.cost;
      roundInfo.pricedCalls += 1;
      roundInfo.cost += entry.cost;
    }
  }
  result.roundCount = roundMap.size ? Math.max(...roundMap.keys()) : 0;
  result.rounds = Array.from(roundMap.values()).sort((a, b) => a.index - b.index);
  return result;
}

function roleUsageTotals(conv) {
  return conversationUsageSnapshot(conv).roleTotals;
}

function runState(convId) {
  if (!state.data || !state.data.run_states) return { running: false };
  return state.data.run_states[convId] || { running: false };
}

function upsertMessage(conv, message) {
  if (!conv || !message) return;
  const idx = conv.messages.findIndex((item) => item.id === message.id);
  if (idx >= 0) conv.messages[idx] = message;
  else conv.messages.push(message);
}

function findMessage(messageId) {
  const conv = getConv();
  if (!conv) return null;
  return conv.messages.find((message) => message.id === messageId) || null;
}

function pushEvent(text, cls) {
  const conv = getConv();
  if (!conv) return;
  const list = state.eventsByConv[conv.id] || (state.eventsByConv[conv.id] = []);
  const now = new Date();
  list.push({
    time: now.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' }),
    text: String(text || ''),
    cls: cls || '',
  });
  if (list.length > 120) list.splice(0, list.length - 120);
  renderInspector();
}

function setConnection(mode) {
  const el = $('#connection-state');
  if (!el) return;
  el.className = 'connection ' + (mode || '');
  const label = el.querySelector('span');
  if (label) label.textContent = mode === 'online' ? '本地已连接' : (mode === 'offline' ? '连接断开' : '连接中');
}

/* ---------- markdown ---------- */

function renderMarkdown(source) {
  let text = String(source || '');
  const codeBlocks = [];
  const fence = String.fromCharCode(96, 96, 96);
  const codeFence = new RegExp(fence + '([\\w-]*)\\n([\\s\\S]*?)' + fence, 'g');
  text = text.replace(codeFence, (_, lang, code) => {
    const idx = codeBlocks.length;
    codeBlocks.push('<pre><code data-lang="' + escapeHtml(lang) + '">' + escapeHtml(code) + '</code></pre>');
    return '\n%%%CODEBLOCK' + idx + '%%%\n';
  });
  text = escapeHtml(text);
  const tick = String.fromCharCode(96);
  const inlineCode = new RegExp(tick + '([^' + tick + '\\n]+)' + tick, 'g');
  text = text.replace(inlineCode, (_, code) => '<code>' + code + '</code>');
  text = text.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  text = text.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
  text = text.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
  text = text.replace(/@([^\s@，。！？、,.;:：]+)/g, '<span class="mention">@$1</span>');

  const lines = text.split('\n');
  const out = [];
  let paragraph = [];
  let listItems = [];
  let listType = '';

  function flushParagraph() {
    if (paragraph.length) {
      out.push('<p>' + paragraph.join('<br>') + '</p>');
      paragraph = [];
    }
  }
  function flushList() {
    if (listItems.length) {
      out.push('<' + listType + '>' + listItems.join('') + '</' + listType + '>');
      listItems = [];
      listType = '';
    }
  }
  function flushAll() {
    flushParagraph();
    flushList();
  }

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      flushAll();
      continue;
    }
    if (/^%%%CODEBLOCK\d+%%%$/.test(trimmed)) {
      flushAll();
      out.push(trimmed);
      continue;
    }
    const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      flushAll();
      const level = heading[1].length;
      out.push('<h' + level + '>' + heading[2] + '</h' + level + '>');
      continue;
    }
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      flushAll();
      out.push('<hr>');
      continue;
    }
    if (/^>\s?/.test(trimmed)) {
      flushAll();
      out.push('<blockquote>' + trimmed.replace(/^>\s?/, '') + '</blockquote>');
      continue;
    }
    const unordered = trimmed.match(/^[-*+]\s+(.+)$/);
    if (unordered) {
      flushParagraph();
      if (listType !== 'ul') {
        flushList();
        listType = 'ul';
      }
      listItems.push('<li>' + unordered[1] + '</li>');
      continue;
    }
    const ordered = trimmed.match(/^\d+\.\s+(.+)$/);
    if (ordered) {
      flushParagraph();
      if (listType !== 'ol') {
        flushList();
        listType = 'ol';
      }
      listItems.push('<li>' + ordered[1] + '</li>');
      continue;
    }
    flushList();
    paragraph.push(line);
  }
  flushAll();

  let html = out.join('');
  html = html.replace(/%%%CODEBLOCK(\d+)%%%/g, (_, idx) => codeBlocks[Number(idx)] || '');
  return html || '<p></p>';
}

/* ---------- rendering ---------- */

function renderAll() {
  if (!state.data) return;
  if (!getConv() && state.data.conversations.length) {
    state.activeId = state.data.conversations[0].id;
  }
  document.body.classList.toggle('usage-open', state.usageOpen);
  const chatView = $('#chat-view');
  const usageView = $('#usage-view');
  if (chatView) chatView.classList.toggle('hidden', state.usageOpen);
  if (usageView) usageView.classList.toggle('hidden', !state.usageOpen);
  renderSidebar();
  renderHeader();
  renderMessages();
  renderComposer();
  renderInspector();
  renderUsageView();
}

function renderSidebar() {
  const conv = getConv();
  const conversations = state.data.conversations || [];
  const count = $('#conv-count');
  if (count) count.textContent = String(conversations.length);
  const list = $('#conversation-list');
  if (list) {
    list.innerHTML = conversations.map((item) => {
      const rs = runState(item.id);
      const running = rs.running;
      const paused = Boolean(rs.paused);
      const active = conv && item.id === conv.id;
      const countMessages = (item.messages || []).filter((m) => m.role !== 'system').length;
      return '<button class="conversation-item ' + (active ? 'active' : '') + '" data-action="select-conversation" data-id="' + escapeHtml(item.id) + '">' +
        '<span class="conversation-icon">' + (paused ? '⏸' : (running ? '◉' : '◇')) + '</span>' +
        '<span class="conversation-copy">' +
          '<span class="conversation-title">' + escapeHtml(item.title || '未命名圆桌') + '</span>' +
          '<span class="conversation-meta">' + (running ? '<i class="live-mini"></i>' + (paused ? '已暂停 · ' : '运行中 · ') : '') + countMessages + ' 条消息</span>' +
        '</span>' +
        '<span class="conv-delete" data-action="delete-conversation" data-id="' + escapeHtml(item.id) + '" title="删除会话">×</span>' +
      '</button>';
    }).join('') || '<div class="event-empty">还没有会话</div>';
  }

  const personas = state.data.personas || [];
  const personaList = $('#persona-list');
  if (personaList) {
    personaList.innerHTML = personas.map((persona) => {
      const color = safeColor(persona.color);
      const provider = persona.provider === 'gemini_web' ? 'Gemini' : 'Codex';
      const speak = speakModeInfo(persona.speak_mode || 'free').short;
      const hostTag = persona.is_host ? ' · 主理人' : '';
      return '<div class="persona-item" style="--accent:' + color + '" data-action="edit-persona" data-id="' + escapeHtml(persona.id) + '">' +
        '<div class="persona-avatar">' + escapeHtml(persona.emoji || '🤖') + '</div>' +
        '<div class="persona-copy">' +
          '<div class="persona-name-row"><span class="persona-name">' + escapeHtml(persona.name) + '</span><span class="persona-mode">' + (persona.can_delegate ? '可派活' : '仅聊天') + ' · ' + provider + ' · ' + speak + ' · ' + permissionShortLabel(persona) + hostTag + '</span></div>' +
          '<div class="persona-role">' + escapeHtml(persona.role || '') + '</div>' +
        '</div>' +
      '</div>';
    }).join('') || '<div class="event-empty">点击上方 + 添加成员</div>';
  }
  renderUsageNav();
}

function renderUsageNav() {
  const label = $('#usage-summary');
  const button = $('#usage-nav-btn');
  if (button) button.classList.toggle('active', state.usageOpen);
  if (!label) return;
  const conv = getConv();
  if (!conv) {
    label.textContent = '当前会话 · 0 tokens';
    return;
  }
  const snapshot = conversationUsageSnapshot(conv);
  let text = '当前会话 · ' + fmtCompactTokens(snapshot.total) + ' tokens';
  if (snapshot.pricedCalls) {
    text += ' · ≈' + fmtMoney(snapshot.cost);
    if (snapshot.unpricedCalls) text += ' + 未配置';
  }
  label.textContent = text;
}

function usageConversation() {
  if (!state.data) return null;
  return (state.data.conversations || []).find((conv) => conv.id === state.usageView.conversationId) || null;
}

function usageCostLabel(cost, pricedCalls, unpricedCalls) {
  if (!pricedCalls && unpricedCalls) return '未配置';
  if (!pricedCalls) return '—';
  return '≈' + fmtMoney(cost) + (unpricedCalls ? ' + 未配置' : '');
}

function usagePageNumbers(totalPages, currentPage) {
  if (totalPages <= 7) return Array.from({ length: totalPages }, (_, index) => index + 1);
  const pages = [1];
  const start = Math.max(2, currentPage - 1);
  const end = Math.min(totalPages - 1, currentPage + 1);
  if (start > 2) pages.push('ellipsis-left');
  for (let page = start; page <= end; page += 1) pages.push(page);
  if (end < totalPages - 1) pages.push('ellipsis-right');
  pages.push(totalPages);
  return pages;
}

function aggregateUsageEntries(entries) {
  const summary = {
    calls: 0,
    total: 0,
    input: 0,
    output: 0,
    cached: 0,
    cost: 0,
    pricedCalls: 0,
    unpricedCalls: 0,
    roles: {},
    rounds: {},
  };
  entries.forEach((entry) => {
    summary.calls += 1;
    summary.total += entry.total;
    summary.input += entry.input;
    summary.output += entry.output;
    summary.cached += entry.cached;
    if (entry.cost == null) {
      summary.unpricedCalls += 1;
    } else {
      summary.pricedCalls += 1;
      summary.cost += entry.cost;
    }
    const roleKey = entry.role.id;
    if (!summary.roles[roleKey]) {
      summary.roles[roleKey] = {
        role: entry.role,
        calls: 0,
        total: 0,
        input: 0,
        output: 0,
        cost: 0,
        pricedCalls: 0,
        unpricedCalls: 0,
      };
    }
    const role = summary.roles[roleKey];
    role.calls += 1;
    role.total += entry.total;
    role.input += entry.input;
    role.output += entry.output;
    if (entry.cost == null) role.unpricedCalls += 1;
    else {
      role.pricedCalls += 1;
      role.cost += entry.cost;
    }
    if (!summary.rounds[entry.round]) {
      summary.rounds[entry.round] = {
        index: entry.round,
        prompt: entry.roundPrompt,
        calls: 0,
        total: 0,
        input: 0,
        output: 0,
        cost: 0,
        pricedCalls: 0,
        unpricedCalls: 0,
        roles: {},
      };
    }
    const round = summary.rounds[entry.round];
    round.calls += 1;
    round.total += entry.total;
    round.input += entry.input;
    round.output += entry.output;
    if (entry.cost == null) round.unpricedCalls += 1;
    else {
      round.pricedCalls += 1;
      round.cost += entry.cost;
    }
    if (!round.roles[roleKey]) {
      round.roles[roleKey] = { role: entry.role, total: 0, calls: 0 };
    }
    round.roles[roleKey].total += entry.total;
    round.roles[roleKey].calls += 1;
  });
  return summary;
}

function renderUsageView() {
  if (!state.usageOpen || !state.data) return;
  const conversations = state.data.conversations || [];
  const conversationSelect = $('#usage-conversation-select');
  const personaSelect = $('#usage-persona-select');
  const roundSelect = $('#usage-round-select');
  if (!conversationSelect || !personaSelect || !roundSelect) return;

  if (!conversations.some((conv) => conv.id === state.usageView.conversationId)) {
    state.usageView.conversationId = state.activeId || (conversations[0] && conversations[0].id) || null;
  }
  conversationSelect.innerHTML = conversations.map((conv) =>
    '<option value="' + escapeHtml(conv.id) + '">' + escapeHtml(conv.title || '未命名圆桌') + '</option>'
  ).join('') || '<option value="">没有会话</option>';
  conversationSelect.value = state.usageView.conversationId || '';

  const conv = usageConversation();
  if (!conv) {
    personaSelect.innerHTML = '<option value="all">全部角色</option>';
    roundSelect.innerHTML = '<option value="all">全部轮次</option>';
    $('#usage-content').innerHTML = '<div class="usage-empty"><b>暂无用量</b><span>选择有对话记录的会话后查看统计。</span></div>';
    return;
  }

  const snapshot = conversationUsageSnapshot(conv);
  const roles = Object.values(snapshot.roleTotals).sort((a, b) => b.total - a.total);
  if (state.usageView.personaId !== 'all' && !roles.some((item) => item.role.id === state.usageView.personaId)) {
    state.usageView.personaId = 'all';
  }
  personaSelect.innerHTML = '<option value="all">全部角色</option>' + roles.map((item) =>
    '<option value="' + escapeHtml(item.role.id) + '">' + escapeHtml(item.role.emoji + ' ' + item.role.name) + '</option>'
  ).join('');
  personaSelect.value = state.usageView.personaId;

  const availableRounds = snapshot.rounds.map((item) => item.index);
  if (state.usageView.round !== 'all' && !availableRounds.includes(Number(state.usageView.round))) {
    state.usageView.round = 'all';
  }
  roundSelect.innerHTML = '<option value="all">全部轮次</option>' + availableRounds.map((round) =>
    '<option value="' + round + '">第 ' + round + ' 轮</option>'
  ).join('');
  roundSelect.value = state.usageView.round;

  const entries = snapshot.entries.filter((entry) =>
    (state.usageView.personaId === 'all' || entry.role.id === state.usageView.personaId)
    && (state.usageView.round === 'all' || entry.round === Number(state.usageView.round))
  );
  renderUsageContent(conv, entries);
}

function renderUsageContent(conv, entries) {
  const content = $('#usage-content');
  if (!content) return;
  if (!entries.length) {
    content.innerHTML = '<div class="usage-empty"><b>暂无用量记录</b><span>当前筛选范围内还没有可统计的 Codex 回答。</span></div>';
    return;
  }
  const summary = aggregateUsageEntries(entries);
  const costLabel = usageCostLabel(summary.cost, summary.pricedCalls, summary.unpricedCalls);
  const roleRows = Object.values(summary.roles).sort((a, b) => b.total - a.total);
  const roundRows = Object.values(summary.rounds).sort((a, b) => a.index - b.index);

  const metrics = [
    { label: '总 Token', value: fmtTokenCount(summary.total), note: summary.calls + ' 次回答' },
    { label: '输入', value: fmtTokenCount(summary.input), note: summary.cached ? fmtTokenCount(summary.cached) + ' 缓存命中' : '无缓存用量' },
    { label: '输出', value: fmtTokenCount(summary.output), note: '仅 Codex' },
    { label: '估算金额', value: costLabel, note: summary.unpricedCalls ? summary.unpricedCalls + ' 次调用未配置单价' : '按已配置单价计算' },
  ];

  const roleHtml = roleRows.map((item) => {
    const color = safeColor(item.role.color);
    return '<tr>' +
      '<td><button class="usage-role-link" data-action="usage-persona" data-id="' + escapeHtml(item.role.id) + '"><span class="usage-role-dot" style="background:' + color + '"></span><b>' + escapeHtml(item.role.emoji + ' ' + item.role.name) + '</b></button></td>' +
      '<td>' + fmtTokenCount(item.calls) + '</td>' +
      '<td>' + fmtTokenCount(item.input) + '</td>' +
      '<td>' + fmtTokenCount(item.output) + '</td>' +
      '<td>' + fmtTokenCount(item.total) + '</td>' +
      '<td>' + escapeHtml(usageCostLabel(item.cost, item.pricedCalls, item.unpricedCalls)) + '</td>' +
    '</tr>';
  }).join('');

  const roundHtml = roundRows.map((item) => {
    const roleChips = Object.values(item.roles)
      .sort((a, b) => b.total - a.total)
      .map((role) => '<span class="usage-round-role">' + escapeHtml(role.role.name) + ' · ' + fmtCompactTokens(role.total) + '</span>')
      .join('');
    const prompt = item.prompt ? item.prompt.slice(0, 90) : '未记录用户消息';
    return '<tr>' +
      '<td><button class="usage-round-link" data-action="usage-round" data-round="' + item.index + '">第 ' + item.index + ' 轮</button></td>' +
      '<td><span class="usage-round-prompt" title="' + escapeHtml(item.prompt || '') + '">' + escapeHtml(prompt) + '</span><div class="usage-round-roles">' + roleChips + '</div></td>' +
      '<td>' + fmtTokenCount(item.total) + '</td>' +
      '<td>' + escapeHtml(usageCostLabel(item.cost, item.pricedCalls, item.unpricedCalls)) + '</td>' +
    '</tr>';
  }).join('');

  const allowedPageSizes = [10, 20, 50, 100];
  const requestedPageSize = Number(state.usageView.entryPageSize || 10);
  const pageSize = allowedPageSizes.includes(requestedPageSize) ? requestedPageSize : 10;
  const totalPages = Math.max(1, Math.ceil(entries.length / pageSize));
  const currentPage = Math.min(totalPages, Math.max(1, Number(state.usageView.entryPage || 1)));
  state.usageView.entryPageSize = pageSize;
  state.usageView.entryPage = currentPage;
  const pageStart = (currentPage - 1) * pageSize;
  const visibleEntries = entries.slice().reverse().slice(pageStart, pageStart + pageSize);
  const entryRows = visibleEntries.map((entry) => {
    const cost = entry.cost == null ? '未配置' : '≈' + fmtMoney(entry.cost);
    const detail = '输入 ' + fmtTokenCount(entry.input)
      + ' · 输出 ' + fmtTokenCount(entry.output)
      + (entry.cached ? ' · 缓存 ' + fmtTokenCount(entry.cached) : '')
      + (entry.reasoning ? ' · 推理输出 ' + fmtTokenCount(entry.reasoning) : '');
    return '<div class="usage-entry">' +
      '<span class="usage-entry-role" style="--accent:' + safeColor(entry.role.color) + '">' + escapeHtml(entry.role.emoji + ' ' + entry.role.name) + (entry.subagent ? '<small>含子 Agent</small>' : '') + '</span>' +
      '<span class="usage-entry-main"><b>第 ' + entry.round + ' 轮 · ' + fmtTokenCount(entry.total) + ' tokens</b><small>' + escapeHtml(detail) + '</small></span>' +
      '<span class="usage-entry-model"><b>' + escapeHtml(shortModel(entry.model || 'inherit')) + '</b><small>' + escapeHtml((entry.provider === 'codex' ? 'Codex' : entry.provider) + ' · ' + fmtTime(entry.created_at)) + '</small></span>' +
      '<span class="usage-entry-cost ' + (entry.cost == null ? 'unpriced' : '') + '">' + escapeHtml(cost) + '</span>' +
    '</div>';
  }).join('');
  const pageButtons = usagePageNumbers(totalPages, currentPage).map((item) => {
    if (typeof item === 'string') return '<span class="usage-page-ellipsis">…</span>';
    const active = item === currentPage;
    return '<button type="button" class="usage-page-number' + (active ? ' active' : '') + '" data-action="usage-page" data-page="' + item + '"' + (active ? ' aria-current="page" disabled' : '') + '>' + item + '</button>';
  }).join('');
  const pageSizeOptions = allowedPageSizes.map((size) =>
    '<option value="' + size + '"' + (size === pageSize ? ' selected' : '') + '>' + size + ' 条</option>'
  ).join('');

  content.innerHTML =
    '<div class="usage-scope"><b>' + escapeHtml(conv.title || '未命名圆桌') + '</b><span>' + escapeHtml(conv.topic || '') + '</span></div>' +
    '<div class="usage-metrics">' + metrics.map((metric) =>
      '<div class="usage-metric"><span>' + escapeHtml(metric.label) + '</span><b>' + escapeHtml(metric.value) + '</b><small>' + escapeHtml(metric.note) + '</small></div>'
    ).join('') + '</div>' +
    '<section class="usage-section"><div class="usage-section-head"><h2>角色明细</h2><span>' + roleRows.length + ' 个角色</span></div>' +
      '<div class="usage-table-wrap"><table class="usage-table"><thead><tr><th>角色</th><th>回答</th><th>输入</th><th>输出</th><th>总计</th><th>金额</th></tr></thead><tbody>' + roleHtml + '</tbody></table></div>' +
    '</section>' +
    '<section class="usage-section"><div class="usage-section-head"><h2>轮次明细</h2><span>' + roundRows.length + ' 轮</span></div>' +
      '<div class="usage-table-wrap"><table class="usage-table usage-round-table"><thead><tr><th>轮次</th><th>用户消息与角色</th><th>总计</th><th>金额</th></tr></thead><tbody>' + roundHtml + '</tbody></table></div>' +
    '</section>' +
    '<section class="usage-section usage-records-section" id="usage-records-section">' +
      '<div class="usage-section-head usage-records-head">' +
        '<div class="usage-section-title"><h2>回答记录</h2><span>共 ' + entries.length + ' 条 · 第 ' + currentPage + ' / ' + totalPages + ' 页</span></div>' +
        '<div class="usage-record-tools">' +
          '<label class="usage-page-size">每页 <select id="usage-page-size">' + pageSizeOptions + '</select></label>' +
          '<nav class="usage-pagination" aria-label="回答记录分页">' +
            '<button type="button" class="usage-page-arrow" data-action="usage-page" data-page="' + (currentPage - 1) + '" aria-label="上一页"' + (currentPage <= 1 ? ' disabled' : '') + '>‹</button>' +
            pageButtons +
            '<button type="button" class="usage-page-arrow" data-action="usage-page" data-page="' + (currentPage + 1) + '" aria-label="下一页"' + (currentPage >= totalPages ? ' disabled' : '') + '>›</button>' +
          '</nav>' +
        '</div>' +
      '</div>' +
      '<div class="usage-entry-list">' + entryRows + '</div>' +
    '</section>';
}

function renderHeader() {
  const conv = getConv();
  if (!conv) return;
  const title = $('#conv-title');
  if (title && document.activeElement !== title) title.value = conv.title || '';
  if (title) title.placeholder = '未命名圆桌';
  const topic = $('#conv-topic');
  if (topic) topic.textContent = conv.topic || '暂无主题';
  const people = participants(conv);
  const stack = $('#participant-stack');
  if (stack) {
    stack.innerHTML = people.slice(0, 4).map((persona) =>
      '<span class="stack-avatar" title="' + escapeHtml(persona.name) + '" style="--accent:' + safeColor(persona.color) + '">' + escapeHtml(persona.emoji || '🤖') + '</span>'
    ).join('') + (people.length > 4 ? '<span class="stack-more">+' + (people.length - 4) + '</span>' : '');
  }
  const ws = conv.workspace || (state.data && state.data.settings.workspace) || '';
  const wsLabel = $('#conv-workspace-label');
  if (wsLabel) wsLabel.textContent = ws ? (conv.workspace ? '本会话：' + ws : '全局：' + ws) : '未设置工作区';
  const wsChip = $('#conv-workspace');
  if (wsChip) wsChip.title = ws ? ('工作区：' + ws + '（点击切换）') : '点击选择工作区';
  const running = runState(conv.id);
  const paused = Boolean(running.running && running.paused);
  const pill = $('#run-pill');
  if (pill) {
    pill.className = 'run-pill ' + (paused ? 'paused' : (running.running ? 'busy' : 'idle'));
    pill.innerHTML = '<span></span>' + (paused ? ('已暂停 · ' + escapeHtml(running.persona_name || 'Codex')) : (running.running ? ('运行中 · ' + escapeHtml(running.persona_name || 'Codex')) : '空闲'));
  }
  const start = $('#start-btn');
  const stop = $('#stop-btn');
  const pause = $('#pause-btn');
  if (start) { start.classList.toggle('hidden', running.running); start.disabled = people.length < 2; start.title = people.length < 2 ? '至少需要 2 位成员' : '开始自由对话'; }
  if (stop) stop.classList.toggle('hidden', !running.running);
  if (pause) {
    pause.classList.toggle('hidden', !running.running);
    pause.textContent = paused ? '▶ 继续' : '❚❚ 暂停';
    pause.disabled = !running.running;
  }
  const host = people.find((persona) => persona.is_host);
  const hostBtn = $('#host-review-btn');
  if (hostBtn) {
    hostBtn.classList.toggle('hidden', !host);
    hostBtn.disabled = Boolean(running.running);
    hostBtn.title = host ? ('让主理人「' + host.name + '」评估团队和任务难度') : '当前没有主理人';
  }
  const hint = $('#roundtable-hint');
  if (hint) {
    hint.textContent = people.length
      ? people.length + ' 位成员 · 独立 Codex 线程 · @点名'
      : '还没有成员，请先在左侧添加或编辑圆桌';
  }
}

function toolCardHtml(tool) {
  const kind = tool.kind || 'tool';
  const labels = { command: '⌘', file: '✎', mcp: '◇', search: '⌕' };
  const label = labels[kind] || '•';
  let title = '';
  if (kind === 'command') title = tool.command || '运行命令';
  else if (kind === 'file') title = tool.summary || '文件变更';
  else if (kind === 'mcp') title = tool.summary || 'MCP 工具调用';
  else if (kind === 'search') title = tool.summary || '网页搜索';
  else title = tool.summary || '工具调用';
  const failed = tool.exit_code != null && Number(tool.exit_code) !== 0;
  const running = tool.status === 'in_progress';
  const statusText = failed ? '失败' : (running ? '进行中' : '完成');
  const output = tool.output || tool.summary || '';
  return '<details class="tool-card" ' + (running ? 'open' : '') + '>' +
    '<summary><span class="tool-icon">' + label + '</span><span class="tool-title">' + escapeHtml(title) + '</span><span class="tool-state ' + (failed ? 'failed' : '') + '">' + statusText + '</span></summary>' +
    '<div class="tool-body"><pre>' + escapeHtml(output || '（无输出）') + '</pre></div>' +
  '</details>';
}

function messageHtml(message, roleTotals) {
  if (message.role === 'system') {
    return '<div class="system-row"><div class="system-note">' + escapeHtml(message.content || '') + '</div></div>';
  }
  const persona = getPersona(message.persona_id) || {
    id: message.persona_id,
    name: message.name || 'AI',
    emoji: '🤖',
    color: '#7c9cff',
    role: '',
    can_delegate: false,
  };
  const isUser = message.role === 'user';
  const meta = message.meta || {};
  const status = meta.status || 'done';
  const activeRun = getConv() ? runState(getConv().id) : {};
  const isPaused = Boolean(!isUser && activeRun.paused && activeRun.message_id === message.id);
  const effectiveStatus = isPaused ? 'paused' : status;
  const isWork = meta.mode === 'work';
  const accent = isUser ? '#7c9cff' : safeColor(persona.color);
  const avatar = isUser ? '👤' : (persona.emoji || '🤖');
  const name = isUser ? '你' : (persona.name || message.name || 'AI');
  const roleText = !isUser && persona.role ? persona.role.slice(0, 20) : '';
  const kind = meta.kind || '';
  const badge = isUser ? '' : kind === 'host_review'
    ? '<span class="msg-badge host">HOST</span>'
    : kind === 'subagent'
      ? '<span class="msg-badge sub">SUB</span>'
      : '<span class="msg-badge ' + (isWork ? 'work' : '') + '">' + (isWork ? 'WORK' : 'CHAT') + '</span>';
  const fallbackBadge = meta.fallback_used
    ? '<span class="msg-badge fallback" title="' + escapeHtml('主模型：' + (meta.fallback_from || 'inherit') + ' → 兜底：' + (meta.fallback_model || '')) + '">兜底</span>'
    : '';
  const statusLabel = effectiveStatus === 'stopped' ? '<span class="msg-status stopped">已停止</span>'
    : effectiveStatus === 'paused' ? '<span class="msg-status paused">已暂停</span>'
    : effectiveStatus === 'error' ? '<span class="msg-status error">失败</span>'
    : effectiveStatus === 'running' || effectiveStatus === 'streaming' ? '<span class="msg-status live">生成中</span>' : '';
  const head = '<div class="msg-head">' +
    '<span class="msg-name">' + escapeHtml(name) + '</span>' +
    badge + fallbackBadge + statusLabel +
    (roleText ? '<span class="msg-role">' + escapeHtml(roleText) + '</span>' : '') +
    '<span class="msg-time">' + escapeHtml(fmtTime(message.created_at)) + '</span>' +
  '</div>';

  let body = '';
  const content = message.content || '';
  if ((status === 'running' || status === 'streaming') && !content) {
    body = '<div class="typing"><i></i><i></i><i></i><span class="typing-label">' + (isPaused ? '已暂停，等待继续…' : 'Codex 正在思考…') + '</span></div>';
  } else {
    body = '<div class="md">' + renderMarkdown(content) + '</div>';
    if (status === 'streaming') {
      body += '<div class="typing"><i></i><i></i><i></i><span class="typing-label">继续生成…</span></div>';
    }
  }

  const tools = Array.isArray(meta.events) ? meta.events : [];
  if (tools.length) {
    body += '<div class="tool-list">' + tools.map(toolCardHtml).join('') + '</div>';
  }
  if (meta.error) {
    const color = status === 'stopped' ? 'var(--muted)' : '#ff9aa8';
    body += '<div class="md" style="margin-top:10px;color:' + color + ';font-size:11px">' + renderMarkdown(meta.error) + '</div>';
  }

  const footParts = [];
  if (!isUser) {
    footParts.push('<span>' + escapeHtml(shortModel(meta.model)) + '</span>');
    if (meta.duration) footParts.push('<span>' + escapeHtml(fmtDuration(meta.duration)) + '</span>');
    const usageInfo = messageUsageInfo(message, getConv());
    if (usageInfo) {
      const roleTotal = (roleTotals || {})[usageInfo.role.id];
      const costText = usageInfo.cost == null ? '金额未配置' : '约 ' + fmtMoney(usageInfo.cost);
      const detail = '输入 ' + fmtTokenCount(usageInfo.input)
        + ' · 输出 ' + fmtTokenCount(usageInfo.output)
        + (usageInfo.cached ? ' · 缓存 ' + fmtTokenCount(usageInfo.cached) : '')
        + (usageInfo.reasoning ? ' · 推理输出 ' + fmtTokenCount(usageInfo.reasoning) : '')
        + ' · ' + costText;
      footParts.push('<span class="token-usage" title="' + escapeHtml(detail) + '">本次 ' + fmtTokenCount(usageInfo.total) + ' tokens · 该角色累计 ' + fmtTokenCount((roleTotal || {}).total || 0) + ' tokens</span>');
    }
  }
  footParts.push('<button class="foot-btn" data-action="copy-message" data-message-id="' + escapeHtml(message.id) + '">复制</button>');
  if (status !== 'running' && status !== 'streaming') {
    const pinned = Boolean(state.memory && state.memory.conversation_id === (getConv() && getConv().id) && (state.memory.pin_ids || []).includes(message.id));
    footParts.push('<button class="foot-btn pin' + (pinned ? ' active' : '') + '" data-action="toggle-pin" data-message-id="' + escapeHtml(message.id) + '">' + (pinned ? '已钉' : '钉住') + '</button>');
  }
  if (!isUser && !['subagent', 'host_review'].includes(kind) && status !== 'running' && status !== 'streaming') {
    footParts.push('<button class="foot-btn" data-action="regenerate" data-message-id="' + escapeHtml(message.id) + '">重新生成</button>');
  }
  if (!isUser && !['subagent', 'host_review'].includes(kind) && persona.can_delegate && status !== 'running' && status !== 'streaming') {
    footParts.push('<button class="foot-btn" data-action="delegate" data-persona-id="' + escapeHtml(persona.id) + '" data-message-id="' + escapeHtml(message.id) + '">派活</button>');
  }
  if (status !== 'running' && status !== 'streaming') {
    footParts.push('<button class="foot-btn danger" data-action="delete-message" data-message-id="' + escapeHtml(message.id) + '">删除</button>');
  }
  const foot = '<div class="message-foot">' + footParts.join('') + '</div>';

  return '<div class="message-row ' + (isUser ? 'user' : 'assistant') + '" style="--accent:' + accent + '">' +
    '<div class="msg-avatar">' + escapeHtml(avatar) + '</div>' +
    '<div class="msg-main">' + head +
      '<div class="bubble ' + (effectiveStatus === 'error' ? 'error' : (effectiveStatus === 'stopped' ? 'stopped' : (effectiveStatus === 'paused' ? 'paused' : ''))) + '">' + body + '</div>' +
      foot +
    '</div>' +
  '</div>';
}

function renderMessages() {
  const container = $('#messages');
  if (!container) return;
  const conv = getConv();
  if (!conv) {
    container.innerHTML = '<div class="empty-state"><div class="empty-orb">✳</div><h2>选择一个圆桌</h2><p>左侧新建一个圆桌，邀请几位 AI 成员开始讨论。</p></div>';
    return;
  }
  const messages = (conv.messages || []).filter((message) => !(message.meta && message.meta.kind === 'welcome'));
  if (!messages.length) {
    container.innerHTML = '<div class="empty-state">' +
      '<div class="empty-orb">✳</div>' +
      '<h2>让多个 Codex 角色围坐一桌</h2>' +
      '<p>每位成员都有独立角色和 Codex 线程。开始自由对话，或把任务派给某位成员执行。</p>' +
      '<div class="suggestion-grid">' +
        SUGGESTIONS.map((item) => '<button class="suggestion" data-action="suggestion" data-text="' + escapeHtml(item.text) + '"><b>' + escapeHtml(item.title) + '</b>' + escapeHtml(item.text) + '</button>').join('') +
      '</div>' +
    '</div>';
    return;
  }
  const nearBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 120;
  const oldTop = container.scrollTop;
  const usageTotals = roleUsageTotals(conv);
  container.innerHTML = '<div class="day-divider">' + escapeHtml((conv.topic || '圆桌讨论').slice(0, 42)) + '</div>' + messages.map((message) => messageHtml(message, usageTotals)).join('');
  if (nearBottom) container.scrollTop = container.scrollHeight;
  else container.scrollTop = oldTop;
}

function renderComposer() {
  const conv = getConv();
  const select = $('#recipient-select');
  if (!select) return;
  const people = participants(conv);
  const previous = state.recipient;
  select.innerHTML = '<option value="all">所有人（依次回应）</option>' +
    people.map((persona) => '<option value="' + escapeHtml(persona.id) + '">' + escapeHtml((persona.emoji || '') + ' ' + persona.name) + '</option>').join('');
  if (previous !== 'all' && people.some((persona) => persona.id === previous)) {
    select.value = previous;
  } else {
    state.recipient = 'all';
    select.value = 'all';
  }
  const toggle = $('#work-toggle');
  const note = $('#composer-note');
  const isAll = state.recipient === 'all';
  if (isAll) state.work = false;
  if (toggle) {
    toggle.classList.toggle('active', state.work);
    toggle.disabled = isAll;
  }
  if (note) {
    note.textContent = state.work ? '派活模式 · workspace-write' : '聊天模式 · 只读工作区';
  }
  const input = $('#composer-input');
  if (input) {
    input.disabled = !conv || !people.length;
    input.placeholder = people.length ? '输入主题、问题，或给某位成员派活…' : '请先给圆桌添加成员';
  }
  const send = $('#send-btn');
  if (send) send.disabled = !conv || !people.length;
}

/* ---------- @ mention picker ---------- */

function mentionContext() {
  const input = $('#composer-input');
  if (!input) return null;
  const cursor = input.selectionStart == null ? input.value.length : input.selectionStart;
  const before = input.value.slice(0, cursor);
  const at = before.lastIndexOf('@');
  if (at < 0) return null;
  const query = before.slice(at + 1);
  if (/[\s\n@]/.test(query) || /[，。！？、；;:：,.!?]/.test(query)) return null;
  return { start: at, end: cursor, query: query };
}

function mentionCandidates(query) {
  const conv = getConv();
  if (!conv) return [];
  const needle = String(query || '').trim().toLowerCase();
  return participants(conv).filter((persona) => {
    if (!needle) return true;
    return String(persona.name || '').toLowerCase().includes(needle);
  }).slice(0, 8);
}

function closeMentionPicker() {
  state.mentionOpen = false;
  state.mentionStart = null;
  state.mentionEnd = null;
  state.mentionIndex = 0;
  const popover = $('#mention-popover');
  if (popover) {
    popover.classList.add('hidden');
    popover.innerHTML = '';
  }
}

function renderMentionPicker() {
  const input = $('#composer-input');
  const popover = $('#mention-popover');
  if (!input || !popover) return;
  const ctx = mentionContext();
  if (!ctx) {
    closeMentionPicker();
    return;
  }
  const candidates = mentionCandidates(ctx.query);
  state.mentionStart = ctx.start;
  state.mentionEnd = ctx.end;
  state.mentionIndex = Math.max(0, Math.min(state.mentionIndex || 0, Math.max(0, candidates.length - 1)));
  if (!candidates.length) {
    closeMentionPicker();
    return;
  }
  state.mentionOpen = true;
  popover.innerHTML = '<div class="mention-head"><span>@ 选择成员</span><small>↑↓ 选择 · Enter/Tab 插入 · Esc 关闭</small></div>' +
    candidates.map((persona, index) => '<button type="button" class="mention-option' + (index === state.mentionIndex ? ' active' : '') + '" data-mention-id="' + escapeHtml(persona.id) + '" role="option" aria-selected="' + (index === state.mentionIndex ? 'true' : 'false') + '">' +
      '<span class="mention-avatar" style="--accent:' + safeColor(persona.color) + '">' + escapeHtml(persona.emoji || '🤖') + '</span>' +
      '<span class="mention-copy"><b>' + escapeHtml(persona.name) + '</b><small>' + escapeHtml(personaRuntimeLabel(persona)) + '</small></span>' +
      '<span class="mention-role">' + escapeHtml(String(persona.role || '').slice(0, 26)) + '</span>' +
    '</button>').join('');
  popover.classList.remove('hidden');
}

function insertMention(persona) {
  const input = $('#composer-input');
  if (!input || !persona) return;
  const ctx = mentionContext();
  const start = ctx ? ctx.start : state.mentionStart;
  const end = ctx ? ctx.end : state.mentionEnd;
  if (start == null || end == null) return;
  const insert = '@' + persona.name + ' ';
  input.value = input.value.slice(0, start) + insert + input.value.slice(end);
  const cursor = start + insert.length;
  input.setSelectionRange(cursor, cursor);
  input.focus();
  input.style.height = 'auto';
  input.style.height = Math.min(190, input.scrollHeight) + 'px';
  closeMentionPicker();
}

function selectMentionAt(index) {
  const candidates = mentionCandidates((mentionContext() || {}).query || '');
  if (!candidates.length) return;
  insertMention(candidates[Math.max(0, Math.min(index, candidates.length - 1))]);
}

function moveMention(delta) {
  const candidates = mentionCandidates((mentionContext() || {}).query || '');
  if (!candidates.length) return;
  state.mentionIndex = (state.mentionIndex + delta + candidates.length) % candidates.length;
  renderMentionPicker();
}

function bindMentionPicker() {
  const popover = $('#mention-popover');
  if (popover) {
    popover.addEventListener('mousedown', (event) => {
      const option = event.target.closest('[data-mention-id]');
      if (!option) return;
      event.preventDefault();
      const persona = getPersona(option.getAttribute('data-mention-id'));
      insertMention(persona);
    });
  }
  document.addEventListener('click', (event) => {
    if (!state.mentionOpen) return;
    if (event.target.closest('#composer-input') || event.target.closest('#mention-popover')) return;
    closeMentionPicker();
  });
}

function fileChangeMeta(kind) {
  const value = String(kind || '').toLowerCase();
  if (value === 'add') return { label: 'A', title: '新增', cls: 'add' };
  if (value === 'delete') return { label: 'D', title: '删除', cls: 'delete' };
  return { label: 'M', title: '修改', cls: 'update' };
}

function renderFileChanges(conv) {
  const list = $('#file-change-list');
  const count = $('#file-change-count');
  if (!list) return;
  const changes = (conv && Array.isArray(conv.file_changes)) ? conv.file_changes : [];
  if (count) count.textContent = String(changes.length);
  const rows = changes.slice(-20).reverse();
  if (!rows.length) {
    list.innerHTML = '<div class="event-empty">还没有文件改动</div>';
    return;
  }
  list.innerHTML = rows.map((change) => {
    const path = String(change.path || change.summary || '（未知文件）');
    const normalized = path.replace(/\\/g, '/');
    const slash = normalized.lastIndexOf('/');
    const base = slash >= 0 ? normalized.slice(slash + 1) : normalized;
    const dir = slash >= 0 ? normalized.slice(0, slash) : '';
    const meta = fileChangeMeta(change.kind);
    return '<div class="file-change-row ' + meta.cls + '" title="' + escapeHtml(path) + '">' +
      '<span class="fc-kind" title="' + escapeHtml(meta.title) + '">' + meta.label + '</span>' +
      '<span class="fc-copy"><b>' + escapeHtml(base || path) + '</b><small>' + escapeHtml(dir || (change.persona_name || '')) + '</small></span>' +
      '<button class="fc-copy-btn" data-action="copy-file-path" data-path="' + escapeHtml(path) + '" title="复制路径">复制</button>' +
    '</div>';
  }).join('');
}

function renderInspector() {
  const conv = getConv();
  const globalWorkspace = state.data ? state.data.settings.workspace : '';
  const workspace = (conv && conv.workspace) || globalWorkspace;
  const workspacePath = $('#workspace-path');
  if (workspacePath) workspacePath.textContent = workspace || '—';
  const workspaceMeta = $('#workspace-meta');
  if (workspaceMeta && state.data) {
    const scope = conv && conv.workspace ? '本会话工作区' : '全局工作区';
    workspaceMeta.textContent = (state.data.settings.codex_bin || 'codex') + '  ·  ' + (state.data.settings.default_model || '继承默认模型') + '  ·  ' + scope;
  }

  renderFileChanges(conv);

  const runCard = $('#run-card');
  if (runCard) {
    const running = conv ? runState(conv.id) : { running: false };
    if (running.running) {
      const persona = getPersona(running.persona_id) || { name: running.persona_name || 'Codex', emoji: '🤖', color: '#7c9cff' };
      runCard.innerHTML = '<div class="run-persona">' +
        '<div class="run-avatar" style="--accent:' + safeColor(persona.color) + '">' + escapeHtml(persona.emoji || '🤖') + '</div>' +
        '<div><div class="run-name">' + escapeHtml(persona.name) + '</div><div class="run-mode">' + (running.paused ? '已暂停 · 等待继续' : (running.mode === 'work' ? '执行任务 · ' + permissionShortLabel(persona) + (persona.require_approval ? ' · 需确认' : '') : '圆桌发言 · 只读')) + '</div></div>' +
      '</div><div class="run-progress"><i></i></div>';
    } else {
      runCard.innerHTML = '<div class="idle-title">当前没有 Codex 任务在运行。</div>';
    }
  }

  const log = $('#event-log');
  if (log) {
    const events = conv ? (state.eventsByConv[conv.id] || []) : [];
    log.innerHTML = events.length
      ? events.map((event) => '<div class="event-line ' + event.cls + '"><span class="event-time">' + escapeHtml(event.time) + '</span><span>' + escapeHtml(event.text) + '</span></div>').join('')
      : '<div class="event-empty">工具调用、命令输出和线程状态会显示在这里。</div>';
    log.scrollTop = log.scrollHeight;
  }

  const subagentList = $('#subagent-list');
  if (subagentList) {
    const subs = (conv && conv.subagents) ? conv.subagents : [];
    subagentList.innerHTML = subs.slice(-6).reverse().map((sub) =>
      '<div class="subagent-card ' + escapeHtml(sub.status || '') + '">' +
        '<div class="subagent-head"><b>' + escapeHtml(sub.name || '子代理') + '</b><span>' + escapeHtml((sub.parent_name || '') + ' · ' + (sub.status || 'running')) + '</span></div>' +
        '<div class="subagent-task">' + escapeHtml((sub.task || '').slice(0, 160)) + '</div>' +
        (sub.result ? '<div class="subagent-result">' + escapeHtml(String(sub.result).slice(0, 180)) + '</div>' : '') +
      '</div>'
    ).join('') || '<div class="event-empty">还没有子代理</div>';
  }

  const memoryMini = $('#memory-mini-stats');
  if (memoryMini) {
    const mem = state.memory && state.memory.conversation_id === (conv && conv.id) ? state.memory : null;
    if (mem && mem.stats) {
      memoryMini.innerHTML = '<span>已覆盖 ' + Number(mem.stats.covered_messages || 0) + '/' + Number(mem.stats.message_count || 0) + '</span>' +
        '<span>待总结 ' + Number(mem.stats.pending_messages || 0) + '</span>' +
        '<span>决策 ' + Number(mem.stats.decision_count || 0) + '</span>' +
        '<span>钉住 ' + Number(mem.stats.pin_count || 0) + '</span>';
      const meta = $('#memory-mini-meta');
      if (meta) meta.textContent = mem.stats.last_summarized_at ? ('上次 ' + fmtTime(mem.stats.last_summarized_at)) : '尚未总结';
    } else {
      memoryMini.innerHTML = '<span>打开面板加载台账</span>';
      const meta = $('#memory-mini-meta');
      if (meta) meta.textContent = '尚未加载';
    }
  }

  const people = conv ? participants(conv) : [];
  const inspectorPeople = $('#inspector-personas');
  if (inspectorPeople) {
    inspectorPeople.innerHTML = people.map((persona) =>
      '<div class="inspector-persona" style="--accent:' + safeColor(persona.color) + '">' +
        '<span class="ip-avatar">' + escapeHtml(persona.emoji || '🤖') + '</span>' +
        '<span class="ip-copy"><span class="ip-name">' + escapeHtml(persona.name) + '</span><span class="ip-model">' + escapeHtml(personaRuntimeLabel(persona)) + '</span></span>' +
        '<span class="ip-actions">' +
          '<button class="ip-delegate" data-action="manual-turn" data-persona-id="' + escapeHtml(persona.id) + '">发言</button>' +
          (persona.can_delegate ? '<button class="ip-delegate" data-action="delegate" data-persona-id="' + escapeHtml(persona.id) + '">派活</button>' : '') +
          '<button class="ip-delegate" data-action="edit-persona" data-id="' + escapeHtml(persona.id) + '" title="编辑角色">✎</button>' +
          '<button class="ip-delegate danger" data-action="remove-participant" data-id="' + escapeHtml(persona.id) + '" title="移出本会话">−</button>' +
        '</span>' +
      '</div>'
    ).join('') || '<div class="event-empty">没有成员</div>';
  }
}

/* ---------- memory ledger ---------- */

function fmtMemoryDate(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

function memoryItemLines(items) {
  return (items || []).map((item) => (item && typeof item === 'object') ? (item.text || item.name || '') : String(item || '')).filter(Boolean).join('\n');
}

function memoryLineItems(id) {
  const el = document.getElementById(id);
  return el ? el.value.split('\n').map((x) => x.trim()).filter(Boolean) : [];
}

function memoryPersonaData() {
  const mem = state.memory;
  if (!mem) return [];
  return mem.participants || (mem.personas || []).map((p) => ({ id: p.persona_id, name: p.name, emoji: p.emoji }));
}

async function refreshMemory(options) {
  const conv = getConv();
  if (!conv) return null;
  const opts = options || {};
  try {
    const pid = opts.personaId || state.memoryPersonaId || '';
    const query = opts.query || '';
    const data = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory?persona_id=' + encodeURIComponent(pid) + '&q=' + encodeURIComponent(query));
    state.memory = data;
    const people = memoryPersonaData();
    if (!state.memoryPersonaId || !people.some((p) => p.id === state.memoryPersonaId)) {
      state.memoryPersonaId = people[0] ? people[0].id : '';
    }
    state.memoryPreview = data.preview || null;
    renderMemory();
    renderMessages();
    return data;
  } catch (error) {
    if (!opts.silent) toast('记忆加载失败：' + error.message, 'error');
    return null;
  }
}

function openMemory() {
  if (!getConv()) {
    toast('请先选择一个会话。', 'info');
    return;
  }
  state.memoryTab = 'summary';
  renderMemoryTabs();
  openDialog('memory-dialog');
  refreshMemory({ silent: false });
}

function renderMemoryTabs() {
  $$('.memory-tab').forEach((tab) => {
    const active = tab.getAttribute('data-memory-tab') === state.memoryTab;
    tab.classList.toggle('active', active);
  });
  $$('.memory-panel').forEach((panel) => {
    panel.classList.toggle('active', panel.getAttribute('data-memory-panel') === state.memoryTab);
  });
}

function renderMemory() {
  const mem = state.memory;
  if (!mem) return;
  const stats = mem.stats || {};
  const statsEl = $('#memory-stats');
  if (statsEl) {
    statsEl.innerHTML = [
      ['已覆盖', Number(stats.covered_messages || 0) + '/' + Number(stats.message_count || 0)],
      ['待总结', Number(stats.pending_messages || 0)],
      ['决策', Number(stats.decision_count || 0)],
      ['问题', Number(stats.question_count || 0)],
      ['约束', Number(stats.constraint_count || 0)],
      ['钉住', Number(stats.pin_count || 0)],
      ['FTS', Number(stats.index_docs || 0)],
      ['向量', Number(stats.vector_docs || 0)],
      ['图谱', Number(stats.graph_nodes || 0) + '/' + Number(stats.graph_edges || 0)],
    ].map((pair) => '<span class="memory-stat"><b>' + escapeHtml(pair[1]) + '</b>' + escapeHtml(pair[0]) + '</span>').join('');
  }
  const summary = mem.summary || {};
  const active = document.activeElement ? document.activeElement.id : '';
  if (active !== 'memory-summary-text') {
    const el = $('#memory-summary-text');
    if (el) el.value = summary.summary || '';
  }
  const fields = [
    ['memory-decisions-input', summary.decisions],
    ['memory-questions-input', summary.open_questions],
    ['memory-constraints-input', summary.constraints],
    ['memory-glossary-input', summary.glossary],
  ];
  fields.forEach(([id, items]) => {
    if (active !== id) {
      const el = document.getElementById(id);
      if (el) el.value = memoryItemLines(items);
    }
  });
  const pinList = $('#memory-pin-list');
  if (pinList) {
    const pins = (mem.pins || []).slice().reverse();
    pinList.innerHTML = pins.length
      ? pins.map((pin) => '<div class="memory-pin-row"><div><b>' + escapeHtml(pin.name || (pin.role === 'user' ? '你' : 'AI')) + '</b><span>' + escapeHtml(fmtMemoryDate(pin.created_at)) + '</span><p>' + escapeHtml(String(pin.content || '').slice(0, 220)) + '</p>' + (pin.note ? '<small>' + escapeHtml(pin.note) + '</small>' : '') + '</div><button class="text-mini-btn" data-action="toggle-pin" data-message-id="' + escapeHtml(pin.message_id) + '">取消钉住</button></div>').join('')
      : '<div class="event-empty">还没有钉住消息。在任意消息底部点「钉住」。</div>';
  }
  const meta = $('#memory-summary-meta');
  if (meta) {
    meta.textContent = '上次总结 ' + fmtMemoryDate(summary.last_summarized_at) + ' · 已覆盖 ' + Number((summary.covered_message_ids || []).length) + ' 条消息' + (summary.summary_manual ? ' · 摘要已手工编辑' : '');
  }
  const people = memoryPersonaData();
  const select = $('#memory-persona-select');
  if (select) {
    const current = state.memoryPersonaId || (people[0] && people[0].id) || '';
    if (select.dataset.optionsKey !== people.map((p) => p.id).join('|')) {
      select.innerHTML = people.map((p) => '<option value="' + escapeHtml(p.id) + '">' + escapeHtml((p.emoji || '') + ' ' + (p.name || p.id)) + '</option>').join('');
      select.dataset.optionsKey = people.map((p) => p.id).join('|');
    }
    if (current) select.value = current;
  }
  const previewSelect = $('#memory-preview-persona');
  if (previewSelect) {
    const key = people.map((p) => p.id).join('|');
    if (previewSelect.dataset.optionsKey !== key) {
      previewSelect.innerHTML = people.map((p) => '<option value="' + escapeHtml(p.id) + '">' + escapeHtml((p.emoji || '') + ' ' + (p.name || p.id)) + '</option>').join('');
      previewSelect.dataset.optionsKey = key;
    }
    if (state.memoryPersonaId) previewSelect.value = state.memoryPersonaId;
  }
  renderMemoryPersona();
  renderMemoryPreview();
  renderMemoryLog();
  renderInspector();
}

function renderMemoryPersona() {
  const mem = state.memory;
  if (!mem) return;
  const card = (mem.personas || []).find((item) => item.persona_id === state.memoryPersonaId) || (mem.personas || [])[0];
  if (!card) return;
  const active = document.activeElement ? document.activeElement.id : '';
  const fields = [
    ['memory-persona-focus', card.role_focus || ''],
    ['memory-persona-notes', card.notes || ''],
    ['memory-persona-facts', memoryItemLines(card.known_facts)],
    ['memory-persona-commitments', memoryItemLines(card.commitments)],
    ['memory-persona-decisions', memoryItemLines(card.decisions)],
    ['memory-persona-tasks', memoryItemLines(card.open_tasks)],
  ];
  fields.forEach(([id, value]) => {
    if (active !== id) {
      const el = document.getElementById(id);
      if (el) el.value = value;
    }
  });
  const rel = $('#memory-persona-relations');
  if (rel) {
    const rows = card.relationships || [];
    rel.innerHTML = rows.length
      ? '<div class="memory-relations-title">协作关系</div><div class="memory-chip-row">' + rows.map((item) => '<span class="memory-chip">' + escapeHtml(item.name || '') + ' ×' + Number(item.mentions || 1) + '</span>').join('') + '</div>'
      : '';
  }
}

function renderMemoryPreview() {
  const mem = state.memory;
  if (!mem) return;
  const preview = state.memoryPreview || mem.preview;
  const statsEl = $('#memory-inject-stats');
  const textEl = $('#memory-preview-text');
  if (!preview) {
    if (textEl) textEl.textContent = '点击「生成预览」查看注入内容。';
    if (statsEl) statsEl.innerHTML = '';
    return;
  }
  const stats = preview.stats || {};
  if (statsEl) {
    statsEl.innerHTML = [
      ['摘要', stats.summary_chars || 0, stats.budgets ? stats.budgets.summary : 0],
      ['角色卡', stats.persona_chars || 0, stats.budgets ? stats.budgets.persona : 0],
      ['钉住', stats.pins_chars || 0, stats.budgets ? stats.budgets.pins : 0],
      ['检索', stats.recall_chars || 0, stats.budgets ? stats.budgets.recall : 0],
      ['总计', stats.total_chars || 0, 0],
    ].map(([label, value, cap]) => '<span class="memory-stat inject"><b>' + Number(value) + '</b>' + escapeHtml(label) + (cap ? '<small>/ ' + Number(cap) + '</small>' : '') + '</span>').join('');
  }
  if (textEl) textEl.textContent = preview.combined || '（暂无记忆内容。开始几轮对话或钉住一条消息后再看。）';
}

function renderMemoryLog() {
  const mem = state.memory;
  if (!mem) return;
  const timelineEl = $('#memory-timeline');
  if (timelineEl) {
    let timeline = mem.timeline || [];
    if (!timeline.length) {
      const summary = mem.summary || {};
      timeline = [
        ...(summary.decisions || []).map((item) => ({ time: item.updated_at, type: item.status === 'accepted' ? 'decision' : 'proposal', text: item.text })),
        ...(summary.open_questions || []).map((item) => ({ time: item.updated_at, type: 'question', text: item.text })),
      ].sort((a, b) => String(b.time || '').localeCompare(String(a.time || '')));
    }
    const typeLabels = { decision: '决策', question: '问题', constraint: '约束', term: '术语', persona_decision: '角色决定', fact: '事实', commitment: '承诺', task: '待办' };
    timelineEl.innerHTML = timeline.length
      ? timeline.slice(0, 60).map((item) => '<div class="memory-timeline-row ' + escapeHtml(item.type || '') + '"><span class="memory-timeline-time">' + escapeHtml(fmtMemoryDate(item.time)) + '</span><span class="memory-timeline-type">' + escapeHtml(typeLabels[item.type] || item.type || 'event') + '</span><span class="memory-timeline-text">' + escapeHtml(item.text || item.label || '') + '</span></div>').join('')
      : '<div class="event-empty">还没有时间线记录。</div>';
  }
  const eventsEl = $('#memory-events');
  if (eventsEl) {
    const labels = {
      'summary.updated': '滚动摘要更新',
      'summary.edited': '摘要手工编辑',
      'memory.rebuilt': '记忆重建',
      'persona.edited': '角色记忆卡编辑',
      'pin.added': '钉住消息',
      'pin.removed': '取消钉住',
      'pin.updated': '更新钉住备注',
      'message.purged': '删除消息并清理记忆引用',
    };
    const events = mem.events || [];
    eventsEl.innerHTML = events.length
      ? events.slice().reverse().slice(0, 40).map((event) => '<div class="memory-event-row"><span>' + escapeHtml(fmtMemoryDate(event.time)) + '</span><b>' + escapeHtml(labels[event.event] || event.event || '事件') + '</b><small>' + escapeHtml(JSON.stringify(Object.assign({}, event, { time: undefined, event: undefined })).replace(/^\{|\}$/g, '')) + '</small></div>').join('')
      : '<div class="event-empty">还没有写入日志。</div>';
  }
}

async function summarizeMemory() {
  const conv = getConv();
  if (!conv) return;
  try {
    const result = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory/summarize', { method: 'POST', body: JSON.stringify({ force: true }) });
    if (result.memory) { state.memory = result.memory; state.memoryPreview = result.memory.preview || null; }
    toast(result.updated ? ('已总结 ' + result.message_count + ' 条消息。') : '没有新的消息需要总结。', 'ok');
    renderMemory();
    renderMessages();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function saveMemorySummary() {
  const conv = getConv();
  if (!conv) return;
  try {
    const payload = {
      summary: $('#memory-summary-text') ? $('#memory-summary-text').value : '',
      decisions: memoryLineItems('memory-decisions-input'),
      open_questions: memoryLineItems('memory-questions-input'),
      constraints: memoryLineItems('memory-constraints-input'),
      glossary: memoryLineItems('memory-glossary-input'),
    };
    state.memory = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory/summary', { method: 'PATCH', body: JSON.stringify(payload) });
    state.memoryPreview = state.memory.preview || null;
    toast('会议摘要已保存，并会注入后续对话。', 'ok');
    renderMemory();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function saveMemoryPersona() {
  const conv = getConv();
  const pid = state.memoryPersonaId;
  if (!conv || !pid) return;
  try {
    const payload = {
      role_focus: $('#memory-persona-focus') ? $('#memory-persona-focus').value : '',
      notes: $('#memory-persona-notes') ? $('#memory-persona-notes').value : '',
      known_facts: memoryLineItems('memory-persona-facts'),
      commitments: memoryLineItems('memory-persona-commitments'),
      decisions: memoryLineItems('memory-persona-decisions'),
      open_tasks: memoryLineItems('memory-persona-tasks'),
    };
    state.memory = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory/personas/' + encodeURIComponent(pid), { method: 'PATCH', body: JSON.stringify(payload) });
    state.memoryPreview = state.memory.preview || null;
    toast('角色记忆卡已保存。', 'ok');
    renderMemory();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function rebuildMemory() {
  const conv = getConv();
  if (!conv) return;
  if (!window.confirm('从原始对话重新生成摘要和自动记忆？手工备注、手工条目和钉住内容会保留。')) return;
  try {
    const result = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory/rebuild', { method: 'POST' });
    if (result.memory) { state.memory = result.memory; state.memoryPreview = result.memory.preview || null; }
    toast('记忆已从原始对话重建。', 'ok');
    renderMemory();
    renderMessages();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function clearMemory() {
  const conv = getConv();
  if (!conv) return;
  if (!window.confirm('清空这个会话的记忆台账？原对话不会丢失。')) return;
  try {
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory', { method: 'DELETE' });
    state.memory = null;
    state.memoryPreview = null;
    await refreshMemory({ silent: true });
    toast('记忆已清空，可以重新生成。', 'ok');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function previewMemoryInject() {
  const conv = getConv();
  const pid = $('#memory-preview-persona') ? $('#memory-preview-persona').value : state.memoryPersonaId;
  if (!conv || !pid) return;
  try {
    const query = $('#memory-preview-query') ? $('#memory-preview-query').value : '';
    state.memoryPreview = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory/preview?persona_id=' + encodeURIComponent(pid) + '&q=' + encodeURIComponent(query));
    renderMemoryPreview();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function togglePin(messageId) {
  const conv = getConv();
  if (!conv || !messageId) return;
  try {
    if (!state.memory || state.memory.conversation_id !== conv.id) await refreshMemory({ silent: true });
    const pinned = Boolean(state.memory && (state.memory.pin_ids || []).includes(messageId));
    let result;
    if (pinned) {
      result = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory/pins/' + encodeURIComponent(messageId), { method: 'DELETE' });
      toast('已取消钉住。', 'info');
    } else {
      let note = '';
      try {
        const value = window.prompt('可选：给这条钉住内容加一句备注', '');
        if (value === null) return;
        note = value || '';
      } catch (_) {
        note = '';
      }
      result = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/memory/pins', { method: 'POST', body: JSON.stringify({ message_id: messageId, note }) });
      toast('已钉住，后续提示词会优先注入。', 'ok');
    }
    if (result && result.memory) { state.memory = result.memory; state.memoryPreview = result.memory.preview || null; }
    renderMessages();
    if ($('#memory-dialog') && $('#memory-dialog').open) renderMemory();
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ---------- interactions ---------- */


async function selectConversation(id) {
  state.usageOpen = false;
  state.activeId = id;
  state.recipient = 'all';
  state.work = false;
  renderAll();
  if (window.innerWidth <= 860) toggleSidebar(false);
  try {
    await api('/api/conversations/' + encodeURIComponent(id) + '/activate', { method: 'POST' });
  } catch (error) {
    toast(error.message, 'error');
  }
}

function openUsage() {
  state.usageOpen = true;
  state.usageView.conversationId = state.activeId;
  state.usageView.personaId = 'all';
  state.usageView.round = 'all';
  state.usageView.entryPage = 1;
  renderAll();
  if (window.innerWidth <= 860) toggleSidebar(false);
}

function closeUsage() {
  state.usageOpen = false;
  renderAll();
}

function toggleSidebar(force) {
  state.sidebarOpen = typeof force === 'boolean' ? force : !state.sidebarOpen;
  document.body.classList.toggle('sidebar-open', state.sidebarOpen);
}

function toggleInspector() {
  state.inspectorHidden = !state.inspectorHidden;
  document.body.classList.toggle('inspector-hidden', state.inspectorHidden);
}

async function copyFilePath(path) {
  if (!path) return;
  try {
    await navigator.clipboard.writeText(path);
    toast('文件路径已复制。', 'ok');
  } catch (_) {
    toast(path, 'info');
  }
}

function setComposer(text) {
  const input = $('#composer-input');
  if (!input) return;
  input.value = text;
  input.focus();
  input.dispatchEvent(new Event('input'));
}

async function sendMessage() {
  const conv = getConv();
  const input = $('#composer-input');
  if (!conv || !input) return;
  const content = input.value.trim();
  if (!content) {
    toast('先写点什么再发送。', 'info');
    return;
  }
  const select = $('#recipient-select');
  const recipient = select ? select.value : 'all';
  const work = state.work && recipient !== 'all';
  if (work && recipient === 'all') {
    toast('派活模式需要先选择一位成员。', 'info');
    return;
  }
  const button = $('#send-btn');
  if (button) button.disabled = true;
  try {
    const message = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/messages', {
      method: 'POST',
      body: JSON.stringify({ content: content, recipient: recipient, work: work, respond: true }),
    });
    upsertMessage(conv, message);
    input.value = '';
    input.style.height = 'auto';
    renderMessages();
    renderSidebar();
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    if (button) button.disabled = false;
    input.focus();
  }
}

async function startAuto() {
  const conv = getConv();
  if (!conv) return;
  const roundsSelect = $('#rounds-select');
  const rounds = roundsSelect ? Number(roundsSelect.value) : 1;
  const people = participants(conv);
  const host = people.find((persona) => persona.is_host);
  const btn = $('#start-btn');
  if (btn) btn.disabled = true;
  try {
    if (host && conv.auto_host !== false) {
      toast('主理人正在评估任务难度和团队配置…', 'info');
      pushEvent('主理人评估团队中', '');
      try {
        await api('/api/conversations/' + encodeURIComponent(conv.id) + '/host-review', { method: 'POST' });
      } catch (error) {
        toast('主理人评估失败，继续直接开始：' + error.message, 'error');
      }
    }
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/start', {
      method: 'POST',
      body: JSON.stringify({ rounds: rounds }),
    });
    pushEvent('开始自由对话，共 ' + rounds + ' 轮', 'ok');
    toast('自由对话已开始。', 'ok');
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function hostReview() {
  const conv = getConv();
  if (!conv) return;
  const btn = $('#host-review-btn');
  if (btn) btn.disabled = true;
  try {
    toast('主理人正在评估当前任务和成员配置…', 'info');
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/host-review', { method: 'POST' });
    pushEvent('主理人完成一次团队评估', 'ok');
    toast('主理人评估完成。', 'ok');
    await refresh();
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    if (btn) btn.disabled = false;
  }
}

function openHandoffDialog() {
  const conv = getConv();
  if (!conv) return;
  const form = $('#handoff-form');
  if (!form) return;
  form.reset();
  openDialog('handoff-dialog');
  setTimeout(() => form.elements.instruction.focus(), 20);
}

async function stopAuto() {
  const conv = getConv();
  if (!conv) return;
  try {
    const result = await api('/api/conversations/' + encodeURIComponent(conv.id) + '/stop', { method: 'POST' });
    if (result.restore_prompt && result.prompt) {
      state.recipient = result.recipient || 'all';
      state.work = Boolean(result.work) && state.recipient !== 'all';
      renderComposer();
      setComposer(result.prompt);
      toast('已停止。提示词已放回输入框，可以修改后重新发送。', 'info');
    } else {
      toast('正在停止当前任务…', 'info');
    }
    await refresh();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function togglePause() {
  const conv = getConv();
  if (!conv) return;
  const running = runState(conv.id);
  if (!running.running) return;
  try {
    const action = running.paused ? 'resume' : 'pause';
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/' + action, { method: 'POST' });
    toast(running.paused ? '已继续运行。' : '已暂停，可随时继续或停止。', 'info');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function deleteMessage(messageId) {
  const conv = getConv();
  if (!conv || !messageId) return;
  if (!window.confirm('删除这条消息？如果删除的是提问，它后面的 AI 回复也会一起删除。')) return;
  try {
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/messages/' + encodeURIComponent(messageId), { method: 'DELETE' });
    toast('消息已删除。', 'ok');
    await refresh();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function regenerateMessage(messageId) {
  const conv = getConv();
  if (!conv || !messageId) return;
  try {
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/messages/' + encodeURIComponent(messageId) + '/regenerate', { method: 'POST' });
    toast('已重新生成，执行面板会显示进度。', 'info');
    await refresh();
  } catch (error) {
    toast(error.message, 'error');
  }
}

const WS_RECENT_KEY = 'roundtable.workspaces';
const wsBrowser = { path: '', parent: '', dirs: [], drives: [], home: '', project: '' };

function recentWorkspaces() {
  try {
    const value = JSON.parse(localStorage.getItem(WS_RECENT_KEY) || '[]');
    return Array.isArray(value) ? value.filter((item) => typeof item === 'string').slice(0, 4) : [];
  } catch (_) {
    return [];
  }
}

function rememberWorkspace(path) {
  if (!path) return;
  const items = [path].concat(recentWorkspaces().filter((item) => item !== path)).slice(0, 6);
  try { localStorage.setItem(WS_RECENT_KEY, JSON.stringify(items)); } catch (_) { /* ignore */ }
}

async function openWorkspaceBrowser() {
  const form = $('#conversation-form');
  const initial = (form && form.elements.workspace.value) || (state.data && state.data.settings.workspace) || '';
  openDialog('workspace-dialog');
  const input = $('#ws-path-input');
  if (input) input.value = initial;
  await loadWorkspaceDir(initial);
}

async function loadWorkspaceDir(path) {
  try {
    const data = await api('/api/fs/list?path=' + encodeURIComponent(path || ''));
    wsBrowser.path = data.path || '';
    wsBrowser.parent = data.parent || '';
    wsBrowser.dirs = data.dirs || [];
    wsBrowser.drives = data.drives || [];
    wsBrowser.home = data.home || '';
    wsBrowser.project = data.project || '';
    renderWorkspaceBrowser();
  } catch (error) {
    toast(error.message, 'error');
  }
}

function renderWorkspaceBrowser() {
  const quick = $('#ws-quick');
  if (quick) {
    const chips = [];
    if (wsBrowser.home) chips.push({ label: '主目录', path: wsBrowser.home });
    if (wsBrowser.project) chips.push({ label: '项目目录', path: wsBrowser.project });
    (wsBrowser.drives || []).forEach((drive) => chips.push({ label: drive, path: drive }));
    recentWorkspaces().forEach((path) => chips.push({ label: path.split(/[\\/]/).filter(Boolean).pop() || path, path: path, title: path }));
    quick.innerHTML = chips.map((item) =>
      '<button type="button" class="ws-chip" data-action="ws-enter" data-path="' + escapeHtml(item.path) + '" title="' + escapeHtml(item.title || item.path) + '">' + escapeHtml(item.label) + '</button>'
    ).join('');
  }
  const current = $('#ws-current-path');
  if (current) current.textContent = wsBrowser.path || '—';
  const input = $('#ws-path-input');
  if (input && wsBrowser.path) input.value = wsBrowser.path;

  const rows = [];
  if (wsBrowser.parent) {
    rows.push('<div class="ws-item parent"><button type="button" class="ws-item-main" data-action="ws-enter" data-path="' + escapeHtml(wsBrowser.parent) + '"><span class="ws-item-icon">↰</span><span>上一级</span></button></div>');
  }
  (wsBrowser.dirs || []).forEach((dir) => {
    rows.push('<div class="ws-item">' +
      '<button type="button" class="ws-item-main" data-action="ws-enter" data-path="' + escapeHtml(dir.path) + '"><span class="ws-item-icon">📁</span><span class="ws-item-name">' + escapeHtml(dir.name) + '</span></button>' +
      '<button type="button" class="ws-item-use" data-action="ws-use-path" data-path="' + escapeHtml(dir.path) + '">选择</button>' +
    '</div>');
  });
  const list = $('#ws-list');
  if (list) list.innerHTML = rows.join('') || '<div class="ws-empty">当前目录下没有子目录</div>';
  const selected = $('#ws-selected');
  if (selected) selected.textContent = wsBrowser.path ? ('将使用：' + wsBrowser.path) : '进入目标目录后点「使用当前目录」';
}

function useWorkspacePath(path) {
  const form = $('#conversation-form');
  if (!form || !form.elements.workspace) return;
  form.elements.workspace.value = path || '';
  rememberWorkspace(path || '');
  closeDialog('workspace-dialog');
  toast(path ? ('工作区已设置为 ' + path) : '已改为跟随全局工作区。', 'ok');
  renderWorkspaceBrowser();
}

async function pickWorkspace() {
  await openWorkspaceBrowser();
}

async function manualTurn(personaId) {
  const conv = getConv();
  if (!conv) return;
  try {
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/turn', {
      method: 'POST',
      body: JSON.stringify({ persona_id: personaId }),
    });
    toast('已让该成员发言。', 'info');
  } catch (error) {
    toast(error.message, 'error');
  }
}

function toggleWork() {
  if (state.recipient === 'all') {
    toast('先选择一位成员，再开启派活模式。', 'info');
    return;
  }
  state.work = !state.work;
  renderComposer();
}

async function copyMessage(messageId) {
  const message = findMessage(messageId);
  if (!message) return;
  try {
    await navigator.clipboard.writeText(message.content || '');
    toast('已复制。', 'ok');
  } catch (_) {
    toast('浏览器不允许访问剪贴板。', 'error');
  }
}

/* ---------- dialogs ---------- */

function modelData() {
  return (state.data && state.data.models) || {
    default_model: '',
    default_reasoning_effort: '',
    models: [],
  };
}

function findModel(modelId) {
  if (!modelId) return null;
  return (modelData().models || []).find((model) => model.id === modelId) || null;
}

function renderFallbackPicker() {
  const form = $('#persona-form');
  const select = $('#fallback-target-select');
  if (!form || !select) return;
  const codexModels = (modelData().models || []);
  const gemini = geminiModes();
  const provider = form.elements.fallback_provider.value || '';
  const model = form.elements.fallback_model.value || '';
  const legacyGemini = form.elements.gemini_fallback_model ? (form.elements.gemini_fallback_model.value || '') : '';
  let current = '';
  if (model && provider === 'gemini_web') current = 'gemini:' + model;
  else if (model) current = 'codex:' + model;
  else if (legacyGemini) current = 'gemini:' + legacyGemini;
  let html = '<option value="">不启用兜底</option>';
  html += '<optgroup label="Codex 全部模型">' + codexModels.map((item) =>
    '<option value="codex:' + escapeHtml(item.id) + '">' + escapeHtml((item.name || item.id) + ' · ' + item.id) + '</option>'
  ).join('') + '</optgroup>';
  const geminiOptions = gemini.modes.filter((item) => !item.locked).map((item) =>
    '<option value="gemini:' + escapeHtml(item.id) + '">' + escapeHtml((item.label || item.id) + ' · ' + (item.sublabel || 'Gemini')) + '</option>'
  ).join('');
  if (geminiOptions) html += '<optgroup label="Gemini 全部可用模型">' + geminiOptions + '</optgroup>';
  select.innerHTML = html;
  if (current && !Array.from(select.options).some((option) => option.value === current)) {
    select.insertAdjacentHTML('beforeend', '<option value="' + escapeHtml(current) + '">' + escapeHtml(current) + '</option>');
  }
  select.value = current;
  renderFallbackEffort();
}

function renderFallbackEffort() {
  const form = $('#persona-form');
  const select = $('#fallback-effort-select');
  if (!form || !select) return;
  const provider = form.elements.fallback_provider.value || '';
  const model = form.elements.fallback_model.value || '';
  let options = [];
  let current = '';
  let help = '主模型失败时自动切换。兜底目标的思考深度可单独设置。';
  if (provider === 'codex' && model) {
    const item = findModel(model);
    const levels = (item && item.reasoning_levels) || [];
    current = form.elements.fallback_reasoning_effort.value || '';
    options = [{ value: '', label: '模型默认' }].concat(levels.map((level) => ({
      value: level.effort,
      label: level.effort + (level.description ? ' · ' + level.description : ''),
    })));
    if (!levels.length) options = [{ value: '', label: '该模型使用默认强度' }];
    help = item
      ? '兜底 Codex 模型：' + item.id + '；可选 ' + (levels.length ? levels.map((level) => level.effort).join(' / ') : '默认')
      : '兜底 Codex 模型：' + model;
  } else if (provider === 'gemini_web' && model) {
    const item = findGeminiMode(model);
    current = form.elements.fallback_gemini_thinking.value || '';
    options = [{ value: '', label: '网页默认' }].concat(geminiModes().levels.map((level) => ({
      value: level.id,
      label: level.label + (level.desc ? ' · ' + level.desc : ''),
    })));
    help = item ? '兜底 Gemini 模型：' + (item.label || item.id) + '；可单独选择思考等级' : '兜底 Gemini 模型：' + model;
  } else {
    options = [{ value: '', label: '先选择兜底模型' }];
    select.disabled = true;
  }
  select.disabled = !(provider && model);
  const allowed = new Set(options.map((item) => item.value));
  if (!allowed.has(current)) current = '';
  select.innerHTML = options.map((item) => '<option value="' + escapeHtml(item.value) + '">' + escapeHtml(item.label) + '</option>').join('');
  select.value = current;
  if (provider === 'codex') form.elements.fallback_reasoning_effort.value = current;
  if (provider === 'gemini_web') form.elements.fallback_gemini_thinking.value = current;
  const helpEl = $('#fallback-effort-help');
  if (helpEl) helpEl.textContent = help;
}

function fmtContext(value) {
  const n = Number(value || 0);
  if (!n) return '';
  if (n >= 1000000) return (n / 1000000).toFixed(n >= 2000000 ? 0 : 1) + 'M';
  if (n >= 1000) return Math.round(n / 1000) + 'K';
  return String(n);
}

const SPEAK_MODES = [
  { id: 'free', label: '自由发言', short: '自由', desc: '每轮都会发言，也响应 @。', help: '参与普通轮询，每轮获得一次发言机会。' },
  { id: 'mention_only', label: '被 @ 才发言', short: '@才发言', desc: '不参与普通轮询，被点名才说。', help: '只有用户或其他 AI 在消息里 @ 这个成员时才发言。' },
  { id: 'self_select', label: '自己选择时机', short: '自选', desc: '每轮可以判断是否值得发言。', help: '每轮获得发言机会，模型认为没必要发言时只回复 [[PASS]] 并跳过。' },
  { id: 'observer', label: '只观察', short: '观察', desc: '不主动发言，只能手动点名或派活。', help: '不进入自动轮询，也不会因为普通对话自动开口；手动发言、派活和 @ 仍然可用。' },
];

const FILE_PERMISSION_OPTIONS = ['read', 'workspace_write', 'full_write'];

function personaPermissionIds(persona) {
  const raw = persona && Array.isArray(persona.file_permissions) ? persona.file_permissions : [];
  const normalized = raw.filter((item) => FILE_PERMISSION_OPTIONS.includes(item));
  if (normalized.length) return normalized;
  const fallback = state.data && state.data.settings ? state.data.settings.work_sandbox : 'workspace-write';
  if (fallback === 'danger-full-access') return ['read', 'workspace_write', 'full_write'];
  if (fallback === 'workspace-write') return ['read', 'workspace_write'];
  return ['read'];
}

function permissionShortLabel(persona) {
  const permissions = personaPermissionIds(persona);
  if (permissions.includes('full_write')) return '完全写入';
  if (permissions.includes('workspace_write')) return '读+受限写';
  return '只读';
}

function speakModeInfo(value) {
  return SPEAK_MODES.find((item) => item.id === value) || SPEAK_MODES[0];
}

function renderSpeakModes() {
  const form = $('#persona-form');
  if (!form || !form.elements.speak_mode) return;
  let current = form.elements.speak_mode.value || 'free';
  if (!SPEAK_MODES.some((item) => item.id === current)) current = 'free';
  form.elements.speak_mode.value = current;
  const row = $('#speak-mode-row');
  if (row) {
    row.innerHTML = SPEAK_MODES.map((item) =>
      '<button type="button" class="speak-mode-option ' + (item.id === current ? 'active' : '') + '" data-speak-mode="' + escapeHtml(item.id) + '">' +
        '<span class="sm-head"><span class="sm-title">' + escapeHtml(item.label) + '</span>' + (item.id === current ? '<span class="sm-check">✓</span>' : '') + '</span>' +
        '<span class="sm-desc">' + escapeHtml(item.desc) + '</span>' +
      '</button>'
    ).join('');
  }
  const help = $('#speak-mode-help');
  if (help) help.textContent = speakModeInfo(current).help;
}

function renderModelPicker() {
  const form = $('#persona-form');
  if (!form || !form.elements.model) return;
  const data = modelData();
  const models = data.models || [];
  const selectedId = form.elements.model.value || '';
  const selected = models.find((model) => model.id === selectedId) || null;
  const defaultModel = models.find((model) => model.id === data.default_model) || null;
  const display = selected || defaultModel;
  const triggerMain = $('#model-trigger-main');
  const triggerMeta = $('#model-trigger-meta');
  if (triggerMain) triggerMain.textContent = selected ? (selected.name || selected.id) : '继承 Codex 默认';
  if (triggerMeta) {
    const parts = [];
    if (selected) {
      parts.push(selected.id);
      if (selected.context_window) parts.push(fmtContext(selected.context_window));
    } else {
      parts.push(data.default_model || 'Codex 配置');
      if (data.default_reasoning_effort) parts.push('思考 ' + data.default_reasoning_effort);
    }
    triggerMeta.textContent = parts.join(' · ');
  }

  const rows = [{ id: '', name: '继承 Codex 默认', idLabel: data.default_model || '', desc: '使用 Codex 当前配置', meta: data.default_reasoning_effort || '' }];
  models.forEach((model) => {
    rows.push({
      id: model.id,
      name: model.name || model.id,
      idLabel: model.id,
      desc: model.description || '',
      meta: fmtContext(model.context_window),
    });
  });
  const optionsEl = $('#model-options');
  if (optionsEl) {
    optionsEl.innerHTML = rows.map((option) =>
      '<button type="button" class="model-option ' + (option.id === selectedId ? 'active' : '') + '" data-model-id="' + escapeHtml(option.id) + '" data-search="' + escapeHtml((option.name + ' ' + option.idLabel + ' ' + option.desc).toLowerCase()) + '">' +
        '<span class="model-option-copy"><span class="model-option-name">' + escapeHtml(option.name) + '</span><span class="model-option-id">' + escapeHtml(option.idLabel) + '</span></span>' +
        '<span class="model-option-meta">' + escapeHtml(option.meta) + '</span>' +
        (option.id === selectedId ? '<span class="model-check">✓</span>' : '') +
      '</button>'
    ).join('');
  }

  const effort = form.elements.reasoning_effort.value || '';
  const levels = (display && display.reasoning_levels) || [];
  const effortEl = $('#effort-row');
  if (effortEl) {
    effortEl.innerHTML = '<button type="button" class="effort-chip inherit ' + (effort ? '' : 'active') + '" data-effort="">继承' + (data.default_reasoning_effort ? ' ' + escapeHtml(data.default_reasoning_effort) : '') + '</button>' +
      levels.map((level) =>
        '<button type="button" class="effort-chip ' + (effort === level.effort ? 'active' : '') + '" data-effort="' + escapeHtml(level.effort) + '" title="' + escapeHtml(level.description || '') + '">' + escapeHtml(level.effort) + '</button>'
      ).join('');
  }
  const help = $('#model-help');
  if (help) {
    help.textContent = selected
      ? '已选 ' + selected.id + '；思考强度可选 ' + (levels.length ? levels.map((level) => level.effort).join(' / ') : '默认')
      : '留空 = 继承 Codex 默认模型';
  }

}

const FALLBACK_GEMINI_THINKING = [
  { id: 'low', label: '低', desc: '快速、高效' },
  { id: 'medium', label: '中', desc: '深度适中' },
  { id: 'high', label: '高', desc: '超级详尽' },
];

function geminiModes() {
  const data = (state.data && state.data.gemini_modes) || {};
  const modes = Array.isArray(data.modes) && data.modes.length ? data.modes : [];
  const levels = Array.isArray(data.thinking_levels) && data.thinking_levels.length ? data.thinking_levels : FALLBACK_GEMINI_THINKING;
  return {
    modes,
    levels,
    defaultMode: data.default_mode || '',
    detectedAt: data.detected_at || '',
    source: data.source || 'fallback',
  };
}

function findGeminiMode(value) {
  const target = String(value || '').trim().toLowerCase();
  if (!target) return null;
  const modes = geminiModes().modes;
  return modes.find((mode) => [mode.id, mode.mode_id, mode.label, mode.sublabel]
    .filter(Boolean)
    .some((item) => String(item).toLowerCase() === target)) || null;
}

function renderGeminiModelPicker() {
  const form = $('#persona-form');
  if (!form || !form.elements.gemini_model) return;
  const data = geminiModes();
  let selectedId = form.elements.gemini_model.value || '';
  let selected = findGeminiMode(selectedId);
  if (selectedId && (!selected || selected.locked)) {
    form.elements.gemini_model.value = '';
    selectedId = '';
    selected = null;
  }
  const triggerMain = $('#gemini-model-trigger-main');
  const triggerMeta = $('#gemini-model-trigger-meta');
  if (triggerMain) triggerMain.textContent = selected ? (selected.label || selected.id) : '网页默认';
  if (triggerMeta) {
    triggerMeta.textContent = selected
      ? [selected.sublabel, selected.id === data.defaultMode ? '网页当前' : ''].filter(Boolean).join(' · ')
      : '沿用 Gemini 网页当前模型';
  }

  const rows = [{ id: '', name: '网页默认', idLabel: '不修改网页设置', desc: '沿用 Gemini 网页当前模型', meta: '' }];
  data.modes.forEach((mode) => {
    rows.push({
      id: mode.id,
      name: mode.label || mode.id,
      idLabel: mode.sublabel || mode.mode_id || mode.id,
      desc: mode.desc || '',
      meta: mode.locked ? '需升级' : (mode.id === data.defaultMode ? '网页当前' : ''),
      locked: Boolean(mode.locked),
    });
  });
  const optionsEl = $('#gemini-model-options');
  if (optionsEl) {
    optionsEl.innerHTML = rows.map((option) =>
      '<button type="button" class="model-option ' + (option.id === selectedId ? 'active' : '') + (option.locked ? ' locked' : '') + '" data-gemini-mode-id="' + escapeHtml(option.id) + '" data-locked="' + (option.locked ? '1' : '0') + '" ' + (option.locked ? 'disabled' : '') + ' data-search="' + escapeHtml((option.name + ' ' + option.idLabel + ' ' + option.desc).toLowerCase()) + '">' +
        '<span class="model-option-copy"><span class="model-option-name">' + escapeHtml(option.name) + '</span><span class="model-option-id">' + escapeHtml(option.idLabel) + '</span></span>' +
        '<span class="model-option-meta">' + escapeHtml(option.meta) + '</span>' +
        (option.id === selectedId ? '<span class="model-check">✓</span>' : '') +
      '</button>'
    ).join('');
  }
  const help = $('#gemini-model-help');
  if (help) {
    const when = data.detectedAt ? ' · ' + data.detectedAt.replace('T', ' ').slice(0, 16) : '';
    help.textContent = '已读取 ' + data.modes.length + ' 个网页模型' + when + '；选择会实际应用到 Gemini 网页。';
  }

}

function renderGeminiThinking() {
  const form = $('#persona-form');
  if (!form || !form.elements.gemini_thinking) return;
  let current = form.elements.gemini_thinking.value || '';
  if (current === 'standard') current = 'medium';
  if (current === 'extended') current = 'high';
  const levels = geminiModes().levels;
  if (current && !levels.some((level) => level.id === current)) current = '';
  form.elements.gemini_thinking.value = current;
  const options = [{ value: '', label: '默认', desc: '沿用网页当前设置' }].concat(
    levels.map((level) => ({ value: level.id, label: level.label, desc: level.desc || '' }))
  );
  const row = $('#gemini-thinking-row');
  if (!row) return;
  row.innerHTML = options.map((option) =>
    '<button type="button" class="effort-chip ' + (option.value === current ? 'active' : '') + '" data-gemini-thinking="' + escapeHtml(option.value) + '" title="' + escapeHtml(option.desc || '') + '">' + escapeHtml(option.label) + '</button>'
  ).join('');
}

async function refreshGeminiModes() {
  try {
    toast('正在从 Gemini 网页读取模型与思考等级…', 'info');
    const payload = await api('/api/gemini/modes/refresh', { method: 'POST' });
    if (!state.data) state.data = {};
    state.data.gemini_modes = payload;
    renderGeminiModelPicker();
    renderGeminiThinking();
    if (payload.error) toast('部分读取失败：' + payload.error, 'error');
    else toast('已读取 ' + (payload.modes || []).length + ' 个 Gemini 模型。', 'ok');
  } catch (error) {
    toast(error.message, 'error');
  }
}

function updateProviderFields() {
  const form = $('#persona-form');
  if (!form) return;
  const provider = form.elements.provider.value;
  $$('.codex-only', form).forEach((el) => el.classList.toggle('hidden', provider !== 'codex'));
  $$('.gemini-only', form).forEach((el) => el.classList.toggle('hidden', provider !== 'gemini_web'));
  if (provider === 'gemini_web') refreshGeminiStatus();
}

function setGeminiStatusUI(status) {
  const logged = Boolean(status && status.logged_in);
  let text = logged ? ('Cookie 已保存' + (status.captured_at ? ' · ' + fmtTime(status.captured_at) : '')) : '未登录';
  if (logged && status && status.needs_verification) text += ' · 建议重新登录';
  if (!logged && status && status.state === 'starting') text = '正在打开登录窗口…';
  if (!logged && status && status.state === 'waiting_login') text = '等待 Google 登录…';
  if (status && (status.state === 'error' || status.state === 'timeout')) text = status.message || '登录失败';
  $$('.gemini-status').forEach((el) => {
    el.textContent = text;
    el.className = 'gemini-status ' + ((logged && !(status && status.needs_verification)) ? 'ok' : ((status && (status.state === 'error' || status.state === 'timeout')) ? 'err' : ''));
  });
}

async function refreshGeminiStatus() {
  try {
    const status = await api('/api/gemini/login/status');
    setGeminiStatusUI(status);
  } catch (_) {
    /* ignore */
  }
}

async function startGeminiLogin() {
  try {
    const status = await api('/api/gemini/login', { method: 'POST' });
    setGeminiStatusUI(status);
    toast('已打开 Google 登录窗口，请完成登录。', 'info');
    clearInterval(state.geminiPoll);
    state.geminiPoll = setInterval(async () => {
      try {
        const current = await api('/api/gemini/login/status');
        setGeminiStatusUI(current);
        if (current.state === 'captured') {
          clearInterval(state.geminiPoll);
          state.geminiPoll = null;
          toast('Gemini 登录成功，Cookie 已保存。', 'ok');
          refresh();
        } else if (current.state === 'error' || current.state === 'timeout' || current.state === 'cancelled') {
          clearInterval(state.geminiPoll);
          state.geminiPoll = null;
          toast(current.message || 'Gemini 登录已结束。', current.state === 'cancelled' ? 'info' : 'error');
        }
      } catch (_) {
        /* keep polling */
      }
    }, 2000);
  } catch (error) {
    toast(error.message, 'error');
  }
}

function openDialog(id) {
  const dialog = document.getElementById(id);
  if (dialog) dialog.showModal();
}

function closeDialog(id) {
  const dialog = document.getElementById(id);
  if (dialog) dialog.close();
}

function pricingModelIds() {
  if (!state.data) return [];
  const ids = new Set();
  const configured = (state.data.settings && state.data.settings.model_prices) || {};
  Object.keys(configured).forEach((model) => ids.add(model));
  const defaultModel = state.data.models && state.data.models.default_model;
  if (defaultModel) ids.add(defaultModel);
  (state.data.personas || []).forEach((persona) => {
    if ((persona.provider || 'codex') === 'codex' && persona.model) ids.add(persona.model);
  });
  (state.data.conversations || []).forEach((conv) => {
    (conv.messages || []).forEach((message) => {
      const meta = message.meta || {};
      if ((meta.provider || 'codex') !== 'codex' || !meta.usage) return;
      const resolved = resolvedUsageModel(meta.model);
      if (resolved) ids.add(resolved);
    });
  });
  return Array.from(ids).filter(Boolean).sort((a, b) => a.localeCompare(b));
}

function renderPriceTable() {
  const table = $('#price-table');
  if (!table || !state.data) return;
  const prices = state.data.settings.model_prices || {};
  const models = pricingModelIds();
  if (!models.length) {
    table.innerHTML = '<div class="price-empty">还没有使用过 Codex 模型。</div>';
    return;
  }
  const currency = usageCurrencyMeta().code;
  table.innerHTML = '<div class="price-row price-head"><span>模型</span><span>输入</span><span>缓存输入</span><span>输出</span></div>' +
    models.map((model) => {
      const price = prices[model] || {};
      const field = (kind, value) =>
        '<input type="number" min="0" step="0.0001" data-price-model="' + escapeHtml(model) + '" data-price-kind="' + kind + '" value="' + escapeHtml(value == null ? '' : value) + '" placeholder="未配置" aria-label="' + escapeHtml(model + ' ' + kind + ' 单价') + '">';
      return '<div class="price-row">' +
        '<code title="' + escapeHtml(model) + '">' + escapeHtml(shortModel(model)) + '</code>' +
        field('input', price.input) +
        field('cached_input', price.cached_input) +
        field('output', price.output) +
      '</div>';
    }).join('') +
    '<small class="price-unit">单位：' + escapeHtml(currency) + ' / 百万 Token</small>';
}

function collectModelPrices() {
  const prices = {};
  $$('#price-table [data-price-model]').forEach((input) => {
    const model = input.getAttribute('data-price-model');
    const kind = input.getAttribute('data-price-kind');
    if (!model || !kind) return;
    prices[model] = prices[model] || {};
    const raw = input.value.trim();
    if (raw !== '') prices[model][kind] = Number(raw);
  });
  return prices;
}

function openSettings() {
  const form = $('#settings-form');
  if (!form || !state.data) return;
  const settings = state.data.settings;
  Object.keys(settings).forEach((key) => {
    const field = form.elements[key];
    if (field) field.value = settings[key];
  });
  renderPriceTable();
  openDialog('settings-dialog');
  refreshGeminiStatus();
}

function openParticipantDialog() {
  const conv = getConv();
  if (!conv || !state.data) return;
  renderParticipantAddList();
  openDialog('participant-dialog');
}

function renderParticipantAddList() {
  const conv = getConv();
  const list = $('#participant-add-list');
  if (!conv || !list || !state.data) return;
  const ids = new Set(conv.participant_ids || []);
  const available = state.data.personas.filter((persona) => !ids.has(persona.id));
  list.innerHTML = available.map((persona) => {
    const provider = persona.provider === 'gemini_web' ? 'Gemini' : 'Codex';
    const speak = speakModeInfo(persona.speak_mode || 'free').short;
    return '<div class="participant-add-item" style="--accent:' + safeColor(persona.color) + '">' +
      '<span class="pa-avatar">' + escapeHtml(persona.emoji || '🤖') + '</span>' +
      '<span class="pa-copy"><span class="pa-name">' + escapeHtml(persona.name) + (persona.is_host ? ' · 主理人' : '') + '</span><span class="pa-meta">' + escapeHtml(provider + ' · ' + speak) + '</span><span class="pa-role">' + escapeHtml(persona.role || '') + '</span></span>' +
      '<button type="button" class="ip-delegate" data-action="add-participant-now" data-id="' + escapeHtml(persona.id) + '">加入</button>' +
    '</div>';
  }).join('') || '<div class="event-empty">所有角色都已经在这个圆桌里了。可以新建一个角色。</div>';
}

async function addParticipant(personaId) {
  const conv = getConv();
  if (!conv || !personaId) return;
  try {
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/participants', {
      method: 'POST',
      body: JSON.stringify({ persona_id: personaId }),
    });
    toast('成员已加入当前圆桌。', 'ok');
    await refresh();
    renderParticipantAddList();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function removeParticipant(personaId) {
  const conv = getConv();
  if (!conv || !personaId) return;
  const persona = getPersona(personaId);
  if (!persona) return;
  const extra = persona.is_host ? '\n\n这是主理人，移出后自动主理将不可用。' : '';
  if (!window.confirm('把「' + persona.name + '」移出当前圆桌？角色本身不会被删除。' + extra)) return;
  try {
    await api('/api/conversations/' + encodeURIComponent(conv.id) + '/participants/' + encodeURIComponent(personaId), { method: 'DELETE' });
    toast('成员已移出当前圆桌。', 'ok');
    await refresh();
  } catch (error) {
    toast(error.message, 'error');
  }
}

function newPersonaFromParticipant() {
  const conv = getConv();
  state.addNewToConv = conv ? conv.id : null;
  closeDialog('participant-dialog');
  openPersonaDialog(null);
}

function openPersonaDialog(personaId) {
  const form = $('#persona-form');
  if (!form) return;
  form.reset();
  const persona = personaId ? getPersona(personaId) : null;
  form.elements.id.value = persona ? persona.id : '';
  form.elements.emoji.value = persona ? (persona.emoji || '🤖') : '🤖';
  form.elements.name.value = persona ? persona.name : '';
  form.elements.color.value = persona ? safeColor(persona.color) : '#7c9cff';
  form.elements.role.value = persona ? persona.role : '';
  form.elements.provider.value = persona ? (persona.provider || 'codex') : 'codex';
  form.elements.model.value = persona ? (persona.model || '') : '';
  let fallbackProvider = persona ? (persona.fallback_provider || '') : '';
  let fallbackModel = persona ? (persona.fallback_model || '') : '';
  const legacyFallback = persona ? (persona.gemini_fallback_model || '') : '';
  if (!fallbackModel && legacyFallback) { fallbackProvider = 'gemini_web'; fallbackModel = legacyFallback; }
  if (!fallbackProvider && fallbackModel) fallbackProvider = 'codex';
  form.elements.fallback_provider.value = fallbackProvider;
  form.elements.fallback_model.value = fallbackModel;
  form.elements.fallback_reasoning_effort.value = persona ? (persona.fallback_reasoning_effort || '') : '';
  form.elements.fallback_gemini_thinking.value = persona ? (persona.fallback_gemini_thinking || '') : '';
  form.elements.reasoning_effort.value = persona ? (persona.reasoning_effort || '') : '';
  const geminiModelValue = persona ? (persona.gemini_model || '') : '';
  const geminiMatch = findGeminiMode(geminiModelValue);
  form.elements.gemini_model.value = geminiMatch ? geminiMatch.id : '';
  form.elements.gemini_gem.value = persona ? (persona.gemini_gem || '') : '';
  let geminiThinkingValue = persona ? (persona.gemini_thinking || '') : '';
  if (geminiThinkingValue === 'standard') geminiThinkingValue = 'medium';
  if (geminiThinkingValue === 'extended') geminiThinkingValue = 'high';
  if (!['', 'low', 'medium', 'high'].includes(geminiThinkingValue)) geminiThinkingValue = '';
  form.elements.gemini_thinking.value = geminiThinkingValue;
  form.elements.max_chars.value = persona ? (persona.max_chars || 500) : 500;
  form.elements.speak_mode.value = persona ? (persona.speak_mode || 'free') : 'free';
  const permissionIds = personaPermissionIds(persona);
  $$('input[name="file_permissions"]', form).forEach((input) => {
    input.checked = permissionIds.includes(input.value);
  });
  form.elements.require_approval.checked = persona ? Boolean(persona.require_approval) : false;
  form.elements.can_delegate.checked = persona ? Boolean(persona.can_delegate) : true;
  form.elements.is_host.checked = persona ? Boolean(persona.is_host) : false;
  form.elements.can_spawn_subagents.checked = persona ? Boolean(persona.can_spawn_subagents) : false;
  $('#persona-dialog-title').textContent = persona ? '编辑成员' : '添加成员';
  renderSpeakModes();
  renderModelPicker();
  renderGeminiModelPicker();
  renderGeminiThinking();
  renderFallbackPicker();
  updateProviderFields();
  const deleteBtn = $('#delete-persona-btn');
  if (deleteBtn) deleteBtn.classList.toggle('hidden', !persona);
  openDialog('persona-dialog');
  setTimeout(() => form.elements.name.focus(), 20);
}

function openConversationDialog(conversationId) {
  const form = $('#conversation-form');
  if (!form || !state.data) return;
  form.reset();
  const conv = conversationId ? state.data.conversations.find((item) => item.id === conversationId) : null;
  form.elements.id.value = conv ? conv.id : '';
  form.elements.title.value = conv ? conv.title : '';
  form.elements.topic.value = conv ? conv.topic : '';
  if (form.elements.workspace) form.elements.workspace.value = conv ? (conv.workspace || '') : '';
  if (form.elements.auto_host) form.elements.auto_host.checked = conv ? conv.auto_host !== false : true;
  const selected = conv ? conv.participant_ids : state.data.personas.slice(0, 3).map((persona) => persona.id);
  const box = $('#participant-checkboxes');
  if (box) {
    box.innerHTML = state.data.personas.map((persona) =>
      '<label><input type="checkbox" value="' + escapeHtml(persona.id) + '" ' + (selected.includes(persona.id) ? 'checked' : '') + '> ' + escapeHtml((persona.emoji || '🤖') + ' ' + persona.name) + '</label>'
    ).join('');
  }
  $('#conversation-dialog-title').textContent = conv ? '编辑圆桌' : '新建圆桌';
  const deleteBtn = $('#delete-conversation-btn');
  if (deleteBtn) deleteBtn.classList.toggle('hidden', !conv);
  openDialog('conversation-dialog');
}

function openDelegateDialog(personaId, task) {
  const form = $('#delegate-form');
  if (!form) return;
  const persona = getPersona(personaId);
  if (!persona) return;
  form.reset();
  form.elements.persona_id.value = persona.id;
  form.elements.task.value = task || '';
  $('#delegate-persona-name').textContent = persona.name;
  openDialog('delegate-dialog');
  setTimeout(() => form.elements.task.focus(), 20);
}

function openExportDialog() {
  if (!getConv()) return;
  openDialog('export-dialog');
}

function enqueueApproval(request) {
  if (!request || !request.id || state.approvalSeen.has(request.id)) return;
  state.approvalSeen.add(request.id);
  state.approvalQueue.push(request);
  if (!state.approvalActive) showNextApproval();
  else toast('Codex 又提交了一项待确认操作，将在当前确认后显示。', 'info');
}

function approvalKindLabel(kind) {
  return {
    command: '命令执行',
    file_change: '文件修改',
    permissions: '额外权限',
  }[kind] || '敏感操作';
}

function showNextApproval() {
  state.approvalActive = state.approvalQueue.shift() || null;
  const dialog = $('#approval-dialog');
  if (!state.approvalActive) {
    if (dialog && dialog.open) dialog.close();
    return;
  }
  const request = state.approvalActive;
  const reason = $('#approval-reason');
  const command = $('#approval-command');
  const kind = $('#approval-kind');
  const cwd = $('#approval-cwd');
  if (reason) {
    reason.textContent = request.reason || (
      request.kind === 'file_change'
        ? 'Codex 请求修改当前文件权限范围之外的文件。'
        : 'Codex 请求执行一项超出当前权限的操作。'
    );
  }
  if (command) {
    command.textContent = request.command || request.grant_root || (
      request.permissions ? JSON.stringify(request.permissions, null, 2) : ''
    );
  }
  if (kind) kind.textContent = approvalKindLabel(request.kind);
  if (cwd) cwd.textContent = request.cwd || '';
  const allowed = request.available_decisions || ['accept', 'decline', 'cancel'];
  const acceptBtn = $('#approval-accept-btn');
  const sessionBtn = $('#approval-session-btn');
  if (acceptBtn) acceptBtn.classList.toggle('hidden', !allowed.includes('accept'));
  if (sessionBtn) sessionBtn.classList.toggle('hidden', !allowed.includes('acceptForSession'));
  if (dialog && !dialog.open) dialog.showModal();
}

function enqueuePendingApprovals() {
  const pending = state.data && Array.isArray(state.data.pending_approvals)
    ? state.data.pending_approvals
    : [];
  pending.forEach((request) => enqueueApproval(request));
}

async function resolveApproval(decision) {
  const request = state.approvalActive;
  if (!request) return;
  const dialog = $('#approval-dialog');
  const buttons = dialog ? $$('button', dialog) : [];
  buttons.forEach((button) => { button.disabled = true; });
  try {
    await api(
      '/api/conversations/' + encodeURIComponent(request.conversation_id) + '/approvals/' + encodeURIComponent(request.id),
      { method: 'POST', body: JSON.stringify({ decision: decision }) },
    );
    toast(decision === 'accept' || decision === 'acceptForSession' ? '已允许 Codex 继续执行。' : '已拒绝本次操作。', 'ok');
    state.approvalActive = null;
    showNextApproval();
  } catch (error) {
    buttons.forEach((button) => { button.disabled = false; });
    toast(error.message, 'error');
  }
}

function downloadExport(format) {
  const conv = getConv();
  if (!conv) return;
  const url = '/api/conversations/' + encodeURIComponent(conv.id) + '/export?format=' + encodeURIComponent(format);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = '';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  closeDialog('export-dialog');
  toast(format === 'json' ? 'JSON 导出已开始。' : 'Markdown 导出已开始。', 'ok');
}

async function copyExportMarkdown() {
  const conv = getConv();
  if (!conv) return;
  try {
    const response = await fetch('/api/conversations/' + encodeURIComponent(conv.id) + '/export?format=md');
    if (!response.ok) throw new Error('导出失败：HTTP ' + response.status);
    const text = await response.text();
    await navigator.clipboard.writeText(text);
    toast('Markdown 已复制到剪贴板。', 'ok');
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ---------- websocket ---------- */

function scheduleRefresh() {
  clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(refresh, 140);
}

async function refresh() {
  try {
    const data = await api('/api/bootstrap');
    state.data = data;
    if (!state.data.conversations.some((conv) => conv.id === state.activeId)) {
      state.activeId = state.data.active_conversation_id || (state.data.conversations[0] && state.data.conversations[0].id) || null;
    }
    renderAll();
    enqueuePendingApprovals();
  } catch (error) {
    toast(error.message, 'error');
  }
}

function handleEvent(event) {
  if (!event || !event.type) return;
  if (event.type === 'hello') {
    state.connected = true;
    setConnection('online');
    return;
  }
  if (event.type === 'ping') return;
  if (event.type === 'state.changed' || event.type === 'conversation.changed') {
    scheduleRefresh();
    return;
  }
  if (event.type === 'toast') {
    toast(event.message, event.level || 'info');
    return;
  }
  const conv = event.conversation_id ? state.data.conversations.find((item) => item.id === event.conversation_id) : null;
  if (!conv) {
    scheduleRefresh();
    return;
  }
  if (event.type === 'filechanges.updated') {
    const active = getConv();
    if (active && active.id === event.conversation_id) {
      active.file_changes = event.file_changes || [];
      renderInspector();
    }
    return;
  }
  if (event.type === 'memory.updated') {
    if (state.memory && state.memory.conversation_id === conv.id) {
      state.memory.stats = event.stats || state.memory.stats;
      if ($('#memory-dialog') && $('#memory-dialog').open) {
        clearTimeout(state.memoryRefreshTimer);
        state.memoryRefreshTimer = setTimeout(() => refreshMemory({ silent: true }), 700);
      }
      renderInspector();
    }
    return;
  }
  if (event.type === 'subagent.updated') {
    const subs = conv.subagents || (conv.subagents = []);
    const idx = subs.findIndex((item) => item.id === event.subagent.id);
    if (idx >= 0) subs[idx] = event.subagent;
    else subs.push(event.subagent);
    renderInspector();
    return;
  }
  if (event.type === 'agent.skipped') {
    pushEvent((event.persona_name || 'AI') + ' 选择暂不发言', '');
    return;
  }
  if (event.type === 'message.deleted') {
    conv.messages = conv.messages.filter((message) => message.id !== event.message_id);
    renderMessages();
    renderSidebar();
    renderHeader();
    renderInspector();
    return;
  }
  if (event.type === 'message.added') {
    const exists = conv.messages.some((message) => message.id === event.message.id);
    upsertMessage(conv, event.message);
    if (!exists && event.message.role === 'assistant') {
      pushEvent((event.message.name || 'AI') + ' 开始发言', '');
    }
    if (!exists && event.message.role === 'user' && event.message.meta && (event.message.meta.kind === 'delegation' || event.message.meta.kind === 'handoff')) {
      pushEvent(event.message.meta.kind === 'handoff' ? '交给 Codex 接手整场讨论' : '收到一个派活任务', 'tool');
    }
    renderMessages();
    renderSidebar();
    renderHeader();
    renderInspector();
    return;
  }
  if (event.type === 'message.updated') {
    upsertMessage(conv, event.message);
    const key = event.message.id + ':' + ((event.message.meta || {}).status || '');
    if ((event.message.meta || {}).status === 'done' && !state.notified.has(key)) {
      state.notified.add(key);
      pushEvent((event.message.name || 'AI') + ' 完成发言', 'ok');
    }
    if ((event.message.meta || {}).status === 'error' && !state.notified.has(key)) {
      state.notified.add(key);
      pushEvent((event.message.name || 'AI') + ' 执行失败', 'err');
    }
    if ((event.message.meta || {}).status === 'stopped' && !state.notified.has(key)) {
      state.notified.add(key);
      pushEvent((event.message.name || 'AI') + ' 已停止', '');
    }
    renderMessages();
    renderSidebar();
    renderHeader();
    renderInspector();
    return;
  }
  if (event.type === 'run.state') {
    if (!state.data.run_states) state.data.run_states = {};
    const wasRunning = Boolean((state.data.run_states[conv.id] || {}).running);
    const wasPaused = Boolean((state.data.run_states[conv.id] || {}).paused);
    state.data.run_states[conv.id] = {
      running: Boolean(event.running),
      auto: Boolean(event.auto),
      paused: Boolean(event.paused),
      persona_id: event.persona_id,
      persona_name: event.persona_name,
      mode: event.mode,
      message_id: event.message_id,
      prompt: event.prompt,
      work: event.work,
    };
    if (event.running && !wasRunning) pushEvent('开始运行：' + (event.persona_name || 'Codex'), '');
    if (event.paused && !wasPaused) pushEvent('任务已暂停', '');
    if (!event.paused && wasPaused) pushEvent('任务已继续', '');
    renderMessages();
    renderHeader();
    renderSidebar();
    renderInspector();
    return;
  }
  if (event.type === 'turn.event') {
    const message = conv.messages.find((item) => item.id === event.message_id);
    if (!message) return;
    const payload = event.event || {};
    if (payload.type === 'approval_request') {
      enqueueApproval(payload.request);
      pushEvent('等待你确认：' + approvalKindLabel((payload.request || {}).kind), 'tool');
    } else if (payload.type === 'approval_resolved') {
      pushEvent(payload.decision === 'accept' || payload.decision === 'acceptForSession' ? '已允许敏感操作' : '已拒绝敏感操作', 'ok');
    } else if (payload.type === 'tool') {
      message.meta = message.meta || {};
      message.meta.events = message.meta.events || [];
      const tool = payload.tool || {};
      const idx = message.meta.events.findIndex((item) => item.id && item.id === tool.id && item.kind === tool.kind);
      if (idx >= 0) message.meta.events[idx] = tool;
      else message.meta.events.push(tool);
      let summary = tool.summary || tool.command || '工具调用';
      if (tool.kind === 'command') summary = '⌘ ' + String(tool.command || '').replace(/\s+/g, ' ').slice(0, 100);
      else summary = '• ' + String(summary).replace(/\s+/g, ' ').slice(0, 100);
      pushEvent(summary, 'tool');
    } else if (payload.type === 'thinking') {
      pushEvent(String(payload.text || '').replace(/\s+/g, ' ').slice(0, 120), '');
    } else if (payload.type === 'error') {
      pushEvent(payload.message || 'Codex 错误', 'err');
    }
    renderMessages();
    renderInspector();
  }
}

function connectWs() {
  if (state.ws && (state.ws.readyState === WebSocket.OPEN || state.ws.readyState === WebSocket.CONNECTING)) return;
  const protocol = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(protocol + '://' + location.host + '/ws');
  state.ws = ws;
  setConnection('connecting');
  ws.onopen = () => setConnection('online');
  ws.onmessage = (event) => {
    try {
      handleEvent(JSON.parse(event.data));
    } catch (error) {
      console.error(error);
    }
  };
  ws.onclose = () => {
    state.connected = false;
    setConnection('offline');
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = setTimeout(connectWs, 1600);
  };
  ws.onerror = () => {
    try { ws.close(); } catch (_) { /* ignore */ }
  };
}

/* ---------- forms ---------- */

function bindForms() {
  bindMentionPicker();
  const usageConversationSelect = $('#usage-conversation-select');
  if (usageConversationSelect) {
    usageConversationSelect.addEventListener('change', () => {
      state.usageView.conversationId = usageConversationSelect.value;
      state.usageView.personaId = 'all';
      state.usageView.round = 'all';
      state.usageView.entryPage = 1;
      renderUsageView();
    });
  }
  const usagePersonaSelect = $('#usage-persona-select');
  if (usagePersonaSelect) {
    usagePersonaSelect.addEventListener('change', () => {
      state.usageView.personaId = usagePersonaSelect.value || 'all';
      state.usageView.entryPage = 1;
      renderUsageView();
    });
  }
  const usageRoundSelect = $('#usage-round-select');
  if (usageRoundSelect) {
    usageRoundSelect.addEventListener('change', () => {
      state.usageView.round = usageRoundSelect.value || 'all';
      state.usageView.entryPage = 1;
      renderUsageView();
    });
  }
  document.addEventListener('change', (event) => {
    if (!event.target || event.target.id !== 'usage-page-size') return;
    const size = Number(event.target.value);
    if (![10, 20, 50, 100].includes(size)) return;
    state.usageView.entryPageSize = size;
    state.usageView.entryPage = 1;
    renderUsageView();
    requestAnimationFrame(() => {
      const scroller = $('.usage-scroll');
      const section = $('#usage-records-section');
      if (scroller && section) scroller.scrollTop = Math.max(0, section.offsetTop - 12);
    });
  });
  const memoryPersonaSelect = $('#memory-persona-select');
  if (memoryPersonaSelect) {
    memoryPersonaSelect.addEventListener('change', () => {
      state.memoryPersonaId = memoryPersonaSelect.value;
      renderMemoryPersona();
      const previewSelect = $('#memory-preview-persona');
      if (previewSelect) previewSelect.value = state.memoryPersonaId;
      refreshMemory({ silent: true, personaId: state.memoryPersonaId });
    });
  }
  const memoryPreviewPersona = $('#memory-preview-persona');
  if (memoryPreviewPersona) {
    memoryPreviewPersona.addEventListener('change', () => {
      state.memoryPersonaId = memoryPreviewPersona.value;
      previewMemoryInject();
    });
  }

  const approvalDialog = $('#approval-dialog');
  if (approvalDialog) {
    approvalDialog.addEventListener('cancel', (event) => {
      event.preventDefault();
      resolveApproval('decline');
    });
  }

  const settingsForm = $('#settings-form');
  if (settingsForm) {
    settingsForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const payload = {};
      ['workspace', 'codex_bin', 'codex_home', 'default_model', 'work_sandbox', 'gemini_browser_path'].forEach((key) => {
        payload[key] = settingsForm.elements[key].value.trim();
      });
      payload.usage_currency = settingsForm.elements.usage_currency.value || 'CNY';
      payload.model_prices = collectModelPrices();
      payload.turn_timeout = Number(settingsForm.elements.turn_timeout.value || 300);
      payload.gemini_timeout = Number(settingsForm.elements.gemini_timeout.value || 600);
      payload.turn_delay = Number(settingsForm.elements.turn_delay.value || 1);
      payload.max_context_messages = Number(settingsForm.elements.max_context_messages.value || 28);
      payload.memory_summary_threshold = Number(settingsForm.elements.memory_summary_threshold.value || 8);
      try {
        await api('/api/settings', { method: 'PATCH', body: JSON.stringify(payload) });
        closeDialog('settings-dialog');
        toast('设置已保存。', 'ok');
        await refresh();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
  }

  const personaForm = $('#persona-form');
  if (personaForm) {
    personaForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const id = personaForm.elements.id.value;
      const filePermissions = $$('input[name="file_permissions"]:checked', personaForm)
        .map((input) => input.value)
        .filter((value) => FILE_PERMISSION_OPTIONS.includes(value));
      if (!filePermissions.length) filePermissions.push('read');
      const payload = {
        name: personaForm.elements.name.value.trim(),
        emoji: personaForm.elements.emoji.value.trim() || '🤖',
        color: personaForm.elements.color.value,
        role: personaForm.elements.role.value.trim(),
        provider: personaForm.elements.provider.value,
        model: personaForm.elements.model.value.trim(),
        fallback_provider: String(personaForm.elements.fallback_target.value || '').split(':')[0],
        fallback_model: String(personaForm.elements.fallback_target.value || '').split(':').slice(1).join(':'),
        fallback_reasoning_effort: personaForm.elements.fallback_reasoning_effort.value,
        fallback_gemini_thinking: personaForm.elements.fallback_gemini_thinking.value,
        reasoning_effort: personaForm.elements.reasoning_effort.value,
        gemini_model: personaForm.elements.gemini_model.value,
        gemini_fallback_model: String(personaForm.elements.fallback_target.value || '').startsWith('gemini:') ? String(personaForm.elements.fallback_target.value).slice(7) : '',
        gemini_gem: personaForm.elements.gemini_gem.value.trim(),
        gemini_thinking: personaForm.elements.gemini_thinking.value,
        speak_mode: personaForm.elements.speak_mode.value || 'free',
        max_chars: Number(personaForm.elements.max_chars.value || 500),
        file_permissions: filePermissions,
        require_approval: personaForm.elements.require_approval.checked,
        can_delegate: personaForm.elements.can_delegate.checked,
        is_host: personaForm.elements.is_host.checked,
        can_spawn_subagents: personaForm.elements.can_spawn_subagents.checked,
      };
      try {
        const saved = id
          ? await api('/api/personas/' + encodeURIComponent(id), { method: 'PATCH', body: JSON.stringify(payload) })
          : await api('/api/personas', { method: 'POST', body: JSON.stringify(payload) });
        if (!id && state.addNewToConv) {
          const convId = state.addNewToConv;
          state.addNewToConv = null;
          try {
            await api('/api/conversations/' + encodeURIComponent(convId) + '/participants', {
              method: 'POST',
              body: JSON.stringify({ persona_id: saved.id }),
            });
            toast('新角色已创建并加入当前圆桌。', 'ok');
          } catch (error) {
            toast('角色已创建，但加入圆桌失败：' + error.message, 'error');
          }
        } else {
          toast('成员已保存。', 'ok');
        }
        closeDialog('persona-dialog');
        await refresh();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
  }

  const speakModeRow = $('#speak-mode-row');
  if (speakModeRow && personaForm) {
    speakModeRow.addEventListener('click', (event) => {
      const option = event.target.closest('[data-speak-mode]');
      if (!option) return;
      personaForm.elements.speak_mode.value = option.getAttribute('data-speak-mode') || 'free';
      renderSpeakModes();
    });
  }

  const permissionGrid = $('.permission-grid', personaForm);
  if (permissionGrid && personaForm) {
    permissionGrid.addEventListener('change', (event) => {
      if (!event.target.matches('input[name="file_permissions"]')) return;
      const read = permissionGrid.querySelector('input[value="read"]');
      const workspaceWrite = permissionGrid.querySelector('input[value="workspace_write"]');
      const fullWrite = permissionGrid.querySelector('input[value="full_write"]');
      if (fullWrite && fullWrite.checked) {
        if (read) read.checked = true;
        if (workspaceWrite) workspaceWrite.checked = true;
      } else if (workspaceWrite && workspaceWrite.checked && read) {
        read.checked = true;
      }
    });
  }

  const fallbackTarget = $('#fallback-target-select');
  if (fallbackTarget && personaForm) {
    fallbackTarget.addEventListener('change', () => {
      const raw = fallbackTarget.value || '';
      const split = raw.indexOf(':');
      if (split < 0) {
        personaForm.elements.fallback_provider.value = '';
        personaForm.elements.fallback_model.value = '';
      } else {
        personaForm.elements.fallback_provider.value = raw.slice(0, split);
        personaForm.elements.fallback_model.value = raw.slice(split + 1);
      }
      renderFallbackEffort();
    });
  }

  const fallbackEffort = $('#fallback-effort-select');
  if (fallbackEffort && personaForm) {
    fallbackEffort.addEventListener('change', () => {
      const provider = personaForm.elements.fallback_provider.value || '';
      if (provider === 'codex') personaForm.elements.fallback_reasoning_effort.value = fallbackEffort.value || '';
      if (provider === 'gemini_web') personaForm.elements.fallback_gemini_thinking.value = fallbackEffort.value || '';
    });
  }

  const modelTrigger = $('#model-trigger');
  if (modelTrigger) {
    modelTrigger.addEventListener('click', () => {
      const panel = $('#model-panel');
      if (panel) panel.classList.toggle('hidden');
    });
  }

  const modelSearch = $('#model-search');
  if (modelSearch) {
    modelSearch.addEventListener('input', () => {
      const query = modelSearch.value.trim().toLowerCase();
      $$('.model-option', $('#model-options')).forEach((row) => {
        row.classList.toggle('hidden', Boolean(query) && !(row.dataset.search || '').includes(query));
      });
    });
  }

  const modelOptions = $('#model-options');
  if (modelOptions && personaForm) {
    modelOptions.addEventListener('click', (event) => {
      const row = event.target.closest('[data-model-id]');
      if (!row) return;
      const id = row.getAttribute('data-model-id') || '';
      personaForm.elements.model.value = id;
      const model = findModel(id);
      personaForm.elements.reasoning_effort.value = model ? (model.default_reasoning_effort || '') : '';
      const panel = $('#model-panel');
      if (panel) panel.classList.add('hidden');
      renderModelPicker();
    });
  }

  const effortRow = $('#effort-row');
  if (effortRow && personaForm) {
    effortRow.addEventListener('click', (event) => {
      const chip = event.target.closest('[data-effort]');
      if (!chip) return;
      personaForm.elements.reasoning_effort.value = chip.getAttribute('data-effort') || '';
      renderModelPicker();
    });
  }

  const geminiModelTrigger = $('#gemini-model-trigger');
  if (geminiModelTrigger) {
    geminiModelTrigger.addEventListener('click', () => {
      const panel = $('#gemini-model-panel');
      if (panel) panel.classList.toggle('hidden');
    });
  }

  const geminiModelSearch = $('#gemini-model-search');
  if (geminiModelSearch) {
    geminiModelSearch.addEventListener('input', () => {
      const query = geminiModelSearch.value.trim().toLowerCase();
      $$('.model-option', $('#gemini-model-options')).forEach((row) => {
        row.classList.toggle('hidden', Boolean(query) && !(row.dataset.search || '').includes(query));
      });
    });
  }

  const geminiModelOptions = $('#gemini-model-options');
  if (geminiModelOptions && personaForm) {
    geminiModelOptions.addEventListener('click', (event) => {
      const row = event.target.closest('[data-gemini-mode-id]');
      if (!row || row.getAttribute('data-locked') === '1') return;
      personaForm.elements.gemini_model.value = row.getAttribute('data-gemini-mode-id') || '';
      const panel = $('#gemini-model-panel');
      if (panel) panel.classList.add('hidden');
      renderGeminiModelPicker();
    });
  }

  const geminiThinkingRow = $('#gemini-thinking-row');
  if (geminiThinkingRow && personaForm) {
    geminiThinkingRow.addEventListener('click', (event) => {
      const chip = event.target.closest('[data-gemini-thinking]');
      if (!chip) return;
      personaForm.elements.gemini_thinking.value = chip.getAttribute('data-gemini-thinking') || '';
      renderGeminiThinking();
    });
  }

  const wsPathInput = $('#ws-path-input');
  if (wsPathInput) {
    wsPathInput.addEventListener('keydown', async (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        await loadWorkspaceDir(wsPathInput.value.trim());
      }
    });
  }

  const providerSelect = $('#persona-provider');
  if (providerSelect) providerSelect.addEventListener('change', updateProviderFields);

  const deletePersona = $('#delete-persona-btn');
  if (deletePersona) {
    deletePersona.addEventListener('click', async () => {
      const id = personaForm && personaForm.elements.id.value;
      if (!id || !window.confirm('确定删除这个成员？历史消息会保留，但它会从所有圆桌中移除。')) return;
      try {
        await api('/api/personas/' + encodeURIComponent(id), { method: 'DELETE' });
        closeDialog('persona-dialog');
        toast('成员已删除。', 'ok');
        await refresh();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
  }

  const conversationForm = $('#conversation-form');
  if (conversationForm) {
    conversationForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const id = conversationForm.elements.id.value;
      const participantIds = $$('#participant-checkboxes input:checked').map((input) => input.value);
      const payload = {
        title: conversationForm.elements.title.value.trim(),
        topic: conversationForm.elements.topic.value.trim(),
        participant_ids: participantIds,
        workspace: conversationForm.elements.workspace ? conversationForm.elements.workspace.value.trim() : '',
        auto_host: conversationForm.elements.auto_host ? conversationForm.elements.auto_host.checked : true,
      };
      try {
        const conv = id
          ? await api('/api/conversations/' + encodeURIComponent(id), { method: 'PATCH', body: JSON.stringify(payload) })
          : await api('/api/conversations', { method: 'POST', body: JSON.stringify(payload) });
        state.activeId = conv.id;
        closeDialog('conversation-dialog');
        toast('圆桌已保存。', 'ok');
        await refresh();
        renderAll();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
  }

  const deleteConversation = $('#delete-conversation-btn');
  if (deleteConversation) {
    deleteConversation.addEventListener('click', async () => {
      const id = conversationForm && conversationForm.elements.id.value;
      if (!id || !window.confirm('确定删除这个圆桌及其全部消息？')) return;
      try {
        await api('/api/conversations/' + encodeURIComponent(id), { method: 'DELETE' });
        closeDialog('conversation-dialog');
        state.activeId = null;
        toast('圆桌已删除。', 'ok');
        await refresh();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
  }

  const delegateForm = $('#delegate-form');
  if (delegateForm) {
    delegateForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const conv = getConv();
      const personaId = delegateForm.elements.persona_id.value;
      const task = delegateForm.elements.task.value.trim();
      if (!conv || !personaId || !task) return;
      try {
        await api('/api/conversations/' + encodeURIComponent(conv.id) + '/delegate', {
          method: 'POST',
          body: JSON.stringify({ persona_id: personaId, task: task }),
        });
        closeDialog('delegate-dialog');
        toast('任务已派给本地 Codex。', 'ok');
        pushEvent('派活：' + task.slice(0, 80), 'tool');
      } catch (error) {
        toast(error.message, 'error');
      }
    });
  }

  const handoffForm = $('#handoff-form');
  if (handoffForm) {
    handoffForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const conv = getConv();
      if (!conv) return;
      const button = $('#handoff-submit-btn');
      const instruction = handoffForm.elements.instruction.value.trim();
      if (button) button.disabled = true;
      try {
        await api('/api/conversations/' + encodeURIComponent(conv.id) + '/handoff', {
          method: 'POST',
          body: JSON.stringify({ instruction: instruction }),
        });
        closeDialog('handoff-dialog');
        toast('已交给 Codex 接手，右侧面板会显示执行过程。', 'ok');
        pushEvent('交给 Codex 接手整场讨论', 'ok');
      } catch (error) {
        toast(error.message, 'error');
      } finally {
        if (button) button.disabled = false;
      }
    });
  }

  const input = $('#composer-input');
  if (input) {
    input.addEventListener('input', () => {
      input.style.height = 'auto';
      input.style.height = Math.min(190, input.scrollHeight) + 'px';
      renderMentionPicker();
    });
    input.addEventListener('click', () => renderMentionPicker());
    input.addEventListener('keyup', (event) => {
      if (['ArrowLeft', 'ArrowRight', 'Home', 'End', 'Backspace', 'Delete'].includes(event.key)) renderMentionPicker();
    });
    input.addEventListener('keydown', (event) => {
      if (event.isComposing) return;
      if (state.mentionOpen) {
        if (event.key === 'ArrowDown') {
          event.preventDefault();
          moveMention(1);
          return;
        }
        if (event.key === 'ArrowUp') {
          event.preventDefault();
          moveMention(-1);
          return;
        }
        if (event.key === 'Escape') {
          event.preventDefault();
          closeMentionPicker();
          return;
        }
        if (event.key === 'Enter' || event.key === 'Tab') {
          event.preventDefault();
          selectMentionAt(state.mentionIndex);
          return;
        }
      }
      if (event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault();
        sendMessage();
      }
    });
  }

  const recipient = $('#recipient-select');
  if (recipient) {
    recipient.addEventListener('change', () => {
      state.recipient = recipient.value;
      if (state.recipient === 'all') state.work = false;
      renderComposer();
    });
  }

  const title = $('#conv-title');
  if (title) {
    title.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        title.blur();
      }
    });
    title.addEventListener('blur', async () => {
      const conv = getConv();
      if (!conv || !title.value.trim() || title.value.trim() === conv.title) return;
      try {
        await api('/api/conversations/' + encodeURIComponent(conv.id), {
          method: 'PATCH',
          body: JSON.stringify({ title: title.value.trim() }),
        });
        conv.title = title.value.trim();
        renderSidebar();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
  }

  $$('.modal').forEach((dialog) => {
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });
  });
}

/* ---------- click delegation ---------- */

document.addEventListener('click', async (event) => {
  const closeTarget = event.target.closest('[data-close]');
  if (closeTarget) {
    closeDialog(closeTarget.getAttribute('data-close'));
    return;
  }
  const actionTarget = event.target.closest('[data-action]');
  if (!actionTarget) return;
  const action = actionTarget.getAttribute('data-action');

  if (action === 'approval-decision') {
    await resolveApproval(actionTarget.getAttribute('data-decision') || 'decline');
  } else if (action === 'open-memory') {
    openMemory();
  } else if (action === 'memory-tab') {
    state.memoryTab = actionTarget.getAttribute('data-memory-tab') || 'summary';
    renderMemoryTabs();
  } else if (action === 'memory-refresh') {
    await refreshMemory({ silent: false });
  } else if (action === 'memory-summarize') {
    await summarizeMemory();
  } else if (action === 'memory-save-summary') {
    await saveMemorySummary();
  } else if (action === 'memory-save-persona') {
    await saveMemoryPersona();
  } else if (action === 'memory-rebuild') {
    await rebuildMemory();
  } else if (action === 'memory-clear') {
    await clearMemory();
  } else if (action === 'memory-preview') {
    await previewMemoryInject();
  } else if (action === 'toggle-pin') {
    await togglePin(actionTarget.getAttribute('data-message-id'));
  } else if (action === 'select-conversation') {
    await selectConversation(actionTarget.getAttribute('data-id'));
  } else if (action === 'delete-conversation') {
    const id = actionTarget.getAttribute('data-id');
    if (!id || !window.confirm('确定删除整个会话？此操作不可恢复。')) return;
    try {
      await api('/api/conversations/' + encodeURIComponent(id), { method: 'DELETE' });
      if (state.activeId === id) state.activeId = null;
      toast('会话已删除。', 'ok');
      await refresh();
    } catch (error) {
      toast(error.message, 'error');
    }
  } else if (action === 'new-conversation') {
    openConversationDialog(null);
  } else if (action === 'edit-conversation') {
    openConversationDialog(state.activeId);
  } else if (action === 'new-persona') {
    openPersonaDialog(null);
  } else if (action === 'edit-persona') {
    openPersonaDialog(actionTarget.getAttribute('data-id'));
  } else if (action === 'settings') {
    openSettings();
  } else if (action === 'open-usage') {
    openUsage();
  } else if (action === 'close-usage') {
    closeUsage();
  } else if (action === 'usage-persona') {
    state.usageView.personaId = actionTarget.getAttribute('data-id') || 'all';
    state.usageView.entryPage = 1;
    renderUsageView();
  } else if (action === 'usage-round') {
    state.usageView.round = actionTarget.getAttribute('data-round') || 'all';
    state.usageView.entryPage = 1;
    renderUsageView();
  } else if (action === 'usage-page') {
    const nextPage = Number(actionTarget.getAttribute('data-page'));
    if (Number.isFinite(nextPage) && nextPage >= 1) {
      state.usageView.entryPage = Math.floor(nextPage);
      renderUsageView();
      requestAnimationFrame(() => {
        const scroller = $('.usage-scroll');
        const section = $('#usage-records-section');
        if (scroller && section) scroller.scrollTop = Math.max(0, section.offsetTop - 12);
      });
    }
  } else if (action === 'toggle-sidebar') {
    toggleSidebar();
  } else if (action === 'toggle-inspector') {
    toggleInspector();
  } else if (action === 'start-auto') {
    await startAuto();
  } else if (action === 'export') {
    openExportDialog();
  } else if (action === 'export-md') {
    downloadExport('md');
  } else if (action === 'export-json') {
    downloadExport('json');
  } else if (action === 'export-copy') {
    await copyExportMarkdown();
  } else if (action === 'gemini-login') {
    await startGeminiLogin();
  } else if (action === 'refresh-gemini-modes') {
    await refreshGeminiModes();
  } else if (action === 'host-review') {
    await hostReview();
  } else if (action === 'handoff') {
    openHandoffDialog();
  } else if (action === 'stop-auto') {
    await stopAuto();
  } else if (action === 'toggle-pause') {
    await togglePause();
  } else if (action === 'delete-message') {
    await deleteMessage(actionTarget.getAttribute('data-message-id'));
  } else if (action === 'regenerate') {
    await regenerateMessage(actionTarget.getAttribute('data-message-id'));
  } else if (action === 'add-participant') {
    openParticipantDialog();
  } else if (action === 'add-participant-now') {
    await addParticipant(actionTarget.getAttribute('data-id'));
  } else if (action === 'remove-participant') {
    await removeParticipant(actionTarget.getAttribute('data-id'));
  } else if (action === 'new-persona-from-participant') {
    newPersonaFromParticipant();
  } else if (action === 'pick-workspace') {
    await pickWorkspace();
  } else if (action === 'ws-go') {
    const input = $('#ws-path-input');
    await loadWorkspaceDir(input ? input.value.trim() : '');
  } else if (action === 'ws-enter') {
    await loadWorkspaceDir(actionTarget.getAttribute('data-path') || '');
  } else if (action === 'ws-use-path') {
    useWorkspacePath(actionTarget.getAttribute('data-path') || '');
  } else if (action === 'ws-use') {
    useWorkspacePath(wsBrowser.path);
  } else if (action === 'clear-conversation-workspace') {
    const form = $('#conversation-form');
    if (form && form.elements.workspace) form.elements.workspace.value = '';
  } else if (action === 'send') {
    await sendMessage();
  } else if (action === 'toggle-work') {
    toggleWork();
  } else if (action === 'delegate') {
    const personaId = actionTarget.getAttribute('data-persona-id');
    const messageId = actionTarget.getAttribute('data-message-id');
    const message = messageId ? findMessage(messageId) : null;
    openDelegateDialog(personaId, message ? message.content : '');
  } else if (action === 'copy-file-path') {
    await copyFilePath(actionTarget.getAttribute('data-path') || '');
  } else if (action === 'copy-message') {
    await copyMessage(actionTarget.getAttribute('data-message-id'));
  } else if (action === 'suggestion') {
    setComposer(actionTarget.getAttribute('data-text') || '');
  } else if (action === 'manual-turn') {
    await manualTurn(actionTarget.getAttribute('data-persona-id'));
  }
});

/* ---------- boot ---------- */

async function boot() {
  try {
    state.data = await api('/api/bootstrap');
    if (!state.data.models) state.data.models = await api('/api/models');
    state.activeId = state.data.active_conversation_id || (state.data.conversations[0] && state.data.conversations[0].id) || null;
    bindForms();
    renderAll();
    enqueuePendingApprovals();
    refreshGeminiStatus();
    setConnection('connecting');
    connectWs();
  } catch (error) {
    toast('启动失败：' + error.message, 'error');
    setConnection('offline');
  }
}

boot();
