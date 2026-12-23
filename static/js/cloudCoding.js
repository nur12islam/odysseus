/**
 * Cloud Coding Module — admin-only GitHub task -> branch + pull request flow.
 *
 * Backend API lives under /api/cloud-coding and is admin-gated. The GitHub
 * token is write-only from the browser's perspective: it is sent once when the
 * connection is saved, never returned by the API, and the token field is
 * always rendered empty.
 */

import uiModule from './ui.js';
import markdownModule from './markdown.js';
import { makeWindowDraggable } from './windowDrag.js';
import Modals from './modalManager.js';

const API_BASE = window.location.origin;
const API = `${API_BASE}/api/cloud-coding`;
const MODAL_ID = 'cloud-coding-modal';

const POLL_MS = 2500;
const DEFAULT_MAX_STEPS = 20;
const MAX_STEPS_LIMIT = 60;
const MAX_TITLE_CHARS = 120;
const MAX_PROMPT_CHARS = 20000;

let _open = false;
let _activeTab = 'tasks'; // 'tasks' | 'new' | 'connection'
let _escHandler = null;
let _pollTimer = null;
let _observer = null;

let _connection = null;
let _connectionLoaded = false;
let _connectionError = '';
let _connectionPromise = null;
let _connectionBusy = false;
let _connectionDirty = false;
let _connectionFormError = '';
let _connectionNotice = '';

let _tasks = [];
let _tasksLoaded = false;
let _tasksError = '';
let _tasksSignature = '';
let _tasksFetching = false;
let _expandedTaskId = null;

// taskId -> { items, lastId, loaded, loading, error, promise }
const _eventsCache = new Map();

let _newTaskBusy = false;
let _newTaskError = '';

// ---------------------------------------------------------------------------
// Small helpers
// ---------------------------------------------------------------------------

function _esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function _toast(msg) {
  try { uiModule.showToast(msg); } catch (_) { /* non-fatal */ }
}

function _errorToast(msg) {
  try { uiModule.showError(msg); } catch (_) { console.error(msg); }
}

