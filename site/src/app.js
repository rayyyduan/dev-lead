(function () {
  'use strict';

  var dataEl = document.getElementById('dev-lead-site-data');
  if (!dataEl) return;

  var SITE_DATA;
  try {
    SITE_DATA = JSON.parse(dataEl.textContent || '{}');
  } catch (err) {
    return;
  }

  var chapters = Array.isArray(SITE_DATA.chapters) ? SITE_DATA.chapters : [];
  var searchIndex = Array.isArray(SITE_DATA.searchIndex) ? SITE_DATA.searchIndex : [];
  var repoUrl = SITE_DATA.repoUrl || 'https://github.com/rayyyduan/dev-lead';
  var version = SITE_DATA.version || '0.0.0';

  if (chapters.length === 0) return;

  // Lookup indices
  var chapterBySlug = Object.create(null);
  var chapterIndexBySlug = Object.create(null);
  var headingToChapter = Object.create(null);

  chapters.forEach(function (ch, idx) {
    chapterBySlug[ch.slug] = ch;
    chapterIndexBySlug[ch.slug] = idx;
    if (Array.isArray(ch.headings)) {
      ch.headings.forEach(function (h) {
        headingToChapter[h.id] = ch.slug;
      });
    }
    if (Array.isArray(ch.allAnchorIds)) {
      ch.allAnchorIds.forEach(function (aid) {
        headingToChapter[aid] = ch.slug;
      });
    }
  });

  // DOM references
  var rootEl = document.documentElement;
  var articleRoot = document.getElementById('article-root');
  var tocNav = document.getElementById('toc-nav');
  var desktopNavList = document.getElementById('desktop-chapter-list');
  var mobileNavList = document.getElementById('mobile-chapter-list');
  var themeToggleBtn = document.getElementById('theme-toggle');
  var mobileMenuBtn = document.getElementById('mobile-menu-btn');
  var mobileDrawer = document.getElementById('mobile-drawer');
  var drawerBackdrop = document.getElementById('drawer-backdrop');
  var searchTrigger = document.getElementById('search-trigger');
  var searchKbd = document.getElementById('search-kbd');
  var searchModal = document.getElementById('search-modal');
  var searchBackdrop = document.getElementById('search-backdrop');
  var searchInput = document.getElementById('search-input');
  var searchClear = document.getElementById('search-clear');
  var searchMeta = document.getElementById('search-meta');
  var searchResultsEl = document.getElementById('search-results');
  var startReadingBtn = document.getElementById('start-reading-btn');
  var brandHome = document.getElementById('brand-home');

  var currentSlug = chapters[0].slug;
  var currentSearchResults = [];
  var selectedSearchIdx = 0;
  var lastFocusedEl = null;
  var scrollSpyTicking = false;

  // --------------------------------------------------------------------------
  // Utilities
  // --------------------------------------------------------------------------

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function escapeRegExp(str) {
    return str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      return navigator.clipboard.writeText(text).catch(function () {
        return fallbackCopy(text);
      });
    }
    return fallbackCopy(text);
  }

  function fallbackCopy(text) {
    return new Promise(function (resolve, reject) {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      ta.style.pointerEvents = 'none';
      document.body.appendChild(ta);
      ta.select();
      try {
        var ok = document.execCommand('copy');
        document.body.removeChild(ta);
        if (ok) resolve();
        else reject(new Error('copy failed'));
      } catch (err) {
        document.body.removeChild(ta);
        reject(err);
      }
    });
  }

  function flashCopyButton(btn) {
    if (!btn) return;
    var labelEl = btn.querySelector('.copy-label') || btn;
    var original = btn.getAttribute('data-orig-label') || labelEl.textContent || '复制';
    btn.setAttribute('data-orig-label', original);
    labelEl.textContent = '已复制';
    btn.classList.add('copied');
    if (btn._copyTimer) clearTimeout(btn._copyTimer);
    btn._copyTimer = setTimeout(function () {
      labelEl.textContent = original;
      btn.classList.remove('copied');
    }, 1800);
  }

  // --------------------------------------------------------------------------
  // Theme Switcher (Paper Light / Obsidian Dark + ?theme= + localStorage)
  // --------------------------------------------------------------------------

  function getTheme() {
    return rootEl.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  }

  function syncThemeButton() {
    if (!themeToggleBtn) return;
    var isDark = getTheme() === 'dark';
    var label = isDark ? '切换至纸白浅色主题' : '切换至炭黑深色主题';
    themeToggleBtn.setAttribute('aria-label', label);
    themeToggleBtn.setAttribute('title', label);
  }

  function setTheme(theme, persist) {
    rootEl.setAttribute('data-theme', theme);
    syncThemeButton();
    if (persist) {
      try {
        localStorage.setItem('dev-lead-site-theme', theme);
      } catch (e) {}
    }
  }

  syncThemeButton();

  if (themeToggleBtn) {
    themeToggleBtn.addEventListener('click', function () {
      var next = getTheme() === 'dark' ? 'light' : 'dark';
      setTheme(next, true);
    });
  }

  // Follow OS theme changes if user hasn't explicitly forced query or localStorage
  if (window.matchMedia) {
    var mq = window.matchMedia('(prefers-color-scheme: dark)');
    var onSystemTheme = function (e) {
      var params = new URLSearchParams(window.location.search);
      var q = params.get('theme');
      if (q === 'dark' || q === 'light') return;
      try {
        if (localStorage.getItem('dev-lead-site-theme')) return;
      } catch (err) {}
      setTheme(e.matches ? 'dark' : 'light', false);
    };
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', onSystemTheme);
    }
  }

  // Platform shortcut hint
  if (searchKbd && typeof navigator !== 'undefined') {
    var isApple = /Mac|iPhone|iPad|iPod/i.test(navigator.platform || navigator.userAgent || '');
    searchKbd.textContent = isApple ? '⌘K' : 'Ctrl K';
  }

  // --------------------------------------------------------------------------
  // Interactive 4-Harness Quick Install Bar
  // --------------------------------------------------------------------------

  var gitCloneUrl = repoUrl.replace(/\/+$/, '') + '.git';
  var HARNESS_CONFIG = {
    antigravity: {
      shellLabel: 'bash · Antigravity',
      cmd: 'git clone ' + gitCloneUrl + ' && cd dev-lead\n./install.sh --harness antigravity',
      note: '安装 Skill、~/.gemini/config/hooks.json 与侧边栏决策面板插件，对话内输入 /dev-lead 即可启程。'
    },
    claude: {
      shellLabel: 'bash · Claude Code',
      cmd: 'git clone ' + gitCloneUrl + ' && cd dev-lead\n./install.sh --harness claude\n./scripts/dev-lead-panel.sh --open',
      note: '无损追加 ~/.claude/settings.json 生命周期 Hook；用独立浏览器工作台集中拍板，结果经 inbox.jsonl 回灌。'
    },
    codex: {
      shellLabel: 'bash · Codex',
      cmd: 'git clone ' + gitCloneUrl + ' && cd dev-lead\n./install.sh --harness codex\n./scripts/dev-lead-panel.sh --open',
      note: '仅在 ~/.codex/hooks.json 写入 "dev-lead" 键与 Skill 软链；配合独立浏览器面板巡检在途与拍板。'
    },
    cursor: {
      shellLabel: 'bash · Cursor',
      cmd: 'git clone ' + gitCloneUrl + ' && cd dev-lead\n./install.sh --harness cursor\n./scripts/dev-lead-panel.sh --open',
      note: '无损追加 ~/.cursor/hooks.json 的 Prompt / Tool Hook；四端共享同一份 ~/.local/share/dev-lead/ 活状态。'
    }
  };

  var installTabs = document.querySelectorAll('.install-tab[data-harness]');
  var installCodeEl = document.getElementById('install-code');
  var installNoteEl = document.getElementById('install-note');
  var installShellLabelEl = document.getElementById('install-shell-label');
  var installCopyBtn = document.getElementById('install-copy-btn');
  var activeHarness = 'antigravity';

  function selectHarness(key) {
    var cfg = HARNESS_CONFIG[key];
    if (!cfg) return;
    activeHarness = key;
    installTabs.forEach(function (tab) {
      var isActive = tab.getAttribute('data-harness') === key;
      tab.classList.toggle('active', isActive);
      tab.setAttribute('aria-selected', isActive ? 'true' : 'false');
    });
    if (installCodeEl) installCodeEl.textContent = cfg.cmd;
    if (installNoteEl) installNoteEl.textContent = cfg.note;
    if (installShellLabelEl) installShellLabelEl.textContent = cfg.shellLabel;
  }

  installTabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      selectHarness(tab.getAttribute('data-harness'));
    });
  });

  if (installCopyBtn) {
    installCopyBtn.addEventListener('click', function () {
      var cfg = HARNESS_CONFIG[activeHarness];
      if (!cfg) return;
      copyText(cfg.cmd).then(function () {
        flashCopyButton(installCopyBtn);
      });
    });
  }

  // --------------------------------------------------------------------------
  // Mobile Top Drawer
  // --------------------------------------------------------------------------

  function setDrawerOpen(open) {
    if (!mobileDrawer || !drawerBackdrop || !mobileMenuBtn) return;
    mobileDrawer.classList.toggle('hidden', !open);
    drawerBackdrop.classList.toggle('hidden', !open);
    mobileMenuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    mobileMenuBtn.setAttribute('aria-label', open ? '关闭章节目录' : '打开章节目录');
  }

  if (mobileMenuBtn) {
    mobileMenuBtn.addEventListener('click', function () {
      var isOpen = mobileDrawer && !mobileDrawer.classList.contains('hidden');
      setDrawerOpen(!isOpen);
    });
  }

  if (drawerBackdrop) {
    drawerBackdrop.addEventListener('click', function () {
      setDrawerOpen(false);
    });
  }

  window.addEventListener('resize', function () {
    if (window.innerWidth >= 860) {
      setDrawerOpen(false);
    }
  });

  // --------------------------------------------------------------------------
  // Chapter Rendering, TOC & Hash Deep-Linking
  // --------------------------------------------------------------------------

  function buildInlineTocHtml(ch) {
    if (!ch.headings || ch.headings.length === 0) return '';
    var items = ch.headings.map(function (h) {
      var cls = h.level === 3 ? 'inline-toc-link level-3' : 'inline-toc-link';
      return '<li><a class="' + cls + '" href="#' + escapeHtml(h.id) + '">' + escapeHtml(h.text) + '</a></li>';
    }).join('');
    return (
      '<details class="inline-toc">' +
        '<summary>本页目录（' + ch.headings.length + ' 节）</summary>' +
        '<ul class="inline-toc-list">' + items + '</ul>' +
      '</details>'
    );
  }

  function buildPagerHtml(idx) {
    var prev = idx > 0 ? chapters[idx - 1] : null;
    var next = idx < chapters.length - 1 ? chapters[idx + 1] : null;
    if (!prev && !next) return '';

    var parts = ['<nav class="chapter-pager" aria-label="章节翻页">'];
    if (prev) {
      parts.push(
        '<a class="pager-link pager-prev" href="#' + escapeHtml(prev.slug) + '" data-chapter-link="' + escapeHtml(prev.slug) + '">' +
          '<span class="pager-dir">← 上一章</span>' +
          '<span class="pager-title">' + escapeHtml(prev.number + ' · ' + prev.title) + '</span>' +
        '</a>'
      );
    }
    if (next) {
      parts.push(
        '<a class="pager-link pager-next" href="#' + escapeHtml(next.slug) + '" data-chapter-link="' + escapeHtml(next.slug) + '">' +
          '<span class="pager-dir">下一章 →</span>' +
          '<span class="pager-title">' + escapeHtml(next.number + ' · ' + next.title) + '</span>' +
        '</a>'
      );
    }
    parts.push('</nav>');
    return parts.join('');
  }

  function buildArticleHtml(ch, idx) {
    var leadBlock = ch.leadHtml
      ? '<div class="chapter-lead">' + ch.leadHtml + '</div>'
      : '';
    return (
      '<article class="chapter-article" data-chapter="' + escapeHtml(ch.slug) + '">' +
        '<header class="chapter-header">' +
          '<div class="chapter-meta">' +
            '<span>第 ' + escapeHtml(ch.number) + ' 章 / 共 ' + chapters.length + ' 章</span>' +
            '<span class="chapter-meta-sep">·</span>' +
            '<span>约 ' + ch.readingMinutes + ' 分钟阅读</span>' +
          '</div>' +
          '<h1 class="chapter-title" id="' + escapeHtml(ch.slug) + '">' + ch.titleHtml + '</h1>' +
          leadBlock +
        '</header>' +
        buildInlineTocHtml(ch) +
        '<div class="prose">' + ch.bodyHtml + '</div>' +
        buildPagerHtml(idx) +
      '</article>'
    );
  }

  function buildTocHtml(ch) {
    if (!ch.headings || ch.headings.length === 0) {
      return '<p class="toc-empty">本章无二级小节</p>';
    }
    var items = ch.headings.map(function (h, i) {
      var cls = 'toc-link' + (h.level === 3 ? ' level-3' : '') + (i === 0 ? ' active' : '');
      return '<li><a class="' + cls + '" href="#' + escapeHtml(h.id) + '" data-toc-id="' + escapeHtml(h.id) + '">' + escapeHtml(h.text) + '</a></li>';
    }).join('');
    return '<ul class="toc-list">' + items + '</ul>';
  }

  function syncNavActive(slug) {
    [desktopNavList, mobileNavList].forEach(function (list) {
      if (!list) return;
      var links = list.querySelectorAll('.chapter-link[data-chapter-link]');
      links.forEach(function (link) {
        var active = link.getAttribute('data-chapter-link') === slug;
        link.classList.toggle('active', active);
        if (active) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      });
    });
  }

  function renderChapter(slug, options) {
    options = options || {};
    var ch = chapterBySlug[slug];
    if (!ch) return false;
    var idx = chapterIndexBySlug[slug];
    var changed = currentSlug !== slug || options.force;

    if (changed) {
      currentSlug = slug;
      if (articleRoot) {
        articleRoot.innerHTML = buildArticleHtml(ch, idx);
      }
      if (tocNav) {
        tocNav.innerHTML = buildTocHtml(ch);
      }
      syncNavActive(slug);
      document.title = ch.title + ' — dev-lead v' + version;
    }

    if (options.targetId && options.targetId !== slug) {
      scrollToAnchor(options.targetId, options.highlight);
    } else if (options.scrollToManual) {
      var manualEl = document.getElementById('manual');
      if (manualEl) {
        manualEl.scrollIntoView({ behavior: options.instant ? 'auto' : 'smooth', block: 'start' });
      }
    }

    requestAnimationFrame(updateScrollSpy);
    return true;
  }

  function scrollToAnchor(id, highlight) {
    var target = document.getElementById(id);
    if (!target) return;
    target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    if (highlight) {
      target.classList.remove('target-flash');
      void target.offsetWidth;
      target.classList.add('target-flash');
    }
    setActiveToc(id);
  }

  function updateHash(hashId) {
    var nextHash = '#' + encodeURIComponent(hashId);
    if (window.location.hash === nextHash) return;
    if (window.history && typeof window.history.pushState === 'function') {
      window.history.pushState(null, '', nextHash);
    } else {
      window.location.hash = nextHash;
    }
  }

  function navigateToId(rawId, options) {
    options = options || {};
    var id = rawId;
    try {
      id = decodeURIComponent(rawId);
    } catch (e) {}

    if (!id || id === 'top') {
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }

    if (id === 'manual') {
      var manualEl = document.getElementById('manual');
      if (manualEl) manualEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
      return;
    }

    if (chapterBySlug[id]) {
      renderChapter(id, { scrollToManual: true, instant: options.instant });
      if (options.pushHash !== false) updateHash(id);
      return;
    }

    var ownerSlug = headingToChapter[id];
    if (ownerSlug) {
      renderChapter(ownerSlug, { targetId: id, highlight: options.highlight });
      if (options.pushHash !== false) updateHash(id);
      return;
    }

    var directEl = document.getElementById(id);
    if (directEl) {
      scrollToAnchor(id, options.highlight);
      if (options.pushHash !== false) updateHash(id);
    }
  }

  // Event delegation for chapter links, anchor links, and code copy buttons
  document.addEventListener('click', function (e) {
    var copyBtn = e.target.closest('.copy-btn[data-copy-code]');
    if (copyBtn) {
      var block = copyBtn.closest('.code-block');
      var codeEl = block ? block.querySelector('pre code') : null;
      if (codeEl) {
        copyText(codeEl.textContent || '').then(function () {
          flashCopyButton(copyBtn);
        });
      }
      return;
    }

    var link = e.target.closest('a[href^="#"]');
    if (!link) return;
    var href = link.getAttribute('href');
    if (!href || href === '#') return;
    var targetId = href.slice(1);
    if (!targetId) return;

    // Close mobile drawer if click originated inside it
    if (link.closest('#mobile-drawer')) {
      setDrawerOpen(false);
    }

    if (link.closest('.inline-toc')) {
      var details = link.closest('details');
      if (details) details.open = false;
    }

    if (targetId === 'top' || targetId === 'manual' || chapterBySlug[targetId] || headingToChapter[targetId] || document.getElementById(targetId)) {
      e.preventDefault();
      navigateToId(targetId, { pushHash: targetId !== 'top', highlight: Boolean(headingToChapter[targetId]) });
    }
  });

  if (startReadingBtn) {
    startReadingBtn.addEventListener('click', function (e) {
      e.preventDefault();
      var manualEl = document.getElementById('manual');
      if (manualEl) manualEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  }

  if (brandHome) {
    brandHome.addEventListener('click', function (e) {
      e.preventDefault();
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  }

  function syncFromLocationHash() {
    var hash = window.location.hash.replace(/^#/, '');
    if (hash) {
      navigateToId(hash, { pushHash: false, highlight: true });
    } else {
      renderChapter(chapters[0].slug, { scrollToManual: false });
    }
  }

  window.addEventListener('hashchange', syncFromLocationHash);
  window.addEventListener('popstate', syncFromLocationHash);

  // --------------------------------------------------------------------------
  // Right-Side TOC Scroll-Spy
  // --------------------------------------------------------------------------

  function setActiveToc(activeId) {
    if (!tocNav) return;
    var links = tocNav.querySelectorAll('.toc-link[data-toc-id]');
    links.forEach(function (link) {
      var isMatch = link.getAttribute('data-toc-id') === activeId;
      link.classList.toggle('active', isMatch);
      if (isMatch) link.setAttribute('aria-current', 'location');
      else link.removeAttribute('aria-current');
    });
  }

  function updateScrollSpy() {
    scrollSpyTicking = false;
    if (!articleRoot || !tocNav) return;
    var headings = articleRoot.querySelectorAll('.prose h2[id], .prose h3[id]');
    if (!headings.length) return;

    var activeId = headings[0].id;
    var threshold = 92;

    // If near bottom of document, highlight the last heading
    var nearBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 24;
    if (nearBottom) {
      activeId = headings[headings.length - 1].id;
    } else {
      for (var i = 0; i < headings.length; i++) {
        var rect = headings[i].getBoundingClientRect();
        if (rect.top <= threshold) {
          activeId = headings[i].id;
        } else {
          break;
        }
      }
    }
    setActiveToc(activeId);
  }

  window.addEventListener('scroll', function () {
    if (!scrollSpyTicking) {
      scrollSpyTicking = true;
      requestAnimationFrame(updateScrollSpy);
    }
  }, { passive: true });

  // --------------------------------------------------------------------------
  // Instant Full-Text Search (Cmd/Ctrl + K)
  // --------------------------------------------------------------------------

  function highlightTerms(plainText, terms) {
    var safe = escapeHtml(plainText);
    if (!terms.length) return safe;
    var pattern = terms.map(escapeRegExp).sort(function (a, b) { return b.length - a.length; }).join('|');
    if (!pattern) return safe;
    var re = new RegExp('(' + pattern + ')', 'gi');
    return safe.replace(re, '<mark>$1</mark>');
  }

  function buildSnippet(text, terms) {
    if (!text) return '';
    var lower = text.toLowerCase();
    var firstIdx = -1;
    for (var i = 0; i < terms.length; i++) {
      var pos = lower.indexOf(terms[i]);
      if (pos !== -1 && (firstIdx === -1 || pos < firstIdx)) {
        firstIdx = pos;
      }
    }
    if (firstIdx === -1) {
      return text.length > 110 ? text.slice(0, 110) + '…' : text;
    }
    var start = Math.max(0, firstIdx - 34);
    var end = Math.min(text.length, start + 116);
    var prefix = start > 0 ? '…' : '';
    var suffix = end < text.length ? '…' : '';
    return prefix + text.slice(start, end) + suffix;
  }

  function runSearch(rawQuery) {
    var query = (rawQuery || '').trim();
    if (searchClear) {
      searchClear.classList.toggle('hidden', !query);
    }

    if (!query) {
      currentSearchResults = chapters.map(function (ch) {
        return {
          chapterSlug: ch.slug,
          chapterNumber: ch.number,
          chapterTitle: ch.title,
          sectionId: ch.slug,
          heading: ch.title,
          snippet: ch.lead || '直达本章阅读',
          terms: []
        };
      });
      selectedSearchIdx = 0;
      if (searchMeta) searchMeta.textContent = '快速直达章节（共 ' + chapters.length + ' 章）';
      renderSearchResults();
      return;
    }

    var terms = query.toLowerCase().split(/\s+/).filter(Boolean);
    var fullLower = query.toLowerCase();
    var scored = [];

    for (var i = 0; i < searchIndex.length; i++) {
      var entry = searchIndex[i];
      var headingLower = (entry.heading || '').toLowerCase();
      var chTitleLower = (entry.chapterTitle || '').toLowerCase();
      var textLower = (entry.text || '').toLowerCase();
      var combined = chTitleLower + ' ' + headingLower + ' ' + textLower;

      var allMatched = true;
      var score = 0;
      for (var t = 0; t < terms.length; t++) {
        var term = terms[t];
        if (combined.indexOf(term) === -1) {
          allMatched = false;
          break;
        }
        if (headingLower.indexOf(term) !== -1) score += 50;
        if (chTitleLower.indexOf(term) !== -1) score += 28;
        if (textLower.indexOf(term) !== -1) score += 14;
      }

      if (!allMatched) continue;
      if (headingLower === fullLower) score += 120;
      else if (headingLower.indexOf(fullLower) !== -1) score += 70;
      if (textLower.indexOf(fullLower) !== -1) score += 25;
      if (entry.headingLevel === 1) score += 8;

      scored.push({
        score: score,
        chapterSlug: entry.chapterSlug,
        chapterNumber: entry.chapterNumber,
        chapterTitle: entry.chapterTitle,
        sectionId: entry.sectionId,
        heading: entry.heading,
        snippet: buildSnippet(entry.text || '', terms),
        terms: terms
      });
    }

    scored.sort(function (a, b) {
      return b.score - a.score;
    });

    currentSearchResults = scored.slice(0, 24);
    selectedSearchIdx = 0;
    if (searchMeta) {
      searchMeta.textContent = currentSearchResults.length > 0
        ? '找到 ' + scored.length + ' 处匹配' + (scored.length > 24 ? '（展示前 24 条）' : '')
        : '未找到与“' + query + '”相关的内容';
    }
    renderSearchResults();
  }

  function renderSearchResults() {
    if (!searchResultsEl) return;
    if (currentSearchResults.length === 0) {
      searchResultsEl.innerHTML = '<li class="search-empty">试试更短的关键词，如“安装”、“拍板”、“Watchdog”、“hook”。</li>';
      return;
    }

    var html = currentSearchResults.map(function (item, idx) {
      var sel = idx === selectedSearchIdx ? ' selected' : '';
      var chBadge = escapeHtml(item.chapterNumber + ' · ' + item.chapterTitle);
      var headingHtml = highlightTerms(item.heading, item.terms);
      var snippetHtml = highlightTerms(item.snippet, item.terms);
      return (
        '<li role="option" aria-selected="' + (idx === selectedSearchIdx ? 'true' : 'false') + '">' +
          '<button type="button" class="search-result-btn' + sel + '" data-result-idx="' + idx + '">' +
            '<div class="search-result-top">' +
              '<span class="search-result-chapter">' + chBadge + '</span>' +
              '<span class="search-result-heading">' + headingHtml + '</span>' +
            '</div>' +
            (snippetHtml ? '<div class="search-result-snippet">' + snippetHtml + '</div>' : '') +
          '</button>' +
        '</li>'
      );
    }).join('');
    searchResultsEl.innerHTML = html;
  }

  function selectSearchResult(idx) {
    var item = currentSearchResults[idx];
    if (!item) return;
    closeSearchModal();
    navigateToId(item.sectionId, { pushHash: true, highlight: true });
  }

  function updateSearchSelection(nextIdx) {
    if (!currentSearchResults.length) return;
    selectedSearchIdx = (nextIdx + currentSearchResults.length) % currentSearchResults.length;
    var btns = searchResultsEl ? searchResultsEl.querySelectorAll('.search-result-btn') : [];
    btns.forEach(function (btn, i) {
      var active = i === selectedSearchIdx;
      btn.classList.toggle('selected', active);
      var li = btn.parentElement;
      if (li) li.setAttribute('aria-selected', active ? 'true' : 'false');
      if (active) btn.scrollIntoView({ block: 'nearest' });
    });
  }

  function openSearchModal() {
    if (!searchModal) return;
    lastFocusedEl = document.activeElement;
    setDrawerOpen(false);
    searchModal.classList.remove('hidden');
    runSearch(searchInput ? searchInput.value : '');
    if (searchInput) {
      searchInput.focus();
      searchInput.select();
    }
  }

  function closeSearchModal() {
    if (!searchModal || searchModal.classList.contains('hidden')) return;
    searchModal.classList.add('hidden');
    if (lastFocusedEl && typeof lastFocusedEl.focus === 'function') {
      lastFocusedEl.focus();
    }
  }

  if (searchTrigger) {
    searchTrigger.addEventListener('click', openSearchModal);
  }

  if (searchBackdrop) {
    searchBackdrop.addEventListener('click', closeSearchModal);
  }

  if (searchInput) {
    searchInput.addEventListener('input', function () {
      runSearch(searchInput.value);
    });
    searchInput.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        updateSearchSelection(selectedSearchIdx + 1);
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        updateSearchSelection(selectedSearchIdx - 1);
      } else if (e.key === 'Enter') {
        e.preventDefault();
        selectSearchResult(selectedSearchIdx);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closeSearchModal();
      }
    });
  }

  if (searchClear) {
    searchClear.addEventListener('click', function () {
      if (searchInput) {
        searchInput.value = '';
        searchInput.focus();
      }
      runSearch('');
    });
  }

  if (searchResultsEl) {
    searchResultsEl.addEventListener('click', function (e) {
      var btn = e.target.closest('.search-result-btn[data-result-idx]');
      if (!btn) return;
      var idx = parseInt(btn.getAttribute('data-result-idx'), 10);
      selectSearchResult(idx);
    });
  }

  // Global keyboard shortcuts
  document.addEventListener('keydown', function (e) {
    var key = (e.key || '').toLowerCase();
    if ((e.metaKey || e.ctrlKey) && key === 'k') {
      e.preventDefault();
      if (searchModal && !searchModal.classList.contains('hidden')) {
        closeSearchModal();
      } else {
        openSearchModal();
      }
      return;
    }

    if (e.key === 'Escape') {
      if (searchModal && !searchModal.classList.contains('hidden')) {
        e.preventDefault();
        closeSearchModal();
        return;
      }
      if (mobileDrawer && !mobileDrawer.classList.contains('hidden')) {
        e.preventDefault();
        setDrawerOpen(false);
      }
      return;
    }

    if (
      e.key === '/' &&
      !e.metaKey &&
      !e.ctrlKey &&
      !e.altKey &&
      searchModal &&
      searchModal.classList.contains('hidden')
    ) {
      var tag = (document.activeElement && document.activeElement.tagName || '').toLowerCase();
      if (tag !== 'input' && tag !== 'textarea' && !document.activeElement.isContentEditable) {
        e.preventDefault();
        openSearchModal();
      }
    }
  });

  // --------------------------------------------------------------------------
  // Initial Route Sync
  // --------------------------------------------------------------------------

  var initialHash = window.location.hash.replace(/^#/, '');
  if (initialHash) {
    navigateToId(initialHash, { pushHash: false, instant: true });
  } else {
    syncNavActive(currentSlug);
    requestAnimationFrame(updateScrollSpy);
  }
})();
