(function () {
  'use strict';

  var metaEl = document.getElementById('dev-lead-landing-meta');
  var META = {};
  if (metaEl) {
    try { META = JSON.parse(metaEl.textContent || '{}'); } catch (e) {}
  }
  var repoUrl = META.repoUrl || 'https://github.com/rayyyduan/dev-lead';
  var rootEl = document.documentElement;

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      return navigator.clipboard.writeText(text).catch(function () { return fallbackCopy(text); });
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

  // --------------------------------------------------------------------------
  // Shared Theme Toggle (dev-lead-site-theme + ?theme=dark|light + OS)
  // --------------------------------------------------------------------------

  var themeToggleBtn = document.getElementById('theme-toggle');

  function getTheme() {
    return rootEl.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
  }

  function syncThemeButton() {
    if (!themeToggleBtn) return;
    var label = getTheme() === 'dark' ? '切换至纸白浅色主题' : '切换至炭黑深色主题';
    themeToggleBtn.setAttribute('aria-label', label);
    themeToggleBtn.setAttribute('title', label);
  }

  function setTheme(theme, persist) {
    rootEl.setAttribute('data-theme', theme);
    syncThemeButton();
    if (persist) {
      try { localStorage.setItem('dev-lead-site-theme', theme); } catch (e) {}
    }
  }

  syncThemeButton();
  if (themeToggleBtn) {
    themeToggleBtn.addEventListener('click', function () {
      setTheme(getTheme() === 'dark' ? 'light' : 'dark', true);
    });
  }

  if (window.matchMedia) {
    var mq = window.matchMedia('(prefers-color-scheme: dark)');
    var onOsTheme = function (e) {
      var q = new URLSearchParams(window.location.search).get('theme');
      if (q === 'dark' || q === 'light') return;
      try { if (localStorage.getItem('dev-lead-site-theme')) return; } catch (err) {}
      setTheme(e.matches ? 'dark' : 'light', false);
    };
    if (typeof mq.addEventListener === 'function') mq.addEventListener('change', onOsTheme);
  }

  // --------------------------------------------------------------------------
  // Mobile Top Drawer
  // --------------------------------------------------------------------------

  var menuBtn = document.getElementById('landing-menu-btn');
  var drawer = document.getElementById('landing-drawer');
  var backdrop = document.getElementById('drawer-backdrop');

  function setDrawerOpen(open) {
    if (!drawer || !backdrop || !menuBtn) return;
    drawer.classList.toggle('hidden', !open);
    backdrop.classList.toggle('hidden', !open);
    menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    menuBtn.setAttribute('aria-label', open ? '关闭页面导航' : '打开页面导航');
  }

  if (menuBtn) {
    menuBtn.addEventListener('click', function () {
      setDrawerOpen(drawer.classList.contains('hidden'));
    });
  }
  if (backdrop) {
    backdrop.addEventListener('click', function () { setDrawerOpen(false); });
  }
  if (drawer) {
    drawer.addEventListener('click', function (e) {
      if (e.target.closest('a')) setDrawerOpen(false);
    });
  }
  window.addEventListener('resize', function () {
    if (window.innerWidth > 980) setDrawerOpen(false);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') setDrawerOpen(false);
  });

  // --------------------------------------------------------------------------
  // Interactive 4-Harness Quick Install Bar (#install)
  // --------------------------------------------------------------------------

  var cloneUrl = repoUrl.replace(/\/+$/, '') + '.git';
  var HARNESS_INSTALL = {
    antigravity: {
      label: 'bash · Antigravity',
      cmd: 'git clone ' + cloneUrl + ' && cd dev-lead\n./install.sh --harness antigravity --link-plugin --native-hook\n./scripts/dev-lead-service.sh start',
      note: '软链安装极薄 Skill（54 行）、侧边栏插件、18 个本地 MCP 工具与 Go 原生 Hook；启动常驻 UDS 服务后发 /dev-lead 即可 1 屏对话式建档。'
    },
    claude: {
      label: 'bash · Claude Code',
      cmd: 'git clone ' + cloneUrl + ' && cd dev-lead\n./install.sh --harness claude --native-hook\n./scripts/dev-lead-service.sh start\n./scripts/dev-lead-panel.sh --open',
      note: '无损追加 ~/.claude/settings.json 白名单 Hook，自动注册 18 个本地 MCP 工具并软链 devlead_{scout,worker,reviewer} 三专职代理，支持 UDS 唤醒与桌面/手机 PWA。'
    },
    codex: {
      label: 'bash · Codex',
      cmd: 'git clone ' + cloneUrl + ' && cd dev-lead\n./install.sh --harness codex --native-hook\n./scripts/dev-lead-service.sh start\n./scripts/dev-lead-panel.sh --open',
      note: '无损追加 ~/.codex/hooks.json 白名单 Hook 与 Skill 软链；Go 原生 Hook 实现 P95 4.6–5.0ms 热路径，并支持 Message Center 唤醒与独立 PWA 决策台。'
    },
    cursor: {
      label: 'bash · Cursor',
      cmd: 'git clone ' + cloneUrl + ' && cd dev-lead\n./install.sh --harness cursor --native-hook\n./scripts/dev-lead-service.sh start\n./scripts/dev-lead-panel.sh --open',
      note: '无损追加 ~/.cursor/hooks.json 与 MCP 配置，离线或派单经 Hook mc_passive_drain 原子拾取；四端共享同一份 SQLite WAL Schema v8 控制面与长期记忆。'
    }
  };

  var activeHarness = 'antigravity';
  var installTabs = document.querySelectorAll('.install-tab[data-harness]');
  var installCode = document.getElementById('install-code');
  var installNote = document.getElementById('install-note');
  var installLabel = document.getElementById('install-shell-label');
  var installCopyBtn = document.getElementById('install-copy-btn');

  installTabs.forEach(function (tab) {
    tab.addEventListener('click', function () {
      var key = tab.getAttribute('data-harness');
      var cfg = HARNESS_INSTALL[key];
      if (!cfg) return;
      activeHarness = key;
      installTabs.forEach(function (t) {
        var on = t.getAttribute('data-harness') === key;
        t.classList.toggle('active', on);
        t.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      if (installCode) installCode.textContent = cfg.cmd;
      if (installNote) installNote.textContent = cfg.note;
      if (installLabel) installLabel.textContent = cfg.label;
    });
  });

  if (installCopyBtn) {
    installCopyBtn.addEventListener('click', function () {
      var cfg = HARNESS_INSTALL[activeHarness];
      if (!cfg) return;
      copyText(cfg.cmd).then(function () {
        var span = installCopyBtn.querySelector('.copy-label') || installCopyBtn;
        span.textContent = '已复制';
        installCopyBtn.classList.add('copied');
        clearTimeout(installCopyBtn._timer);
        installCopyBtn._timer = setTimeout(function () {
          span.textContent = '复制';
          installCopyBtn.classList.remove('copied');
        }, 1800);
      });
    });
  }

  // --------------------------------------------------------------------------
  // Interactive 3-Mode Product Demo Stage (#demo)
  // --------------------------------------------------------------------------

  var modeTabs = document.querySelectorAll('.demo-mode-tab[data-demo-tab]');
  var demoPanes = document.querySelectorAll('.demo-pane[data-demo-pane]');
  var chromeViewEl = document.getElementById('demo-chrome-view');
  var statusPillEl = document.getElementById('demo-status-pill');
  var activeDemoTab = 'workbench';

  // ---------- View 1 Data: Decision Workbench ----------
  var INITIAL_DECISIONS = [
    {
      id: 'd-1042',
      instance: 'frontend',
      ticket: '#1042',
      harness: '',
      time: '2 分钟前',
      title: '支付页 3DS 验证超时后的重试策略',
      summary: '子代理复现了弱网环境下 3DS 弹窗超时的偶发重复扣款风险。已完成幂等键改造，需拍板重试上限与兜底交互。',
      reportTitle: 'reports/T1042.md',
      reportSummaryTitle: '调查结论（RUNTIME_VERIFIED）',
      reportBullets: [
        '根因：3DS 回调超时（15s）后按钮提前恢复可点击，但未携带 client_idempotency_key。',
        '改动范围：src/checkout/pay.ts（+42/-9）与 tests/checkout.spec.ts（18/18 通过）。',
        '压测对比：指数退避重试 1 次可将弱网成功率从 84.2% 提升至 97.6%，无重复扣款。'
      ],
      reportSnippet: 'status: RUNTIME_VERIFIED\nevidence_id: ev_9f3c2a (sha256:8e41...b2)\nretry_policy: 1x backoff (1.5s) -> fallback banner',
      options: [
        { key: '1', label: '方案 A · 自动带幂等键重试 1 次，仍失败给出温和重试横幅', desc: '兼顾弱网转化率与零重复扣款，前端改动最小且已过单测。', recommended: true },
        { key: '2', label: '方案 B · 首次超时直接中断并提示用户重新下单', desc: '实现最简单，但弱网场景转化率预计下降约 12%。', recommended: false },
        { key: '3', label: '方案 C · 后端新增轮询补单接口再合并上线', desc: '需要跨端联动排期，建议拆分到下个迭代处理。', recommended: false }
      ]
    },
    {
      id: 'd-2091',
      instance: 'backend',
      ticket: '#2091',
      harness: 'Claude',
      time: '6 分钟前',
      title: 'OAuth 刷新令牌并发请求的分布式锁选型',
      summary: '多标签页同时过期触发并发 refresh 导致旧 token 被提前吊销。Claude 侧子代理已完成单机与 Redis 锁基准对比，待拍板。',
      reportTitle: 'reports/T2091.md',
      reportSummaryTitle: '基准与并发测试（TEST_VERIFIED）',
      reportBullets: [
        '复现：20 并发请求同时刷新同一 session，无锁时 14/20 收到 401 误踢出。',
        'Redis NX + 5s 宽限窗口：20/20 全部拿到新 token，P99 耗时仅增 2.4ms。',
        '零额外依赖：复用现有 Redis 连接池，无需引入 Redlock 第三方库。'
      ],
      reportSnippet: 'SET auth:refresh:{uid} {nonce} NX PX 3000\nevidence_id: ev_4b10d7 (sha256:3c9a...11)\nconcurrent_20_pass_rate: 100%',
      options: [
        { key: '1', label: '方案 A · Redis SET NX 短锁 + 5 秒旧令牌宽限窗口', desc: '彻底消除多标签页误踢出，复用现有连接池零新增依赖。', recommended: true },
        { key: '2', label: '方案 B · 仅在前端队列串行化 refresh 请求', desc: '跨浏览器标签页无法共享内存队列，仍存在并发撞车风险。', recommended: false }
      ]
    },
    {
      id: 'd-305',
      instance: 'infra',
      ticket: '#305',
      harness: 'Codex',
      time: '11 分钟前',
      title: 'CI 缓存键拆分与 PR 流水线加速方案',
      summary: 'Codex 侧排查发现 PR 构建平均耗时 8m40s，其中 62% 耗在跨分支缓存失效重装依赖。是否按 lockfile 哈希拆层？',
      reportTitle: 'reports/T305.md',
      reportSummaryTitle: 'CI 火焰图与实测对比',
      reportBullets: [
        '现状：单一大缓存键包含构建产物，每次 commit 均命中失败。',
        '拆分为 deps-lockfile 缓存 + 构建缓存后，PR 实测从 8m40s 降至 2m55s。',
        '仅改动 .github/workflows/ci.yml，回滚成本一行配置。'
      ],
      reportSnippet: 'before: 8m40s (cache hit 18%)\nafter:  2m55s (cache hit 91%)\ndiff:   .github/workflows/ci.yml (+14/-6)',
      options: [
        { key: '1', label: '方案 A · 按 lockfile 哈希独立缓存依赖层并合入 dev', desc: '立即可省 66% PR 等待时间，零风险且易于回滚。', recommended: true },
        { key: '2', label: '方案 B · 迁移自托管 Runner 统一提速', desc: '涉及机器运维成本，建议等业务规模翻倍后再评估。', recommended: false }
      ]
    }
  ];

  var queue = INITIAL_DECISIONS.map(function (d) { return Object.assign({}, d); });
  var selectedId = queue[0].id;
  var selectedOptByDecision = Object.create(null);
  var quickLookOpen = false;
  var sentHistory = [];
  var pendingUndo = null; // { item, index, optLabel, seconds, timer }

  var wbLayout = document.getElementById('wb-layout');
  var wbQueueList = document.getElementById('wb-queue-list');
  var wbRailCount = document.getElementById('wb-rail-count');
  var wbStage = document.getElementById('wb-stage');
  var wbQuickLook = document.getElementById('wb-quicklook');
  var wbQlTitle = document.getElementById('wb-ql-title');
  var wbQlBody = document.getElementById('wb-ql-body');
  var wbQlClose = document.getElementById('wb-ql-close');
  var wbToast = document.getElementById('wb-toast');
  var wbToastText = document.getElementById('wb-toast-text');
  var wbUndoBtn = document.getElementById('wb-undo-btn');

  function updateChromeHeader() {
    if (!chromeViewEl || !statusPillEl) return;
    if (activeDemoTab === 'workbench') {
      chromeViewEl.textContent = '待拍板队列';
      statusPillEl.textContent = queue.length > 0 ? ('待拍板 ' + queue.length) : '已全部清空';
    } else if (activeDemoTab === 'overview') {
      chromeViewEl.textContent = '在途总览 · 统一任务清单';
      statusPillEl.textContent = '4 实例 · 2 待验收 · 1 停滞';
    } else {
      chromeViewEl.textContent = 'L1 总管拆单与统一唤醒';
      statusPillEl.textContent = 'Message Center 唤醒 · 硬闸门防撞单';
    }
  }

  function renderHarnessBadge(harness) {
    if (!harness) return '';
    var cls = harness === 'Claude' ? 'h-badge h-claude' : 'h-badge h-codex';
    return '<span class="' + cls + '">' + escapeHtml(harness) + '</span>';
  }

  function getSelectedItem() {
    for (var i = 0; i < queue.length; i++) {
      if (queue[i].id === selectedId) return queue[i];
    }
    return queue[0] || null;
  }

  function renderQuickLook(item) {
    if (!wbQuickLook || !wbLayout) return;
    if (!item || !quickLookOpen) {
      wbQuickLook.classList.add('hidden');
      wbLayout.classList.remove('has-quicklook');
      return;
    }
    wbQuickLook.classList.remove('hidden');
    wbLayout.classList.add('has-quicklook');
    if (wbQlTitle) wbQlTitle.textContent = item.reportTitle;
    if (wbQlBody) {
      var bullets = item.reportBullets.map(function (b) {
        return '<li>' + escapeHtml(b) + '</li>';
      }).join('');
      wbQlBody.innerHTML =
        '<h4>' + escapeHtml(item.reportSummaryTitle) + '</h4>' +
        '<ul>' + bullets + '</ul>' +
        '<pre class="wb-ql-code"><code>' + escapeHtml(item.reportSnippet) + '</code></pre>';
    }
  }

  function renderWorkbench() {
    if (!wbQueueList || !wbStage) return;
    if (wbRailCount) wbRailCount.textContent = String(queue.length);
    updateChromeHeader();

    if (queue.length === 0) {
      wbQueueList.innerHTML = '<div style="padding:10px 8px;font-size:12.5px;color:var(--fg-muted);">队列已清空</div>';
      quickLookOpen = false;
      renderQuickLook(null);
      var logRows = sentHistory.map(function (h) {
        return '<div><strong>' + escapeHtml(h.instance + ' ' + h.ticket) + '</strong> · ' + escapeHtml(h.optLabel) + '</div>';
      }).join('');
      wbStage.innerHTML =
        '<div class="wb-empty">' +
          '<div class="wb-empty-kicker">INBOX ZERO</div>' +
          '<h3 class="wb-empty-title">待拍板全部清空</h3>' +
          '<p class="wb-empty-desc">刚才的决定已通过 request_id 幂等校验并原子写入对应大管家的双态投递队列与 SQLite 审计表，手机与桌面状态实时一致。</p>' +
          (logRows ? '<div class="wb-sent-log">' + logRows + '</div>' : '') +
          '<button type="button" class="btn-primary btn-sm" id="wb-replay-btn">重播演练</button>' +
        '</div>';
      return;
    }

    var activeItem = getSelectedItem();
    selectedId = activeItem.id;
    var chosenKey = selectedOptByDecision[activeItem.id] || activeItem.options[0].key;

    wbQueueList.innerHTML = queue.map(function (item) {
      var isAct = item.id === activeItem.id;
      return (
        '<button type="button" class="wb-q-item' + (isAct ? ' active' : '') + '" data-wb-select="' + escapeHtml(item.id) + '">' +
          '<div class="wb-q-top">' +
            '<span class="wb-q-inst">' + escapeHtml(item.instance + ' ' + item.ticket) + '</span>' +
            renderHarnessBadge(item.harness) +
          '</div>' +
          '<span class="wb-q-title">' + escapeHtml(item.title) + '</span>' +
        '</button>'
      );
    }).join('');

    var optsHtml = activeItem.options.map(function (opt) {
      var isSel = opt.key === chosenKey;
      var recTag = opt.recommended ? '<span class="wb-opt-rec">★ 推荐</span>' : '';
      var directBtn = opt.recommended
        ? '<button type="button" class="wb-direct-btn" data-wb-direct="' + escapeHtml(opt.key) + '">直接发</button>'
        : '';
      return (
        '<div class="wb-opt' + (isSel ? ' selected' : '') + '" role="button" tabindex="0" data-wb-opt="' + escapeHtml(opt.key) + '">' +
          '<div class="wb-opt-main">' +
            '<div class="wb-opt-head">' +
              '<span class="wb-opt-key">' + escapeHtml(opt.key) + '</span>' +
              '<span class="wb-opt-title">' + escapeHtml(opt.label) + '</span>' +
              recTag +
            '</div>' +
            '<div class="wb-opt-desc">' + escapeHtml(opt.desc) + '</div>' +
          '</div>' +
          directBtn +
        '</div>'
      );
    }).join('');

    wbStage.innerHTML =
      '<div class="wb-letter-meta">' +
        '<span>' + escapeHtml(activeItem.instance) + '</span>' +
        '<span>·</span>' +
        '<span>' + escapeHtml(activeItem.ticket) + '</span>' +
        renderHarnessBadge(activeItem.harness) +
        '<span>·</span>' +
        '<span>' + escapeHtml(activeItem.time) + '</span>' +
      '</div>' +
      '<h3 class="wb-letter-title">' + escapeHtml(activeItem.title) + '</h3>' +
      '<p class="wb-letter-summary">' + escapeHtml(activeItem.summary) + '</p>' +
      '<div class="wb-evidence-row">' +
        '<button type="button" class="wb-ev-btn' + (quickLookOpen ? ' active' : '') + '" data-wb-toggle-ql>' +
          '📄 ' + (quickLookOpen ? '收起详报预览' : '查看详报（' + escapeHtml(activeItem.reportTitle) + '）') +
        '</button>' +
      '</div>' +
      '<div class="wb-options">' + optsHtml + '</div>' +
      '<div class="wb-action-bar">' +
        '<span class="wb-action-hint">选择态与投递态分离 · 服务端 5 秒撤销窗（按 Z 键撤回）· request_id 幂等</span>' +
        '<button type="button" class="btn-primary btn-sm" data-wb-send-selected>发送所选方案</button>' +
      '</div>';

    renderQuickLook(activeItem);
  }

  function commitPendingUndo() {
    if (!pendingUndo) return;
    clearInterval(pendingUndo.timer);
    pendingUndo = null;
    if (wbToast) wbToast.classList.add('hidden');
  }

  function showUndoToast(item, optLabel, secondsLeft) {
    if (!wbToast || !wbToastText || !wbUndoBtn) return;
    wbToast.classList.remove('hidden');
    wbUndoBtn.classList.remove('hidden');
    wbToastText.textContent = '已发 ' + item.instance + ' ' + item.ticket + ' · ' + secondsLeft + 's · 可撤销';
  }

  function dispatchDecision(optKey) {
    var item = getSelectedItem();
    if (!item) return;
    var idx = queue.indexOf(item);
    var opt = item.options[0];
    for (var i = 0; i < item.options.length; i++) {
      if (item.options[i].key === optKey) { opt = item.options[i]; break; }
    }

    commitPendingUndo();
    queue.splice(idx, 1);
    sentHistory.push({ instance: item.instance, ticket: item.ticket, optLabel: opt.label });
    selectedId = queue[idx] ? queue[idx].id : (queue[0] ? queue[0].id : '');

    var seconds = 5;
    showUndoToast(item, opt.label, seconds);
    var timer = setInterval(function () {
      seconds -= 1;
      if (seconds <= 0) {
        commitPendingUndo();
      } else if (pendingUndo) {
        pendingUndo.seconds = seconds;
        showUndoToast(item, opt.label, seconds);
      }
    }, 1000);

    pendingUndo = { item: item, index: idx, optLabel: opt.label, seconds: seconds, timer: timer };
    renderWorkbench();
  }

  if (wbUndoBtn) {
    wbUndoBtn.addEventListener('click', function () {
      if (!pendingUndo) return;
      var restored = pendingUndo;
      clearInterval(restored.timer);
      pendingUndo = null;
      queue.splice(Math.min(restored.index, queue.length), 0, restored.item);
      sentHistory.pop();
      selectedId = restored.item.id;
      if (wbToast && wbToastText) {
        wbToastText.textContent = '已撤销 ' + restored.item.instance + ' ' + restored.item.ticket + '，已放回待拍板队列';
        wbUndoBtn.classList.add('hidden');
        setTimeout(function () {
          if (!pendingUndo && wbToast) wbToast.classList.add('hidden');
        }, 1800);
      }
      renderWorkbench();
    });
  }

  if (wbQlClose) {
    wbQlClose.addEventListener('click', function () {
      quickLookOpen = false;
      renderWorkbench();
    });
  }

  if (wbQueueList) {
    wbQueueList.addEventListener('click', function (e) {
      var btn = e.target.closest('[data-wb-select]');
      if (!btn) return;
      selectedId = btn.getAttribute('data-wb-select');
      renderWorkbench();
    });
  }

  if (wbStage) {
    wbStage.addEventListener('click', function (e) {
      if (e.target.closest('#wb-replay-btn')) {
        commitPendingUndo();
        queue = INITIAL_DECISIONS.map(function (d) { return Object.assign({}, d); });
        selectedId = queue[0].id;
        sentHistory = [];
        quickLookOpen = false;
        renderWorkbench();
        return;
      }
      if (e.target.closest('[data-wb-toggle-ql]')) {
        quickLookOpen = !quickLookOpen;
        renderWorkbench();
        return;
      }
      var directBtn = e.target.closest('[data-wb-direct]');
      if (directBtn) {
        e.stopPropagation();
        dispatchDecision(directBtn.getAttribute('data-wb-direct'));
        return;
      }
      if (e.target.closest('[data-wb-send-selected]')) {
        var cur = getSelectedItem();
        if (cur) dispatchDecision(selectedOptByDecision[cur.id] || cur.options[0].key);
        return;
      }
      var optEl = e.target.closest('[data-wb-opt]');
      if (optEl) {
        var curItem = getSelectedItem();
        if (curItem) {
          selectedOptByDecision[curItem.id] = optEl.getAttribute('data-wb-opt');
          renderWorkbench();
        }
      }
    });
  }

  // ---------- View 2 Data: In-Flight Watchdog Overview ----------
  var OVERVIEW_INSTANCES = [
    {
      name: 'director',
      badgeHtml: '<span class="h-badge h-meta">[总管]</span>',
      cwd: '~/workspace',
      tasks: [
        { id: 'D-01', title: '统筹 3 个领域大管家 · 今日派单 4 项（0 撞单）', badgeCls: 'w-active', badgeText: '运行中' }
      ],
      audits: [
        '14:32 · devlead_task_dispatch -> frontend (Message Center 立即唤醒)',
        '14:18 · devlead_task_dispatch -> backend (T8-2)',
        '13:55 · SQLite WAL v8 L1 实例名录自动刷新（4 实例）'
      ]
    },
    {
      name: 'frontend',
      badgeHtml: '',
      cwd: '~/apps/checkout-web',
      tasks: [
        {
          id: 'T5-1',
          title: 'T5-1 支付按钮防连点与幂等键',
          badgeCls: 'w-ready',
          badgeText: '待验收',
          summary: 'reports/T5-1.summary.md：已补齐 client_idempotency_key 与双次点击守卫；单测 18/18 通过，验证级别 RUNTIME_VERIFIED。'
        },
        { id: 'T5-2', title: 'T5-2 购物车优惠券算价重构', badgeCls: 'w-stalled', badgeText: '疑似停滞 · 31m' },
        { id: 'T5-3', title: 'T5-3 结算页 E2E 回归验证', badgeCls: 'w-blocked', badgeText: '等 T5-2' }
      ],
      audits: [
        '14:33 · decide #1042 方案 A 已发送并核销',
        '14:19 · devlead_reviewer 1 轮收敛（APPROVE_WITH_NITS）· T5-1 待验收',
        '14:02 · devlead_worker 启动 T5-2（超 25m 阈值自动告警）'
      ]
    },
    {
      name: 'backend',
      badgeHtml: '<span class="h-badge h-claude">Claude</span>',
      cwd: '~/services/auth-api',
      tasks: [
        { id: 'T8-1', title: 'T8-1 JWT 密钥轮换集成测试', badgeCls: 'w-active', badgeText: '正常 · 9m' },
        { id: 'T8-2', title: 'T8-2 刷新令牌宽限窗口灰度开关', badgeCls: 'w-next', badgeText: '前置已清 · 可启动' }
      ],
      audits: [
        '14:26 · Message Center 投递并核销工作台拍板 #2091',
        '14:10 · 内核归属锁更新（Claude Code 接管）'
      ]
    },
    {
      name: 'infra',
      badgeHtml: '<span class="h-badge h-codex">Codex</span>',
      cwd: '~/infra/ci-pipelines',
      tasks: [
        {
          id: 'T3-1',
          title: 'T3-1 Docker 构建层与 lockfile 缓存拆分',
          badgeCls: 'w-ready',
          badgeText: '待验收',
          summary: 'reports/T3-1.summary.md：PR 流水线耗时由 8m40s 降至 2m55s，命中率 91%，验证级别 TEST_VERIFIED。'
        }
      ],
      audits: [
        '14:29 · watchdog 标出 T3-1 待验收',
        '14:04 · Codex Hook 增量扫描完成'
      ]
    }
  ];

  var openAudits = { frontend: true };
  var openSummaries = {};
  var ovGrid = document.getElementById('ov-grid');

  function renderOverview() {
    if (!ovGrid) return;
    ovGrid.innerHTML = OVERVIEW_INSTANCES.map(function (inst) {
      var tasksHtml = inst.tasks.map(function (t) {
        var peekBtn = t.summary
          ? '<button type="button" class="ov-peek-btn" data-ov-summary="' + escapeHtml(t.id) + '">' + (openSummaries[t.id] ? '收起简报' : '看简报') + '</button>'
          : '';
        var summaryBox = (t.summary && openSummaries[t.id])
          ? '<div class="ov-summary-box">' + escapeHtml(t.summary) + '</div>'
          : '';
        return (
          '<div>' +
            '<div class="ov-task-row">' +
              '<span class="ov-task-title">' + escapeHtml(t.title) + '</span>' +
              '<div class="ov-task-actions">' +
                '<span class="w-badge ' + t.badgeCls + '">' + escapeHtml(t.badgeText) + '</span>' +
                peekBtn +
              '</div>' +
            '</div>' +
            summaryBox +
          '</div>'
        );
      }).join('');

      var isAuditOpen = Boolean(openAudits[inst.name]);
      var auditHtml = isAuditOpen
        ? '<ul class="ov-audit-list">' + inst.audits.map(function (a) { return '<li>' + escapeHtml(a) + '</li>'; }).join('') + '</ul>'
        : '';

      return (
        '<div class="ov-card">' +
          '<div class="ov-card-head">' +
            '<div class="ov-inst-left">' +
              '<span class="ov-inst-name">' + escapeHtml(inst.name) + '</span>' +
              inst.badgeHtml +
            '</div>' +
            '<span class="ov-cwd">' + escapeHtml(inst.cwd) + '</span>' +
          '</div>' +
          '<div class="ov-tasks">' + tasksHtml + '</div>' +
          '<button type="button" class="ov-audit-toggle" data-ov-audit="' + escapeHtml(inst.name) + '">' +
            (isAuditOpen ? '▾ 收起最近流转记录（SQLite 审计表）' : '▸ 展开最近流转记录（SQLite 审计表 · ' + inst.audits.length + ' 条）') +
          '</button>' +
          auditHtml +
        '</div>'
      );
    }).join('');
  }

  if (ovGrid) {
    ovGrid.addEventListener('click', function (e) {
      var sumBtn = e.target.closest('[data-ov-summary]');
      if (sumBtn) {
        var tid = sumBtn.getAttribute('data-ov-summary');
        openSummaries[tid] = !openSummaries[tid];
        renderOverview();
        return;
      }
      var audBtn = e.target.closest('[data-ov-audit]');
      if (audBtn) {
        var name = audBtn.getAttribute('data-ov-audit');
        openAudits[name] = !openAudits[name];
        renderOverview();
      }
    });
  }

  // ---------- View 3 Data: Meta-Lead Dispatch & Anti-Collision ----------
  var META_SCENARIOS = [
    {
      id: 'apple-pay',
      prompt: '「给结算页加 Apple Pay，同时补齐服务端回调验签和 CI 回归流水线」',
      routingNote: '读取 dev-lead.db L1 名录（仅 1 行/实例，硬闸门禁止跨实例通读），按目录与关键词命中 3 个领域大管家',
      targets: [
        {
          inst: 'frontend',
          harness: '',
          task: 'T21 · 接入 Apple Pay 按钮、可用性检测与降级提示',
          guard: '可写边界：src/checkout/** · Message Center 立即唤醒'
        },
        {
          inst: 'backend',
          harness: 'Claude',
          task: 'T22 · 实现苹果回调验签与幂等入账接口',
          guard: '可写边界：services/pay/** · 依赖 after:T21 联调契约'
        },
        {
          inst: 'infra',
          harness: 'Codex',
          task: 'T23 · 新增沙盒支付 E2E 流水线与密钥门禁检查',
          guard: '可写边界：.github/workflows/** · 依赖 after:T22'
        }
      ],
      antiCollision: '三道防撞单护栏：① Go 原生 Hook 白名单（P95 4.6–5.0ms）+ 活跃 UNIQUE(ext_ref) 与 Lease(epoch) 拦截重复接单和旧窗越权写入；② after:T21 / after:T22 依赖链由 Watchdog 自动标灰阻塞，前置未清绝不抢跑；③ policy.evaluate 语义硬权限合并，任何项目规则无法放宽本机 local.md 设备禁区。'
    },
    {
      id: 'auth-401',
      prompt: '「排查登录 401 偶发掉线，同步修前端续期弹窗和灰度监控告警」',
      routingNote: '通过 core/router.py 匹配关键词「401」「登录」「告警」，拆成 3 条互不干扰的子工单并经 Message Center 统一派发唤醒',
      targets: [
        {
          inst: 'backend',
          harness: 'Claude',
          task: 'T31 · 定位刷新令牌并发竞争并上线 5s 宽限窗口',
          guard: '可写边界：services/auth/** · Message Center 唤醒 Claude'
        },
        {
          inst: 'frontend',
          harness: '',
          task: 'T32 · 优化 401 无感续期重试与登录过期引导弹窗',
          guard: '可写边界：src/auth/** · 依赖 after:T31 接口契约'
        },
        {
          inst: 'infra',
          harness: 'Codex',
          task: 'T33 · 补齐 401 突发率 Prometheus 规则与回归校验',
          guard: '可写边界：monitoring/** · 离线由 mc_passive_drain 拾取'
        }
      ],
      antiCollision: '三道防撞单机制：① 总管只下发任务与验收标准，PreToolUse 硬闸门仅允许总管只读他人简报；② 派单经 MCP devlead_task_dispatch / core/cli.py dispatch 走 Message Center 立即唤醒在线端，离线或 Cursor 由 Hook mc_passive_drain 条件 CAS 原子拾取，不再双写旧 inbox；③ L2 收完活由 devlead_reviewer 1 轮收敛验收，只回传 ≤ 8 行简报与 SHA-256 evidence_id。'
    }
  ];

  var activeMetaId = META_SCENARIOS[0].id;
  var metaSamplesEl = document.getElementById('meta-samples');
  var metaStageEl = document.getElementById('meta-stage');

  function renderMeta() {
    if (!metaSamplesEl || !metaStageEl) return;
    metaSamplesEl.innerHTML = META_SCENARIOS.map(function (s) {
      var act = s.id === activeMetaId ? ' active' : '';
      return '<button type="button" class="meta-sample-btn' + act + '" data-meta-sample="' + escapeHtml(s.id) + '">' + escapeHtml(s.prompt) + '</button>';
    }).join('');

    var cur = META_SCENARIOS[0];
    for (var i = 0; i < META_SCENARIOS.length; i++) {
      if (META_SCENARIOS[i].id === activeMetaId) { cur = META_SCENARIOS[i]; break; }
    }

    var cardsHtml = cur.targets.map(function (t) {
      return (
        '<div class="meta-l2-card dispatched">' +
          '<div class="meta-l2-top">' +
            '<span class="meta-l2-name">L2 · ' + escapeHtml(t.inst) + '</span>' +
            renderHarnessBadge(t.harness) +
          '</div>' +
          '<p class="meta-l2-task">' + escapeHtml(t.task) + '</p>' +
          '<div class="meta-l2-guard">' + escapeHtml(t.guard) + '</div>' +
        '</div>'
      );
    }).join('');

    metaStageEl.innerHTML =
      '<div class="meta-flow">' +
        '<div class="meta-tier meta-tier-l1">' +
          '<div class="meta-tier-head">' +
            '<span class="meta-tier-title">L1 总管 · director <span class="h-badge h-meta">[总管]</span></span>' +
            '<span class="meta-tier-note">devlead_task_dispatch / core/cli.py dispatch</span>' +
          '</div>' +
          '<p class="meta-tier-desc">' + escapeHtml(cur.routingNote) + '</p>' +
        '</div>' +
        '<div class="meta-l2-grid">' + cardsHtml + '</div>' +
        '<div class="meta-guard-bar"><strong>防串台与硬闸门机制：</strong>' + escapeHtml(cur.antiCollision) + '</div>' +
      '</div>';
  }

  if (metaSamplesEl) {
    metaSamplesEl.addEventListener('click', function (e) {
      var btn = e.target.closest('[data-meta-sample]');
      if (!btn) return;
      activeMetaId = btn.getAttribute('data-meta-sample');
      renderMeta();
    });
  }

  // Demo Mode Switching
  function setDemoTab(tabKey) {
    activeDemoTab = tabKey;
    modeTabs.forEach(function (t) {
      var on = t.getAttribute('data-demo-tab') === tabKey;
      t.classList.toggle('active', on);
      t.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    demoPanes.forEach(function (p) {
      p.classList.toggle('hidden', p.getAttribute('data-demo-pane') !== tabKey);
    });
    updateChromeHeader();
  }

  modeTabs.forEach(function (t) {
    t.addEventListener('click', function () {
      setDemoTab(t.getAttribute('data-demo-tab'));
    });
  });

  // Initial render of all 3 interactive views
  renderWorkbench();
  renderOverview();
  renderMeta();
  setDemoTab('workbench');
})();