async function _api(path, { method = 'GET', body } = {}) {
  const init = {
    method,
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
  };
  if (body !== undefined) init.body = JSON.stringify(body);
  let res;
  try {
    res = await fetch(`${API}${path}`, init);
  } catch (_) {
    throw new Error('Could not reach the Odysseus server. Check your connection and try again.');
  }
  let data = null;
  try { data = await res.json(); } catch (_) { /* non-JSON error body */ }
  if (!res.ok) {
    const detail = data && data.detail;
    let msg;
    if (typeof detail === 'string' && detail.trim()) msg = detail;
    else if (Array.isArray(detail) && detail.length) {
      msg = detail.map(d => (d && typeof d === 'object' ? (d.msg || JSON.stringify(d)) : String(d))).join('; ');
    } else if (res.status === 401) msg = 'You need to sign in again.';
    else if (res.status === 403) msg = 'Cloud Coding is admin-only.';
    else if (res.status === 404) msg = 'Not found.';
    else msg = `Request failed (${res.status})`;
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  return data;
}

function _body() {
  return document.querySelector(`#${MODAL_ID} .cc-body`);
}

function _parseDate(value) {
  if (!value) return null;
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? null : d;
}

function _timeAgo(value) {
  const d = _parseDate(value);
  if (!d) return '';
  const diff = Math.max(0, Date.now() - d.getTime());
  const sec = Math.floor(diff / 1000);
  if (sec < 45) return 'just now';
  const min = Math.floor(sec / 60);
  if (min < 60) return `${Math.max(1, min)}m ago`;
  const hr = Math.floor(min / 60);
  if (hr < 24) return `${hr}h ago`;
  const day = Math.floor(hr / 24);
  if (day < 30) return `${day}d ago`;
  return d.toLocaleDateString();
}

function _absTime(value) {
  const d = _parseDate(value);
  return d ? d.toLocaleString() : '';
}

function _fmtClock(value) {
  const d = _parseDate(value);
  if (!d) return '';
  return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function _durationLabel(start, end) {
  const a = _parseDate(start);
  const b = _parseDate(end);
  if (!a || !b) return '';
  const sec = Math.max(0, Math.round((b.getTime() - a.getTime()) / 1000));
  if (sec < 60) return `${sec}s`;
  const min = Math.floor(sec / 60);
  const rem = sec % 60;
  if (min < 60) return `${min}m ${rem}s`;
  const hr = Math.floor(min / 60);
  return `${hr}h ${min % 60}m`;
}

function _shortSha(sha) {
  const s = String(sha || '').trim();
  return s ? s.slice(0, 7) : '';
}

function _safePrUrl(url) {
  const raw = String(url || '').trim();
  if (!raw) return '';
  try {
    const u = new URL(raw);
    if (u.protocol === 'https:' && (u.hostname === 'github.com' || u.hostname.endsWith('.github.com'))) {
      return u.href;
    }
  } catch (_) { /* invalid URL */ }
  return '';
}

function _renderMarkdown(text) {
  const raw = String(text || '').trim();
  if (!raw) return '';
  try {
    return markdownModule.processWithThinking(markdownModule.squashOutsideCode(raw));
  } catch (_) {
    return `<pre>${_esc(raw)}</pre>`;
  }
}

function _isActiveStatus(status) {
  return status === 'queued' || status === 'running';
}

function _statusLabel(status) {
  switch (status) {
    case 'queued': return 'Queued';
    case 'running': return 'Running';
    case 'succeeded': return 'Succeeded';
    case 'failed': return 'Failed';
    case 'cancelled': return 'Cancelled';
    case 'aborted': return 'Aborted';
    default: return status ? String(status) : 'Unknown';
  }
}

function _statusClass(status) {
  switch (status) {
    case 'queued':
    case 'running':
    case 'succeeded':
    case 'failed':
    case 'cancelled':
    case 'aborted':
      return status;
    default:
      return 'queued';
  }
}

function _tokenSourceLabel(source) {
  if (source === 'stored') return 'Saved encrypted token';
  if (source === 'env') return 'Server GITHUB_TOKEN';
  return 'No token';
}

function _connectionReady(c) {
  return !!(c && c.configured && c.has_token);
}

// ---------------------------------------------------------------------------
// Connection state
// ---------------------------------------------------------------------------

async function _fetchConnection() {
  try {
    const data = await _api('/connection');
    _connection = data && typeof data === 'object' ? data : null;
    _connectionError = '';
  } catch (e) {
    _connectionError = (e && e.message) || 'Could not load the GitHub connection.';
  } finally {
    _connectionLoaded = true;
  }
  _updateConnectionIndicators();
  return _connection;
}

function _ensureConnection(force = false) {
  if (_connectionPromise) return _connectionPromise;
  if (_connectionLoaded && !force) return Promise.resolve(_connection);
  _connectionPromise = _fetchConnection().finally(() => { _connectionPromise = null; });
  return _connectionPromise;
}

function _updateConnectionIndicators() {
  const dot = document.getElementById('cc-conn-dot');
  const pill = document.getElementById('cc-tab-status');
  const c = _connection;
  const loaded = _connectionLoaded;
  if (dot) {
    dot.classList.remove('ok', 'warn', 'off');
    if (!loaded) dot.classList.add('off');
    else if (_connectionReady(c)) dot.classList.add('ok');
    else if (c && c.configured) dot.classList.add('warn');
    else dot.classList.add('off');
  }
  if (pill) {
    pill.classList.remove('ok', 'warn');
    if (!loaded) {
      pill.textContent = '';
    } else if (_connectionReady(c)) {
      pill.textContent = 'GitHub connected';
      pill.classList.add('ok');
    } else if (c && c.configured) {
      pill.textContent = 'Token missing';
      pill.classList.add('warn');
    } else {
      pill.textContent = 'Setup needed';
      pill.classList.add('warn');
    }
  }
}

// ---------------------------------------------------------------------------
// Tasks state + events
// ---------------------------------------------------------------------------

function _updateTaskCount() {
  const n = _tasksLoaded ? String(_tasks.length) : '';
  const tabCount = document.getElementById('cc-tab-count');
  if (tabCount) tabCount.textContent = n;
  const headCount = document.getElementById('cc-task-count');
  if (headCount) headCount.textContent = n;
}

function _eventsFor(taskId) {
  return _eventsCache.get(taskId) || null;
}

function _ensureEventsEntry(taskId) {
  let cache = _eventsCache.get(taskId);
  if (!cache) {
    cache = { items: [], lastId: 0, loaded: false, loading: false, error: '', promise: null };
    _eventsCache.set(taskId, cache);
  }
  return cache;
}

function _fetchEvents(taskId, { reset = false } = {}) {
  if (!taskId) return Promise.resolve(null);
  const cache = _ensureEventsEntry(taskId);
  if (cache.loading && cache.promise) return cache.promise;
  if (reset) {
    cache.items = [];
    cache.lastId = 0;
    cache.loaded = false;
  }
  cache.loading = true;
  cache.error = '';
  cache.promise = (async () => {
    try {
      let after = cache.lastId || 0;
      for (let page = 0; page < 10; page++) {
        const data = await _api(`/tasks/${encodeURIComponent(taskId)}/events?after=${after}&limit=500`);
        const evs = Array.isArray(data && data.events) ? data.events : [];
        if (evs.length) {
          cache.items.push(...evs);
          const last = evs[evs.length - 1];
          cache.lastId = Number((data && data.last_id) || (last && last.id) || cache.lastId) || cache.lastId;
          after = cache.lastId;
        }
        if (evs.length < 500) break;
      }
      cache.loaded = true;
    } catch (e) {
      cache.error = (e && e.message) || 'Could not load task events.';
      cache.loaded = true;
    } finally {
      cache.loading = false;
      cache.promise = null;
    }
    return cache;
  })();
  return cache.promise;
}

async function _fetchTasks() {
  if (_tasksFetching) return;
  _tasksFetching = true;
  try {
    const data = await _api('/tasks');
    const list = Array.isArray(data && data.tasks) ? data.tasks : [];
    const sig = JSON.stringify(list);
    const changed = sig !== _tasksSignature;
    _tasks = list;
    _tasksSignature = sig;
    _tasksError = '';
    _tasksLoaded = true;
    _updateTaskCount();
    if (_open && _activeTab === 'tasks' && changed) _renderTaskList();
    if (_expandedTaskId) {
      await _fetchEvents(_expandedTaskId);
      if (_open && _activeTab === 'tasks') _syncEventTimeline(_expandedTaskId);
    }
  } catch (e) {
    _tasksError = (e && e.message) || 'Could not load tasks.';
    _tasksLoaded = true;
    if (_open && _activeTab === 'tasks') _renderTaskList();
  } finally {
    _tasksFetching = false;
  }
}

// ---------------------------------------------------------------------------
// Event timeline rendering
// ---------------------------------------------------------------------------

function _renderEventHtml(ev) {
  const type = String((ev && ev.type) || 'event');
  const data = ev && ev.data && typeof ev.data === 'object' ? ev.data : {};
  const time = _fmtClock(ev && ev.created_at);
  let body = '';
  if (type === 'phase') {
    body = `<span>${_esc(data.message || data.phase || 'Working…')}</span>`;
  } else if (type === 'tool_start') {
    const tool = _esc(data.tool || 'tool');
    const cmd = data.command ? `<span class="cc-event-command">${_esc(data.command)}</span>` : '';
    body = `<span class="cc-event-tool">&#8594; ${tool}</span>${cmd}`;
  } else if (type === 'tool_output') {
    const tool = _esc(data.tool || 'tool');
    const exitCode = data.exit_code;
    const exit = (typeof exitCode === 'number') ? `<span class="cc-event-exit">exit ${_esc(exitCode)}</span>` : '';
    const out = data.output ? `<pre class="cc-event-output">${_esc(data.output)}</pre>` : '';
    body = `<span class="cc-event-tool">&#8592; ${tool}</span>${exit}${out}`;
  } else if (type === 'agent_step') {
    const round = data.round != null ? data.round : '';
    body = `<span>Agent round ${_esc(round)}</span>`;
  } else if (type === 'error') {
    body = `<span>${_esc(data.message || 'Agent error')}</span>`;
  } else if (type === 'notice') {
    body = `<span>${_esc(data.message || 'Notice')}</span>`;
  } else if (type === 'status') {
    body = `<span>${_esc(data.message || data.status || 'Status updated')}</span>`;
  } else {
    body = `<span>${_esc(data.message || type)}</span>`;
  }
  let cls = '';
  if (type === 'error') cls = ' cc-event-error';
  else if (type === 'status') cls = ' cc-event-status';
  else if (type === 'phase') cls = ' cc-event-phase';
  const timeHtml = time ? `<span class="cc-event-time">${_esc(time)}</span>` : '';
  return `<div class="cc-event${cls}">${timeHtml}<span class="cc-event-body">${body}</span></div>`;
}

function _syncEventTimeline(taskId) {
  if (!taskId) return;
  const el = document.getElementById(`cc-events-${taskId}`);
  if (!el) return;
  const cache = _eventsCache.get(taskId);
  if (!cache) return;
  const lastRendered = Number(el.dataset.lastId || 0);
  const fresh = cache.items.filter(ev => Number(ev && ev.id || 0) > lastRendered);
  if (fresh.length) {
    el.querySelectorAll('.cc-event-empty').forEach(node => node.remove());
    const wasNearBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) < 40;
    const frag = document.createDocumentFragment();
    for (const ev of fresh) {
      const holder = document.createElement('div');
      holder.innerHTML = _renderEventHtml(ev);
      if (holder.firstElementChild) frag.appendChild(holder.firstElementChild);
    }
    el.appendChild(frag);
    const last = fresh[fresh.length - 1];
    el.dataset.lastId = String(Number(last && last.id) || lastRendered);
    if (wasNearBottom) el.scrollTop = el.scrollHeight;
    return;
  }
  if (cache.error) {
    el.innerHTML = `<div class="cc-event-empty">${_esc(cache.error)}</div>`;
    return;
  }
  if (cache.loaded && !cache.loading && !cache.items.length) {
    el.innerHTML = '<div class="cc-event-empty">No events recorded yet.</div>';
  }
}

// ---------------------------------------------------------------------------
// Tasks tab
// ---------------------------------------------------------------------------

function _renderBanner() {
  const host = document.getElementById('cc-tasks-banner');
  if (!host) return;
  let html = '';
  if (_connectionError) {
    html = `<div class="cc-banner cc-banner-warn"><span>${_esc(_connectionError)}</span><button type="button" class="admin-btn-sm" data-cc-goto="connection">Open Connection</button></div>`;
  } else if (_connectionLoaded) {
    const c = _connection || {};
    if (!c.configured) {
      html = '<div class="cc-banner cc-banner-warn"><span>Connect a GitHub repository before starting a Cloud Coding task.</span><button type="button" class="admin-btn-sm" data-cc-goto="connection">Open Connection</button></div>';
    } else if (!c.has_token) {
      html = '<div class="cc-banner cc-banner-warn"><span>No GitHub token is configured. Add one in Connection settings or set <code>GITHUB_TOKEN</code> on the server.</span><button type="button" class="admin-btn-sm" data-cc-goto="connection">Open Connection</button></div>';
    } else {
      const login = c.github_login ? ` as <strong>${_esc(c.github_login)}</strong>` : '';
      html = `<div class="cc-banner cc-banner-ok"><span>Connected to <strong>${_esc(c.repository)}</strong>${login} · PR base <code>${_esc(c.base_branch || 'main')}</code> · ${_esc(_tokenSourceLabel(c.token_source))}</span></div>`;
    }
  }
  host.innerHTML = html;
  host.querySelectorAll('[data-cc-goto]').forEach(btn => {
    btn.addEventListener('click', () => _switchTab(btn.dataset.ccGoto));
  });
}

function _renderTaskCard(task) {
  const id = String(task && task.id || '');
  const safeId = _esc(id);
  const status = String(task && task.status || 'queued');
  const statusCls = _statusClass(status);
  const statusLabel = _statusLabel(status);
  const expanded = _expandedTaskId === id;
  const active = _isActiveStatus(status);
  const title = _esc((task && task.title) || 'Untitled task');
  const repository = _esc((task && task.repository) || '');
  const branch = String(task && task.branch_name || '');
  const baseBranch = _esc((task && task.base_branch) || 'main');
  const createdAbs = _absTime(task && task.created_at);
  const createdAgo = _timeAgo(task && task.created_at);
  const prUrl = _safePrUrl(task && task.pr_url);
  const prNumber = task && task.pr_number;
  const metaBits = [];
  if (repository) metaBits.push(`<code>${repository}</code>`);
  if (branch) metaBits.push(`<code>${_esc(branch)}</code> &#8594; <code>${baseBranch}</code>`);
  if (createdAgo) metaBits.push(`<span title="${_esc(createdAbs)}">${_esc(createdAgo)}</span>`);
  const metaHtml = metaBits.join(' · ');

  let details = '';
  if (expanded) {
    const errorText = String((task && task.error) || '').trim();
    const resultText = String((task && task.result) || '').trim();
    const promptText = String((task && task.prompt) || '').trim();
    const changed = Array.isArray(task && task.changed_files) ? task.changed_files : [];
    const cache = _eventsFor(id);
    const eventsPlaceholder = (cache && cache.loaded && !cache.error && !cache.items.length)
      ? 'No events recorded yet.'
      : 'Loading events…';

    const stats = [];
    if (task && task.model) stats.push(`<span class="cc-stat-chip"><strong>Model</strong> ${_esc(task.model)}</span>`);
    const rounds = Number(task && task.rounds) || 0;
    const maxSteps = Number(task && task.max_steps) || DEFAULT_MAX_STEPS;
    if (active || rounds > 0 || status === 'succeeded' || status === 'failed') {
      stats.push(`<span class="cc-stat-chip"><strong>Rounds</strong> ${_esc(rounds)} / ${_esc(maxSteps)}</span>`);
    }
    const toolCalls = Number(task && task.tool_calls) || 0;
    if (active || toolCalls > 0 || status === 'succeeded' || status === 'failed') {
      stats.push(`<span class="cc-stat-chip"><strong>Tool calls</strong> ${_esc(toolCalls)}</span>`);
    }
    const commitShort = _shortSha(task && task.commit_sha);
    if (commitShort) stats.push(`<span class="cc-stat-chip"><strong>Commit</strong> <code>${_esc(commitShort)}</code></span>`);
    const dur = _durationLabel(task && (task.started_at || task.created_at), task && task.finished_at);
    if (dur) stats.push(`<span class="cc-stat-chip"><strong>Duration</strong> ${_esc(dur)}</span>`);

    const filesHtml = changed.length
      ? `<details class="cc-files"><summary>${changed.length} changed file${changed.length === 1 ? '' : 's'}</summary><ul>${changed.slice(0, 200).map(f => `<li><code>${_esc(f)}</code></li>`).join('')}${changed.length > 200 ? `<li>…and ${changed.length - 200} more</li>` : ''}</ul></details>`
      : '';

    const prHtml = prUrl
      ? `<a class="admin-btn-add cc-pr-link" href="${_esc(prUrl)}" target="_blank" rel="noopener noreferrer">Open PR${prNumber ? ` #${_esc(prNumber)}` : ''}</a>`
      : '';

    details = `
      <div class="cc-task-details">
        ${errorText ? `<div class="cc-error-box">${_esc(errorText)}</div>` : ''}
        ${promptText ? `<div class="cc-detail-block"><div class="cc-detail-label">Prompt</div><div class="cc-prompt">${_esc(promptText)}</div></div>` : ''}
        ${resultText ? `<div class="cc-detail-block"><div class="cc-detail-label">Agent summary</div><div class="cc-result">${_renderMarkdown(resultText)}</div></div>` : ''}
        ${stats.length ? `<div class="cc-task-stats">${stats.join('')}</div>` : ''}
        ${filesHtml}
        <div class="cc-detail-block">
          <div class="cc-detail-label">Progress</div>
          <div class="cc-event-timeline" id="cc-events-${safeId}" data-last-id="0">
            <div class="cc-event-empty">${eventsPlaceholder}</div>
          </div>
        </div>
        <div class="cc-task-actions">
          ${prHtml}
          <button type="button" class="admin-btn-sm cc-copy-branch-btn" data-branch="${_esc(branch)}"${branch ? '' : ' disabled'}>Copy branch</button>
          <span class="cc-spacer"></span>
          ${active ? `<button type="button" class="admin-btn-sm cc-cancel-btn" data-task-id="${safeId}">Cancel task</button>` : ''}
          ${!active ? `<button type="button" class="admin-btn-sm cc-delete-btn" data-task-id="${safeId}">Delete</button>` : ''}
        </div>
      </div>
    `;
  }

  return `
    <div class="cc-task-card${expanded ? ' expanded' : ''}" data-task-id="${safeId}">
      <button type="button" class="cc-task-head" data-task-id="${safeId}" aria-expanded="${expanded ? 'true' : 'false'}">
        <span class="cc-status-dot cc-status-${statusCls}" aria-hidden="true"></span>
        <span class="cc-task-headtext">
          <span class="cc-task-title">${title}</span>
          <span class="cc-task-meta">${metaHtml}</span>
        </span>
        <span class="cc-status-pill cc-status-${statusCls}">${_esc(statusLabel)}</span>
        <svg class="cc-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="9 18 15 12 9 6"/></svg>
      </button>
      ${details}
    </div>
  `;
}

function _copyText(text) {
  const raw = String(text || '');
  if (!raw) return;
  const fallback = () => {
    try {
      const ta = document.createElement('textarea');
      ta.value = raw;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand('copy');
      ta.remove();
      if (ok) _toast('Branch name copied');
      else _errorToast('Could not copy branch name');
    } catch (_) {
      _errorToast('Could not copy branch name');
    }
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(raw).then(() => _toast('Branch name copied')).catch(fallback);
  } else {
    fallback();
  }
}

async function _cancelTask(taskId, btn) {
  if (!taskId) return;
  if (btn) { btn.disabled = true; btn.textContent = 'Cancelling…'; }
  try {
    await _api(`/tasks/${encodeURIComponent(taskId)}/cancel`, { method: 'POST' });
    _toast('Task cancelled');
    _tasksSignature = '';
    await _fetchTasks();
    if (_expandedTaskId === taskId) {
      await _fetchEvents(taskId);
      if (_open && _activeTab === 'tasks') _syncEventTimeline(taskId);
    }
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = 'Cancel task'; }
    _errorToast((e && e.message) || 'Could not cancel the task.');
  }
}

