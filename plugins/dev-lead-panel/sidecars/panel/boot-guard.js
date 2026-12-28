/* Classic non-module boot guard: catches ESM load errors, top-level exceptions, and 5s boot timeouts. */
(function () {
  var BOOT_TIMEOUT_MS = 5000;
  var booted = false;
  var hasError = false;
  var watchdogId = null;
  var customRetryHandler = null;
  var pendingFailure = null;
  var buttonsBound = false;
  var scriptBound = false;

  window.__DEV_LEAD_PANEL_BOOTED__ = false;

  function $(id) {
    return document.getElementById(id);
  }

  function scrubDetail(raw) {
    var text = String(raw || '')
      .replace(/([?&#](?:access_)?token=)[^&#\s]+/gi, '$1***')
      .replace(/\s+/g, ' ')
      .trim();
    if (text.length > 240) {
      return text.slice(0, 237) + '…';
    }
    return text;
  }

  function hideSiblingViews() {
    var ids = ['empty-state', 'triage-view', 'overview-view', 'mobile-view', 'queue-rail', 'wide-quicklook', 'plugin-drawer-wrap'];
    for (var i = 0; i < ids.length; i += 1) {
      var el = $(ids[i]);
      if (el) el.classList.add('hidden');
    }
  }

  function clearWatchdog() {
    if (watchdogId !== null) {
      clearTimeout(watchdogId);
      watchdogId = null;
    }
  }

  function bindActionButtons() {
    if (buttonsBound) return;
    var reloadBtn = $('btn-boot-reload');
    var retryBtn = $('btn-boot-retry');
    if (!reloadBtn && !retryBtn) return;
    buttonsBound = true;
    if (reloadBtn) {
      reloadBtn.addEventListener('click', function () {
        window.location.reload();
      });
    }
    if (retryBtn) {
      retryBtn.addEventListener('click', function () {
        if (typeof customRetryHandler === 'function') {
          var fn = customRetryHandler;
          fn();
        } else {
          window.location.reload();
        }
      });
    }
  }

  function renderFailure(title, detail, opts) {
    var bootState = $('boot-state');
    if (!bootState) {
      pendingFailure = { title: title, detail: detail, opts: opts || {} };
      return;
    }
    bindActionButtons();
    hideSiblingViews();
    var titleEl = $('boot-title');
    var detailEl = $('boot-detail');
    var actionsEl = $('boot-actions');
    var retryBtn = $('btn-boot-retry');
    var reloadBtn = $('btn-boot-reload');

    bootState.classList.remove('hidden');
    bootState.classList.add('is-error');
    if (titleEl) titleEl.textContent = title || '面板加载失败';

    var cleanDetail = scrubDetail(detail);
    if (detailEl) {
      detailEl.textContent = cleanDetail;
      detailEl.classList.toggle('hidden', !cleanDetail);
    }

    customRetryHandler = opts && typeof opts.onRetry === 'function' ? opts.onRetry : null;
    if (retryBtn) {
      retryBtn.textContent = (opts && opts.retryLabel) || '重试';
      retryBtn.classList.toggle('hidden', !customRetryHandler);
    }
    if (reloadBtn) {
      reloadBtn.textContent = (opts && opts.reloadLabel) || '重新加载';
    }
    if (actionsEl) {
      actionsEl.classList.remove('hidden');
    }
  }

  function showBootFailure(title, detail, opts) {
    if (booted) return;
    hasError = true;
    clearWatchdog();
    renderFailure(title, detail, opts);
  }

  function showBootLoading(title) {
    if (booted) return;
    hasError = false;
    pendingFailure = null;
    customRetryHandler = null;
    var bootState = $('boot-state');
    hideSiblingViews();
    if (bootState) {
      bootState.classList.remove('hidden');
      bootState.classList.remove('is-error');
    }
    var titleEl = $('boot-title');
    var detailEl = $('boot-detail');
    var actionsEl = $('boot-actions');
    if (titleEl) titleEl.textContent = title || '正在加载面板…';
    if (detailEl) {
      detailEl.textContent = '';
      detailEl.classList.add('hidden');
    }
    if (actionsEl) actionsEl.classList.add('hidden');
    startWatchdog();
  }

  function startWatchdog() {
    clearWatchdog();
    if (booted) return;
    watchdogId = setTimeout(function () {
      watchdogId = null;
      if (!booted && !hasError) {
        showBootFailure('面板加载超时', '5 秒内未完成首屏初始化，请点击重新加载');
      }
    }, BOOT_TIMEOUT_MS);
  }

  function onAppScriptError(target) {
    var scriptEl = target && target.getAttribute ? target : $('panel-app-script');
    var src = (scriptEl && scriptEl.getAttribute && scriptEl.getAttribute('src')) || '/app.bundle.js';
    var proto = (window.location && window.location.protocol) || '';
    var suffix = proto ? '（' + proto + '，服务可能已重启或连接中断）' : '（服务可能已重启或连接中断）';
    showBootFailure('面板脚本加载失败', '无法加载 ' + src + suffix);
  }

  function onWindowError(ev) {
    if (booted) return;
    var target = ev && ev.target;
    if (target && target.id === 'panel-app-script') {
      onAppScriptError(target);
      return;
    }
    var errObj = ev && ev.error;
    var msg = (errObj && (errObj.message || String(errObj))) || (ev && ev.message) || '';
    if (msg) {
      showBootFailure('面板初始化异常', msg);
    }
  }

  function onUnhandledRejection(ev) {
    if (booted) return;
    var reason = ev && ev.reason;
    var msg = (reason && (reason.message || String(reason))) || '未处理的异步异常';
    showBootFailure('面板初始化异常', msg);
  }

  function bindScriptElement() {
    if (scriptBound) return;
    var scriptEl = $('panel-app-script');
    if (!scriptEl) return;
    scriptBound = true;
    scriptEl.addEventListener('error', function () {
      onAppScriptError(scriptEl);
    });
  }

  function onDomReady() {
    bindActionButtons();
    bindScriptElement();
    if (pendingFailure && !booted) {
      var item = pendingFailure;
      pendingFailure = null;
      renderFailure(item.title, item.detail, item.opts);
    }
  }

  window.__DEV_LEAD_PANEL_MARK_BOOTED__ = function () {
    if (booted) return;
    booted = true;
    window.__DEV_LEAD_PANEL_BOOTED__ = true;
    pendingFailure = null;
    customRetryHandler = null;
    clearWatchdog();
    var bootState = $('boot-state');
    if (bootState) bootState.classList.add('hidden');
    window.removeEventListener('error', onWindowError, true);
    window.removeEventListener('unhandledrejection', onUnhandledRejection);
  };

  window.__DEV_LEAD_PANEL_SHOW_BOOT_ERROR__ = function (title, detail, opts) {
    showBootFailure(title, detail, opts);
  };

  window.__DEV_LEAD_PANEL_SET_BOOT_LOADING__ = function (title) {
    showBootLoading(title);
  };

  window.addEventListener('error', onWindowError, true);
  window.addEventListener('unhandledrejection', onUnhandledRejection);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', onDomReady);
  }
  onDomReady();
  startWatchdog();
})();
