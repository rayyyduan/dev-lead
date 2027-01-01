(function () {
  'use strict';

  var rootEl = document.documentElement;
  var themeBtn = document.getElementById('theme-toggle');
  var heroImg = document.getElementById('hero-shot-img');
  var heroCaption = document.getElementById('hero-shot-caption');
  var shotTabs = Array.prototype.slice.call(document.querySelectorAll('[data-shot]'));
  var SHOTS = {
    decisions: {
      light: 'assets/panel-decisions-light.png',
      dark: 'assets/panel-decisions-dark.png',
      alt: 'dev-lead 待拍板决策工作台实拍界面',
      caption: '多个项目汇总到同一张面板，直接点选拍板'
    },
    overview: {
      light: 'assets/panel-overview-light.png',
      dark: 'assets/panel-overview-dark.png',
      alt: 'dev-lead 多项目在途总览实拍界面',
      caption: '所有在途任务与简报集中一屏，状态随时可查'
    }
  };
  var activeShot = 'decisions';

  function getTheme() { return rootEl.getAttribute('data-theme') === 'dark' ? 'dark' : 'light'; }

  function syncImages() {
    var theme = getTheme();
    var shot = SHOTS[activeShot] || SHOTS.decisions;
    if (heroImg) {
      heroImg.setAttribute('data-img-light', shot.light);
      heroImg.setAttribute('data-img-dark', shot.dark);
      heroImg.src = shot[theme];
      heroImg.alt = shot.alt;
    }
    if (heroCaption) heroCaption.textContent = shot.caption;
    document.querySelectorAll('img[data-img-light][data-img-dark]').forEach(function (img) {
      if (img !== heroImg) img.src = img.getAttribute(theme === 'dark' ? 'data-img-dark' : 'data-img-light');
    });
  }

  function setTheme(theme, persist) {
    rootEl.setAttribute('data-theme', theme);
    if (themeBtn) {
      var label = theme === 'dark' ? '切换至浅色主题' : '切换至深色主题';
      themeBtn.setAttribute('aria-label', label);
      themeBtn.setAttribute('title', label);
    }
    syncImages();
    if (persist) { try { localStorage.setItem('dev-lead-site-theme', theme); } catch (e) {} }
  }

  setTheme(getTheme(), false);
  if (themeBtn) themeBtn.addEventListener('click', function () { setTheme(getTheme() === 'dark' ? 'light' : 'dark', true); });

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

  shotTabs.forEach(function (btn) {
    btn.addEventListener('click', function () {
      var next = btn.getAttribute('data-shot');
      if (!SHOTS[next] || next === activeShot) return;
      activeShot = next;
      shotTabs.forEach(function (t) {
        var on = t.getAttribute('data-shot') === activeShot;
        t.classList.toggle('active', on);
        t.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      syncImages();
    });
  });

  function copyText(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var ta = document.createElement('textarea');
      ta.value = text; ta.setAttribute('readonly', ''); ta.style.cssText = 'position:fixed;opacity:0';
      document.body.appendChild(ta); ta.select();
      try { var ok = document.execCommand('copy'); document.body.removeChild(ta); ok ? resolve() : reject(new Error('copy')); }
      catch (err) { document.body.removeChild(ta); reject(err); }
    });
  }

  document.addEventListener('click', function (e) {
    var btn = e.target.closest('[data-copy-target]');
    var target = btn && document.getElementById(btn.getAttribute('data-copy-target'));
    if (!target) return;
    copyText((target.textContent || '').trim()).then(function () {
      btn.textContent = '已复制'; btn.classList.add('copied');
      setTimeout(function () { btn.textContent = '复制'; btn.classList.remove('copied'); }, 1600);
    }).catch(function () {});
  });

  var menuBtn = document.getElementById('landing-menu-btn');
  var drawer = document.getElementById('landing-drawer');
  var backdrop = document.getElementById('drawer-backdrop');
  function setDrawerOpen(open) {
    if (!drawer || !backdrop || !menuBtn) return;
    drawer.classList.toggle('hidden', !open);
    backdrop.classList.toggle('hidden', !open);
    menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
  if (menuBtn) menuBtn.addEventListener('click', function () { setDrawerOpen(drawer.classList.contains('hidden')); });
  if (backdrop) backdrop.addEventListener('click', function () { setDrawerOpen(false); });
  if (drawer) drawer.addEventListener('click', function (e) { if (e.target.closest('a')) setDrawerOpen(false); });
})();