async function _deleteTask(taskId) {
  if (!taskId) return;
  const task = _tasks.find(t => t.id === taskId);
  const name = (task && task.title) ? `"${task.title}"` : 'this task';
  let ok = false;
  try {
    ok = await uiModule.styledConfirm(
      `Delete ${name}? Its event history will be removed. Existing Git branches and pull requests are not affected.`,
      { confirmText: 'Delete', danger: true },
    );
  } catch (_) { ok = false; }
  if (!ok) return;
  try {
    await _api(`/tasks/${encodeURIComponent(taskId)}`, { method: 'DELETE' });
    _tasks = _tasks.filter(t => t.id !== taskId);
    _eventsCache.delete(taskId);
    if (_expandedTaskId === taskId) _expandedTaskId = null;
    _tasksSignature = '';
    _tasksLoaded = true;
    _toast('Task deleted');
    _updateTaskCount();
    if (_activeTab === 'tasks') _renderTaskList();
    await _fetchTasks();
  } catch (e) {
    _errorToast((e && e.message) || 'Could not delete the task.');
  }
}

function _toggleTaskExpanded(taskId) {
  if (!taskId) return;
  if (_expandedTaskId === taskId) {
    _expandedTaskId = null;
    _renderTaskList();
    return;
  }
  _expandedTaskId = taskId;
  _renderTaskList();
  _fetchEvents(taskId).then(() => {
    if (_open && _activeTab === 'tasks' && _expandedTaskId === taskId) _syncEventTimeline(taskId);
  });
}

