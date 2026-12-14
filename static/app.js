(() => {
  'use strict';

  const state = {
    tab: 'home',
    tabHistory: [],
    mode: 'aligned',       // aligned | calendar
    net: true,             // true = net of confirmed reimbursements
    selectedMonth: null,
    selectedCategory: null,
    trendsWindow: 12,
    sankeyKind: 'monthly', // monthly | average
    sankeyWindow: 6,
    sankeyExpanded: null,  // { nodeId, slug, group, label, color, items: [...] }
    sankeyTransform: { x: 10, y: 10, scale: 1 },
    sankeyFittedOnce: false,
    aiSubtab: 'chat',      // chat | reports
    chatSessionId: 'default',
    manageSubtab: 'queue', // queue | categories | merchants
    reviewFilter: 'pending',
    merchantFilter: { q: '', category: '', entityType: 'all', txType: 'Withdrawal', sort: 'spend_desc' },
    txFilter: { q: '', category: '', merchantKey: '', merchantLabel: '', month: '', fixedOnly: false, sort: 'date_desc' },
    scrollMemory: {},
    categories: [],
    categorySuggestions: [],
    overview: null,
    trends: null,
    sankey: null,
    review: null,
    reports: [],
    prompts: [],
    chat: [],
    aiBusy: false,
    aiStatusText: '',
    aiSteps: [],
    aiElapsed: 0,
    aiAbort: null,
    chatStickToBottom: true,
    paperlessUrl: '',
    swReg: null,
    watchedJobs: {}, // jobId -> { sessionId, question }
    notifyEnabled: localStorage.getItem('cash_notify') === '1',
    hideAmounts: localStorage.getItem('twocents_hide_amounts') === '1',
    reportBusy: false,
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const fmtEUR = (v, signed = false) => {
    if (state.hideAmounts) return '€ •••';
    const n = Number(v || 0);
    const abs = Math.abs(n).toLocaleString('en-IE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (signed) return (n > 0 ? '+€' : n < 0 ? '-€' : '€') + abs;
    return (n < 0 ? '-€' : '€') + abs;
  };
  const fmtEUR0 = (v) => {
    if (state.hideAmounts) return '€ •••';
    const n = Number(v || 0);
    const abs = Math.round(Math.abs(n)).toLocaleString('en-IE');
    return (n < 0 ? '-€' : '€') + abs;
  };
  const esc = (s) =>
    String(s ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');

  const shortMonth = (ym) => {
    if (!ym || ym.length < 7) return ym || '';
    const [y, m] = ym.split('-');
    const names = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    return `${names[Number(m) - 1] || m} '${y.slice(2)}`;
  };

  function toast(msg, ms = 2400, onClick = null) {
    const el = $('#toast');
    el.textContent = msg;
    el.classList.toggle('clickable', !!onClick);
    el.onclick = onClick ? () => { el.classList.add('hidden'); onClick(); } : null;
    el.classList.remove('hidden');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { el.classList.add('hidden'); el.onclick = null; el.classList.remove('clickable'); }, ms);
  }

  function fmtAge(secs) {
    if (secs == null) return 'Not created yet';
    if (secs < 60) return `${secs}s ago`;
    if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
    if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
    return `${Math.floor(secs / 86400)}d ago`;
  }

  function openChatSession(sessionId) {
    if (sessionId && sessionId !== state.chatSessionId) {
      detachActiveAIStream();
      state.chatSessionId = sessionId;
    }
    state.aiSubtab = 'chat';
    if (state.tab !== 'ai') {
      switchTab('ai');
    } else {
      loadAI();
    }
  }

  async function notifyAIReplyReady(sessionId, snippet) {
    const viewingSameChat = !document.hidden && state.tab === 'ai' && state.aiSubtab === 'chat' && state.chatSessionId === sessionId;
    if (viewingSameChat) return;

    const body = (snippet || 'Your financial analysis is ready.').replace(/[#*_`]/g, '').slice(0, 120);

    // 1. OS / PWA Notification via Service Worker when permission granted & enabled
    if (state.notifyEnabled && 'Notification' in window && Notification.permission === 'granted') {
      try {
        const reg = state.swReg || (navigator.serviceWorker ? await navigator.serviceWorker.ready : null);
        if (reg && reg.showNotification) {
          await reg.showNotification('Two Cents · AI reply ready', {
            body,
            icon: '/icon.svg?v=9',
            badge: '/icon.svg?v=9',
            tag: `twocents-ai-${sessionId}`,
            renotify: true,
            data: { sessionId },
          });
        } else {
          const n = new Notification('Two Cents · AI reply ready', { body, icon: '/icon.svg?v=9', tag: `twocents-ai-${sessionId}` });
          n.onclick = () => { window.focus(); openChatSession(sessionId); };
        }
      } catch {}
    }

    // 2. In-app clickable jump banner if user is browsing another tab inside Two Cents
    if (!document.hidden) {
      toast('AI reply ready · View chat →', 6000, () => openChatSession(sessionId));
    }
  }

  function saveWatchedJobs() {
    try { localStorage.setItem('cash_watched_jobs', JSON.stringify(state.watchedJobs)); } catch {}
  }

  function trackAIJob(jobId, sessionId, question) {
    if (!jobId) return;
    state.watchedJobs[jobId] = { sessionId, question: (question || '').slice(0, 80) };
    saveWatchedJobs();
    ensureJobWatcherRunning();
  }

  let _jobWatcherTimer = null;
  function ensureJobWatcherRunning() {
    if (_jobWatcherTimer) return;
    _jobWatcherTimer = setInterval(async () => {
      const ids = Object.keys(state.watchedJobs);
      if (!ids.length) {
        clearInterval(_jobWatcherTimer);
        _jobWatcherTimer = null;
        return;
      }
      for (const jid of ids) {
        const info = state.watchedJobs[jid];
        try {
          const res = await api(`/api/ai/job/${encodeURIComponent(jid)}/status`);
          const job = res?.job;
          if (!job || job.status !== 'running') {
            delete state.watchedJobs[jid];
            saveWatchedJobs();
            if (job && job.status === 'done') {
              notifyAIReplyReady(job.session_id || info.sessionId, job.snippet);
            }
          }
        } catch {}
      }
    }, 7000);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
      ...opts,
    });
    if (!res.ok) {
      let detail = `${res.status}`;
      try { const j = await res.json(); detail = j.detail || detail; } catch {}
      throw new Error(detail);
    }
    return res.json();
  }

  // Full safe GFM Markdown renderer (including contained tables, code blocks, lists, headings, links)
  function inlineMd(s) {
    let h = esc(s);
    h = h.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    h = h.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    h = h.replace(/(?<!\*)\*([^*\n]+)\*(?!\*)/g, '<em>$1</em>');
    h = h.replace(/`([^`]+)`/g, '<code style="background:rgba(255,255,255,0.08);padding:1px 5px;border-radius:4px">$1</code>');
    return h;
  }

  function renderMd(md) {
    if (!md) return '';
    const lines = String(md).replace(/\r\n/g, '\n').split('\n');
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];
      const trim = line.trim();

      // Fenced code block
      if (trim.startsWith('```')) {
        const code = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith('```')) {
          code.push(esc(lines[i]));
          i++;
        }
        i++;
        out.push(`<pre class="md-pre"><code>${code.join('\n')}</code></pre>`);
        continue;
      }

      // GFM Table: header row with | followed by separator row |---|
      if (trim.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
        const parseRow = (r) => r.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
        const headers = parseRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].trim().includes('|') && lines[i].trim() !== '') {
          bodyRows.push(parseRow(lines[i]));
          i++;
        }
        out.push(
          `<div class="md-table-wrap"><table class="md-table"><thead><tr>${headers.map((h) => `<th>${inlineMd(h)}</th>`).join('')}</tr></thead><tbody>` +
          bodyRows.map((r) => `<tr>${headers.map((_, ci) => `<td>${inlineMd(r[ci] || '')}</td>`).join('')}</tr>`).join('') +
          `</tbody></table></div>`
        );
        continue;
      }

      if (!trim) { i++; continue; }

      if (/^---+$/.test(trim)) { out.push('<hr>'); i++; continue; }

      if (/^#{1,4}\s+/.test(trim)) {
        const lvl = Math.min(4, trim.match(/^#+/)[0].length + 1);
        out.push(`<h${lvl}>${inlineMd(trim.replace(/^#+\s+/, ''))}</h${lvl}>`);
        i++; continue;
      }

      if (/^[-*•]\s+/.test(trim)) {
        const items = [];
        while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
          items.push(`<li>${inlineMd(lines[i].trim().replace(/^[-*•]\s+/, ''))}</li>`);
          i++;
        }
        out.push(`<ul>${items.join('')}</ul>`);
        continue;
      }

      if (/^\d+\.\s+/.test(trim)) {
        const items = [];
        while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
          items.push(`<li>${inlineMd(lines[i].trim().replace(/^\d+\.\s+/, ''))}</li>`);
          i++;
        }
        out.push(`<ol>${items.join('')}</ol>`);
        continue;
      }

      out.push(`<p>${inlineMd(trim)}</p>`);
      i++;
    }
    return out.join('');
  }

  function updateReviewBadges(count) {
    $$('[data-review-badge]').forEach((el) => {
      el.textContent = String(count || 0);
      el.classList.toggle('hidden', !count || count <= 0);
    });
  }

  function captureScroll(ids) {
    const snap = { y: window.scrollY, h: {} };
    ids.forEach((id) => {
      const node = document.getElementById(id);
      if (node) snap.h[id] = node.scrollLeft;
      else if (state.scrollMemory[id] != null) snap.h[id] = state.scrollMemory[id];
    });
    return snap;
  }

  function restoreScroll(snap, restoreY = true) {
    requestAnimationFrame(() => {
      Object.entries(snap.h).forEach(([id, left]) => {
        const node = document.getElementById(id);
        if (node) {
          node.scrollLeft = left;
          state.scrollMemory[id] = left;
        }
      });
      if (restoreY) window.scrollTo({ top: snap.y, behavior: 'instant' });
    });
  }

  function trackHorizontalScroll(id) {
    const node = document.getElementById(id);
    if (!node) return;
    node.addEventListener('scroll', () => { state.scrollMemory[id] = node.scrollLeft; }, { passive: true });
  }

  // ---------- Swipe-Down Overlay Sheet ----------
  function openSheet(html) {
    $('#sheet-body').innerHTML = html;
    const panel = $('#sheet-panel');
    panel.style.transform = '';
    $('#sheet-backdrop').classList.remove('hidden');
  }

  function closeSheet() {
    $('#sheet-backdrop').classList.add('hidden');
    $('#sheet-panel').style.transform = '';
  }

  function hasScrollableAncestor(target, stopEl) {
    let el = target && target.nodeType === 1 ? target : target?.parentElement;
    while (el && el !== stopEl) {
      const tag = el.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'OPTION') return true;
      const style = window.getComputedStyle(el);
      const oy = style.overflowY;
      if ((oy === 'auto' || oy === 'scroll' || oy === 'overlay') && el.scrollHeight > el.clientHeight + 2) {
        return true;
      }
      el = el.parentElement;
    }
    return false;
  }

  function initSheetSwipe() {
    const dragZone = $('#sheet-drag-zone');
    const panel = $('#sheet-panel');
    let startY = 0, startX = 0, curDy = 0, active = false;
    let touchEligible = false, touchPulling = false;

    const beginDrag = (y) => { active = true; startY = y; curDy = 0; panel.style.transition = 'none'; };
    const moveDrag = (y) => {
      if (!active) return;
      curDy = Math.max(0, y - startY);
      panel.style.transform = `translateY(${curDy}px)`;
    };
    const endDrag = () => {
      if (!active) return;
      active = false;
      panel.style.transition = '';
      if (curDy > 85) closeSheet();
      else panel.style.transform = '';
      curDy = 0;
    };

    // Handle bar always allows direct smooth drag-to-close
    dragZone.addEventListener('pointerdown', (e) => {
      dragZone.setPointerCapture(e.pointerId);
      beginDrag(e.clientY);
    });
    dragZone.addEventListener('pointermove', (e) => moveDrag(e.clientY));
    dragZone.addEventListener('pointerup', endDrag);
    dragZone.addEventListener('pointercancel', endDrag);

    // Pull-down on sheet body ONLY when outside inner scrollable lists & already at top
    panel.addEventListener('touchstart', (e) => {
      touchEligible = false;
      touchPulling = false;
      if (e.touches.length !== 1) return;
      if (e.target.closest('#sheet-drag-zone')) return;
      if (panel.scrollTop > 1) return;
      if (hasScrollableAncestor(e.target, panel)) return;
      touchEligible = true;
      startX = e.touches[0].clientX;
      startY = e.touches[0].clientY;
    }, { passive: true });

    panel.addEventListener('touchmove', (e) => {
      if (!touchEligible || e.touches.length !== 1) return;
      const dx = e.touches[0].clientX - startX;
      const dy = e.touches[0].clientY - startY;

      if (!touchPulling) {
        // User scrolled upward or horizontally -> permanently yield to native scroll for this touch
        if (dy < -4 || Math.abs(dx) > Math.abs(dy) + 4 || panel.scrollTop > 1) {
          touchEligible = false;
          return;
        }
        if (dy > 10) {
          touchPulling = true;
          beginDrag(e.touches[0].clientY - dy);
        } else {
          return;
        }
      }
      e.preventDefault();
      moveDrag(e.touches[0].clientY);
    }, { passive: false });

    const finishTouch = () => {
      touchEligible = false;
      if (touchPulling) {
        touchPulling = false;
        endDrag();
      }
    };
    panel.addEventListener('touchend', finishTouch);
    panel.addEventListener('touchcancel', finishTouch);
  }

  // ---------- Custom Compact Category Picker (Replaces Ugly Native Select) ----------
  const CAT_SWATCHES = [
    '#B67300', '#5B9A77', '#4E8E85', '#C77844', '#AE6A7E',
    '#8A72A6', '#C29B40', '#5B829E', '#B86666', '#6E78A8',
  ];

  async function ensureCategories(force = false) {
    if (force || !state.categories.length) {
      state.categories = await api('/api/categories');
    }
    return state.categories;
  }

  function findCatById(id) {
    return state.categories.find((c) => Number(c.id) === Number(id)) || null;
  }

  function findCatBySlug(slug) {
    return state.categories.find((c) => c.slug === slug) || null;
  }

  function renderCatTriggerHtml(idAttr, cat, placeholder = 'Select category') {
    const color = cat ? cat.color : '#746A60';
    const label = cat ? cat.name : placeholder;
    return `
      <button type="button" class="cat-trigger" ${idAttr}>
        <span class="cat-trigger-left">
          <span class="dot" style="background:${color}"></span>
          <span>${esc(label)}</span>
        </span>
        <span class="cat-trigger-chev">▾</span>
      </button>`;
  }

  function closeCategoryPicker() {
    $('#cat-picker-backdrop').classList.add('hidden');
    $('#cat-picker-panel').innerHTML = '';
  }

  async function openCategoryPicker({
    title = 'Category',
    selectedId = null,
    selectedSlug = null,
    allowAll = false,
    expenseOnly = true,
    allowCreate = true,
    onSelect,
  }) {
    await ensureCategories();
    const backdrop = $('#cat-picker-backdrop');
    const panel = $('#cat-picker-panel');
    let addOpen = false;
    let newColor = CAT_SWATCHES[0];
    let newFixed = false;
    let filterText = '';

    const render = () => {
      const cats = state.categories.filter((c) => {
        if (expenseOnly && c.kind !== 'expense') return false;
        if (filterText && !c.name.toLowerCase().includes(filterText.toLowerCase())) return false;
        return true;
      });

      panel.innerHTML = `
        <div class="cat-picker-head">
          <div class="cat-picker-title">${esc(title)}</div>
          <button type="button" class="btn btn-sm" id="cp-close">✕</button>
        </div>
        ${state.categories.length > 10 ? `<input class="input" id="cp-search" placeholder="Filter categories…" value="${esc(filterText)}" style="padding:7px 10px;font-size:13px" />` : ''}
        <div class="cat-grid">
          ${allowAll ? `
            <button type="button" class="cat-pill-opt ${!selectedSlug && !selectedId ? 'selected' : ''}" data-cp-all="1">
              <span class="dot" style="background:#8E8479"></span>
              <span class="lbl">All categories</span>
            </button>` : ''}
          ${cats.map((c) => {
            const isSel = (selectedId != null && Number(c.id) === Number(selectedId))
              || (selectedSlug != null && selectedSlug !== '' && c.slug === selectedSlug);
            return `
              <button type="button" class="cat-pill-opt ${isSel ? 'selected' : ''}" data-cp-id="${c.id}">
                <span class="dot" style="background:${c.color}"></span>
                <span class="lbl">${esc(c.name)}</span>
              </button>`;
          }).join('')}
        </div>
        ${allowCreate ? (addOpen ? `
          <div class="cat-picker-add-box">
            <input class="input" id="cp-new-name" placeholder="New category name…" style="padding:8px 10px;font-size:13.5px" />
            <div class="swatch-row">
              ${CAT_SWATCHES.map((col) => `
                <button type="button" class="swatch-dot ${col === newColor ? 'selected' : ''}" data-cp-col="${col}" style="background:${col}"></button>`).join('')}
            </div>
            <label class="check-row" style="margin-top:0">
              <input type="checkbox" id="cp-new-fixed" ${newFixed ? 'checked' : ''} />
              <span>Fixed monthly by default</span>
            </label>
            <div class="review-actions-2">
              <button type="button" class="btn btn-sm" id="cp-add-cancel">Cancel</button>
              <button type="button" class="btn btn-sm btn-primary" id="cp-add-save">Create &amp; Select</button>
            </div>
          </div>` : `
          <div class="cat-picker-add-box" style="padding-top:8px">
            <button type="button" class="btn btn-sm" id="cp-add-open" style="width:100%;color:var(--accent-hi)">+ New category</button>
          </div>`) : ''}
      `;

      $('#cp-close', panel).onclick = closeCategoryPicker;
      const searchEl = $('#cp-search', panel);
      if (searchEl) {
        searchEl.oninput = (e) => {
          filterText = e.target.value;
          const pos = e.target.selectionStart;
          render();
          const next = $('#cp-search', panel);
          if (next) { next.focus(); next.setSelectionRange(pos, pos); }
        };
      }
      $('[data-cp-all]', panel)?.addEventListener('click', () => {
        closeCategoryPicker();
        onSelect(null);
      });
      $$('[data-cp-id]', panel).forEach((btn) => {
        btn.onclick = () => {
          const cat = findCatById(btn.dataset.cpId);
          closeCategoryPicker();
          if (cat) onSelect(cat);
        };
      });
      $('#cp-add-open', panel)?.addEventListener('click', () => {
        addOpen = true;
        render();
        $('#cp-new-name', panel)?.focus();
      });
      $('#cp-add-cancel', panel)?.addEventListener('click', () => {
        addOpen = false;
        render();
      });
      $$('[data-cp-col]', panel).forEach((sw) => {
        sw.onclick = () => {
          newColor = sw.dataset.cpCol;
          $$('[data-cp-col]', panel).forEach((s) => s.classList.toggle('selected', s.dataset.cpCol === newColor));
        };
      });
      $('#cp-new-fixed', panel)?.addEventListener('change', (e) => { newFixed = e.target.checked; });
      $('#cp-add-save', panel)?.addEventListener('click', async () => {
        const nm = ($('#cp-new-name', panel)?.value || '').trim();
        if (!nm) { toast('Enter a category name'); return; }
        const saveBtn = $('#cp-add-save', panel);
        saveBtn.disabled = true;
        try {
          const created = await api('/api/categories', {
            method: 'POST',
            body: JSON.stringify({ name: nm, color: newColor, default_fixed: newFixed }),
          });
          await ensureCategories(true);
          toast(`Created ${created.name}`);
          closeCategoryPicker();
          onSelect(created);
        } catch (e) {
          toast(e.message);
          saveBtn.disabled = false;
        }
      });
    };

    backdrop.classList.remove('hidden');
    render();
  }

  // ---------- Navigation & Back Button ----------
  function updateChrome() {
    const showBack = state.tab === 'transactions' && state.tabHistory.length > 0;
    $('#btn-back').classList.toggle('hidden', !showBack);

    // Lock full viewport height on Sankey & Ask AI chat so mobile browser chrome never causes resize jumps
    const locked = state.tab === 'sankey' || (state.tab === 'ai' && state.aiSubtab === 'chat');
    $('#app-shell').classList.toggle('screen-locked', locked);
  }

  function switchTab(tab, pushHistory = true) {
    if (state.tab === 'ai' && tab !== 'ai') detachActiveAIStream();
    if (pushHistory && state.tab !== tab) {
      state.tabHistory.push(state.tab);
      if (state.tabHistory.length > 10) state.tabHistory.shift();
    }
    state.tab = tab;
    $$('.tab-view').forEach((v) => v.classList.toggle('active', v.id === `view-${tab}`));
    $$('[data-tab]').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
    updateChrome();
    window.scrollTo({ top: 0, behavior: 'instant' });
    loadTab(tab, false);
  }

  function goBack() {
    const prev = state.tabHistory.pop() || 'home';
    switchTab(prev, false);
  }

  async function loadTab(tab, preserveY = false) {
    try {
      if (tab === 'home') await loadHome(preserveY);
      else if (tab === 'trends') await loadTrends(preserveY);
      else if (tab === 'sankey') await loadSankey(preserveY);
      else if (tab === 'transactions') await loadTransactions(preserveY);
      else if (tab === 'review') await loadReview(preserveY);
      else if (tab === 'ai') await loadAI();
    } catch (e) {
      toast(e.message);
    }
  }

  // ---------- Settings Sheet (General + MCP Controls + Rolling DB Backups) ----------
  function openRestoreConfirmPopup(backup) {
    const backdrop = $('#cat-picker-backdrop');
    const panel = $('#cat-picker-panel');
    panel.innerHTML = `
      <div class="cat-picker-head">
        <div class="cat-picker-title" style="color:#E08A87">Restore Database Backup?</div>
        <button type="button" class="btn btn-sm" id="rc-close">✕</button>
      </div>
      <div style="font-size:13.5px;line-height:1.45;color:var(--text-2)">
        This will restore <strong style="color:var(--text)">${esc(backup.title)}</strong>
        (${esc(fmtAge(backup.age_seconds))}${backup.label && backup.label !== backup.title ? ` · ${esc(backup.label)}` : ''}) and replace your current local Two Cents database.
        <div style="margin-top:6px;font-size:12px;color:var(--text-3)">Your Firefly III data is unaffected. A safety snapshot of your current state is saved automatically first.</div>
      </div>
      <div class="review-actions-2" style="margin-top:4px">
        <button type="button" class="btn" id="rc-cancel">Cancel</button>
        <button type="button" class="btn btn-danger" id="rc-confirm">Restore Backup</button>
      </div>
    `;
    backdrop.classList.remove('hidden');
    $('#rc-close', panel).onclick = closeCategoryPicker;
    $('#rc-cancel', panel).onclick = closeCategoryPicker;
    $('#rc-confirm', panel).onclick = async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.textContent = 'Restoring…';
      try {
        await api(`/api/backups/${encodeURIComponent(backup.slot)}/restore`, { method: 'POST' });
        toast(`Restored ${backup.title}`);
        state.overview = null;
        state.categories = [];
        closeCategoryPicker();
        closeSheet();
        loadTab(state.tab, false);
      } catch (err) {
        toast(err.message);
        btn.disabled = false;
        btn.textContent = 'Restore Backup';
      }
    };
  }

  async function openSettingsSheet() {
    const lastSync = state.overview?.last_sync ? state.overview.last_sync.slice(0, 16).replace('T', ' ') + ' UTC' : 'Never';
    openSheet('<div class="muted">Loading settings…</div>');

    const [cfg, bkpRes] = await Promise.all([
      api('/api/settings').catch(() => ({ mcp_enabled: true, mcp_allow_writes: true, mcp_port: 8001 })),
      api('/api/backups').catch(() => ({ backups: [] })),
    ]);
    const backups = bkpRes.backups || [];
    const notifSupported = 'Notification' in window;
    const notifPerm = notifSupported ? Notification.permission : 'unsupported';
    const notifOn = state.notifyEnabled && notifPerm === 'granted';

    openSheet(`
      <div style="font-size:17px;font-weight:800;margin-bottom:4px">Settings</div>

      <div class="setting-section-label">Display &amp; Sync</div>
      <div class="setting-row">
        <div>
          <div class="setting-title">Budget Month Alignment</div>
          <div class="setting-sub">Align salary &amp; fixed bills to their month</div>
        </div>
        <div class="segmented">
          <button class="seg-btn ${state.mode === 'aligned' ? 'active' : ''}" data-set-mode="aligned">Aligned</button>
          <button class="seg-btn ${state.mode === 'calendar' ? 'active' : ''}" data-set-mode="calendar">Calendar</button>
        </div>
      </div>
      <div class="setting-row">
        <div>
          <div class="setting-title">Reimbursements</div>
          <div class="setting-sub">Deduct confirmed group splits</div>
        </div>
        <div class="segmented">
          <button class="seg-btn ${state.net ? 'active' : ''}" data-set-net="1">Net</button>
          <button class="seg-btn ${!state.net ? 'active' : ''}" data-set-net="0">Gross</button>
        </div>
      </div>
      <div class="setting-row">
        <div>
          <div class="setting-title">AI Reply Notifications</div>
          <div class="setting-sub">${notifPerm === 'denied' ? 'Blocked in browser settings' : 'Notify when a long AI prompt finishes'}</div>
        </div>
        <div class="segmented">
          <button class="seg-btn ${notifOn ? 'active' : ''}" data-set-notif="1" ${!notifSupported || notifPerm === 'denied' ? 'disabled' : ''}>On</button>
          <button class="seg-btn ${!notifOn ? 'active' : ''}" data-set-notif="0">Off</button>
        </div>
      </div>
      <div class="setting-row">
        <div>
          <div class="setting-title">Bank Data Sync</div>
          <div class="setting-sub">Last synced ${esc(lastSync)}</div>
        </div>
        <button class="btn btn-sm btn-primary" id="set-sync-now">Sync now</button>
      </div>

      <div class="setting-section-label">MCP Server (Local LAN · :${cfg.mcp_port || 8001})</div>
      <div class="setting-row">
        <div>
          <div class="setting-title">MCP Server</div>
          <div class="setting-sub">Enable local LAN MCP endpoint</div>
        </div>
        <div class="segmented">
          <button class="seg-btn ${cfg.mcp_enabled ? 'active' : ''}" data-mcp-en="1">On</button>
          <button class="seg-btn ${!cfg.mcp_enabled ? 'active' : ''}" data-mcp-en="0">Off</button>
        </div>
      </div>
      <div class="setting-row" style="${!cfg.mcp_enabled ? 'opacity:0.45' : ''}">
        <div>
          <div class="setting-title">MCP Permissions</div>
          <div class="setting-sub">${cfg.mcp_allow_writes ? 'Read &amp; Write tools enabled' : 'Strictly Read-Only (writes blocked)'}</div>
        </div>
        <div class="segmented">
          <button class="seg-btn ${!cfg.mcp_allow_writes ? 'active' : ''}" data-mcp-wr="0" ${!cfg.mcp_enabled ? 'disabled' : ''}>Read</button>
          <button class="seg-btn ${cfg.mcp_allow_writes ? 'active' : ''}" data-mcp-wr="1" ${!cfg.mcp_enabled ? 'disabled' : ''}>Write</button>
        </div>
      </div>

      <div class="setting-section-label">Database Backups</div>
      <div>
        ${backups.map((b, idx) => `
          <div class="backup-row">
            <div style="min-width:0;flex:1">
              <div class="setting-title">${esc(b.title)}</div>
              <div class="setting-sub" style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">
                ${b.available ? `${esc(fmtAge(b.age_seconds))}${b.label && b.label !== b.title ? ` · ${esc(b.label)}` : ''}` : 'Waiting for first snapshot'}
              </div>
            </div>
            <button class="btn btn-sm" data-bkp-restore="${idx}" ${!b.available ? 'disabled' : ''}>Restore</button>
          </div>`).join('')}
      </div>
    `);

    const root = $('#sheet-body');
    $$('[data-set-mode]', root).forEach((b) =>
      b.onclick = () => {
        state.mode = b.dataset.setMode;
        state.overview = null;
        openSettingsSheet();
        loadTab(state.tab, true);
      }
    );
    $$('[data-set-net]', root).forEach((b) =>
      b.onclick = () => {
        state.net = b.dataset.setNet === '1';
        state.overview = null;
        openSettingsSheet();
        loadTab(state.tab, true);
      }
    );
    $$('[data-set-notif]', root).forEach((b) => {
      b.onclick = async () => {
        const want = b.dataset.setNotif === '1';
        if (want && 'Notification' in window) {
          const perm = Notification.permission === 'granted' ? 'granted' : await Notification.requestPermission();
          if (perm !== 'granted') {
            toast('Notification permission not granted');
            state.notifyEnabled = false;
            localStorage.setItem('cash_notify', '0');
            openSettingsSheet();
            return;
          }
          state.notifyEnabled = true;
          localStorage.setItem('cash_notify', '1');
          toast('Notifications enabled');
        } else {
          state.notifyEnabled = false;
          localStorage.setItem('cash_notify', '0');
          toast('Notifications disabled');
        }
        openSettingsSheet();
      };
    });
    $$('[data-mcp-en]', root).forEach((b) => {
      b.onclick = async () => {
        await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ mcp_enabled: b.dataset.mcpEn === '1' }) });
        toast(b.dataset.mcpEn === '1' ? 'MCP server enabled' : 'MCP server disabled');
        openSettingsSheet();
      };
    });
    $$('[data-mcp-wr]', root).forEach((b) => {
      b.onclick = async () => {
        await api('/api/settings', { method: 'PATCH', body: JSON.stringify({ mcp_allow_writes: b.dataset.mcpWr === '1' }) });
        toast(b.dataset.mcpWr === '1' ? 'MCP write tools allowed' : 'MCP locked to read-only');
        openSettingsSheet();
      };
    });
    $$('[data-bkp-restore]', root).forEach((b) => {
      b.onclick = () => {
        const bkp = backups[Number(b.dataset.bkpRestore)];
        if (bkp && bkp.available) openRestoreConfirmPopup(bkp);
      };
    });
    $('#set-sync-now', root).onclick = async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.textContent = 'Syncing…';
      try {
        const res = await api('/api/sync?run_llm=false', { method: 'POST' });
        toast(`Synced ${res.sync.total_journals} transactions`);
        state.overview = null;
        closeSheet();
        loadTab(state.tab, true);
      } catch (err) {
        toast(err.message);
        btn.disabled = false;
        btn.textContent = 'Sync now';
      }
    };
  }

  // ---------- Charts ----------
  function svgAreaChart(points, color = '#C98528') {
    if (!points || points.length < 2) return '<div class="muted">Not enough history yet.</div>';
    const W = 640, H = 155, padL = 50, padR = 12, padT = 12, padB = 24;
    const vals = points.map((p) => p.balance);
    const minV = Math.min(...vals) * 0.95;
    const maxV = Math.max(...vals) * 1.03 || 1;
    const span = maxV - minV || 1;
    const x = (i) => padL + (i / (points.length - 1)) * (W - padL - padR);
    const y = (v) => padT + (1 - (v - minV) / span) * (H - padT - padB);

    const pts = points.map((p, i) => `${x(i).toFixed(1)},${y(p.balance).toFixed(1)}`).join(' ');
    const area = `${padL},${H - padB} ${pts} ${x(points.length - 1).toFixed(1)},${H - padB}`;

    const grid = [minV, (minV + maxV) / 2, maxV].map((tv) => {
      const yy = y(tv).toFixed(1);
      return `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="rgba(214,152,82,0.09)"/>
              <text x="${padL - 8}" y="${Number(yy) + 4}" text-anchor="end" fill="#7E6D5D" font-size="11">${fmtEUR0(tv)}</text>`;
    }).join('');

    const step = Math.max(1, Math.ceil(points.length / 6));
    const xLabels = points.map((p, i) => {
      if (i % step !== 0 && i !== points.length - 1) return '';
      return `<text x="${x(i).toFixed(1)}" y="${H - 5}" text-anchor="middle" fill="#7E6D5D" font-size="11">${shortMonth(p.month)}</text>`;
    }).join('');

    const last = points[points.length - 1];
    return `
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
        <defs><linearGradient id="nwGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${color}" stop-opacity="0.28"/><stop offset="100%" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>
        ${grid}
        <polygon points="${area}" fill="url(#nwGrad)"/>
        <polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>
        <circle cx="${x(points.length - 1).toFixed(1)}" cy="${y(last.balance).toFixed(1)}" r="4" fill="${color}" stroke="#0D0907" stroke-width="2"/>
        ${xLabels}
      </svg>`;
  }

  function svgCashflowChart(series) {
    if (!series || !series.length) return '';
    const data = series.slice(-12);
    const W = 680, H = 205, padL = 50, padR = 12, padT = 14, padB = 26;
    const maxV = Math.max(...data.map((d) => Math.max(d.income, d.total_spend)), 100) * 1.1;
    const y = (v) => padT + (1 - v / maxV) * (H - padT - padB);
    const slotW = (W - padL - padR) / data.length;
    const barW = Math.min(18, slotW * 0.34);

    const grid = [0, 0.5, 1].map((f) => {
      const tv = maxV * f;
      const yy = y(tv).toFixed(1);
      return `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="rgba(214,152,82,0.09)"/>
              <text x="${padL - 8}" y="${Number(yy) + 4}" text-anchor="end" fill="#7E6D5D" font-size="11">${fmtEUR0(tv)}</text>`;
    }).join('');

    const bars = data.map((d, i) => {
      const cx = padL + i * slotW + slotW / 2;
      const base = H - padB;
      const incH = base - y(d.income);
      const fixH = base - y(d.fixed_spend);
      const varH = base - y(d.variable_spend);
      return `
        <g>
          <rect x="${(cx - barW - 1.5).toFixed(1)}" y="${y(d.income).toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1, incH).toFixed(1)}" rx="3" fill="#5B9A77" opacity="0.88"><title>${d.month} Income: ${fmtEUR(d.income)}</title></rect>
          <rect x="${(cx + 1.5).toFixed(1)}" y="${(base - fixH).toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(0, fixH).toFixed(1)}" rx="2" fill="#6E78A8"><title>${d.month} Fixed: ${fmtEUR(d.fixed_spend)}</title></rect>
          <rect x="${(cx + 1.5).toFixed(1)}" y="${(base - fixH - varH).toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(0, varH).toFixed(1)}" rx="3" fill="#C77844"><title>${d.month} Variable: ${fmtEUR(d.variable_spend)}</title></rect>
          <text x="${cx.toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="#7E6D5D" font-size="10">${shortMonth(d.month).split(' ')[0]}</text>
        </g>`;
    }).join('');

    return `
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${grid}${bars}</svg>
      <div style="display:flex;gap:14px;font-size:11px;color:#B09F8E;margin-top:4px;justify-content:center">
        <span><span class="dot" style="background:#5B9A77"></span> Income</span>
        <span><span class="dot" style="background:#6E78A8"></span> Fixed</span>
        <span><span class="dot" style="background:#C77844"></span> Variable</span>
      </div>`;
  }

  function svgCategoryBarChart(series, color, avgVal) {
    if (!series || !series.length) return '';
    const W = 680, H = 185, padL = 48, padR = 12, padT = 14, padB = 26;
    const maxV = Math.max(...series.map((s) => s.amount), avgVal || 0, 10) * 1.15;
    const y = (v) => padT + (1 - v / maxV) * (H - padT - padB);
    const slotW = (W - padL - padR) / series.length;
    const barW = Math.min(28, slotW * 0.56);

    const grid = [0, 0.5, 1].map((f) => {
      const tv = maxV * f;
      const yy = y(tv).toFixed(1);
      return `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="rgba(214,152,82,0.09)"/>
              <text x="${padL - 8}" y="${Number(yy) + 4}" text-anchor="end" fill="#7E6D5D" font-size="11">${fmtEUR0(tv)}</text>`;
    }).join('');

    const avgLine = avgVal > 0
      ? `<line x1="${padL}" y1="${y(avgVal).toFixed(1)}" x2="${W - padR}" y2="${y(avgVal).toFixed(1)}" stroke="#F6F1EB" stroke-dasharray="4 4" opacity="0.4"/>
         <text x="${W - padR - 4}" y="${(y(avgVal) - 5).toFixed(1)}" text-anchor="end" fill="#D4C5B4" font-size="10">avg ${fmtEUR0(avgVal)}</text>`
      : '';

    const bars = series.map((s, i) => {
      const cx = padL + i * slotW + slotW / 2;
      const bh = (H - padB) - y(s.amount);
      return `<g><rect x="${(cx - barW / 2).toFixed(1)}" y="${y(s.amount).toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(2, bh).toFixed(1)}" rx="4" fill="${color}" opacity="0.9"><title>${s.month}: ${fmtEUR(s.amount)}</title></rect>
              <text x="${cx.toFixed(1)}" y="${H - 6}" text-anchor="middle" fill="#7E6D5D" font-size="10">${shortMonth(s.month).split(' ')[0]}</text></g>`;
    }).join('');

    return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">${grid}${bars}${avgLine}</svg>`;
  }

  // ---------- TRUE ZERO-CROSSING, UNIFORM-SCALE PORTRAIT SANKEY ----------
  function buildSankeySvg(data, expanded) {
    if (!data || !data.nodes || !data.nodes.length) {
      return { html: '<div class="muted" style="padding:20px">No data for this period.</div>', width: 490, coreWidth: 490, height: 600, nodeMap: {} };
    }

    const hasExp = !!(expanded && expanded.items && expanded.items.length);
    const rawById = {};
    data.nodes.forEach((n) => { rawById[n.id] = n; });

    const srcNodes = data.nodes.filter((n) => n.col === 0).map((n) => ({ ...n, c: 0 }));
    const allocNodes = data.nodes.filter((n) => n.col === 2).map((n) => ({ ...n, c: 1 }));
    const leafNodes = data.nodes.filter((n) => n.col === 3).map((n) => ({ ...n, c: 2 }));
    const expNodes = hasExp
      ? expanded.items.slice(0, 14).map((it, idx) => ({
          id: `exp_${idx}`,
          label: it.label,
          meta: `${it.tx_count}×`,
          c: 3,
          value: it.value,
          color: it.color || expanded.color || '#B67300',
          merchant_key: it.merchant_key,
          slug: it.slug,
          isLeafItem: true,
        }))
      : [];

    // Portrait-friendly column X positions so Fit fills ~90% of a phone screen cleanly!
    const coreWidth = 468;
    const colX = hasExp ? [10, 146, 286, 482] : [10, 146, 286];
    const W = hasExp ? 668 : coreWidth;
    const nodeW = 10;
    const padTop = 24, padBot = 24;
    const colGaps = [16, 26, 12, 12];

    const cols = hasExp ? [srcNodes, allocNodes, leafNodes, expNodes] : [srcNodes, allocNodes, leafNodes];

    // 1. Build ZERO-CROSSING links:
    //    Col 0 -> Col 1 via monotonic two-pointer greedy sweep (money is fungible -> 0 crossings guaranteed!)
    const links = [];
    const remSrc = srcNodes.map((n) => n.value);
    const remDst = allocNodes.map((n) => n.value);
    let si = 0, di = 0;
    while (si < srcNodes.length && di < allocNodes.length) {
      const flow = Math.min(remSrc[si], remDst[di]);
      if (flow > 0.01) {
        links.push({
          source: srcNodes[si].id,
          target: allocNodes[di].id,
          value: flow,
          color: allocNodes[di].color,
        });
      }
      remSrc[si] -= flow;
      remDst[di] -= flow;
      if (remSrc[si] <= 0.01) si++;
      if (remDst[di] <= 0.01) di++;
    }

    //    Col 1 -> Col 2 (already ordered top-to-bottom: Fixed, Variable, Saved -> 0 crossings!)
    data.links.forEach((lk) => {
      if (rawById[lk.source]?.col === 2 && rawById[lk.target]?.col === 3) {
        links.push({ source: lk.source, target: lk.target, value: lk.value, color: lk.color });
      }
    });

    //    Col 2 (expanded branch) -> Col 3 (individual items sorted by cost desc)
    if (hasExp) {
      expNodes.forEach((en) => {
        links.push({ source: expanded.nodeId, target: en.id, value: en.value, color: en.color });
      });
    }

    // 2. Unified pixel-per-euro scale across cols 0, 1, 2 so ribbon thickness stays visually consistent!
    const totalEur = Math.max(
      srcNodes.reduce((a, n) => a + n.value, 0),
      allocNodes.reduce((a, n) => a + n.value, 0),
      1
    );
    const maxLeafCount = Math.max(leafNodes.length, expNodes.length, 6);
    const H = Math.max(640, maxLeafCount * 36 + padTop + padBot);
    const usableH = H - padTop - padBot;

    // Pick a single pxPerEur so the column with most gaps still fits comfortably inside usableH
    const maxGaps = Math.max(
      Math.max(0, srcNodes.length - 1) * colGaps[0],
      Math.max(0, allocNodes.length - 1) * colGaps[1],
      Math.max(0, leafNodes.length - 1) * colGaps[2]
    );
    const pxPerEur = Math.max(0.05, (usableH - maxGaps - leafNodes.length * 4) / totalEur);

    const nodeMap = {};
    cols.forEach((cNodes, ci) => {
      if (!cNodes.length) return;
      const g = colGaps[ci];
      let heights;
      if (ci === 3) {
        // Expanded column scales proportionally to fill a clean fan beside its parent
        const expSum = cNodes.reduce((a, n) => a + n.value, 0) || 1;
        const availExp = Math.min(usableH * 0.78, Math.max(240, cNodes.length * 36));
        const gTot = Math.max(0, cNodes.length - 1) * g;
        heights = cNodes.map((n) => Math.max(12, ((n.value / expSum) * (availExp - gTot))));
      } else {
        heights = cNodes.map((n) => Math.max(8, n.value * pxPerEur));
      }
      const sumH = heights.reduce((a, b) => a + b, 0);
      const gTot = Math.max(0, cNodes.length - 1) * g;
      if (sumH + gTot > usableH) {
        const k = Math.max(0.2, (usableH - gTot) / sumH);
        heights = heights.map((h) => Math.max(6, h * k));
      }
      const colTotalH = heights.reduce((a, b) => a + b, 0) + gTot;

      let curY;
      if (ci === 3 && nodeMap[expanded.nodeId]) {
        const parentCenter = nodeMap[expanded.nodeId].y + nodeMap[expanded.nodeId].h / 2;
        curY = Math.max(padTop, Math.min(H - padBot - colTotalH, parentCenter - colTotalH / 2));
      } else {
        curY = padTop + Math.max(0, (usableH - colTotalH) / 2);
      }

      cNodes.forEach((n, idx) => {
        n.x = colX[ci];
        n.y = curY;
        n.h = heights[idx];
        n.outY = curY;
        n.inY = curY;
        n.outSum = 0;
        n.inSum = 0;
        nodeMap[n.id] = n;
        curY += n.h + g;
      });
    });

    links.forEach((lk) => {
      if (nodeMap[lk.source]) nodeMap[lk.source].outSum += lk.value;
      if (nodeMap[lk.target]) nodeMap[lk.target].inSum += lk.value;
    });

    // 3. Draw FILLED closed cubic Bézier ribbons with smooth gradient-like translucency
    const paths = links.map((lk) => {
      const s = nodeMap[lk.source], t = nodeMap[lk.target];
      if (!s || !t) return '';
      const h0 = s.outSum > 0 ? (lk.value / s.outSum) * s.h : 0;
      const h1 = t.inSum > 0 ? (lk.value / t.inSum) * t.h : 0;
      const y0Top = s.outY, y0Bot = y0Top + h0;
      const y1Top = t.inY, y1Bot = y1Top + h1;
      s.outY = y0Bot;
      t.inY = y1Bot;

      const x0 = s.x + nodeW;
      const x1 = t.x;
      const mx = (x0 + x1) / 2;
      const d = `M ${x0} ${y0Top.toFixed(1)} C ${mx.toFixed(1)} ${y0Top.toFixed(1)}, ${mx.toFixed(1)} ${y1Top.toFixed(1)}, ${x1} ${y1Top.toFixed(1)} L ${x1} ${y1Bot.toFixed(1)} C ${mx.toFixed(1)} ${y1Bot.toFixed(1)}, ${mx.toFixed(1)} ${y0Bot.toFixed(1)}, ${x0} ${y0Bot.toFixed(1)} Z`;

      const isExpLink = hasExp && lk.source === expanded.nodeId;
      return `<path class="sankey-link" data-src="${lk.source}" data-tgt="${lk.target}"
                d="${d}" fill="${lk.color}" fill-opacity="${isExpLink ? '0.46' : '0.26'}" stroke="none"/>`;
    }).join('');

    // 4. Resolve vertical label Y positions per column so NO two labels ever overlap!
    const labelYMap = {};
    cols.forEach((cNodes, ci) => {
      const minSpacing = ci === 1 ? 34 : 27;
      let prevY = padTop - 6;
      cNodes.forEach((n) => {
        let cy = n.y + n.h / 2;
        if (cy < prevY + minSpacing) cy = prevY + minSpacing;
        labelYMap[n.id] = cy;
        prevY = cy;
      });
    });

    const nodesSvg = Object.values(nodeMap).map((n) => {
      const isExpandedNode = hasExp && expanded.nodeId === n.id;
      const cy = labelYMap[n.id] ?? (n.y + n.h / 2);
      const shortLbl = n.label.length > 22 ? n.label.slice(0, 21) + '…' : n.label;
      const metaTxt = n.meta && n.c >= 2 ? ` · ${n.meta}` : '';

      // Col 1 (Fixed / Variable / Saved): crisp pill centered cleanly over/beside bar — NEVER colliding with bar above
      let labelGroup = '';
      if (n.c === 1) {
        const pillW = Math.max(82, shortLbl.length * 6.8 + 14);
        const pillX = n.x + nodeW / 2 - pillW / 2;
        const pillY = cy - 15;
        labelGroup = `
          <rect x="${pillX.toFixed(1)}" y="${pillY.toFixed(1)}" width="${pillW.toFixed(1)}" height="30" rx="7" fill="rgba(13,9,7,0.88)" stroke="rgba(214,152,82,0.18)" stroke-width="1"/>
          <text x="${(n.x + nodeW / 2).toFixed(1)}" y="${(cy - 2).toFixed(1)}" text-anchor="middle" fill="#F6F1EB" font-size="11.5" font-weight="700">${esc(shortLbl)}</text>
          <text x="${(n.x + nodeW / 2).toFixed(1)}" y="${(cy + 10).toFixed(1)}" text-anchor="middle" fill="#D4C5B4" font-size="10.5" font-weight="600">${fmtEUR0(n.value)}</text>`;
      } else {
        const tx = n.x + nodeW + 7;
        const pillBg = n.c === 0
          ? `<rect x="${(tx - 4).toFixed(1)}" y="${(cy - 14).toFixed(1)}" width="${Math.max(84, shortLbl.length * 6.8 + 10).toFixed(1)}" height="29" rx="6" fill="rgba(13,9,7,0.74)"/>`
          : '';
        labelGroup = `
          ${pillBg}
          <text x="${tx}" y="${(cy - 2).toFixed(1)}" text-anchor="start" fill="#F6F1EB" font-size="11.5" font-weight="700">${esc(shortLbl)}</text>
          <text x="${tx}" y="${(cy + 10).toFixed(1)}" text-anchor="start" fill="#B09F8E" font-size="10.5">${fmtEUR0(n.value)}${esc(metaTxt)}</text>`;
      }

      return `
        <g class="sankey-node" data-id="${n.id}">
          <rect x="${n.x}" y="${n.y.toFixed(1)}" width="${nodeW}" height="${n.h.toFixed(1)}" rx="3" fill="${n.color}"
                stroke="${isExpandedNode ? '#F6F1EB' : 'none'}" stroke-width="${isExpandedNode ? '2' : '0'}"/>
          ${labelGroup}
        </g>`;
    }).join('');

    return {
      html: `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">${paths}${nodesSvg}</svg>`,
      width: W,
      coreWidth,
      height: H,
      nodeMap,
    };
  }

  function renderTxRow(tx) {
    const color = tx.cat_color || '#746A60';
    const letter = (tx.counterparty || '?').trim().charAt(0).toUpperCase();
    const isOut = tx.tx_type === 'Withdrawal';
    const isIn = tx.tx_type === 'Deposit';
    const amtClass = isIn ? 'pos' : isOut ? '' : 'muted';
    const displayAmt = isOut
      ? fmtEUR(-(state.net ? tx.net_amount : tx.amount), true)
      : isIn
      ? fmtEUR(state.net ? tx.net_amount : tx.amount, true)
      : fmtEUR(tx.amount);

    const pills = [];
    if (tx.cat_name) pills.push(`<span class="tag-pill">${esc(tx.cat_name)}</span>`);
    if (tx.is_fixed) pills.push('<span class="tag-pill fixed">Fixed</span>');
    if (tx.reimbursed_amount > 0) pills.push(`<span class="tag-pill reimb">-€${tx.reimbursed_amount.toFixed(0)}</span>`);
    if (tx.is_reimbursement_deposit) pills.push('<span class="tag-pill reimb">Split</span>');
    if (tx.paperless_doc_id) pills.push('<span class="tag-pill paperless">Receipt</span>');

    return `
      <div class="tx-row" data-tx-id="${tx.id}">
        <div class="tx-left">
          <div class="tx-avatar" style="background:${color}22;color:${color}">${esc(letter)}</div>
          <div class="tx-info">
            <div class="tx-name">${esc(tx.counterparty || tx.description)}</div>
            <div class="tx-meta"><span>${tx.date}</span>${pills.join('')}</div>
          </div>
        </div>
        <div class="tx-right">
          <div class="tx-amt num ${amtClass}">${displayAmt}</div>
          ${tx.reimbursed_amount > 0 && state.net ? `<div class="tx-sub num">${fmtEUR(tx.amount)}</div>` : ''}
        </div>
      </div>`;
  }

  // ---------- View 1: Home ----------
  async function loadHome(preserveY = false) {
    const snap = captureScroll(['home-months']);
    const qs = new URLSearchParams({ mode: state.mode, net: String(state.net) });
    if (state.selectedMonth) qs.set('month', state.selectedMonth);
    const data = await api(`/api/overview?${qs}`);
    state.overview = data;
    state.selectedMonth = data.active_month;
    updateReviewBadges(data.pending_reviews);

    const cm = data.current_month;
    const el = $('#view-home');
    const maxCat = Math.max(...(data.category_breakdown.map((c) => c.amount)), 1);

    el.innerHTML = `
      <div class="section-flat">
        <div class="hero-balance num">${fmtEUR(data.total_balance)}</div>
        <div class="hero-sub-row">
          <span>Checking <strong class="num">${fmtEUR(data.checking_balance)}</strong></span>
          <span>Savings <strong class="num">${fmtEUR(data.savings_balance)}</strong></span>
        </div>
        <div class="acct-strip">
          ${data.accounts.map((a) => `
            <div class="acct-pill">
              <div class="acct-pill-name">${esc(a.name)}</div>
              <div class="acct-pill-bal num">${fmtEUR(a.current_balance)}</div>
            </div>`).join('')}
        </div>
      </div>

      ${data.pending_reviews > 0 ? `
        <div class="review-banner" id="home-review-cta">
          <span style="font-weight:700;font-size:13.5px">${data.pending_reviews} items to review</span>
          <span class="btn btn-sm btn-primary">Review →</span>
        </div>` : ''}

      <div class="chip-row fade-scroll" id="home-months">
        ${data.available_months.slice(0, 16).map((m) => `
          <button class="chip ${m === data.active_month ? 'active' : ''}" data-month="${m}">${shortMonth(m)}</button>`).join('')}
      </div>

      <div class="section">
        <div class="section-head">
          <div class="section-title">${shortMonth(cm.month)}</div>
          <span class="tag-pill ${cm.net_saved >= 0 ? 'reimb' : ''}">${cm.savings_rate}% saved</span>
        </div>
        <div class="kpi-grid">
          <div><div class="kpi-label">Income</div><div class="kpi-val num pos">${fmtEUR(cm.income)}</div></div>
          <div><div class="kpi-label">Fixed</div><div class="kpi-val num ind">${fmtEUR(cm.fixed_spend)}</div></div>
          <div><div class="kpi-label">Variable</div><div class="kpi-val num">${fmtEUR(cm.variable_spend)}</div></div>
          <div><div class="kpi-label">Saved</div><div class="kpi-val num ${cm.net_saved >= 0 ? 'pos' : 'neg'}">${fmtEUR(cm.net_saved, true)}</div></div>
        </div>
      </div>

      <div class="two-col">
        <div class="section">
          <div class="section-head"><div class="section-title">Balance</div></div>
          <div class="chart-wrap">${svgAreaChart(data.balance_history)}</div>
        </div>

        <div class="section">
          <div class="section-head"><div class="section-title">Categories</div></div>
          ${data.category_breakdown.length ? data.category_breakdown.slice(0, 8).map((c) => `
            <div class="cat-row" data-cat-jump="${c.slug}">
              <div class="cat-row-top">
                <div class="cat-row-name"><span class="dot" style="background:${c.color}"></span>${esc(c.name)}</div>
                <div class="num" style="font-weight:700">${fmtEUR(c.amount)}</div>
              </div>
              <div class="cat-bar-track"><div class="cat-bar-fill" style="width:${Math.max(3, c.amount / maxCat * 100).toFixed(1)}%;background:${c.color}"></div></div>
            </div>`).join('') : '<div class="muted">No spending this month.</div>'}
        </div>
      </div>

      <div class="section">
        <div class="section-head">
          <div class="section-title">Recent</div>
          <button class="btn btn-sm" id="btn-all-tx">All →</button>
        </div>
        ${data.recent_transactions.map(renderTxRow).join('')}
      </div>
    `;

    trackHorizontalScroll('home-months');
    restoreScroll(snap, preserveY);

    $('#home-review-cta')?.addEventListener('click', () => switchTab('review'));
    $('#btn-all-tx')?.addEventListener('click', () => {
      state.txFilter = { q: '', category: '', merchantKey: '', merchantLabel: '', month: '', fixedOnly: false, sort: 'date_desc' };
      switchTab('transactions');
    });
    $$('#home-months .chip', el).forEach((b) =>
      b.addEventListener('click', () => { state.selectedMonth = b.dataset.month; loadHome(true); })
    );
    $$('[data-cat-jump]', el).forEach((r) =>
      r.addEventListener('click', () => { state.selectedCategory = r.dataset.catJump; switchTab('trends'); })
    );
    bindTxClicks(el);
  }

  // ---------- View 2: Trends ----------
  async function loadTrends(preserveY = false) {
    const snap = captureScroll(['trend-cats']);
    const qs = new URLSearchParams({ months: String(state.trendsWindow), mode: state.mode, net: String(state.net) });
    if (state.selectedCategory) qs.set('category', state.selectedCategory);
    const [ov, tr] = await Promise.all([
      state.overview ? Promise.resolve(state.overview) : api(`/api/overview?mode=${state.mode}&net=${state.net}`),
      api(`/api/trends?${qs}`),
    ]);
    state.trends = tr;
    const sel = tr.selected;
    const el = $('#view-trends');

    el.innerHTML = `
      <div class="section">
        <div class="section-head">
          <div class="section-title">Cashflow</div>
          <div class="segmented">
            ${[6, 12, 24].map((w) => `<button class="seg-btn ${state.trendsWindow === w ? 'active' : ''}" data-tw="${w}">${w}M</button>`).join('')}
          </div>
        </div>
        <div class="chart-wrap">${svgCashflowChart(ov.monthly_series)}</div>
      </div>

      <div class="section">
        <div class="section-head"><div class="section-title">Categories</div></div>
        <div class="chip-row fade-scroll" id="trend-cats">
          ${tr.categories.filter((c) => c.total > 0).map((c) => {
            const dTxt = c.delta_pct !== null ? ` <span style="opacity:0.75">${c.delta_pct > 0 ? '+' : ''}${Math.round(c.delta_pct)}%</span>` : '';
            return `<button class="chip ${sel && c.slug === sel.slug ? 'active' : ''}" data-slug="${c.slug}">
              <span class="dot" style="background:${c.color}"></span>${esc(c.name)}${dTxt}
            </button>`;
          }).join('')}
        </div>

        ${sel ? `
          <div class="kpi-grid" style="margin:10px 0 12px">
            <div><div class="kpi-label">Avg / mo</div><div class="kpi-val num">${fmtEUR(sel.avg_monthly)}</div></div>
            <div><div class="kpi-label">3M Trend</div><div class="kpi-val num ${sel.delta_pct > 8 ? 'neg' : sel.delta_pct < -5 ? 'pos' : ''}">${sel.delta_pct !== null ? `${sel.delta_pct > 0 ? '+' : ''}${sel.delta_pct}%` : '—'}</div></div>
            <div><div class="kpi-label">${state.trendsWindow}M Total</div><div class="kpi-val num">${fmtEUR(sel.total)}</div></div>
            <div><div class="kpi-label">Fixed</div><div class="kpi-val num ind">${sel.fixed_share}%</div></div>
          </div>

          <div class="chart-wrap">${svgCategoryBarChart(sel.series, sel.color, sel.avg_monthly)}</div>

          <div style="margin-top:12px">
            <div class="section-head">
              <div class="section-title">Top Merchants</div>
              <button class="btn btn-sm" id="btn-cat-tx">Transactions →</button>
            </div>
            ${sel.top_merchants.map((m) => `
              <div class="detail-row" data-merch-jump="${esc(m.name)}" style="cursor:pointer">
                <span>${esc(m.name)} <span class="muted">(${m.count}×)</span></span>
                <strong class="num">${fmtEUR(m.total)}</strong>
              </div>`).join('')}
          </div>
        ` : ''}
      </div>
    `;

    trackHorizontalScroll('trend-cats');
    restoreScroll(snap, preserveY);

    $$('[data-tw]', el).forEach((b) =>
      b.addEventListener('click', () => { state.trendsWindow = Number(b.dataset.tw); loadTrends(true); })
    );
    $$('#trend-cats .chip', el).forEach((b) =>
      b.addEventListener('click', () => { state.selectedCategory = b.dataset.slug; loadTrends(true); })
    );
    $('#btn-cat-tx')?.addEventListener('click', () => {
      state.txFilter = { q: '', category: sel.slug, merchantKey: '', merchantLabel: '', month: '', fixedOnly: false, sort: 'amount_desc' };
      switchTab('transactions');
    });
    $$('[data-merch-jump]', el).forEach((r) =>
      r.addEventListener('click', () => {
        state.txFilter = { q: r.dataset.merchJump, category: sel.slug, merchantKey: '', merchantLabel: '', month: '', fixedOnly: false, sort: 'date_desc' };
        switchTab('transactions');
      })
    );
  }

  // ---------- View 3: Full-Screen Pan/Zoom Sankey (Single-line controls, nothing below) ----------
  function attachSankeyPanZoom(viewport, stage, svgW, svgH, shouldFit, coreW = svgW) {
    const applyTf = () => {
      const t = state.sankeyTransform;
      stage.style.transform = `translate3d(${t.x.toFixed(1)}px, ${t.y.toFixed(1)}px, 0) scale(${t.scale.toFixed(3)})`;
    };

    const fitToViewport = () => {
      const vw = viewport.clientWidth || 370;
      const vh = viewport.clientHeight || 580;
      // Fit generously to core 3-column width & full height so it fills the phone screen crisply!
      const fitW = vw / (coreW || svgW);
      const fitH = vh / svgH;
      const scale = Math.max(0.72, Math.min(1.25, Math.min(fitW, fitH) * 0.98));
      const x = Math.max(4, (vw - (coreW || svgW) * scale) / 2);
      const y = Math.max(4, (vh - svgH * scale) / 2);
      state.sankeyTransform = { x, y, scale };
      state.sankeyFittedOnce = true;
      applyTf();
    };

    if (shouldFit || !state.sankeyFittedOnce) fitToViewport();
    else applyTf();

    let dragging = false, moved = false;
    let startX = 0, startY = 0, origX = 0, origY = 0;
    const pointers = new Map();
    let pinchDist0 = 0, pinchScale0 = 1;

    viewport.addEventListener('pointerdown', (e) => {
      if (e.target.closest('.sankey-controls')) return;
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      viewport.setPointerCapture(e.pointerId);
      if (pointers.size === 1) {
        dragging = true; moved = false;
        startX = e.clientX; startY = e.clientY;
        origX = state.sankeyTransform.x; origY = state.sankeyTransform.y;
        viewport.classList.add('dragging');
      } else if (pointers.size === 2) {
        dragging = false;
        const pts = [...pointers.values()];
        pinchDist0 = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1;
        pinchScale0 = state.sankeyTransform.scale;
      }
    });

    viewport.addEventListener('pointermove', (e) => {
      if (!pointers.has(e.pointerId)) return;
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });

      if (pointers.size === 2) {
        const pts = [...pointers.values()];
        const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1;
        const nextScale = Math.max(0.32, Math.min(2.8, pinchScale0 * (dist / pinchDist0)));
        const rect = viewport.getBoundingClientRect();
        const cx = (pts[0].x + pts[1].x) / 2 - rect.left;
        const cy = (pts[0].y + pts[1].y) / 2 - rect.top;
        const ratio = nextScale / state.sankeyTransform.scale;
        state.sankeyTransform.x = cx - (cx - state.sankeyTransform.x) * ratio;
        state.sankeyTransform.y = cy - (cy - state.sankeyTransform.y) * ratio;
        state.sankeyTransform.scale = nextScale;
        moved = true;
        applyTf();
        return;
      }

      if (!dragging) return;
      const dx = e.clientX - startX;
      const dy = e.clientY - startY;
      if (Math.hypot(dx, dy) > 6) moved = true;
      state.sankeyTransform.x = origX + dx;
      state.sankeyTransform.y = origY + dy;
      applyTf();
    });

    const endPtr = (e) => {
      pointers.delete(e.pointerId);
      if (pointers.size === 0) {
        dragging = false;
        viewport.classList.remove('dragging');
      }
    };
    viewport.addEventListener('pointerup', endPtr);
    viewport.addEventListener('pointercancel', endPtr);

    viewport.addEventListener('wheel', (e) => {
      e.preventDefault();
      const rect = viewport.getBoundingClientRect();
      const cx = e.clientX - rect.left;
      const cy = e.clientY - rect.top;
      const factor = e.deltaY < 0 ? 1.12 : 0.89;
      const nextScale = Math.max(0.32, Math.min(2.8, state.sankeyTransform.scale * factor));
      const ratio = nextScale / state.sankeyTransform.scale;
      state.sankeyTransform.x = cx - (cx - state.sankeyTransform.x) * ratio;
      state.sankeyTransform.y = cy - (cy - state.sankeyTransform.y) * ratio;
      state.sankeyTransform.scale = nextScale;
      applyTf();
    }, { passive: false });

    return {
      wasDragged: () => moved,
      fit: fitToViewport,
      zoomBy: (f) => {
        const vw = viewport.clientWidth / 2;
        const vh = viewport.clientHeight / 2;
        const nextScale = Math.max(0.32, Math.min(2.8, state.sankeyTransform.scale * f));
        const ratio = nextScale / state.sankeyTransform.scale;
        state.sankeyTransform.x = vw - (vw - state.sankeyTransform.x) * ratio;
        state.sankeyTransform.y = vh - (vh - state.sankeyTransform.y) * ratio;
        state.sankeyTransform.scale = nextScale;
        applyTf();
      },
    };
  }

  async function loadSankey(preservePos = false) {
    const snap = captureScroll(['sankey-months']);
    state.sankeyExpanded = null;
    if (!state.overview) {
      state.overview = await api(`/api/overview?mode=${state.mode}&net=${state.net}`);
      state.selectedMonth = state.overview.active_month;
    }
    const qs = new URLSearchParams({ kind: state.sankeyKind, mode: state.mode, net: String(state.net) });
    if (state.sankeyKind === 'monthly') qs.set('month', state.selectedMonth);
    else qs.set('window', String(state.sankeyWindow));

    state.sankey = await api(`/api/sankey?${qs}`);
    renderSankeyView(snap, !preservePos);
  }

  function renderSankeyView(snap = null, fitCanvas = false) {
    const sk = state.sankey;
    const built = buildSankeySvg(sk, state.sankeyExpanded);
    const el = $('#view-sankey');

    el.innerHTML = `
      <div class="sankey-top-row">
        <div class="segmented">
          <button class="seg-btn ${state.sankeyKind === 'monthly' ? 'active' : ''}" data-sk="monthly">Mo</button>
          <button class="seg-btn ${state.sankeyKind === 'average' ? 'active' : ''}" data-sk="average">Avg</button>
        </div>
        <div class="chip-row fade-scroll" id="sankey-months">
          ${state.sankeyKind === 'monthly'
            ? state.overview.available_months.slice(0, 16).map((m) => `
                <button class="chip ${m === state.selectedMonth ? 'active' : ''}" data-sm="${m}">${shortMonth(m)}</button>`).join('')
            : [3, 6, 12, 24].map((w) => `
                <button class="chip ${state.sankeyWindow === w ? 'active' : ''}" data-sw="${w}">${w === 24 ? 'All' : w + 'M'}</button>`).join('')}
        </div>
      </div>

      <div class="sankey-viewport" id="sankey-viewport">
        <div class="sankey-stage" id="sankey-stage">${built.html}</div>
        <div class="sankey-controls">
          ${state.sankeyExpanded ? '<button class="sankey-ctrl-btn" id="sk-collapse">✕</button>' : ''}
          <button class="sankey-ctrl-btn" id="sk-zoom-out">−</button>
          <button class="sankey-ctrl-btn" id="sk-fit">Fit</button>
          <button class="sankey-ctrl-btn" id="sk-zoom-in">+</button>
        </div>
      </div>
    `;

    trackHorizontalScroll('sankey-months');
    if (snap) restoreScroll(snap, false);

    const viewport = $('#sankey-viewport', el);
    const stage = $('#sankey-stage', el);
    const pz = attachSankeyPanZoom(viewport, stage, built.width, built.height, fitCanvas, built.coreWidth);
    $('#sk-zoom-in', el).onclick = () => pz.zoomBy(1.22);
    $('#sk-zoom-out', el).onclick = () => pz.zoomBy(0.82);
    $('#sk-fit', el).onclick = () => pz.fit();
    $('#sk-collapse', el)?.addEventListener('click', () => {
      state.sankeyExpanded = null;
      renderSankeyView(captureScroll(['sankey-months']), false);
    });

    $$('[data-sk]', el).forEach((b) =>
      b.addEventListener('click', () => { state.sankeyKind = b.dataset.sk; loadSankey(false); })
    );
    $$('[data-sw]', el).forEach((b) =>
      b.addEventListener('click', () => { state.sankeyWindow = Number(b.dataset.sw); loadSankey(true); })
    );
    $$('[data-sm]', el).forEach((b) =>
      b.addEventListener('click', () => { state.selectedMonth = b.dataset.sm; loadSankey(true); })
    );

    const openMerchantTx = (mkey, label, slug) => {
      state.txFilter = {
        q: '',
        category: mkey ? '' : (slug || ''),
        merchantKey: mkey || '',
        merchantLabel: label || mkey || '',
        month: state.sankeyKind === 'monthly' ? state.selectedMonth : '',
        fixedOnly: false,
        sort: 'amount_desc',
      };
      switchTab('transactions');
    };

    const expandBranch = async (nodeId, slug, group, label, color) => {
      if (state.sankeyExpanded && state.sankeyExpanded.nodeId === nodeId) {
        state.sankeyExpanded = null;
        renderSankeyView(captureScroll(['sankey-months']), false);
        return;
      }
      const bqs = new URLSearchParams({ kind: state.sankeyKind, mode: state.mode, net: String(state.net) });
      if (slug) bqs.set('slug', slug);
      if (group) bqs.set('group', group);
      if (state.sankeyKind === 'monthly') bqs.set('month', state.selectedMonth);
      else bqs.set('window', String(state.sankeyWindow));
      try {
        const res = await api(`/api/sankey/branch?${bqs}`);
        if (!res.items || !res.items.length) return;
        state.sankeyExpanded = { nodeId, slug, group, label, color, items: res.items };
        // Keep exact pan/zoom transform — DO NOT reset position on expand!
        renderSankeyView(captureScroll(['sankey-months']), false);
      } catch (e) {
        toast(e.message);
      }
    };

    const handleNodeAction = (n) => {
      if (!n) return;
      if (n.isLeafItem || (n.merchant_key && !n.expandable)) {
        openMerchantTx(n.merchant_key, n.label, n.slug);
        return;
      }
      if (n.expandable && n.slug) {
        expandBranch(n.id, n.slug, 'variable', n.label, n.color);
        return;
      }
      if (n.id === 'grp_fixed' || n.id === 'grp_var') {
        expandBranch(n.id, '', n.id === 'grp_fixed' ? 'fixed' : 'variable', n.label, n.color);
      }
    };

    // Clicking EITHER a flow ribbon OR a node expands/opens cleanly!
    $$('.sankey-link', el).forEach((lk) => {
      lk.addEventListener('click', () => {
        if (pz.wasDragged()) return;
        const tgt = built.nodeMap[lk.dataset.tgt];
        if (tgt) handleNodeAction(tgt);
      });
    });

    $$('.sankey-node', el).forEach((nd) => {
      nd.addEventListener('click', () => {
        if (pz.wasDragged()) return;
        handleNodeAction(built.nodeMap[nd.dataset.id]);
      });
    });
  }

  // ---------- View 4: Transactions ----------
  async function loadTransactions(preserveY = false) {
    const snap = captureScroll([]);
    if (!state.categories.length) state.categories = await api('/api/categories');
    if (!state.overview) state.overview = await api(`/api/overview?mode=${state.mode}&net=${state.net}`);
    const f = state.txFilter;
    const qs = new URLSearchParams({ mode: state.mode, limit: '100', sort: f.sort || 'date_desc' });
    if (f.q) qs.set('q', f.q);
    if (f.category) qs.set('category', f.category);
    if (f.merchantKey) qs.set('merchant_key', f.merchantKey);
    if (f.month) qs.set('month', f.month);
    if (f.fixedOnly) qs.set('fixed_only', 'true');

    const exportQs = new URLSearchParams({ mode: state.mode, sort: f.sort || 'date_desc' });
    if (f.q) exportQs.set('q', f.q);
    if (f.category) exportQs.set('category', f.category);
    if (f.merchantKey) exportQs.set('merchant_key', f.merchantKey);
    if (f.month) exportQs.set('month', f.month);
    if (f.fixedOnly) exportQs.set('fixed_only', 'true');

    const data = await api(`/api/transactions?${qs}`);
    const el = $('#view-transactions');
    el.innerHTML = `
      <div class="section-flat">
        ${f.merchantKey ? `
          <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
            <span class="tag-pill paperless" style="font-size:12px;padding:4px 9px">${esc(f.merchantLabel || f.merchantKey)}</span>
            <button class="btn btn-sm" id="tx-clear-merch">✕</button>
          </div>` : ''}
        <div class="filter-bar">
          <input class="input" id="tx-search" placeholder="Search…" value="${esc(f.q)}" />
          <div class="filter-row">
            ${renderCatTriggerHtml('id="tx-cat-btn"', findCatBySlug(f.category), 'All categories')}
            <select class="select" id="tx-month-sel">
              <option value="">All months</option>
              ${(state.overview.available_months || []).map((m) => `<option value="${m}" ${f.month === m ? 'selected' : ''}>${shortMonth(m)}</option>`).join('')}
            </select>
          </div>
          <div class="filter-row" style="align-items:center">
            <select class="select" id="tx-sort-sel">
              <option value="date_desc" ${f.sort === 'date_desc' ? 'selected' : ''}>Newest</option>
              <option value="date_asc" ${f.sort === 'date_asc' ? 'selected' : ''}>Oldest</option>
              <option value="amount_desc" ${f.sort === 'amount_desc' ? 'selected' : ''}>Highest cost</option>
              <option value="amount_asc" ${f.sort === 'amount_asc' ? 'selected' : ''}>Lowest cost</option>
            </select>
            <label class="check-row" style="margin-top:0">
              <input type="checkbox" id="tx-fixed-chk" ${f.fixedOnly ? 'checked' : ''} />
              <span>Fixed only</span>
            </label>
          </div>
        </div>
      </div>

      <div class="section">
        <div class="section-head">
          <div class="section-title">${data.total} transactions</div>
          <a class="btn btn-sm" id="tx-export-csv" href="/api/transactions/export.csv?${exportQs.toString()}" download="2cents-transactions.csv">Export CSV</a>
        </div>
        ${data.items.length ? data.items.map(renderTxRow).join('') : '<div class="muted">No matching transactions.</div>'}
      </div>
    `;

    restoreScroll(snap, preserveY);

    $('#tx-clear-merch', el)?.addEventListener('click', () => {
      state.txFilter.merchantKey = ''; state.txFilter.merchantLabel = ''; loadTransactions(false);
    });
    let deb;
    $('#tx-search', el).addEventListener('input', (e) => {
      clearTimeout(deb);
      deb = setTimeout(() => { state.txFilter.q = e.target.value.trim(); loadTransactions(false); }, 260);
    });
    $('#tx-cat-btn', el).addEventListener('click', () => {
      openCategoryPicker({
        title: 'Filter by Category',
        selectedSlug: state.txFilter.category,
        allowAll: true,
        expenseOnly: false,
        allowCreate: false,
        onSelect: (cat) => {
          state.txFilter.category = cat ? cat.slug : '';
          loadTransactions(false);
        },
      });
    });
    $('#tx-month-sel', el).addEventListener('change', (e) => { state.txFilter.month = e.target.value; loadTransactions(false); });
    $('#tx-sort-sel', el).addEventListener('change', (e) => { state.txFilter.sort = e.target.value; loadTransactions(false); });
    $('#tx-fixed-chk', el).addEventListener('change', (e) => { state.txFilter.fixedOnly = e.target.checked; loadTransactions(false); });
    bindTxClicks(el, data.items);
  }

  function bindTxClicks(root, itemsCache = null) {
    const map = {};
    (itemsCache || state.overview?.recent_transactions || []).forEach((t) => { map[t.id] = t; });
    $$('[data-tx-id]', root).forEach((row) => {
      row.addEventListener('click', () => {
        const tx = map[Number(row.dataset.txId)];
        if (tx) openTxSheet(tx);
      });
    });
  }

  async function openTxSheet(tx) {
    await ensureCategories();
    const effMonth = tx.effective_month || tx.aligned_month || tx.calendar_month;
    let selectedCatId = Number(tx.category_id || 0);
    const curCat = findCatById(selectedCatId);

    openSheet(`
      <div style="margin-bottom:12px">
        <div class="muted">${tx.date} · ${esc(tx.source_account_name || '')} → ${esc(tx.dest_account_name || '')}</div>
        <div style="font-size:17px;font-weight:800;margin:2px 0">${esc(tx.counterparty || tx.description)}</div>
        <div style="font-size:23px;font-weight:800" class="num ${tx.tx_type === 'Deposit' ? 'pos' : ''}">${fmtEUR(tx.amount)}</div>
        ${tx.reimbursed_amount > 0 ? `<div class="muted pos">Split -${fmtEUR(tx.reimbursed_amount)} · Your share ${fmtEUR(tx.net_amount)}</div>` : ''}
        <div class="muted" style="margin-top:4px;word-break:break-word">${esc(tx.description)}</div>
      </div>

      ${tx.tx_type === 'Withdrawal' ? `
        <div class="form-group">
          <button class="btn btn-sm" id="m-gp-toggle" style="width:100%;color:var(--accent-hi)">
            ${tx.reimbursed_amount > 0 ? 'Edit group purchase' : '+ Track group purchase'}
          </button>
          <div id="m-gp-box" class="hidden"></div>
        </div>` : ''}

      <div class="form-group">
        <label class="form-label">Category</label>
        <div id="m-cat-wrap">${renderCatTriggerHtml('id="m-cat-btn"', curCat, 'Select category')}</div>
        <label class="check-row">
          <input type="checkbox" id="m-apply-merchant" />
          <span>Apply to all <strong>${esc(tx.merchant_key || tx.counterparty)}</strong></span>
        </label>
      </div>

      <div class="form-group">
        <label class="form-label">Budget Month</label>
        <input class="input" id="m-month" value="${esc(effMonth)}" placeholder="YYYY-MM" />
      </div>

      <div class="form-group">
        <label class="check-row"><input type="checkbox" id="m-fixed" ${tx.is_fixed ? 'checked' : ''} /><span>Fixed recurring</span></label>
        <label class="check-row"><input type="checkbox" id="m-excl" ${tx.user_excluded ? 'checked' : ''} /><span>Exclude from totals</span></label>
      </div>

      <div class="form-group">
        <label class="form-label">Note</label>
        <input class="input" id="m-notes" value="${esc(tx.user_notes || '')}" placeholder="Add note…" />
      </div>

      <div class="form-group">
        <label class="form-label">Receipt</label>
        ${tx.paperless_doc_id ? `
          <div style="display:flex;gap:8px;align-items:center;margin-bottom:6px;flex-wrap:wrap">
            <a class="btn btn-sm btn-primary" href="${esc(tx.paperless_url || (state.paperlessUrl ? `${state.paperlessUrl}/documents/${tx.paperless_doc_id}/details` : '#'))}" target="_blank" rel="noopener">Open receipt ↗</a>
            <span class="muted">${esc(tx.paperless_doc_title || `#${tx.paperless_doc_id}`)}</span>
          </div>` : ''}
        <div style="display:flex;gap:6px">
          <input class="input" id="m-pl-q" value="${esc((tx.counterparty || '').split(' ').slice(0, 2).join(' '))}" placeholder="Search Paperless…" />
          <button class="btn btn-sm" id="m-pl-btn">Find</button>
        </div>
        <div id="m-pl-results" style="margin-top:6px"></div>
      </div>

      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:12px">
        <button class="btn" id="m-cancel">Close</button>
        <button class="btn btn-primary" id="m-save">Save</button>
      </div>
    `);

    const root = $('#sheet-body');
    $('#m-cancel', root).onclick = closeSheet;

    const bindTxCatBtn = () => {
      $('#m-cat-btn', root)?.addEventListener('click', () => {
        openCategoryPicker({
          title: 'Category',
          selectedId: selectedCatId,
          expenseOnly: tx.tx_type === 'Withdrawal',
          allowCreate: true,
          onSelect: (cat) => {
            if (!cat) return;
            selectedCatId = Number(cat.id);
            $('#m-cat-wrap', root).innerHTML = renderCatTriggerHtml('id="m-cat-btn"', cat);
            bindTxCatBtn();
          },
        });
      });
    };
    bindTxCatBtn();

    $('#m-gp-toggle', root)?.addEventListener('click', async () => {
      const box = $('#m-gp-box', root);
      if (!box.classList.contains('hidden')) { box.classList.add('hidden'); return; }
      box.classList.remove('hidden');
      box.innerHTML = '<div class="gp-panel muted">Finding repayments…</div>';
      try {
        const res = await api(`/api/transactions/${tx.id}/repayment-candidates`);
        const cands = res.candidates || [];
        if (!cands.length) {
          box.innerHTML = `<div class="gp-panel muted">No personal repayments found (${res.window.start} → ${res.window.end}).</div>`;
          return;
        }
        const renderSum = () => {
          const checked = $$('.gp-chk:checked', box);
          const sum = checked.reduce((a, c) => a + Number(c.dataset.amt || 0), 0);
          const net = Math.max(0, Number(tx.amount) - sum);
          $('#gp-live-sum', box).innerHTML = `Repaid <strong class="pos">+${fmtEUR(sum)}</strong> · Your share <strong>${fmtEUR(net)}</strong>`;
        };
        box.innerHTML = `
          <div class="gp-panel">
            <div style="max-height:200px;overflow-y:auto">
              ${cands.map((c) => `
                <label class="gp-cand" style="cursor:pointer">
                  <input type="checkbox" class="gp-chk" value="${c.journal_id}" data-amt="${c.amount}" ${c.linked || (tx.reimbursed_amount === 0 && c.suggested) ? 'checked' : ''} style="margin-top:3px" />
                  <div style="flex:1;min-width:0">
                    <div style="display:flex;justify-content:space-between;gap:8px">
                      <strong>${esc(c.person_name)}</strong>
                      <strong class="num pos">+${fmtEUR(c.amount)}</strong>
                    </div>
                    <div class="muted">${c.date} · ${esc(c.reason)}</div>
                  </div>
                </label>`).join('')}
            </div>
            <div id="gp-live-sum" class="muted" style="margin:8px 0"></div>
            <button class="btn btn-sm btn-yes" id="gp-save-btn" style="width:100%">Save Group</button>
          </div>`;
        renderSum();
        $$('.gp-chk', box).forEach((chk) => chk.addEventListener('change', renderSum));
        $('#gp-save-btn', box).onclick = async () => {
          const ids = $$('.gp-chk:checked', box).map((c) => Number(c.value));
          await api(`/api/transactions/${tx.id}/group-purchase`, { method: 'POST', body: JSON.stringify({ deposit_ids: ids }) });
          toast('Saved');
          state.overview = null;
          closeSheet();
          loadTab(state.tab, true);
        };
      } catch (e) {
        box.innerHTML = `<div class="gp-panel neg">${esc(e.message)}</div>`;
      }
    });

    $('#m-pl-btn', root).onclick = async () => {
      const q = $('#m-pl-q', root).value.trim();
      const box = $('#m-pl-results', root);
      if (q.length < 2) return;
      box.innerHTML = '<div class="muted">Searching…</div>';
      try {
        const res = await api(`/api/paperless/search?q=${encodeURIComponent(q)}`);
        if (!res.results?.length) { box.innerHTML = '<div class="muted">No matches.</div>'; return; }
        box.innerHTML = res.results.map((d) => `
          <div class="detail-row" style="align-items:center">
            <div style="min-width:0;flex:1">
              <a href="${esc(d.url)}" target="_blank" rel="noopener" style="color:var(--accent-hi);font-weight:600;text-decoration:none">${esc(d.title)} ↗</a>
              <div class="muted">${esc(d.created)}</div>
            </div>
            <button class="btn btn-sm" data-link-doc="${d.id}" data-link-title="${esc(d.title)}">Link</button>
          </div>`).join('');
        $$('[data-link-doc]', box).forEach((b) => {
          b.onclick = async () => {
            await api(`/api/transactions/${tx.id}`, {
              method: 'PATCH',
              body: JSON.stringify({ paperless_doc_id: Number(b.dataset.linkDoc), paperless_doc_title: b.dataset.linkTitle }),
            });
            toast('Receipt linked');
            closeSheet();
            loadTab(state.tab, true);
          };
        });
      } catch (e) { box.innerHTML = `<div class="muted neg">${esc(e.message)}</div>`; }
    };

    $('#m-save', root).onclick = async () => {
      try {
        await api(`/api/transactions/${tx.id}`, {
          method: 'PATCH',
          body: JSON.stringify({
            category_id: selectedCatId || null,
            apply_to_merchant: $('#m-apply-merchant', root).checked,
            effective_month: $('#m-month', root).value.trim(),
            is_fixed: $('#m-fixed', root).checked,
            excluded: $('#m-excl', root).checked,
            notes: $('#m-notes', root).value,
          }),
        });
        toast('Saved');
        state.overview = null;
        closeSheet();
        loadTab(state.tab, true);
      } catch (e) { toast(e.message); }
    };
  }

  // ---------- View 5: Review Feed (with Group Purchase Edit Sheet) ----------
  async function openGroupEditSheet(itemId) {
    openSheet('<div class="muted">Loading options…</div>');
    try {
      const data = await api(`/api/review/${itemId}/edit-options`);
      const renderNet = () => {
        const expSel = $('#ge-exp');
        const expAmt = Number(expSel.selectedOptions[0]?.dataset.amt || 0);
        const sum = $$('.ge-dep:checked').reduce((a, c) => a + Number(c.dataset.amt || 0), 0);
        const net = Math.max(0, expAmt - sum);
        const extra = sum > expAmt ? ` · €${(sum - expAmt).toFixed(2)} ancillary` : '';
        $('#ge-summary').innerHTML = `Spend <strong>${fmtEUR(expAmt)}</strong> − Repaid <strong class="pos">${fmtEUR(sum)}</strong> = Your share <strong>${fmtEUR(net)}</strong>${extra}`;
      };

      openSheet(`
        <div style="font-size:17px;font-weight:800;margin-bottom:10px">Edit Group Purchase</div>
        <div class="form-group">
          <label class="form-label">Outgoing Purchase</label>
          <select class="select" id="ge-exp">
            ${data.expenses.map((e) => `
              <option value="${e.id}" data-amt="${e.amount}" ${e.selected ? 'selected' : ''}>
                ${e.date} · ${esc(e.counterparty.slice(0, 28))} (${fmtEUR(e.amount)})
              </option>`).join('')}
          </select>
        </div>
        <div class="form-group">
          <label class="form-label">Repayments</label>
          <div style="max-height:240px;overflow-y:auto">
            ${data.deposits.map((d) => `
              <label class="gp-cand" style="cursor:pointer">
                <input type="checkbox" class="ge-dep" value="${d.journal_id}" data-amt="${d.amount}" ${d.selected ? 'checked' : ''} style="margin-top:3px" />
                <div style="flex:1;min-width:0">
                  <div style="display:flex;justify-content:space-between;gap:8px">
                    <strong>${esc(d.person_name)}</strong>
                    <strong class="num pos">+${fmtEUR(d.amount)}</strong>
                  </div>
                  <div class="muted">${d.date}${d.description ? ` · ${esc(d.description.slice(0, 50))}` : ''}</div>
                </div>
              </label>`).join('')}
          </div>
        </div>
        <div id="ge-summary" class="muted" style="margin:8px 0 12px"></div>
        <div class="review-actions-2">
          <button class="btn" id="ge-cancel">Cancel</button>
          <button class="btn btn-yes" id="ge-save">Save &amp; Approve</button>
        </div>
      `);

      renderNet();
      $('#ge-exp').addEventListener('change', renderNet);
      $$('.ge-dep').forEach((c) => c.addEventListener('change', renderNet));
      $('#ge-cancel').onclick = closeSheet;
      $('#ge-save').onclick = async () => {
        const expId = Number($('#ge-exp').value);
        const depIds = $$('.ge-dep:checked').map((c) => Number(c.value));
        if (!depIds.length) { toast('Select at least one repayment'); return; }
        await api(`/api/review/${itemId}/edit-confirm`, {
          method: 'POST',
          body: JSON.stringify({ expense_journal_id: expId, deposit_ids: depIds }),
        });
        toast('Group purchase saved');
        state.overview = null;
        closeSheet();
        loadReview(true);
      };
    } catch (e) {
      openSheet(`<div class="neg">${esc(e.message)}</div>`);
    }
  }

  function openCategoryEditSheet(cat = null) {
    const isNew = !cat;
    let chosenColor = cat?.color || CAT_SWATCHES[state.categories.length % CAT_SWATCHES.length];
    const isSystem = cat && ['other', 'income', 'transfer'].includes(cat.slug);

    openSheet(`
      <div style="font-size:17px;font-weight:800;margin-bottom:12px">${isNew ? 'New Category' : 'Edit Category'}</div>
      <div class="form-group">
        <label class="form-label">Name</label>
        <input class="input" id="ce-name" value="${esc(cat?.name || '')}" placeholder="e.g. Pharmacy & Medical" />
      </div>
      <div class="form-group">
        <label class="form-label">Color</label>
        <div class="swatch-row">
          ${CAT_SWATCHES.map((col) => `
            <button type="button" class="swatch-dot ${col.toLowerCase() === chosenColor.toLowerCase() ? 'selected' : ''}" data-ce-col="${col}" style="background:${col}"></button>`).join('')}
        </div>
      </div>
      <div class="form-group">
        <label class="check-row">
          <input type="checkbox" id="ce-fixed" ${cat?.default_fixed ? 'checked' : ''} />
          <span>Fixed monthly expense by default</span>
        </label>
      </div>
      <div class="review-actions-2" style="margin-top:14px">
        <button class="btn" id="ce-cancel">Cancel</button>
        <button class="btn btn-primary" id="ce-save">${isNew ? 'Create' : 'Save'}</button>
      </div>
      ${!isNew && !isSystem ? `
        <button class="btn btn-sm" id="ce-del" style="width:100%;margin-top:10px;color:#E08A87;background:rgba(194,94,91,0.14)">
          Delete category (moves items to Uncategorized)
        </button>` : ''}
    `);

    const root = $('#sheet-body');
    $('#ce-cancel', root).onclick = closeSheet;
    $$('[data-ce-col]', root).forEach((sw) => {
      sw.onclick = () => {
        chosenColor = sw.dataset.ceCol;
        $$('[data-ce-col]', root).forEach((s) => s.classList.toggle('selected', s.dataset.ceCol === chosenColor));
      };
    });
    $('#ce-save', root).onclick = async () => {
      const name = ($('#ce-name', root).value || '').trim();
      if (!name) { toast('Enter a name'); return; }
      const default_fixed = $('#ce-fixed', root).checked;
      try {
        if (isNew) {
          await api('/api/categories', { method: 'POST', body: JSON.stringify({ name, color: chosenColor, default_fixed }) });
          toast(`Created ${name}`);
        } else {
          await api(`/api/categories/${cat.id}`, { method: 'PATCH', body: JSON.stringify({ name, color: chosenColor, default_fixed }) });
          toast('Saved');
        }
        await ensureCategories(true);
        state.overview = null;
        closeSheet();
        loadReview(true);
      } catch (e) { toast(e.message); }
    };
    $('#ce-del', root)?.addEventListener('click', async () => {
      try {
        await api(`/api/categories/${cat.id}`, { method: 'DELETE' });
        toast(`Deleted ${cat.name}`);
        await ensureCategories(true);
        state.overview = null;
        closeSheet();
        loadReview(true);
      } catch (e) { toast(e.message); }
    });
  }

  function openMerchantEditSheet(m) {
    let selectedCatId = Number(m.category_id || 0);
    const curCat = findCatById(selectedCatId);

    openSheet(`
      <div style="margin-bottom:12px">
        <div class="muted">${m.entity_type === 'person' ? 'Person' : 'Merchant'} · ${m.tx_count}× · Last ${m.last_date}</div>
        <div style="font-size:17px;font-weight:800;margin:2px 0">${esc(m.display_name)}</div>
        <div style="font-size:21px;font-weight:800" class="num ${m.tx_type === 'Deposit' ? 'pos' : ''}">${fmtEUR(m.total_eur)} <span class="muted" style="font-size:12.5px;font-weight:500">(avg ${fmtEUR(m.avg_eur)})</span></div>
      </div>

      <div class="form-group">
        <label class="form-label">Category</label>
        <div id="me-cat-wrap">${renderCatTriggerHtml('id="me-cat-btn"', curCat, 'Select category')}</div>
      </div>

      ${m.tx_type === 'Withdrawal' ? `
        <div class="form-group">
          <label class="check-row">
            <input type="checkbox" id="me-fixed" ${m.is_fixed ? 'checked' : ''} />
            <span>Fixed monthly expense</span>
          </label>
        </div>` : ''}

      <button class="btn btn-sm" id="me-open-tx" style="width:100%;margin-bottom:12px;color:var(--accent-hi)">View all ${m.tx_count} transactions →</button>

      <div class="review-actions-2">
        <button class="btn" id="me-cancel">Cancel</button>
        <button class="btn btn-primary" id="me-save">Save</button>
      </div>
    `);

    const root = $('#sheet-body');
    $('#me-cancel', root).onclick = closeSheet;
    const bindBtn = () => {
      $('#me-cat-btn', root)?.addEventListener('click', () => {
        openCategoryPicker({
          title: m.display_name,
          selectedId: selectedCatId,
          expenseOnly: m.tx_type === 'Withdrawal',
          allowCreate: true,
          onSelect: (cat) => {
            if (!cat) return;
            selectedCatId = Number(cat.id);
            $('#me-cat-wrap', root).innerHTML = renderCatTriggerHtml('id="me-cat-btn"', cat);
            bindBtn();
          },
        });
      });
    };
    bindBtn();

    $('#me-open-tx', root).onclick = () => {
      closeSheet();
      state.txFilter = {
        q: '', category: '', merchantKey: m.merchant_key, merchantLabel: m.display_name,
        month: '', fixedOnly: false, sort: 'date_desc',
      };
      switchTab('transactions');
    };

    $('#me-save', root).onclick = async () => {
      try {
        const body = { category_id: selectedCatId || null, tx_type: m.tx_type };
        if (m.tx_type === 'Withdrawal') body.is_fixed = $('#me-fixed', root).checked;
        await api(`/api/merchants/${encodeURIComponent(m.merchant_key)}`, { method: 'PATCH', body: JSON.stringify(body) });
        toast('Updated');
        state.overview = null;
        await ensureCategories(true);
        closeSheet();
        loadReview(true);
      } catch (e) { toast(e.message); }
    };
  }

  async function loadReview(preserveY = false) {
    const snap = captureScroll(['merch-sorts']);
    await ensureCategories(state.manageSubtab === 'categories');
    const el = $('#view-review');

    // Always keep pending count fresh for top badge
    const revData = state.manageSubtab === 'queue'
      ? await api(`/api/review?status=${state.reviewFilter}`)
      : (state.review || await api('/api/review?status=pending'));
    if (state.manageSubtab === 'queue') state.review = revData;
    const pendingCount = revData.counts?.pending || 0;
    updateReviewBadges(pendingCount);

    const subtabBar = `
      <div class="section-head" style="margin-bottom:10px">
        <div class="segmented" style="width:100%;display:grid;grid-template-columns:repeat(3,1fr)">
          <button class="seg-btn ${state.manageSubtab === 'queue' ? 'active' : ''}" data-msub="queue">Queue${pendingCount ? ` (${pendingCount})` : ''}</button>
          <button class="seg-btn ${state.manageSubtab === 'categories' ? 'active' : ''}" data-msub="categories">Categories</button>
          <button class="seg-btn ${state.manageSubtab === 'merchants' ? 'active' : ''}" data-msub="merchants">Merchants</button>
        </div>
      </div>`;

    const bindSubtabs = () => {
      $$('[data-msub]', el).forEach((b) =>
        b.addEventListener('click', () => { state.manageSubtab = b.dataset.msub; loadReview(false); })
      );
    };

    // ----- Subtab 1: Queue (Open review actions) -----
    if (state.manageSubtab === 'queue') {
      const data = revData;
      const pickedMap = {};
      data.items.forEach((it) => {
        if (it.kind === 'category_check') {
          pickedMap[it.id] = Number(it.payload?.suggested_category_id || 0);
        }
      });

      el.innerHTML = `
        ${subtabBar}
        <div class="section-head" style="margin-bottom:10px">
          <div class="segmented">
            ${['pending', 'confirmed', 'rejected'].map((st) => `
              <button class="seg-btn ${state.reviewFilter === st ? 'active' : ''}" data-rf="${st}">
                ${st[0].toUpperCase() + st.slice(1)} (${data.counts?.[st] || 0})
              </button>`).join('')}
          </div>
        </div>

        ${data.items.length ? data.items.map((it) => {
          const p = it.payload || {};
          if (it.kind === 'reimbursement') {
            return `
              <div class="review-card">
                <div class="review-head">
                  <span class="review-kind">Group Purchase</span>
                  <span class="muted">${Math.round((it.confidence || 0.7) * 100)}%</span>
                </div>
                <div class="review-title">${esc(p.expense_counterparty || it.title)}</div>
                <div class="detail-list">
                  <div class="detail-row">
                    <span>${p.expense_date}</span>
                    <strong class="num neg">-${fmtEUR(p.expense_amount)}</strong>
                  </div>
                  ${(p.deposits || []).map((d) => `
                    <div class="detail-row">
                      <span>${esc(d.counterparty)} <span class="muted">${d.date}</span></span>
                      <strong class="num pos">+${fmtEUR(d.amount)}</strong>
                    </div>`).join('')}
                  <div class="detail-row">
                    <strong>Your share</strong>
                    <strong class="num">${fmtEUR(p.net_expense)}</strong>
                  </div>
                </div>
                ${it.status === 'pending' ? `
                  <div class="review-actions-3">
                    <button class="btn btn-no" data-decide="rejected" data-id="${it.id}">No</button>
                    <button class="btn" data-edit-gp="${it.id}">Edit</button>
                    <button class="btn btn-yes" data-decide="confirmed" data-id="${it.id}">Yes</button>
                  </div>` : `
                  <div class="review-actions-2">
                    <button class="btn btn-sm" data-edit-gp="${it.id}">Edit</button>
                    <button class="btn btn-sm" data-decide="${it.status === 'confirmed' ? 'rejected' : 'confirmed'}" data-id="${it.id}">Switch to ${it.status === 'confirmed' ? 'No' : 'Yes'}</button>
                  </div>`}
              </div>`;
          }

          const curCat = findCatById(pickedMap[it.id]);
          return `
            <div class="review-card">
              <div class="review-head">
                <span class="review-kind">Category</span>
                <span class="muted">${p.tx_count || 0}× · ${fmtEUR(p.total_eur || 0)}</span>
              </div>
              <div class="review-title">${esc(p.counterparty || it.title)}</div>
              <div style="display:flex;gap:6px;margin:8px 0">
                <button class="btn btn-sm" data-inspect-mk="${esc(p.merchant_key || '')}" data-inspect-id="${it.id}">Inspect ▾</button>
                <button class="btn btn-sm" data-open-mk="${esc(p.merchant_key || '')}" data-open-label="${esc(p.counterparty || '')}">Transactions →</button>
              </div>
              <div class="detail-list hidden" id="inspect-box-${it.id}"></div>
              ${it.status === 'pending' ? `
                <div class="form-group" style="margin-bottom:8px" id="rcat-wrap-${it.id}">
                  ${renderCatTriggerHtml(`data-rcat-btn="${it.id}"`, curCat, 'Choose category')}
                </div>
                <div class="review-actions-2">
                  <button class="btn btn-no" data-decide="rejected" data-id="${it.id}">Skip</button>
                  <button class="btn btn-yes" data-cat-apply="${it.id}">Apply</button>
                </div>` : `<span class="tag-pill">${it.status.toUpperCase()}</span>`}
            </div>`;
        }).join('') : `<div class="muted" style="padding:24px;text-align:center">Queue is clear.</div>`}
      `;

      bindSubtabs();
      restoreScroll(snap, preserveY);

      $$('[data-rf]', el).forEach((b) =>
        b.addEventListener('click', () => { state.reviewFilter = b.dataset.rf; loadReview(false); })
      );
      $$('[data-edit-gp]', el).forEach((b) =>
        b.addEventListener('click', () => openGroupEditSheet(Number(b.dataset.editGp)))
      );
      const bindRcatBtn = (id) => {
        const btn = $(`[data-rcat-btn="${id}"]`, el);
        if (!btn) return;
        btn.onclick = () => {
          openCategoryPicker({
            title: 'Select Category',
            selectedId: pickedMap[id],
            expenseOnly: true,
            allowCreate: true,
            onSelect: (cat) => {
              if (!cat) return;
              pickedMap[id] = Number(cat.id);
              const wrap = $(`#rcat-wrap-${id}`, el);
              if (wrap) {
                wrap.innerHTML = renderCatTriggerHtml(`data-rcat-btn="${id}"`, cat);
                bindRcatBtn(id);
              }
            },
          });
        };
      };
      Object.keys(pickedMap).forEach((id) => bindRcatBtn(Number(id)));

      $$('[data-inspect-mk]', el).forEach((b) =>
        b.addEventListener('click', async () => {
          const box = $(`#inspect-box-${b.dataset.inspectId}`, el);
          if (!box.classList.contains('hidden')) { box.classList.add('hidden'); return; }
          box.classList.remove('hidden');
          box.innerHTML = '<div class="muted">Loading…</div>';
          try {
            const res = await api(`/api/merchants/${encodeURIComponent(b.dataset.inspectMk)}/samples?limit=8`);
            box.innerHTML = (res.samples || []).map((r) => `
              <div class="detail-row">
                <div style="min-width:0;flex:1"><div><strong>${r.date}</strong></div><div class="muted" style="word-break:break-word">${esc(r.description || r.counterparty)}</div></div>
                <strong class="num">${fmtEUR(r.amount)}</strong>
              </div>`).join('') || '<div class="muted">None found.</div>';
          } catch (e) { box.innerHTML = `<div class="neg">${esc(e.message)}</div>`; }
        })
      );
      $$('[data-open-mk]', el).forEach((b) =>
        b.addEventListener('click', () => {
          state.txFilter = {
            q: '', category: '', merchantKey: b.dataset.openMk, merchantLabel: b.dataset.openLabel,
            month: '', fixedOnly: false, sort: 'amount_desc',
          };
          switchTab('transactions');
        })
      );
      $$('[data-cat-apply]', el).forEach((b) =>
        b.addEventListener('click', async () => {
          const id = Number(b.dataset.catApply);
          const catId = pickedMap[id];
          if (!catId) { toast('Choose a category first'); return; }
          b.disabled = true;
          await api(`/api/review/${id}`, { method: 'POST', body: JSON.stringify({ decision: 'confirmed', category_id: catId }) });
          toast('Updated');
          state.overview = null;
          loadReview(true);
        })
      );
      $$('[data-decide]', el).forEach((b) =>
        b.addEventListener('click', async () => {
          const id = Number(b.dataset.id);
          const decision = b.dataset.decide;
          b.disabled = true;
          await api(`/api/review/${id}`, { method: 'POST', body: JSON.stringify({ decision }) });
          state.overview = null;
          loadReview(true);
        })
      );
      return;
    }

    // ----- Subtab 2: Categories Manager + Suggested Categories -----
    if (state.manageSubtab === 'categories') {
      const sugRes = await api('/api/categories/suggestions');
      state.categorySuggestions = sugRes.suggestions || [];
      const expenseCats = state.categories.filter((c) => c.kind === 'expense');

      el.innerHTML = `
        ${subtabBar}
        <div class="section">
          <div class="section-head">
            <div class="section-title">Your Categories (${expenseCats.length})</div>
            <button class="btn btn-sm btn-primary" id="btn-cat-new">+ New</button>
          </div>
          ${expenseCats.map((c) => `
            <div class="manage-row" data-cat-edit="${c.id}" style="cursor:pointer">
              <div style="display:flex;align-items:center;gap:10px;min-width:0;flex:1">
                <span class="dot" style="background:${c.color};width:11px;height:11px"></span>
                <div style="min-width:0;flex:1">
                  <div style="font-weight:700;font-size:13.5px;display:flex;align-items:center;gap:6px">
                    <span>${esc(c.name)}</span>
                    ${c.default_fixed ? '<span class="tag-pill fixed">Fixed</span>' : ''}
                  </div>
                  <div class="muted">${c.merchant_count || 0} merchants · ${c.tx_count || 0}×</div>
                </div>
              </div>
              <div style="text-align:right;flex-shrink:0">
                <div class="num" style="font-weight:700;font-size:13.5px">${fmtEUR0(c.total_eur || 0)}</div>
              </div>
            </div>`).join('')}
        </div>

        ${state.categorySuggestions.length ? `
          <div class="section">
            <div class="section-head"><div class="section-title">Suggested Categories</div></div>
            <div class="suggest-wrap">
              ${state.categorySuggestions.map((s, idx) => `
                <button type="button" class="suggest-pill" data-add-sug="${idx}">
                  <span class="dot" style="background:${s.color}"></span>
                  <span>+ ${esc(s.name)}</span>
                  ${s.matched_merchants > 0 ? `<span class="muted" style="font-size:11px">(${s.matched_merchants})</span>` : ''}
                </button>`).join('')}
            </div>
          </div>` : ''}
      `;

      bindSubtabs();
      restoreScroll(snap, preserveY);

      $('#btn-cat-new', el).onclick = () => openCategoryEditSheet(null);
      $$('[data-cat-edit]', el).forEach((row) => {
        row.onclick = () => {
          const cat = findCatById(row.dataset.catEdit);
          if (cat) openCategoryEditSheet(cat);
        };
      });
      $$('[data-add-sug]', el).forEach((btn) => {
        btn.onclick = async () => {
          const s = state.categorySuggestions[Number(btn.dataset.addSug)];
          if (!s) return;
          btn.disabled = true;
          try {
            await api('/api/categories', {
              method: 'POST',
              body: JSON.stringify({ name: s.name, color: s.color, default_fixed: s.default_fixed }),
            });
            toast(`Added ${s.name}`);
            await ensureCategories(true);
            loadReview(true);
          } catch (e) { toast(e.message); btn.disabled = false; }
        };
      });
      return;
    }

    // ----- Subtab 3: Merchants & People Directory (filterable & sortable) -----
    const mf = state.merchantFilter;
    const mqs = new URLSearchParams({
      entity_type: mf.entityType,
      tx_type: mf.txType,
      sort: mf.sort,
      limit: '250',
    });
    if (mf.q) mqs.set('q', mf.q);
    if (mf.category) mqs.set('category', mf.category);
    const mData = await api(`/api/merchants?${mqs}`);
    const mItems = mData.items || [];

    el.innerHTML = `
      ${subtabBar}
      <div class="section-flat">
        <div class="filter-bar">
          <input class="input" id="merch-q" placeholder="Search merchants or people…" value="${esc(mf.q)}" />
          <div class="filter-row">
            ${renderCatTriggerHtml('id="merch-cat-btn"', findCatBySlug(mf.category), 'All categories')}
            <div class="segmented" style="display:grid;grid-template-columns:1fr 1fr">
              <button class="seg-btn ${mf.txType === 'Withdrawal' ? 'active' : ''}" data-mtt="Withdrawal">Out</button>
              <button class="seg-btn ${mf.txType === 'Deposit' ? 'active' : ''}" data-mtt="Deposit">In</button>
            </div>
          </div>
          <div style="display:flex;gap:6px;align-items:center">
            <div class="segmented">
              ${[['all', 'All'], ['merchant', 'Merchants'], ['person', 'People']].map(([k, lbl]) => `
                <button class="seg-btn ${mf.entityType === k ? 'active' : ''}" data-met="${k}">${lbl}</button>`).join('')}
            </div>
            <div class="chip-row fade-scroll" id="merch-sorts" style="flex:1;padding:0">
              ${[['spend_desc', 'Spend ↓'], ['count_desc', 'Count ↓'], ['recent_desc', 'Recent'], ['cat_asc', 'Category'], ['name_asc', 'A–Z']].map(([k, lbl]) => `
                <button class="chip ${mf.sort === k ? 'active' : ''}" data-msort="${k}">${lbl}</button>`).join('')}
            </div>
          </div>
        </div>
      </div>

      <div class="section">
        <div class="section-head"><div class="section-title">${mData.total} ${mf.entityType === 'person' ? 'people' : mf.entityType === 'merchant' ? 'merchants' : 'items'}</div></div>
        ${mItems.length ? mItems.map((m, idx) => `
          <div class="manage-row" data-mrow="${idx}" style="cursor:pointer">
            <div style="min-width:0;flex:1">
              <div style="font-weight:600;font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(m.display_name)}</div>
              <div class="tx-meta">
                <span>${m.tx_count}× · ${m.last_date}</span>
                ${m.entity_type === 'person' ? '<span class="tag-pill paperless">Person</span>' : ''}
                ${m.is_fixed ? '<span class="tag-pill fixed">Fixed</span>' : ''}
              </div>
            </div>
            <div style="display:flex;flex-direction:column;align-items:flex-end;gap:4px;flex-shrink:0">
              <div class="num ${m.tx_type === 'Deposit' ? 'pos' : ''}" style="font-weight:700;font-size:13px">${fmtEUR0(m.total_eur)}</div>
              <button type="button" class="cat-chip-btn" data-mcat="${idx}">
                <span class="dot" style="background:${m.cat_color || '#746A60'}"></span>
                <span class="lbl">${esc(m.cat_name || 'Uncategorized')}</span>
              </button>
            </div>
          </div>`).join('') : '<div class="muted" style="padding:18px;text-align:center">No matches.</div>'}
      </div>
    `;

    bindSubtabs();
    trackHorizontalScroll('merch-sorts');
    restoreScroll(snap, preserveY);

    let mDeb;
    $('#merch-q', el).addEventListener('input', (e) => {
      clearTimeout(mDeb);
      mDeb = setTimeout(() => { state.merchantFilter.q = e.target.value.trim(); loadReview(false); }, 250);
    });
    $('#merch-cat-btn', el).onclick = () => {
      openCategoryPicker({
        title: 'Filter by Category',
        selectedSlug: state.merchantFilter.category,
        allowAll: true,
        expenseOnly: false,
        allowCreate: false,
        onSelect: (cat) => {
          state.merchantFilter.category = cat ? cat.slug : '';
          loadReview(false);
        },
      });
    };
    $$('[data-mtt]', el).forEach((b) =>
      b.addEventListener('click', () => { state.merchantFilter.txType = b.dataset.mtt; loadReview(false); })
    );
    $$('[data-met]', el).forEach((b) =>
      b.addEventListener('click', () => { state.merchantFilter.entityType = b.dataset.met; loadReview(false); })
    );
    $$('[data-msort]', el).forEach((b) =>
      b.addEventListener('click', () => { state.merchantFilter.sort = b.dataset.msort; loadReview(true); })
    );
    $$('[data-mcat]', el).forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const m = mItems[Number(btn.dataset.mcat)];
        if (!m) return;
        openCategoryPicker({
          title: m.display_name,
          selectedId: m.category_id,
          expenseOnly: m.tx_type === 'Withdrawal',
          allowCreate: true,
          onSelect: async (cat) => {
            if (!cat) return;
            try {
              await api(`/api/merchants/${encodeURIComponent(m.merchant_key)}`, {
                method: 'PATCH',
                body: JSON.stringify({ category_id: Number(cat.id), tx_type: m.tx_type }),
              });
              toast(`${m.display_name} → ${cat.name}`);
              state.overview = null;
              await ensureCategories(true);
              loadReview(true);
            } catch (err) { toast(err.message); }
          },
        });
      };
    });
    $$('[data-mrow]', el).forEach((row) => {
      row.onclick = () => {
        const m = mItems[Number(row.dataset.mrow)];
        if (m) openMerchantEditSheet(m);
      };
    });
  }

  // ---------- View 6: ChatGPT-Style Ask AI, Reports & Chats Drawer ----------
  function dotsHtml() {
    return '<span class="ai-dots" aria-hidden="true"><i></i><i></i><i></i></span>';
  }

  function renderThinkingHtml() {
    if (!state.aiBusy) return '';
    const steps = state.aiSteps || [];
    const cur = state.aiStatusText || steps[steps.length - 1] || 'Thinking';
    const doneSteps = steps.filter((s, i) => i < steps.length - 1 || s !== cur).slice(-3);
    const elTxt = state.aiElapsed > 0 ? `<span class="ai-step-elapsed">${state.aiElapsed}s</span>` : '';
    return `
      <div class="ai-thinking-box" id="ai-thinking-live">
        ${doneSteps.map((s) => `<div class="ai-step-done"><span>✓</span><span>${esc(s)}</span></div>`).join('')}
        <div class="ai-step-live">
          <span>${esc(cur)}</span>
          ${dotsHtml()}
          ${elTxt}
        </div>
      </div>`;
  }

  function updateThinkingLive() {
    const box = $('#ai-thinking-live');
    if (!box) return;
    if (!state.aiBusy) {
      box.remove();
      return;
    }
    const wrap = document.createElement('div');
    wrap.innerHTML = renderThinkingHtml().trim();
    if (wrap.firstElementChild) box.replaceWith(wrap.firstElementChild);
  }

  function scrollChatIfStuck() {
    const log = $('#chat-log');
    if (log && state.chatStickToBottom) {
      log.scrollTop = log.scrollHeight;
    }
  }

  function detachActiveAIStream() {
    if (state.aiAbort) {
      try { state.aiAbort.abort(); } catch {}
      state.aiAbort = null;
    }
    state.aiBusy = false;
    state.aiSteps = [];
    state.aiStatusText = '';
    state.aiElapsed = 0;
  }

  async function openChatsSheet() {
    openSheet('<div class="muted">Loading chats…</div>');
    try {
      const res = await api('/api/ai/sessions');
      const sessions = res.sessions || [];
      openSheet(`
        <div class="section-head" style="margin-bottom:10px">
          <div style="font-size:17px;font-weight:800">Chats</div>
          <button class="btn btn-sm btn-primary" id="pc-new">+ New chat</button>
        </div>
        ${sessions.length ? sessions.map((s) => `
          <div class="detail-row" data-load-sess="${esc(s.session_id)}" style="cursor:pointer;padding:10px 0;align-items:center">
            <div style="min-width:0;flex:1">
              <div style="font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:flex;align-items:center;gap:6px">
                <span style="overflow:hidden;text-overflow:ellipsis">${esc(s.title || 'Chat')}</span>
                ${s.session_id === state.chatSessionId ? '<span class="tag-pill paperless">Current</span>' : ''}
              </div>
              <div class="muted" style="display:flex;align-items:center;gap:6px">
                ${s.is_running
                  ? `<span style="color:var(--accent-hi);font-weight:600;display:inline-flex;align-items:center;gap:5px">${esc(s.status_text || 'Working')} ${dotsHtml()}</span>`
                  : `<span>${s.message_count} messages · ${esc((s.last_at || '').slice(0, 16))}</span>`}
              </div>
            </div>
            ${s.is_running ? `<span style="color:var(--accent-hi);flex-shrink:0">${dotsHtml()}</span>` : ''}
          </div>`).join('') : '<div class="muted">No chats yet.</div>'}
      `);
      $('#pc-new').onclick = () => {
        detachActiveAIStream();
        state.chatSessionId = 's_' + Date.now();
        state.chat = [];
        state.aiSubtab = 'chat';
        state.chatStickToBottom = true;
        closeSheet();
        updateChrome();
        renderAI();
      };
      $$('[data-load-sess]').forEach((row) => {
        row.onclick = async () => {
          const nextSid = row.dataset.loadSess;
          closeSheet();
          if (nextSid !== state.chatSessionId) {
            detachActiveAIStream();
            state.chatSessionId = nextSid;
          }
          state.aiSubtab = 'chat';
          state.chatStickToBottom = true;
          await loadAI();
        };
      });
    } catch (e) {
      openSheet(`<div class="neg">${esc(e.message)}</div>`);
    }
  }

  async function syncActiveAIChat() {
    if (state.tab !== 'ai' || state.aiSubtab !== 'chat') return;
    if (state.aiBusy) return;
    const sid = state.chatSessionId;
    try {
      const [histRes, jobRes] = await Promise.all([
        api(`/api/ai/history?session_id=${encodeURIComponent(sid)}`),
        api(`/api/ai/job?session_id=${encodeURIComponent(sid)}`).catch(() => ({ job: null })),
      ]);
      if (state.chatSessionId !== sid) return;
      state.chat = histRes.messages || [];
      renderAI();
      if (jobRes?.job && jobRes.job.status === 'running' && !state.aiBusy) {
        attachToAIJob(jobRes.job);
      }
    } catch {}
  }

  async function loadAI() {
    const sid = state.chatSessionId;
    const [promptsRes, histRes, repRes, jobRes] = await Promise.all([
      api('/api/ai/prompts'),
      api(`/api/ai/history?session_id=${encodeURIComponent(sid)}`),
      api('/api/reports'),
      api(`/api/ai/job?session_id=${encodeURIComponent(sid)}`).catch(() => ({ job: null })),
    ]);
    if (state.chatSessionId !== sid) return;
    state.prompts = promptsRes.prompts || [];
    state.chat = histRes.messages || [];
    state.reports = repRes.reports || [];
    state.chatStickToBottom = true;
    updateChrome();
    renderAI();

    if (jobRes?.job && jobRes.job.status === 'running' && !state.aiBusy) {
      attachToAIJob(jobRes.job);
    }
  }

  function renderActionCard(a) {
    const p = a.preview || {};
    const merchants = p.merchants || [];
    const txs = p.transactions || [];
    const pairs = p.pairs || [];
    const st = a.status || 'pending';

    return `
      <div class="action-card ${st}" data-action-card="${a.action_id}">
        <div class="action-title">${esc(a.title)}</div>
        <div class="action-sub">${esc(a.summary)}</div>
        ${merchants.length ? `
          <div class="action-list">
            ${merchants.map((m) => `
              <div class="action-row">
                <div style="min-width:0;flex:1">
                  <div><strong>${esc(m.counterparty)}</strong> <span class="muted">${esc(m.merchant_key)}</span></div>
                  <div class="muted">${m.tx_count}× · ${fmtEUR(m.total_eur)} · ${esc(m.from_category)} → <strong class="pos">${esc(m.to_category)}</strong></div>
                </div>
                <span class="tag-pill ${m.will_change ? 'shift' : ''}">${m.will_change ? 'change' : 'same'}</span>
              </div>`).join('')}
          </div>` : ''}
        ${txs.length ? `
          <div class="action-list">
            ${txs.map((t) => `
              <div class="action-row">
                <div style="min-width:0;flex:1">
                  <div><strong>${esc(t.counterparty)}</strong> <span class="muted">${t.date} · ${fmtEUR(t.amount)}</span></div>
                  ${t.from_category ? `<div class="muted">${esc(t.from_category)} → <strong class="pos">${esc(t.to_category)}</strong></div>` : ''}
                </div>
                ${t.from_month ? `<span class="tag-pill shift">${esc(t.from_month)} → ${esc(t.to_month)}</span>` : `<span class="tag-pill ${t.will_change ? 'shift' : ''}">${t.will_change ? 'change' : 'same'}</span>`}
              </div>`).join('')}
          </div>` : ''}
        ${pairs.length ? `
          <div class="action-list">
            ${pairs.map((pr) => `
              <div class="action-row" style="align-items:flex-start">
                <div style="min-width:0;flex:1">
                  <div><strong>${esc(pr.expense_counterparty)}</strong> <span class="muted">${pr.expense_date}</span></div>
                  ${(pr.deposits || []).map((d) => `<div class="muted pos">← ${esc(d.counterparty)} (${d.date}) +${fmtEUR(d.amount)}</div>`).join('')}
                  <div class="muted">Net <strong style="color:var(--text)">${fmtEUR(pr.net_amount)}</strong>${pr.note ? ` · ${esc(pr.note)}` : ''}</div>
                </div>
                <strong class="num neg">-${fmtEUR(pr.expense_amount)}</strong>
              </div>`).join('')}
          </div>` : ''}
        ${a.action_type === 'create_category' && p.name ? `
          <div style="display:flex;align-items:center;gap:8px;margin-bottom:10px">
            <span class="dot" style="background:${p.color || '#B67300'};width:12px;height:12px"></span>
            <strong>${esc(p.name)}</strong>
            ${p.default_fixed ? '<span class="tag-pill fixed">Fixed</span>' : ''}
          </div>` : ''}
        ${a.action_type === 'action_plan' && (p.steps || []).length ? `
          <div class="action-list">
            ${p.steps.map((step, i) => `
              <div class="action-row">
                <span>${i + 1}. ${esc(step)}</span>
                <span class="tag-pill shift">step</span>
              </div>`).join('')}
          </div>` : ''}
        <div class="action-footer">
          ${st === 'pending' ? `
            <div class="review-actions-2">
              <button type="button" class="btn btn-sm btn-no" data-action-cancel="${a.action_id}">Cancel</button>
              <button type="button" class="btn btn-sm btn-yes" data-action-apply="${a.action_id}">Apply</button>
            </div>` : `<span class="tag-pill ${st === 'applied' ? 'reimb' : ''}">${st.toUpperCase()}</span>`}
        </div>
      </div>`;
  }

  function bindActionCardHandlers(root) {
    $$('[data-action-apply]', root).forEach((b) => {
      if (b.dataset.bound) return;
      b.dataset.bound = '1';
      b.onclick = async () => {
        const aid = Number(b.dataset.actionApply);
        b.disabled = true;
        b.textContent = 'Applying…';
        try {
          const res = await api(`/api/ai/actions/${aid}/apply`, { method: 'POST' });
          toast(`Updated ${res.updated_transactions || 0} transactions`);
          state.overview = null;
          state.categories = [];
          state.chat.forEach((m) => (m.actions || []).forEach((a) => { if (a.action_id === aid) a.status = 'applied'; }));
          // Update ONLY this card in-place so streaming messages & scroll are NEVER disturbed!
          const card = $(`[data-action-card="${aid}"]`);
          if (card) {
            card.classList.remove('pending');
            card.classList.add('applied');
            const foot = $('.action-footer', card);
            if (foot) foot.innerHTML = '<span class="tag-pill reimb">APPLIED</span>';
          }
        } catch (e) {
          toast(e.message);
          b.disabled = false;
          b.textContent = 'Apply';
        }
      };
    });
    $$('[data-action-cancel]', root).forEach((b) => {
      if (b.dataset.bound) return;
      b.dataset.bound = '1';
      b.onclick = async () => {
        const aid = Number(b.dataset.actionCancel);
        b.disabled = true;
        try {
          await api(`/api/ai/actions/${aid}/cancel`, { method: 'POST' });
          state.chat.forEach((m) => (m.actions || []).forEach((a) => { if (a.action_id === aid) a.status = 'cancelled'; }));
          const card = $(`[data-action-card="${aid}"]`);
          if (card) {
            card.classList.remove('pending');
            card.classList.add('cancelled');
            const foot = $('.action-footer', card);
            if (foot) foot.innerHTML = '<span class="tag-pill">CANCELLED</span>';
          }
        } catch (e) { toast(e.message); b.disabled = false; }
      };
    });
  }

  function renderAI() {
    updateChrome();
    const el = $('#view-ai');
    const prevLog = $('#chat-log', el);
    const prevScrollTop = prevLog ? prevLog.scrollTop : null;
    const prevInput = $('#chat-input', el);
    const prevDraft = prevInput ? prevInput.value : '';

    if (state.aiSubtab === 'reports') {
      el.innerHTML = `
        <div class="ai-header">
          <div class="segmented">
            <button class="seg-btn" data-ais="chat">Chat</button>
            <button class="seg-btn active" data-ais="reports">Reports (${state.reports.length})</button>
          </div>
          <button class="btn btn-sm" id="btn-chats">Chats</button>
        </div>

        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px">
          <button class="btn btn-sm btn-primary" data-gen="monthly" ${state.reportBusy ? 'disabled' : ''}>+ Monthly</button>
          <button class="btn btn-sm" data-gen="weekly" ${state.reportBusy ? 'disabled' : ''}>+ Weekly</button>
          <button class="btn btn-sm" data-gen="trend" ${state.reportBusy ? 'disabled' : ''}>+ 6M Trend</button>
        </div>
        ${state.reportBusy ? '<div class="muted" style="margin-bottom:10px;color:var(--accent-hi)">Generating report…</div>' : ''}
        ${state.reports.length ? state.reports.map((r, idx) => `
          <details class="report-item" ${idx === 0 ? 'open' : ''}>
            <summary style="cursor:pointer;list-style:none">
              <div style="display:flex;justify-content:space-between;gap:8px;align-items:center">
                <strong style="font-size:14.5px">${esc(r.title)}</strong>
                <span class="tag-pill">${esc(r.report_type)}</span>
              </div>
              <div class="muted" style="margin-top:3px">${esc(r.created_at.slice(0, 10))}</div>
            </summary>
            <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border)">
              ${renderMd(r.body_md)}
            </div>
          </details>`).join('') : '<div class="muted" style="padding:24px;text-align:center">No reports yet.</div>'}
      `;
      bindAIEvents(el);
      return;
    }

    // ChatGPT-style Full-Height Chat Layout
    el.innerHTML = `
      <div class="ai-shell">
        <div class="ai-header">
          <div class="segmented">
            <button class="seg-btn active" data-ais="chat">Chat</button>
            <button class="seg-btn" data-ais="reports">Reports (${state.reports.length})</button>
          </div>
          <div style="display:flex;gap:6px">
            <button class="btn btn-sm" id="btn-chats">Chats</button>
            <button class="btn btn-sm" id="btn-new-chat">+</button>
          </div>
        </div>

        <div class="ai-scroll" id="chat-log">
          ${state.chat.length ? state.chat.map((m, idx) => `
            <div class="msg ${m.role}" data-msg-idx="${idx}">
              <div class="msg-body">${m.role === 'assistant' ? renderMd(m.content) : esc(m.content).replace(/\n/g, '<br>')}</div>
              <div class="msg-actions">${(m.actions || []).map(renderActionCard).join('')}</div>
              ${state.aiBusy && idx === state.chat.length - 1 && m.role === 'assistant' ? renderThinkingHtml() : ''}
            </div>`).join('') : '<div style="margin:auto;text-align:center;color:var(--text-3);font-size:15px;font-weight:600">Ask anything about your finances</div>'}
        </div>

        <div class="ai-dock">
          <div class="ai-prompts-row">
            ${state.prompts.map((p) => `<button type="button" class="prompt-chip" data-prompt="${esc(p.prompt)}">${esc(p.label)}</button>`).join('')}
          </div>
          <div class="composer-pill">
            <textarea class="composer-input" id="chat-input" rows="1" placeholder="Message…"
              autocomplete="off" autocorrect="on" autocapitalize="sentences" enterkeyhint="enter"
              name="cash_chat_prompt" data-1p-ignore="true" data-lpignore="true" data-bwignore="true"
              ${state.aiBusy ? 'disabled' : ''}>${esc(prevDraft)}</textarea>
            <button type="button" class="composer-send" id="chat-send" aria-label="Send" ${state.aiBusy ? 'disabled' : ''}>
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M12 19V5"/><path d="m5 12 7-7 7 7"/></svg>
            </button>
          </div>
        </div>
      </div>
    `;

    bindAIEvents(el);
    const log = $('#chat-log', el);
    if (log) {
      if (state.chatStickToBottom) log.scrollTop = log.scrollHeight;
      else if (prevScrollTop != null) log.scrollTop = prevScrollTop;
    }
  }

  function bindAIEvents(el) {
    $$('[data-ais]', el).forEach((b) =>
      b.addEventListener('click', () => { state.aiSubtab = b.dataset.ais; renderAI(); })
    );
    $('#btn-chats', el)?.addEventListener('click', openChatsSheet);
    $('#btn-new-chat', el)?.addEventListener('click', () => {
      detachActiveAIStream();
      state.chatSessionId = 's_' + Date.now();
      state.chat = [];
      state.chatStickToBottom = true;
      renderAI();
    });
    $$('.prompt-chip', el).forEach((b) =>
      b.addEventListener('click', () => {
        if (!state.aiBusy) sendQuestionStream(b.dataset.prompt);
      })
    );

    const log = $('#chat-log', el);
    if (log) {
      log.addEventListener('scroll', () => {
        state.chatStickToBottom = (log.scrollHeight - log.scrollTop - log.clientHeight) < 70;
      }, { passive: true });
    }

    const input = $('#chat-input', el);
    const sendBtn = $('#chat-send', el);
    const autoGrow = () => {
      if (!input) return;
      input.style.height = '36px';
      const sh = input.scrollHeight;
      if (input.value && sh > 38) {
        input.style.height = Math.min(120, sh) + 'px';
        input.style.overflowY = sh > 120 ? 'auto' : 'hidden';
      } else {
        input.style.height = '36px';
        input.style.overflowY = 'hidden';
      }
    };
    const triggerSend = () => {
      if (!input || state.aiBusy) return;
      const q = input.value.trim();
      if (!q) return;
      input.value = '';
      autoGrow();
      sendQuestionStream(q);
    };
    if (input) {
      autoGrow();
      input.addEventListener('input', autoGrow);
      // Enter creates a newline naturally; Ctrl+Enter / Cmd+Enter sends on desktop
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
          e.preventDefault();
          triggerSend();
        }
      });
    }
    sendBtn?.addEventListener('click', triggerSend);

    $$('[data-gen]', el).forEach((b) =>
      b.addEventListener('click', async () => {
        state.reportBusy = true;
        renderAI();
        try {
          const rep = await api('/api/reports/generate', { method: 'POST', body: JSON.stringify({ report_type: b.dataset.gen }) });
          state.reports.unshift(rep);
          toast('Report ready');
        } catch (e) { toast(e.message); }
        finally { state.reportBusy = false; renderAI(); }
      })
    );

    bindActionCardHandlers(el);
  }

  async function consumeAISseStream(resp, sessionId, botMsg, botIdx, onJobId) {
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let gotTerminal = false;

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (state.chatSessionId !== sessionId) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split('\n\n');
      buf = parts.pop() || '';

      for (const chunk of parts) {
        const line = chunk.trim();
        if (!line.startsWith('data: ')) continue;
        let ev;
        try { ev = JSON.parse(line.slice(6)); } catch { continue; }
        if (state.chatSessionId !== sessionId) return false;

        if (ev.type === 'job' && ev.job_id) {
          if (onJobId) onJobId(ev.job_id);
        } else if (ev.type === 'status') {
          const txt = ev.text || 'Working';
          if (!state.aiSteps.length || state.aiSteps[state.aiSteps.length - 1] !== txt) {
            state.aiSteps.push(txt);
          }
          state.aiStatusText = txt;
          updateThinkingLive();
          scrollChatIfStuck();
        } else if (ev.type === 'heartbeat') {
          state.aiElapsed = ev.elapsed || state.aiElapsed;
          if (ev.text) state.aiStatusText = ev.text;
          updateThinkingLive();
        } else if (ev.type === 'reset_text') {
          botMsg.content = '';
          const msgBody = $(`[data-msg-idx="${botIdx}"] .msg-body`);
          if (msgBody) msgBody.innerHTML = '';
        } else if (ev.type === 'token') {
          botMsg.content += ev.text || '';
          const msgBody = $(`[data-msg-idx="${botIdx}"] .msg-body`);
          if (msgBody) msgBody.innerHTML = renderMd(botMsg.content);
          scrollChatIfStuck();
        } else if (ev.type === 'action' && ev.action) {
          if (!botMsg.actions.some((a) => a.action_id === ev.action.action_id)) {
            botMsg.actions.push(ev.action);
            // Append card directly in-place (NEVER re-render the whole view mid-stream!)
            const actWrap = $(`[data-msg-idx="${botIdx}"] .msg-actions`);
            if (actWrap) {
              actWrap.insertAdjacentHTML('beforeend', renderActionCard(ev.action));
              bindActionCardHandlers(actWrap);
              scrollChatIfStuck();
            }
          }
        } else if (ev.type === 'done') {
          gotTerminal = true;
        } else if (ev.type === 'error') {
          gotTerminal = true;
          botMsg.content = ev.error || 'Request failed';
          const msgBody = $(`[data-msg-idx="${botIdx}"] .msg-body`);
          if (msgBody) msgBody.innerHTML = renderMd(botMsg.content);
        }
      }
    }
    return gotTerminal;
  }

  async function attachToAIJob(job) {
    if (state.aiBusy) return;
    const sid = job.session_id || state.chatSessionId;
    const ctrl = new AbortController();
    state.aiAbort = ctrl;
    state.aiBusy = true;
    state.aiSteps = (job.steps && job.steps.length) ? [...job.steps] : [job.status_text || 'Working'];
    state.aiStatusText = job.status_text || 'Working';
    state.aiElapsed = job.elapsed || 0;
    const botMsg = { role: 'assistant', content: '', tools_used: [], actions: [] };
    state.chat.push(botMsg);
    const botIdx = state.chat.length - 1;
    renderAI();

    try {
      const resp = await fetch(`/api/ai/job/${encodeURIComponent(job.job_id)}/stream`, { signal: ctrl.signal });
      if (resp.ok && resp.body) {
        await consumeAISseStream(resp, sid, botMsg, botIdx, null);
      }
    } catch (e) {
      if (e.name === 'AbortError') return;
    } finally {
      if (state.chatSessionId === sid && state.aiAbort === ctrl) {
        state.aiAbort = null;
        state.aiBusy = false;
        state.aiSteps = [];
        state.aiElapsed = 0;
        try {
          const hist = await api(`/api/ai/history?session_id=${encodeURIComponent(sid)}`);
          if (state.chatSessionId === sid && hist?.messages) state.chat = hist.messages;
        } catch {}
        renderAI();
      }
    }
  }

  async function sendQuestionStream(q) {
    if (state.aiBusy) return;
    if (state.chat.length === 0 && state.chatSessionId === 'default') {
      state.chatSessionId = 's_' + Date.now();
    }
    const sid = state.chatSessionId;
    const ctrl = new AbortController();
    state.aiAbort = ctrl;
    state.aiBusy = true;
    state.aiSteps = ['Sending request'];
    state.aiStatusText = 'Sending request';
    state.aiElapsed = 0;
    state.chatStickToBottom = true;
    state.chat.push({ role: 'user', content: q, tools_used: [], actions: [] });
    const botMsg = { role: 'assistant', content: '', tools_used: [], actions: [] };
    state.chat.push(botMsg);
    const botIdx = state.chat.length - 1;
    renderAI();

    let activeJobId = null;
    try {
      const resp = await fetch('/api/ai/ask/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: q, session_id: sid }),
        signal: ctrl.signal,
      });
      if (!resp.ok || !resp.body) throw new Error(`HTTP ${resp.status}`);
      const finished = await consumeAISseStream(resp, sid, botMsg, botIdx, (jid) => {
        activeJobId = jid;
        trackAIJob(jid, sid, q);
      });
      if (!finished && activeJobId && state.chatSessionId === sid && !ctrl.signal.aborted) {
        botMsg.content = '';
        const r2 = await fetch(`/api/ai/job/${encodeURIComponent(activeJobId)}/stream`, { signal: ctrl.signal });
        if (r2.ok && r2.body) await consumeAISseStream(r2, sid, botMsg, botIdx, null);
      }
    } catch (e) {
      if (e.name === 'AbortError') return;
      if (activeJobId && state.chatSessionId === sid) {
        try {
          state.aiStatusText = 'Reconnecting';
          updateThinkingLive();
          botMsg.content = '';
          const r2 = await fetch(`/api/ai/job/${encodeURIComponent(activeJobId)}/stream`, { signal: ctrl.signal });
          if (r2.ok && r2.body) await consumeAISseStream(r2, sid, botMsg, botIdx, null);
        } catch {}
      } else if (state.chatSessionId === sid) {
        botMsg.content = botMsg.content || `Error: ${e.message}`;
      }
    } finally {
      if (state.chatSessionId === sid && state.aiAbort === ctrl) {
        state.aiAbort = null;
        state.aiBusy = false;
        state.aiSteps = [];
        state.aiElapsed = 0;
        if (activeJobId && state.watchedJobs[activeJobId]) {
          delete state.watchedJobs[activeJobId];
          saveWatchedJobs();
          notifyAIReplyReady(sid, botMsg.content);
        }
        // Refresh from DB cleanly so Applied action card statuses & saved message match 100%
        try {
          const hist = await api(`/api/ai/history?session_id=${encodeURIComponent(sid)}`);
          if (state.chatSessionId === sid && hist?.messages?.length) state.chat = hist.messages;
        } catch {}
        renderAI();
      }
    }
  }

  function syncPrivacyButton() {
    const btn = $('#btn-privacy');
    if (!btn) return;
    const on = !!state.hideAmounts;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', on ? 'true' : 'false');
    btn.setAttribute('aria-label', on ? 'Show amounts' : 'Hide amounts');
    btn.title = on ? 'Show amounts' : 'Hide amounts';
    btn.innerHTML = on
      ? '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9.88 9.88a3 3 0 1 0 4.24 4.24"/><path d="M10.73 5.08A10.43 10.43 0 0 1 12 5c7 0 10 7 10 7a13.16 13.16 0 0 1-1.67 2.68"/><path d="M6.61 6.61A13.526 13.526 0 0 0 2 12s3 7 10 7a9.74 9.74 0 0 0 5.39-1.61"/><line x1="2" x2="22" y1="2" y2="22"/></svg>'
      : '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7Z"/><circle cx="12" cy="12" r="3"/></svg>';
  }

  // ---------- Init ----------
  function init() {
    initSheetSwipe();
    syncPrivacyButton();
    $$('[data-tab]').forEach((b) => b.addEventListener('click', () => switchTab(b.dataset.tab)));
    $('#btn-back').addEventListener('click', goBack);
    $('#brand-wordmark').addEventListener('click', () => switchTab('home'));
    $('#btn-privacy')?.addEventListener('click', () => {
      state.hideAmounts = !state.hideAmounts;
      localStorage.setItem('twocents_hide_amounts', state.hideAmounts ? '1' : '0');
      syncPrivacyButton();
      loadTab(state.tab, true);
    });
    $('#btn-settings').addEventListener('click', openSettingsSheet);
    $('#sheet-backdrop').addEventListener('click', (e) => {
      if (e.target.id === 'sheet-backdrop') closeSheet();
    });
    $('#cat-picker-backdrop').addEventListener('click', (e) => {
      if (e.target.id === 'cat-picker-backdrop') closeCategoryPicker();
    });

    // Auto-refresh Ask AI whenever you return from another app or unlock your phone
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && state.tab === 'ai') syncActiveAIChat();
    });
    window.addEventListener('pageshow', () => {
      if (state.tab === 'ai') syncActiveAIChat();
    });

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').then((reg) => { state.swReg = reg; }).catch(() => {});
      navigator.serviceWorker.addEventListener('message', (e) => {
        if (e.data && e.data.type === 'OPEN_CHAT') {
          openChatSession(e.data.sessionId || '');
        }
      });
    }

    // Load Paperless public URL & resume any previously watched AI jobs for notifications
    api('/api/health').then((h) => { state.paperlessUrl = h.paperless_public_url || ''; }).catch(() => {});
    try {
      const saved = JSON.parse(localStorage.getItem('cash_watched_jobs') || '{}');
      if (saved && typeof saved === 'object' && Object.keys(saved).length) {
        state.watchedJobs = saved;
        ensureJobWatcherRunning();
      }
    } catch {}

    // Support deep-link from PWA notifications: /?tab=ai&session=<id>
    const params = new URLSearchParams(window.location.search);
    const deepTab = params.get('tab');
    const deepSess = params.get('session');
    if (deepTab === 'ai') {
      if (deepSess) state.chatSessionId = deepSess;
      history.replaceState({}, '', '/');
      switchTab('ai', false);
    } else {
      updateChrome();
      loadHome(false);
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
