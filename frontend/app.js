/* AI Info Hub — Serene Daylight Minimalist Mobile + Desktop App */
(() => {
  'use strict';

  const STORE = {
    bookmarks: 'aihub_v2_bookmarks',
    extracts: 'aihub_v2_extracts',
    localTopics: 'aihub_v2_local_topics',
    cloudSync: 'aihub_cloud_sync',
  };

  const DEFAULT_TOPICS = [
    { id: 'kw_ai', short: 'AI', name: 'AI 精选', type: 'builtin_ai', sort: 'heat', query: 'AI LLM Agent' },
    { id: 'kw_github_rising', short: '星榜', name: 'GitHub 飙星', type: 'builtin_github_rising', sort: 'stars', query: 'github rising' },
    { id: 'kw_aigc_video', short: '视频', name: 'AIGC 视频', type: 'builtin_aigc_video', sort: 'heat', query: 'AI video' },
    { id: 'kw_free_quota', short: '额度', name: '免费额度', type: 'builtin_free_quota', sort: 'heat', query: 'free tier' },
  ];

  const state = {
    mode: 'static', // 'local' | 'static'
    payload: { items: [], feeds: [], keyword_topics: [], stats: {}, generated_at: '' },
    activeMode: 'topic', // 'topic' | 'fav' | 'extract'
    topicId: 'kw_ai',
    githubSort: 'stars', // 'stars' (总升星数) | 'velocity' (日均增速)
    search: '',
    expandedIds: new Set(),
    selectedDesktopId: null,
    bookmarks: new Set(readJson(STORE.bookmarks, [])),
    extracts: new Set(readJson(STORE.extracts, [])),
    localTopics: readJson(STORE.localTopics, []),
    deferredPrompt: null,
  };

  function readJson(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch {
      return fallback;
    }
  }

  function writeJson(key, val) {
    try {
      localStorage.setItem(key, JSON.stringify(val));
    } catch {
      // ignore storage quota errors
    }
  }

  function esc(s) {
    return String(s || '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[c]));
  }

  function fmtNum(n) {
    const v = Number(n || 0);
    if (v >= 1000) return (v / 1000).toFixed(1) + 'k';
    return String(v);
  }

  function isDesktop() {
    return window.matchMedia('(min-width: 980px)').matches;
  }

  function toast(msg) {
    const el = document.getElementById('toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.remove('show'), 2200);
  }

  // Persist bookmarks & extract queue (and sync to local backend extract_queue.json when local)
  function persistUserLists() {
    const bArr = Array.from(state.bookmarks);
    const eArr = Array.from(state.extracts);
    writeJson(STORE.bookmarks, bArr);
    writeJson(STORE.extracts, eArr);
    if (state.mode === 'local') {
      fetch('/api/state', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ bookmarks: bArr, extract_ids: eArr }),
      }).catch(() => {});
    }
  }

  function getTopics() {
    const cloud = (state.payload.keyword_topics || []).length
      ? state.payload.keyword_topics
      : DEFAULT_TOPICS;
    const normalized = cloud.map((t) => ({
      ...t,
      short: t.short || (t.name || '主题').slice(0, 2),
    }));
    const seen = new Set(normalized.map((t) => t.id));
    for (const lt of state.localTopics) {
      if (!seen.has(lt.id)) {
        normalized.push({ ...lt, short: lt.short || (lt.name || '主题').slice(0, 2) });
      }
    }
    return normalized;
  }

  function matchesTopic(item, topic) {
    if (!topic) return true;
    const t = topic.type || 'custom';
    if (t === 'builtin_ai') {
      return item.category !== 'github_rising' && item.feed_id !== 'github_aigc_video';
    }
    if (t === 'builtin_github_rising') {
      return item.category === 'github_rising' || (item.tags || []).includes('github_rising');
    }
    if (t === 'builtin_aigc_video') {
      return item.category === 'aigc_video' || (item.tags || []).includes('aigc_video');
    }
    if (t === 'builtin_free_quota') {
      return item.category === 'free_quota' || (item.tags || []).includes('free_quota');
    }
    if ((item.topic_ids || []).includes(topic.id)) return true;
    const hay = `${item.title_zh} ${item.title} ${item.summary_zh} ${item.summary} ${(item.matched_keywords || []).join(' ')}`.toLowerCase();
    const terms = String(topic.query || '')
      .split(/[,，|/\s]+/)
      .map((x) => x.trim().toLowerCase())
      .filter((x) => x.length >= 2);
    return terms.some((w) => hay.includes(w));
  }

  function getVisibleArticles() {
    const all = state.payload.items || [];
    const topics = getTopics();
    const curTopic = topics.find((x) => x.id === state.topicId) || topics[0];
    const q = state.search.trim().toLowerCase();

    let list = all.filter((it) => {
      if (state.activeMode === 'fav') return state.bookmarks.has(it.id);
      if (state.activeMode === 'extract') return state.extracts.has(it.id);
      return matchesTopic(it, curTopic);
    });

    if (q) {
      list = list.filter((it) =>
        `${it.title_zh} ${it.title} ${it.summary_zh} ${it.summary} ${it.feed_name}`.toLowerCase().includes(q)
      );
    }

    // Sorting rules: GitHub Rising sorts strictly by stars (or star velocity); others sort by composite heat_score
    const isGitHubView = state.activeMode === 'topic' && curTopic && curTopic.type === 'builtin_github_rising';
    list = [...list].sort((a, b) => {
      if (isGitHubView) {
        const am = a.meta || {};
        const bm = b.meta || {};
        if (state.githubSort === 'velocity') {
          return (bm.stars_per_day || 0) - (am.stars_per_day || 0) || (bm.stars || 0) - (am.stars || 0);
        }
        return (bm.stars || 0) - (am.stars || 0) || (bm.stars_per_day || 0) - (am.stars_per_day || 0);
      }
      return (b.heat_score || 0) - (a.heat_score || 0) || (b.published_ts || 0) - (a.published_ts || 0);
    });

    return { list, curTopic, isGitHubView };
  }

  // ---- Rendering ----
  function renderOrbs() {
    const topics = getTopics();
    const wrap = document.getElementById('orbList');
    wrap.innerHTML = topics.map((t) => {
      const active = state.activeMode === 'topic' && state.topicId === t.id;
      return `
        <button
          class="orb-btn${active ? ' active' : ''}"
          type="button"
          role="tab"
          aria-selected="${active}"
          data-topic="${esc(t.id)}"
          title="${esc(t.name)}"
        >${esc(t.short)}</button>
      `;
    }).join('');

    wrap.querySelectorAll('[data-topic]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.activeMode = 'topic';
        state.topicId = btn.dataset.topic;
        renderAll();
        document.getElementById('articleList').scrollTop = 0;
      });
    });
  }

  function renderDock() {
    document.getElementById('favCount').textContent = String(state.bookmarks.size);
    document.getElementById('extractCount').textContent = String(state.extracts.size);
    document.getElementById('dockFavBtn').classList.toggle('active', state.activeMode === 'fav');
    document.getElementById('dockExtractBtn').classList.toggle('active', state.activeMode === 'extract');
  }

  function renderHeader(curTopic, isGitHubView) {
    const h = document.getElementById('channelHeading');
    const sortEl = document.getElementById('sortLabel');
    const queueBar = document.getElementById('extractQueueBar');

    queueBar.classList.toggle('hidden', state.activeMode !== 'extract');

    if (state.activeMode === 'fav') {
      h.textContent = '收藏';
      sortEl.textContent = `共 ${state.bookmarks.size} 篇`;
    } else if (state.activeMode === 'extract') {
      h.textContent = '待提取文章';
      sortEl.textContent = `已选 ${state.extracts.size} 篇`;
    } else {
      h.textContent = curTopic ? curTopic.name : 'AI 精选';
      if (isGitHubView) {
        sortEl.textContent = state.githubSort === 'stars' ? '按升星数 ↕' : '按日增星速 ↕';
      } else {
        sortEl.textContent = '按热度排序';
      }
    }
  }

  function metricText(it, isGitHubView) {
    const m = it.meta || {};
    if (isGitHubView || m.stars) {
      const spd = m.stars_per_day ? ` · +${fmtNum(m.stars_per_day)}/天` : '';
      return `★ ${fmtNum(m.stars)}${spd}`;
    }
    return `热度 ${it.heat_score || 75}`;
  }

  function renderFeed() {
    const { list, curTopic, isGitHubView } = getVisibleArticles();
    renderHeader(curTopic, isGitHubView);
    const container = document.getElementById('articleList');

    if (!list.length) {
      const msg = state.activeMode === 'fav'
        ? '暂无收藏文章，点击任意卡片右下角「收藏」即可保存。'
        : state.activeMode === 'extract'
          ? '暂无待提取文章，点击任意卡片右下角「提取」加入后续写作素材池。'
          : '当前板块下暂无匹配内容。';
      container.innerHTML = `<div class="empty-box">${msg}</div>`;
      return;
    }

    container.innerHTML = list.map((it) => {
      const isExp = state.expandedIds.has(it.id);
      const isFav = state.bookmarks.has(it.id);
      const isExt = state.extracts.has(it.id);
      const isDeskSel = isDesktop() && state.selectedDesktopId === it.id;
      const shortTime = (it.published || '').slice(5, 16);
      const showOrig = it.title && it.title_zh && it.title !== it.title_zh;

      return `
        <article class="article-card${isDeskSel ? ' selected-desktop' : ''}" data-card="${esc(it.id)}">
          <div class="card-meta-row">
            <span class="card-source-time">${esc(it.feed_name)} · ${esc(shortTime)}</span>
            <span class="card-metric">${esc(metricText(it, isGitHubView))}</span>
          </div>
          <h2 class="card-title" data-select="${esc(it.id)}">${esc(it.title_zh || it.title)}</h2>
          ${isExp ? `
            <div class="card-fulltext">
              ${showOrig ? `<p class="orig-title-note">原标题：${esc(it.title)}</p>` : ''}
              ${it.content_html_zh || `<p>${esc(it.summary_zh || it.summary)}</p>`}
            </div>
          ` : `<p class="card-summary">${esc(it.summary_zh || it.summary)}</p>`}
          <div class="card-footer">
            <button class="expand-link" type="button" data-expand="${esc(it.id)}">${isExp ? '收起全文' : '展开全文'}</button>
            <div class="card-actions-right">
              <button class="card-act-btn${isFav ? ' active' : ''}" type="button" data-fav="${esc(it.id)}" aria-pressed="${isFav}">
                <svg viewBox="0 0 24 24" fill="${isFav ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m19 21-7-4-7 4V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2z"/></svg>
                <span>收藏</span>
              </button>
              <button class="card-act-btn${isExt ? ' active' : ''}" type="button" data-extract="${esc(it.id)}" aria-pressed="${isExt}">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="9" y1="13" x2="15" y2="13"/></svg>
                <span>提取</span>
              </button>
              <a class="card-act-btn" href="${esc(it.source_url)}" target="_blank" rel="noopener noreferrer">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
                <span>原网页</span>
              </a>
            </div>
          </div>
        </article>
      `;
    }).join('');

    // Wire card interactions
    container.querySelectorAll('[data-select]').forEach((el) => {
      el.addEventListener('click', () => {
        const id = el.dataset.select;
        if (isDesktop()) {
          state.selectedDesktopId = id;
          renderDesktopReader();
          container.querySelectorAll('.article-card').forEach((c) => {
            c.classList.toggle('selected-desktop', c.dataset.card === id);
          });
        } else {
          toggleExpand(id);
        }
      });
    });

    container.querySelectorAll('[data-expand]').forEach((btn) => {
      btn.addEventListener('click', () => toggleExpand(btn.dataset.expand));
    });

    container.querySelectorAll('[data-fav]').forEach((btn) => {
      btn.addEventListener('click', () => toggleBookmark(btn.dataset.fav));
    });

    container.querySelectorAll('[data-extract]').forEach((btn) => {
      btn.addEventListener('click', () => toggleExtract(btn.dataset.extract));
    });

    // On desktop, auto-select first visible article if current selection isn't set
    if (isDesktop() && (!state.selectedDesktopId || !list.some((x) => x.id === state.selectedDesktopId))) {
      state.selectedDesktopId = list[0].id;
      renderDesktopReader();
      const firstCard = container.querySelector(`[data-card="${CSS.escape(list[0].id)}"]`);
      if (firstCard) firstCard.classList.add('selected-desktop');
    }
  }

  function renderDesktopReader() {
    if (!isDesktop()) return;
    const item = (state.payload.items || []).find((x) => x.id === state.selectedDesktopId);
    const canvas = document.getElementById('readerCanvas');
    const hint = document.getElementById('readerMetaHint');
    const actions = document.getElementById('readerBarActions');

    if (!item) {
      hint.textContent = '选择左侧文章阅读完整中文内容';
      actions.classList.add('hidden');
      canvas.innerHTML = '<div class="reader-placeholder"><p>选择左侧文章即可在此浏览完整中文正文，或在卡片内直接点击「展开全文」。</p></div>';
      return;
    }

    const isFav = state.bookmarks.has(item.id);
    const isExt = state.extracts.has(item.id);
    const m = item.meta || {};
    const showOrig = item.title && item.title_zh && item.title !== item.title_zh;

    hint.textContent = `${item.feed_name} · ${item.published}`;
    actions.classList.remove('hidden');

    const favBtn = document.getElementById('readerFavBtn');
    const extBtn = document.getElementById('readerExtractBtn');
    const origLink = document.getElementById('readerOriginLink');
    favBtn.classList.toggle('active', isFav);
    extBtn.classList.toggle('active', isExt);
    origLink.href = item.source_url || '#';

    const metaParts = [`<span>来源：${esc(item.feed_name)}</span>`, `<span>时间：${esc(item.published)}</span>`];
    if (m.stars) metaParts.push(`<span>升星：★ ${fmtNum(m.stars)}${m.stars_per_day ? `（+${fmtNum(m.stars_per_day)}/天）` : ''}</span>`);
    else metaParts.push(`<span>综合热度：${item.heat_score || 75}</span>`);
    if (m.language) metaParts.push(`<span>语言：${esc(m.language)}</span>`);
    if (m.points) metaParts.push(`<span>社区互动：${m.points} 赞 · ${m.comments || 0} 评</span>`);

    canvas.innerHTML = `
      <div class="reader-inner">
        <h2 class="reader-title">${esc(item.title_zh || item.title)}</h2>
        ${showOrig ? `<p class="reader-orig">${esc(item.title)}</p>` : ''}
        <div class="reader-meta-strip">${metaParts.join('')}</div>
        <div class="reader-body">${item.content_html_zh || `<p>${esc(item.summary_zh || item.summary)}</p>`}</div>
      </div>
    `;
    canvas.scrollTop = 0;
  }

  function renderAll() {
    renderOrbs();
    renderDock();
    renderFeed();
    renderDesktopReader();
  }

  // ---- Actions ----
  function toggleExpand(id) {
    if (state.expandedIds.has(id)) state.expandedIds.delete(id);
    else state.expandedIds.add(id);
    renderFeed();
  }

  function toggleBookmark(id) {
    if (state.bookmarks.has(id)) {
      state.bookmarks.delete(id);
      toast('已取消收藏');
    } else {
      state.bookmarks.add(id);
      toast('已加入收藏');
    }
    persistUserLists();
    renderDock();
    renderFeed();
    renderDesktopReader();
  }

  function toggleExtract(id) {
    if (state.extracts.has(id)) {
      state.extracts.delete(id);
      toast('已移出待提取列表');
    } else {
      state.extracts.add(id);
      toast('已加入「待提取」列表');
    }
    persistUserLists();
    renderDock();
    renderFeed();
    renderDesktopReader();
  }

  function getQueuedItems() {
    return (state.payload.items || []).filter((it) => state.extracts.has(it.id));
  }

  async function copyQueueMarkdown() {
    const items = getQueuedItems();
    if (!items.length) {
      toast('待提取列表为空');
      return;
    }
    const md = items.map((it, i) => {
      const plainBody = (it.content_html_zh || '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
      return `## ${i + 1}. ${it.title_zh || it.title}\n- 来源：${it.feed_name}（${it.published}）\n- 原网页：${it.source_url}\n- 摘要：${it.summary_zh || it.summary}\n- 正文素材：${plainBody}\n`;
    }).join('\n---\n\n');
    try {
      await navigator.clipboard.writeText(md);
      toast(`已复制 ${items.length} 篇待提取素材（Markdown）`);
    } catch {
      toast('复制失败，请使用「导出 JSON」');
    }
  }

  function exportQueueJson() {
    const items = getQueuedItems();
    if (!items.length) {
      toast('待提取列表为空');
      return;
    }
    const blob = new Blob([JSON.stringify({ exported_at: new Date().toISOString(), count: items.length, items }, null, 2)], {
      type: 'application/json;charset=utf-8',
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `extract-queue-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    URL.revokeObjectURL(url);
    toast(`已导出 ${items.length} 篇待提取素材 JSON`);
  }

  // ---- Modals & Topics Management ----
  function openModal(id) {
    if (id === 'addTopicModal') renderTopicManager();
    if (id === 'feedsModal') renderFeedsModal();
    document.getElementById(id).classList.remove('hidden');
  }

  function closeModal(id) {
    document.getElementById(id).classList.add('hidden');
  }

  function renderTopicManager() {
    const topics = getTopics();
    const wrap = document.getElementById('topicManageList');
    wrap.innerHTML = topics.map((t) => {
      const builtin = t.type && t.type.startsWith('builtin_');
      return `
        <div class="topic-row">
          <div class="topic-row-left">
            <span class="topic-orb-mini">${esc(t.short)}</span>
            <div style="min-width:0;">
              <div class="topic-row-name">${esc(t.name)}</div>
              <div class="topic-row-q">${esc(t.description || t.query)}</div>
            </div>
          </div>
          ${builtin
            ? '<span class="topic-builtin-tag">默认</span>'
            : `<button class="topic-del-btn" data-del-topic="${esc(t.id)}" type="button">删除</button>`
          }
        </div>
      `;
    }).join('');

    wrap.querySelectorAll('[data-del-topic]').forEach((btn) => {
      btn.addEventListener('click', () => deleteTopic(btn.dataset.delTopic));
    });

    const syncCfg = readJson(STORE.cloudSync, { repo: '', token: '' });
    document.getElementById('ghRepoInput').value = syncCfg.repo || '';
    document.getElementById('ghTokenInput').value = syncCfg.token || '';
  }

  function renderFeedsModal() {
    const feeds = state.payload.feeds || [];
    const ok = feeds.filter((f) => f.last_status === 'ok').length;
    document.getElementById('feedsSummary').textContent =
      `最近更新：${state.payload.generated_at || '-'} · 正常 ${ok} / ${feeds.length} 个云端直连采集源`;
    document.getElementById('feedsTbody').innerHTML = feeds.map((f) => `
      <tr>
        <td><a href="${esc(f.url)}" target="_blank" rel="noopener noreferrer" style="color:var(--ink-body);text-decoration:none;">${esc(f.feed_name)}</a></td>
        <td class="${f.last_status === 'ok' ? 'st-ok' : 'st-err'}">${f.last_status === 'ok' ? '正常' : '异常'}</td>
        <td>${f.item_count}</td>
      </tr>
    `).join('');
  }

  async function addTopic(short, name, query) {
    if (state.mode === 'local') {
      try {
        const res = await fetch('/api/keywords/add', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ short, name, query }),
        });
        if (res.ok) {
          const data = await res.json();
          state.payload.keyword_topics = data.custom_keywords || state.payload.keyword_topics;
          toast(`已新增「${short}」导航球，正在后台抓取`);
          renderAll();
          renderTopicManager();
          setTimeout(() => loadFeed(false), 6000);
          return;
        }
      } catch {
        // fall back to local storage
      }
    }

    const id = 'local_kw_' + Date.now().toString(36);
    state.localTopics.push({ id, short, name, query, type: 'custom', sort: 'heat', enabled: true, description: query });
    writeJson(STORE.localTopics, state.localTopics);
    state.activeMode = 'topic';
    state.topicId = id;
    renderAll();
    renderTopicManager();

    const syncCfg = readJson(STORE.cloudSync, null);
    if (syncCfg && syncCfg.repo && syncCfg.token) {
      const ok = await syncTopicsToGitHub(syncCfg, { action: 'add', id, short, name, query });
      if (ok) {
        toast(`已同步「${short}」到云端并触发抓取`);
        return;
      }
    }
    toast(`已添加「${short}」导航球`);
  }

  async function deleteTopic(id) {
    if (state.mode === 'local') {
      try {
        const res = await fetch('/api/keywords/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ id }),
        });
        if (res.ok) {
          const data = await res.json();
          state.payload.keyword_topics = data.custom_keywords || state.payload.keyword_topics;
        }
      } catch {
        // ignore
      }
    }
    state.localTopics = state.localTopics.filter((t) => t.id !== id);
    writeJson(STORE.localTopics, state.localTopics);
    if (state.topicId === id) state.topicId = 'kw_ai';

    const syncCfg = readJson(STORE.cloudSync, null);
    if (state.mode === 'static' && syncCfg && syncCfg.repo && syncCfg.token) {
      await syncTopicsToGitHub(syncCfg, { action: 'delete', id });
    }
    renderAll();
    renderTopicManager();
    toast('已移除该板块');
  }

  async function syncTopicsToGitHub(syncCfg, change) {
    try {
      const headers = {
        Authorization: `Bearer ${syncCfg.token}`,
        Accept: 'application/vnd.github+json',
        'Content-Type': 'application/json',
      };
      const fileApi = `https://api.github.com/repos/${syncCfg.repo}/contents/backend/config.json`;
      const getRes = await fetch(fileApi, { headers });
      if (!getRes.ok) return false;
      const fileObj = await getRes.json();
      const decoded = decodeURIComponent(escape(atob(fileObj.content.replace(/\n/g, ''))));
      const cfg = JSON.parse(decoded);
      cfg.custom_keywords = cfg.custom_keywords || [];
      if (change.action === 'add') {
        cfg.custom_keywords.push({
          id: change.id,
          short: change.short,
          name: change.name,
          query: change.query,
          type: 'custom',
          sort: 'heat',
          enabled: true,
          description: `关键词主动追踪：${change.query}`,
        });
      } else {
        cfg.custom_keywords = cfg.custom_keywords.filter((k) => k.id !== change.id);
      }
      const nextContent = btoa(unescape(encodeURIComponent(JSON.stringify(cfg, null, 2) + '\n')));
      const putRes = await fetch(fileApi, {
        method: 'PUT',
        headers,
        body: JSON.stringify({ message: `chore: update nav orb (${change.action})`, content: nextContent, sha: fileObj.sha }),
      });
      if (!putRes.ok) return false;
      await triggerGitHubWorkflow(syncCfg);
      return true;
    } catch {
      return false;
    }
  }

  async function triggerGitHubWorkflow(syncCfg) {
    try {
      const res = await fetch(
        `https://api.github.com/repos/${syncCfg.repo}/actions/workflows/daily-update.yml/dispatches`,
        {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${syncCfg.token}`,
            Accept: 'application/vnd.github+json',
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ ref: 'main' }),
        }
      );
      return res.ok;
    } catch {
      return false;
    }
  }

  // ---- Data Loading & PWA ----
  async function detectMode() {
    try {
      const res = await fetch('/api/mode', { cache: 'no-store' });
      if (res.ok) {
        const info = await res.json();
        if (info.mode === 'local') {
          state.mode = 'local';
          const us = info.user_state || {};
          if (Array.isArray(us.bookmarks) && us.bookmarks.length && !state.bookmarks.size) {
            us.bookmarks.forEach((x) => state.bookmarks.add(x));
          }
          if (Array.isArray(us.extract_ids) && us.extract_ids.length && !state.extracts.size) {
            us.extract_ids.forEach((x) => state.extracts.add(x));
          }
        }
      }
    } catch {
      state.mode = 'static';
    }
  }

  async function loadFeed(notify = false) {
    const btn = document.getElementById('refreshBtn');
    if (btn) btn.classList.add('spinning');
    try {
      const res = await fetch(`./data/feed.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!res.ok) throw new Error('load failed');
      state.payload = await res.json();
      renderAll();
      if (notify) toast(`已同步至 ${state.payload.generated_at}`);
    } catch {
      toast('正在加载情报数据…');
    } finally {
      if (btn) btn.classList.remove('spinning');
    }
  }

  function initPwa() {
    if ('serviceWorker' in navigator && (location.protocol === 'https:' || location.hostname === '127.0.0.1' || location.hostname === 'localhost')) {
      navigator.serviceWorker.register('./sw.js').catch(() => {});
    }
    const btn = document.getElementById('installPwaBtn');
    window.addEventListener('beforeinstallprompt', (e) => {
      e.preventDefault();
      state.deferredPrompt = e;
      if (btn) btn.classList.remove('hidden');
    });
    if (btn) {
      btn.addEventListener('click', async () => {
        if (!state.deferredPrompt) return;
        state.deferredPrompt.prompt();
        const { outcome } = await state.deferredPrompt.userChoice;
        state.deferredPrompt = null;
        if (outcome === 'accepted') {
          btn.classList.add('hidden');
          toast('已添加到桌面');
        }
      });
    }
  }

  function bindEvents() {
    // Bottom-right dock buttons
    document.getElementById('dockFavBtn').addEventListener('click', () => {
      state.activeMode = state.activeMode === 'fav' ? 'topic' : 'fav';
      renderAll();
      document.getElementById('articleList').scrollTop = 0;
    });
    document.getElementById('dockExtractBtn').addEventListener('click', () => {
      state.activeMode = state.activeMode === 'extract' ? 'topic' : 'extract';
      renderAll();
      document.getElementById('articleList').scrollTop = 0;
    });

    // Sort toggle (for GitHub channel: switch between total stars & daily velocity)
    document.getElementById('sortToggleBtn').addEventListener('click', () => {
      const topics = getTopics();
      const cur = topics.find((x) => x.id === state.topicId);
      if (state.activeMode === 'topic' && cur && cur.type === 'builtin_github_rising') {
        state.githubSort = state.githubSort === 'stars' ? 'velocity' : 'stars';
        renderFeed();
        toast(state.githubSort === 'stars' ? '已切换：按总升星数排序' : '已切换：按近期日均增速排序');
      } else {
        toast('按来源知名度、社区赞评与跨源曝光综合排序');
      }
    });

    // Search
    const drawer = document.getElementById('searchDrawer');
    const input = document.getElementById('searchInput');
    const clearBtn = document.getElementById('clearSearchBtn');
    document.getElementById('toggleSearchBtn').addEventListener('click', () => {
      drawer.classList.toggle('hidden');
      if (!drawer.classList.contains('hidden')) input.focus();
    });
    input.addEventListener('input', () => {
      state.search = input.value;
      clearBtn.classList.toggle('hidden', !state.search);
      renderFeed();
    });
    clearBtn.addEventListener('click', () => {
      input.value = '';
      state.search = '';
      clearBtn.classList.add('hidden');
      renderFeed();
      input.focus();
    });

    // Refresh
    document.getElementById('refreshBtn').addEventListener('click', async () => {
      if (state.mode === 'local') {
        document.getElementById('refreshBtn').classList.add('spinning');
        toast('正在刷新并翻译最新情报…');
        try {
          await fetch('/api/refresh', { method: 'POST' });
          await loadFeed(true);
        } catch {
          toast('刷新失败，请稍后重试');
        } finally {
          document.getElementById('refreshBtn').classList.remove('spinning');
        }
      } else {
        await loadFeed(true);
      }
    });

    // Desktop reader bar actions
    document.getElementById('readerFavBtn').addEventListener('click', () => {
      if (state.selectedDesktopId) toggleBookmark(state.selectedDesktopId);
    });
    document.getElementById('readerExtractBtn').addEventListener('click', () => {
      if (state.selectedDesktopId) toggleExtract(state.selectedDesktopId);
    });

    // Extract queue export actions
    document.getElementById('copyQueueMdBtn').addEventListener('click', copyQueueMarkdown);
    document.getElementById('exportQueueJsonBtn').addEventListener('click', exportQueueJson);

    // Modals
    document.getElementById('openAddModalBtn').addEventListener('click', () => openModal('addTopicModal'));
    document.getElementById('openFeedsBtn').addEventListener('click', () => openModal('feedsModal'));
    document.querySelectorAll('[data-close]').forEach((btn) => {
      btn.addEventListener('click', () => closeModal(btn.dataset.close));
    });
    document.querySelectorAll('.modal-mask').forEach((mask) => {
      mask.addEventListener('click', (e) => {
        if (e.target === mask) mask.classList.add('hidden');
      });
    });

    // Add topic form
    document.getElementById('addTopicForm').addEventListener('submit', async (e) => {
      e.preventDefault();
      const short = document.getElementById('orbShortInput').value.trim();
      const name = document.getElementById('orbNameInput').value.trim();
      const query = document.getElementById('orbQueryInput').value.trim();
      if (!short || !name || !query) return;
      await addTopic(short, name, query);
      document.getElementById('orbShortInput').value = '';
      document.getElementById('orbNameInput').value = '';
      document.getElementById('orbQueryInput').value = '';
      closeModal('addTopicModal');
    });

    // Cloud sync config
    document.getElementById('saveSyncBtn').addEventListener('click', () => {
      const repo = document.getElementById('ghRepoInput').value.trim();
      const token = document.getElementById('ghTokenInput').value.trim();
      writeJson(STORE.cloudSync, { repo, token });
      toast('已保存同步配置');
    });
    document.getElementById('triggerCloudBtn').addEventListener('click', async () => {
      const syncCfg = readJson(STORE.cloudSync, { repo: '', token: '' });
      if (!syncCfg.repo || !syncCfg.token) {
        toast('请先填写仓库与 Token');
        return;
      }
      const ok = await triggerGitHubWorkflow(syncCfg);
      toast(ok ? '已触发云端抓取，约 1~2 分钟生效' : '触发失败，请检查配置');
    });

    window.addEventListener('resize', () => renderDesktopReader());
  }

  async function init() {
    initPwa();
    bindEvents();
    await detectMode();
    await loadFeed(false);
  }

  init();
})();