function _renderTaskList() {
  const list = document.getElementById('cc-task-list');
  if (!list) return;
  _updateTaskCount();
  if (!_tasksLoaded) {
    list.innerHTML = '<div class="cc-empty">Loading tasks…</div>';
    return;
  }
  if (_tasksError && !_tasks.length) {
    list.innerHTML = `<div class="cc-error-box">${_esc(_tasksError)}</div>`;
    return;
  }
  if (!_tasks.length) {
    list.innerHTML = `
      <div class="cc-empty">
        <div style="margin-bottom:8px;">No Cloud Coding tasks yet.</div>
        <button type="button" class="admin-btn-sm" id="cc-empty-new-btn">Start your first task</button>
      </div>
    `;
    document.getElementById('cc-empty-new-btn')?.addEventListener('click', () => _switchTab('new'));
    return;
  }
  const errorBanner = _tasksError ? `<div class="cc-error-box">${_esc(_tasksError)}</div>` : '';
  list.innerHTML = errorBanner + _tasks.map(_renderTaskCard).join('');

  list.querySelectorAll('.cc-task-head').forEach(btn => {
    btn.addEventListener('click', () => _toggleTaskExpanded(btn.dataset.taskId));
  });
  list.querySelectorAll('.cc-cancel-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      _cancelTask(btn.dataset.taskId, btn);
    });
  });
  list.querySelectorAll('.cc-delete-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      _deleteTask(btn.dataset.taskId);
    });
  });
  list.querySelectorAll('.cc-copy-branch-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      _copyText(btn.dataset.branch || '');
    });
  });

  if (_expandedTaskId) {
    _syncEventTimeline(_expandedTaskId);
    const cache = _eventsFor(_expandedTaskId);
    if (cache && !cache.loaded && !cache.loading) {
      _fetchEvents(_expandedTaskId).then(() => {
        if (_open && _activeTab === 'tasks' && _expandedTaskId) _syncEventTimeline(_expandedTaskId);
      });
    }
  }
}

function _renderTasksTab() {
  const body = _body();
  if (!body) return;
  body.innerHTML = `
    <div class="admin-card cc-card">
      <div class="cc-card-head">
        <h2>Cloud Coding Tasks <span id="cc-task-count" class="memory-count"></span></h2>
        <div class="cc-head-actions">
          <button type="button" class="memory-toolbar-btn" id="cc-refresh-btn" title="Refresh tasks and events">Refresh</button>
          <button type="button" class="admin-btn-add" id="cc-new-task-btn">+ New Task</button>
        </div>
      </div>
      <p class="memory-desc">Turn a GitHub task into a pull request. The coding agent works in a fresh cloud clone of your connected repository, commits to a new branch, pushes it, and opens a PR for you to review and merge.</p>
      <div id="cc-tasks-banner"></div>
      <div id="cc-task-list" class="cc-task-list"></div>
    </div>
  `;
  document.getElementById('cc-refresh-btn')?.addEventListener('click', async () => {
    _tasksSignature = '';
    await _fetchTasks();
    if (_expandedTaskId) {
      await _fetchEvents(_expandedTaskId);
      if (_activeTab === 'tasks') _syncEventTimeline(_expandedTaskId);
    }
  });
  document.getElementById('cc-new-task-btn')?.addEventListener('click', () => _switchTab('new'));
  _renderBanner();
  _renderTaskList();
}

// ---------------------------------------------------------------------------
// New task tab
// ---------------------------------------------------------------------------

function _showNewError(msg) {
  _newTaskError = msg || '';
  const box = document.getElementById('cc-new-error');
  if (!box) return;
  box.textContent = _newTaskError;
  box.classList.toggle('hidden', !_newTaskError);
}

function _renderNewTab() {
  const body = _body();
  if (!body) return;
  if (!_connectionLoaded) {
    body.innerHTML = '<div class="admin-card cc-card"><div class="cc-empty">Loading GitHub connection…</div></div>';
    _ensureConnection().then(() => {
      if (_open && _activeTab === 'new' && !_newTaskBusy) _renderNewTab();
    });
    return;
  }
  const c = _connection || {};
  const ready = _connectionReady(c);
  let notice = '';
  if (!ready) {
    const why = !c.configured
      ? 'No GitHub repository is connected yet.'
      : 'No GitHub token is configured yet.';
    notice = `<div class="cc-banner cc-banner-warn">
      <span>${_esc(why)} Set up your repository and token before creating a task.</span>
      <button type="button" class="admin-btn-sm" id="cc-new-open-connection">Open Connection</button>
    </div>`;
  }
  body.innerHTML = `
    <div class="admin-card cc-card">
      <h2>New Cloud Coding Task</h2>
      <p class="memory-desc">Describe the change. The agent edits files in a fresh clone, commits to a new branch, pushes it, and opens a pull request against your base branch. Nothing is pushed to the base branch directly, and no pull request is merged automatically.</p>
      ${notice}
      <div class="cc-new-target${ready ? '' : ' cc-disabled'}">
        <div><span class="cc-detail-label">Repository</span><strong>${_esc(c.repository || 'Not connected')}</strong></div>
        <div><span class="cc-detail-label">PR base</span><code>${_esc(c.base_branch || 'main')}</code></div>
        <div><span class="cc-detail-label">Token</span><span>${_esc(_tokenSourceLabel(c.token_source))}</span></div>
      </div>
      <form id="cc-new-form" class="cc-form" novalidate autocomplete="off">
        <label class="task-form-label" for="cc-task-title">Title <span class="cc-optional">(optional)</span></label>
        <input id="cc-task-title" class="task-form-input" type="text" maxlength="${MAX_TITLE_CHARS}" placeholder="Short task title — derived from the prompt if left blank" autocomplete="off">
        <label class="task-form-label" for="cc-task-prompt">Task prompt</label>
        <textarea id="cc-task-prompt" class="task-form-input cc-textarea" rows="8" maxlength="${MAX_PROMPT_CHARS}" placeholder="Example: Fix the login redirect loop on the settings page, add a regression test, and update the docs." required></textarea>
        <label class="task-form-label" for="cc-task-steps">Max agent steps</label>
        <input id="cc-task-steps" class="task-form-input cc-steps-input" type="number" min="1" max="${MAX_STEPS_LIMIT}" step="1" value="${DEFAULT_MAX_STEPS}">
        <div class="cc-form-hint">Each step is one model round. Default ${DEFAULT_MAX_STEPS}, maximum ${MAX_STEPS_LIMIT}.</div>
        <div id="cc-new-error" class="cc-error-box${_newTaskError ? '' : ' hidden'}">${_esc(_newTaskError)}</div>
        <div class="cc-form-actions">
          <button type="button" class="admin-btn-sm" id="cc-new-clear">Clear</button>
          <button type="submit" class="admin-btn-add" id="cc-new-submit"${ready && !_newTaskBusy ? '' : ' disabled'}>${_newTaskBusy ? 'Creating…' : 'Start Task'}</button>
        </div>
      </form>
    </div>
  `;
  document.getElementById('cc-new-open-connection')?.addEventListener('click', () => _switchTab('connection'));
  document.getElementById('cc-new-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    _submitNewTask();
  });
  document.getElementById('cc-new-clear')?.addEventListener('click', () => {
    const t = document.getElementById('cc-task-title');
    const p = document.getElementById('cc-task-prompt');
    const s = document.getElementById('cc-task-steps');
    if (t) t.value = '';
    if (p) p.value = '';
    if (s) s.value = String(DEFAULT_MAX_STEPS);
    _showNewError('');
    if (p) p.focus();
  });
  ['cc-task-prompt', 'cc-task-title', 'cc-task-steps'].forEach(elId => {
    document.getElementById(elId)?.addEventListener('input', () => {
      if (_newTaskError) _showNewError('');
    });
  });
  if (!ready) _showNewError('');
}

async function _submitNewTask() {
  if (_newTaskBusy) return;
  const promptEl = document.getElementById('cc-task-prompt');
  const titleEl = document.getElementById('cc-task-title');
  const stepsEl = document.getElementById('cc-task-steps');
  const submitBtn = document.getElementById('cc-new-submit');
  const prompt = (promptEl && promptEl.value || '').trim();
  const title = (titleEl && titleEl.value || '').trim();
  let steps = parseInt(stepsEl && stepsEl.value, 10);
  if (!prompt) {
    _showNewError('Describe the task you want the agent to do.');
    if (promptEl) promptEl.focus();
    return;
  }
  if (Number.isNaN(steps)) steps = DEFAULT_MAX_STEPS;
  if (steps < 1 || steps > MAX_STEPS_LIMIT) {
    _showNewError(`Max steps must be between 1 and ${MAX_STEPS_LIMIT}.`);
    if (stepsEl) stepsEl.focus();
    return;
  }
  _showNewError('');
  _newTaskBusy = true;
  if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = 'Creating…'; }
  try {
    const payload = { prompt, max_steps: steps };
    if (title) payload.title = title;
    const data = await _api('/tasks', { method: 'POST', body: payload });
    const task = data && data.task;
    if (task) {
      _tasks = [task, ..._tasks.filter(t => t.id !== task.id)];
      _tasksLoaded = true;
      _tasksSignature = '';
      _ensureEventsEntry(task.id);
      _expandedTaskId = task.id;
    }
    _newTaskError = '';
    _newTaskBusy = false;
    if (promptEl) promptEl.value = '';
    if (titleEl) titleEl.value = '';
    if (stepsEl) stepsEl.value = String(DEFAULT_MAX_STEPS);
    _toast('Task queued');
    _updateTaskCount();
    _switchTab('tasks');
    if (task) {
      _fetchEvents(task.id).then(() => {
        if (_open && _activeTab === 'tasks' && _expandedTaskId === task.id) _syncEventTimeline(task.id);
      });
    }
  } catch (e) {
    _newTaskBusy = false;
    if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = 'Start Task'; }
    _showNewError((e && e.message) || 'Could not create the task.');
  }
}

// ---------------------------------------------------------------------------
// Connection tab
// ---------------------------------------------------------------------------

function _setConnError(msg) {
  _connectionFormError = msg || '';
  const box = document.getElementById('cc-conn-error');
  if (!box) return;
  box.textContent = _connectionFormError;
  box.classList.toggle('hidden', !_connectionFormError);
}

function _clearConnNotice() {
  _connectionNotice = '';
  const box = document.getElementById('cc-conn-notice');
  if (box) box.classList.add('hidden');
}

function _renderConnectionTab() {
  const body = _body();
  if (!body) return;
  if (!_connectionLoaded) {
    body.innerHTML = '<div class="admin-card cc-card"><div class="cc-empty">Loading GitHub connection…</div></div>';
    _ensureConnection().then(() => {
      if (_open && _activeTab === 'connection' && !_connectionBusy && !_connectionDirty) _renderConnectionTab();
    });
    return;
  }
  _connectionDirty = false;
  const c = _connection || {};
  const hasStored = c.token_source === 'stored';
  const hasEnv = !!c.env_token_available;
  const connected = _connectionReady(c);
  const statusText = connected ? 'Connected' : (c.configured ? 'Token missing' : 'Not connected');
  const tokenText = _tokenSourceLabel(c.token_source);

  body.innerHTML = `
    <div class="admin-card cc-card">
      <div class="cc-card-head">
        <h2>GitHub Connection</h2>
        <span class="cc-conn-pill ${connected ? 'ok' : 'warn'}">${_esc(statusText)}</span>
      </div>
      <p class="memory-desc">Connect one GitHub repository. Cloud Coding creates branches and pull requests there; nothing is merged automatically. Cloud Coding is admin-only, and connection settings are verified with GitHub before saving.</p>
      ${_connectionError ? `<div class="cc-error-box">${_esc(_connectionError)}</div>` : ''}
      <div class="cc-conn-summary">
        <div class="cc-summary-row"><span class="cc-detail-label">Repository</span><span>${c.repository ? `<code>${_esc(c.repository)}</code>` : '<span class="cc-muted">Not set</span>'}</span></div>
        <div class="cc-summary-row"><span class="cc-detail-label">Base branch</span><span>${c.configured ? `<code>${_esc(c.base_branch || 'main')}</code>` : '<span class="cc-muted">—</span>'}</span></div>
        <div class="cc-summary-row"><span class="cc-detail-label">GitHub account</span><span>${c.github_login ? _esc(c.github_login) : '<span class="cc-muted">—</span>'}</span></div>
        <div class="cc-summary-row"><span class="cc-detail-label">Token</span><span>${_esc(tokenText)}${hasStored && hasEnv ? ' <span class="cc-muted">(overrides server GITHUB_TOKEN)</span>' : ''}</span></div>
      </div>
      ${hasEnv && !hasStored ? '<div class="cc-banner cc-banner-ok"><span>Using the server environment variable <code>GITHUB_TOKEN</code>. You can optionally save an encrypted token below to override it.</span></div>' : ''}
      ${c.keep_workspaces ? '<div class="cc-banner cc-banner-info"><span>Workspaces are kept after tasks finish because <code>ODYSSEUS_CLOUD_CODING_KEEP_WORKSPACES=1</code> is set.</span></div>' : ''}
      <form id="cc-conn-form" class="cc-form" novalidate autocomplete="off">
        <label class="task-form-label" for="cc-conn-repo">Repository</label>
        <input id="cc-conn-repo" class="task-form-input" type="text" placeholder="owner/repository" value="${_esc(c.repository || '')}" autocomplete="off" spellcheck="false" required>
        <div class="cc-form-hint">GitHub <code>owner/name</code> slug, for example <code>nuris12islam/odysseus</code>.</div>
        <label class="task-form-label" for="cc-conn-branch">Base branch</label>
        <input id="cc-conn-branch" class="task-form-input" type="text" placeholder="main" value="${_esc(c.base_branch || 'main')}" autocomplete="off" spellcheck="false" required>
        <div class="cc-form-hint">Tasks branch from this branch and open PRs against it. Use a protected or non-production branch such as <code>dev</code> to review before merging.</div>
        <label class="task-form-label" for="cc-conn-token">GitHub token</label>
        <input id="cc-conn-token" class="task-form-input" type="password" value="" placeholder="${hasStored ? 'Leave blank to keep the saved token' : (hasEnv ? 'Leave blank to use GITHUB_TOKEN' : 'Paste a GitHub personal access token')}" autocomplete="new-password" spellcheck="false">
        <div class="cc-form-hint">Fine-grained token with <strong>Contents</strong> and <strong>Pull requests</strong> read/write access for this repository (or a classic token with <code>repo</code> scope). Stored encrypted at rest and never returned by the API. The token must belong to an account that can push to the repository.</div>
        <div id="cc-conn-error" class="cc-error-box${_connectionFormError ? '' : ' hidden'}">${_esc(_connectionFormError)}</div>
        <div id="cc-conn-notice" class="cc-banner cc-banner-ok${_connectionNotice ? '' : ' hidden'}"><span>${_esc(_connectionNotice)}</span></div>
        <div class="cc-form-actions">
          ${hasStored && hasEnv ? '<button type="button" class="admin-btn-sm" id="cc-conn-clear-token">Use server token instead</button>' : ''}
          ${c.configured ? '<button type="button" class="admin-btn-delete" id="cc-conn-disconnect">Disconnect</button>' : ''}
          <span class="cc-spacer"></span>
          <button type="submit" class="admin-btn-add" id="cc-conn-save"${_connectionBusy ? ' disabled' : ''}>${_connectionBusy ? 'Verifying…' : 'Save &amp; verify'}</button>
        </div>
      </form>
    </div>
  `;

  const form = document.getElementById('cc-conn-form');
  if (form) {
    form.addEventListener('input', () => {
      _connectionDirty = true;
      if (_connectionFormError) _setConnError('');
      if (_connectionNotice) _clearConnNotice();
    });
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      _saveConnection();
    });
  }
  document.getElementById('cc-conn-clear-token')?.addEventListener('click', _clearStoredToken);
  document.getElementById('cc-conn-disconnect')?.addEventListener('click', _disconnect);
}

async function _saveConnection() {
  if (_connectionBusy) return;
  const repoEl = document.getElementById('cc-conn-repo');
  const branchEl = document.getElementById('cc-conn-branch');
  const tokenEl = document.getElementById('cc-conn-token');
  const repository = (repoEl && repoEl.value || '').trim();
  const baseBranch = (branchEl && branchEl.value || '').trim();
  const token = (tokenEl && tokenEl.value || '').trim();
  if (!repository) {
    _setConnError('Repository is required (owner/name).');
    if (repoEl) repoEl.focus();
    return;
  }
  const c = _connection || {};
  const payload = { repository, base_branch: baseBranch || c.base_branch || 'main' };
  if (token) payload.token = token;
  if (!token && c.token_source === 'none' && !c.env_token_available) {
    _setConnError('A GitHub token is required. Paste a personal access token.');
    if (tokenEl) tokenEl.focus();
    return;
  }
  _setConnError('');
  _clearConnNotice();
  _connectionBusy = true;
  const btn = document.getElementById('cc-conn-save');
  if (btn) { btn.disabled = true; btn.textContent = 'Verifying…'; }
  try {
    const data = await _api('/connection', { method: 'PUT', body: payload });
    _connection = data && typeof data === 'object' ? data : null;
    _connectionLoaded = true;
    _connectionError = '';
    _connectionNotice = 'Connection saved and verified with GitHub.';
    _connectionBusy = false;
    _connectionDirty = false;
    if (tokenEl) tokenEl.value = '';
    _updateConnectionIndicators();
    _toast('GitHub connection verified');
    if (_activeTab === 'connection') _renderConnectionTab();
  } catch (e) {
    _connectionBusy = false;
    if (btn) { btn.disabled = false; btn.textContent = 'Save & verify'; }
    _setConnError((e && e.message) || 'Could not save the connection.');
  }
}

async function _clearStoredToken() {
  if (_connectionBusy) return;
  const c = _connection || {};
  if (!c.repository) return;
  _connectionBusy = true;
  _setConnError('');
  _clearConnNotice();
  const btn = document.getElementById('cc-conn-clear-token');
  if (btn) { btn.disabled = true; btn.textContent = 'Clearing…'; }
  try {
    const data = await _api('/connection', {
      method: 'PUT',
      body: {
        repository: c.repository,
        base_branch: c.base_branch || 'main',
        clear_token: true,
      },
    });
    _connection = data && typeof data === 'object' ? data : null;
    _connectionLoaded = true;
    _connectionError = '';
    _connectionNotice = 'Saved token removed. Using the server GITHUB_TOKEN.';
    _connectionBusy = false;
    _connectionDirty = false;
    _updateConnectionIndicators();
    _toast('Saved token removed');
    if (_activeTab === 'connection') _renderConnectionTab();
  } catch (e) {
    _connectionBusy = false;
    if (btn) { btn.disabled = false; btn.textContent = 'Use server token instead'; }
    _setConnError((e && e.message) || 'Could not clear the saved token.');
  }
}

async function _disconnect() {
  if (_connectionBusy) return;
  let ok = false;
  try {
    ok = await uiModule.styledConfirm(
      'Disconnect this GitHub repository? The saved token and repository settings will be removed. Existing tasks and pull requests are not affected.',
      { confirmText: 'Disconnect', danger: true },
    );
  } catch (_) { ok = false; }
  if (!ok) return;
  _connectionBusy = true;
  _setConnError('');
  _clearConnNotice();
  const btn = document.getElementById('cc-conn-disconnect');
  if (btn) { btn.disabled = true; btn.textContent = 'Disconnecting…'; }
  try {
    await _api('/connection', { method: 'DELETE' });
    _connection = null;
    _connectionLoaded = true;
    _connectionError = '';
    _connectionNotice = 'Disconnected from GitHub.';
    _connectionBusy = false;
    _connectionDirty = false;
    _updateConnectionIndicators();
    _toast('GitHub disconnected');
    if (_activeTab === 'connection') _renderConnectionTab();
  } catch (e) {
    _connectionBusy = false;
    if (btn) { btn.disabled = false; btn.textContent = 'Disconnect'; }
    _setConnError((e && e.message) || 'Could not disconnect.');
  }
}

// ---------------------------------------------------------------------------
// Tabs + polling + modal lifecycle
// ---------------------------------------------------------------------------

function _renderActiveTab() {
  if (!_open) return;
  if (_activeTab === 'new') _renderNewTab();
  else if (_activeTab === 'connection') _renderConnectionTab();
  else _renderTasksTab();
}

function _switchTab(tab) {
  if (tab !== 'tasks' && tab !== 'new' && tab !== 'connection') tab = 'tasks';
  _activeTab = tab;
  const modal = document.getElementById(MODAL_ID);
  if (!modal) return;
  modal.querySelectorAll('.cc-tab').forEach(btn => {
    const on = btn.dataset.tab === tab;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  _renderActiveTab();
  if (tab === 'connection') {
    if (!_connectionLoaded) {
      _ensureConnection().then(() => {
        if (_open && _activeTab === 'connection' && !_connectionBusy && !_connectionDirty) _renderConnectionTab();
      });
    } else if (!_connectionBusy && !_connectionDirty) {
      // Refresh in the background; avoid clobbering edits in progress.
      _ensureConnection(true).then(() => {
        if (_open && _activeTab === 'connection' && !_connectionBusy && !_connectionDirty) _renderConnectionTab();
      });
    }
  } else if (tab === 'new') {
    if (!_connectionLoaded) {
      _ensureConnection().then(() => {
        if (_open && _activeTab === 'new' && !_newTaskBusy) _renderNewTab();
      });
    }
  } else if (tab === 'tasks') {
    if (!_connectionLoaded) {
      _ensureConnection().then(() => {
        if (_open && _activeTab === 'tasks') _renderBanner();
      });
    }
    fetchTasksSoon();
  }
}

function fetchTasksSoon() {
  _fetchTasks();
}

function _startPolling() {
  if (_pollTimer) return;
  _pollTimer = setInterval(() => {
    if (!_open) return;
    if (Modals.isMinimized(MODAL_ID)) return;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
    if (_activeTab === 'tasks' || _expandedTaskId) _fetchTasks();
  }, POLL_MS);
}

function _stopPolling() {
  if (_pollTimer) {
    clearInterval(_pollTimer);
    _pollTimer = null;
  }
}

/** Common teardown: clear polling/listeners/observer and modalManager state. */
function _teardown() {
  _open = false;
  _stopPolling();
  if (_escHandler) {
    document.removeEventListener('keydown', _escHandler);
    _escHandler = null;
  }
  if (_observer) {
    try { _observer.disconnect(); } catch (_) { /* ignore */ }
    _observer = null;
  }
  if (Modals.isRegistered(MODAL_ID)) Modals.unregister(MODAL_ID);
}

export function openCloudCoding(opts) {
  const requestedTab = (opts && opts.tab) || 'tasks';
  if (_open) {
    const existing = document.getElementById(MODAL_ID);
    if (existing) {
      if (requestedTab && requestedTab !== _activeTab) _switchTab(requestedTab);
      return;
    }
    _open = false;
    _stopPolling();
  }
  // Remove any stale shell/unregister leftover before rebuilding.
  _teardown();
  const stale = document.getElementById(MODAL_ID);
  if (stale) stale.remove();

  _open = true;
  _activeTab = 'tasks';
  _expandedTaskId = null;
  _eventsCache.clear();
  _tasksSignature = '';
  _tasksError = '';
  _tasksLoaded = false;
  _connectionFormError = '';
  _connectionNotice = '';
  _connectionDirty = false;
  _connectionBusy = false;
  _newTaskBusy = false;
  _newTaskError = '';

  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = MODAL_ID;
  modal.innerHTML = `
    <div class="modal-content cloud-coding-modal-content">
      <div class="modal-header">
        <h4>
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-2px;margin-right:6px" aria-hidden="true"><circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M6 9v6"/><circle cx="18" cy="18" r="3"/><path d="M14 6h1a3 3 0 0 1 3 3v6"/></svg>
          Cloud Coding
        </h4>
        <span class="cc-conn-pill" id="cc-tab-status"></span>
        <button class="close-btn" id="cloud-coding-close" type="button" aria-label="Close Cloud Coding" title="Close">&times;</button>
      </div>
      <div class="memory-tabs cc-tabs" role="tablist">
        <button type="button" class="memory-tab cc-tab active" data-tab="tasks" role="tab" aria-selected="true">
          Tasks <span id="cc-tab-count" class="memory-count"></span>
        </button>
        <button type="button" class="memory-tab cc-tab" data-tab="new" role="tab" aria-selected="false">
          New Task
        </button>
        <button type="button" class="memory-tab cc-tab" data-tab="connection" role="tab" aria-selected="false">
          <span class="cc-tab-dot off" id="cc-conn-dot"></span>Connection
        </button>
      </div>
      <div class="modal-body cc-body"></div>
    </div>
  `;
  document.body.appendChild(modal);

  modal.querySelectorAll('.cc-tab').forEach(btn => {
    btn.addEventListener('click', () => _switchTab(btn.dataset.tab));
  });

  const content = modal.querySelector('.modal-content');
  const header = modal.querySelector('.modal-header');
  if (content && header) makeWindowDraggable(modal, { content, header });

  document.getElementById('cloud-coding-close')?.addEventListener('click', closeCloudCoding);

  modal.addEventListener('click', (e) => {
    if (uiModule.isTouchInsideModal && uiModule.isTouchInsideModal()) return;
    if (e.target === modal) closeCloudCoding();
  });

  _escHandler = (e) => {
    if (e.key !== 'Escape') return;
    closeCloudCoding();
  };
  document.addEventListener('keydown', _escHandler);

  Modals.register(MODAL_ID, {
    railBtnId: 'rail-cloud-coding',
    sidebarBtnId: 'tool-cloud-coding-btn',
    closeFn: () => _doCloseCloudCoding(),
    restoreFn: () => {
      // Woke up from a minimized dock chip: refresh without clobbering edits.
      if (!_open) return;
      _ensureConnection(true).then(() => {
        if (_open && _activeTab === 'connection' && !_connectionBusy && !_connectionDirty) _renderConnectionTab();
        else if (_open && _activeTab === 'tasks') _renderBanner();
      });
      _fetchTasks();
    },
  });

  // Safety net: if something else removes the modal from the DOM without
  // going through closeCloudCoding (e.g. a generic swipe/backdrop handler),
  // tear down polling and modal registration instead of leaking them.
  if (typeof MutationObserver === 'function') {
    _observer = new MutationObserver(() => {
      if (!document.getElementById(MODAL_ID)) _teardown();
    });
    _observer.observe(document.body, { childList: true });
  }

  _updateConnectionIndicators();
  _updateTaskCount();
  _switchTab(requestedTab);
  _startPolling();
}

function _doCloseCloudCoding() {
  _teardown();
  const modal = document.getElementById(MODAL_ID);
  if (modal) {
    const content = modal.querySelector('.modal-content');
    if (content) {
      content.classList.add('modal-closing');
      content.addEventListener('animationend', () => modal.remove(), { once: true });
      setTimeout(() => { if (modal.parentElement) modal.remove(); }, 250);
    } else {
      modal.remove();
    }
  }
}

export function closeCloudCoding() {
  if (!_open && !Modals.isMinimized(MODAL_ID)) return;
  if (Modals.isRegistered(MODAL_ID)) {
    Modals.close(MODAL_ID);
  } else {
    _doCloseCloudCoding();
  }
}

export function isCloudCodingOpen() {
  if (Modals.isMinimized(MODAL_ID)) return false;
  return _open;
}

const cloudCodingModule = { openCloudCoding, closeCloudCoding, isCloudCodingOpen };
export default cloudCodingModule;
window.cloudCodingModule = cloudCodingModule;
