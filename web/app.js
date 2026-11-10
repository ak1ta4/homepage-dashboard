(() => {
  // Served by the local agent → same origin. Anywhere else (browser extension, GitHub Pages)
  // → talk to the agent on this machine directly; without it the page degrades gracefully.
  const AGENT = 'http://127.0.0.1:47800';
  const API = location.origin === AGENT || location.origin === 'http://localhost:47800' ? '' : AGENT;
  const IS_WEB = location.protocol === 'https:' || location.protocol === 'http:';
  // Wallpaper Engine (wallpaper/index.html loads ?mode=wallpaper): it forwards the mouse but
  // never the keyboard, so search, bookmarks and text inputs are hidden.
  const WALLPAPER = new URLSearchParams(location.search).get('mode') === 'wallpaper';
  if (WALLPAPER) document.documentElement.classList.add('wallpaper');
  // ?demo: fictional machine, track, tasks and bookmarks; no agent, no saving.
  // Used for the README screenshots and the GitHub Pages preview.
  const DEMO = new URLSearchParams(location.search).has('demo');
  // Default location; override locally in config.json (served by the agent, git-ignored).
  let WX = { city: 'Madrid', region: 'Spain', lat: 40.4168, lon: -3.7038 };

  const $ = id => document.getElementById(id);
  const pad = n => String(n).padStart(2, '0');
  const setText = (id, v) => { const el = $(id); if (el.textContent !== String(v)) el.textContent = v; };

  const fillSegs = (el, ratio) => {
    const n = +el.dataset.n;
    if (el.children.length !== n) el.innerHTML = '<i></i>'.repeat(n);
    const on = Math.round(Math.max(0, Math.min(1, ratio)) * n);
    [...el.children].forEach((s, i) => s.classList.toggle('on', i < on));
  };

  // ---------- Search ----------
  const form = $('search'), q = $('q');
  const URL_RE = /^(https?:\/\/)?[\w-]+(\.[\w-]+)+(:\d+)?(\/\S*)?$/i;
  const isUrlish = v => !/\s/.test(v) && URL_RE.test(v);
  const toUrl = v => /^https?:\/\//i.test(v) ? v : 'https://' + v;
  const googleUrl = v => 'https://www.google.com/search?q=' + encodeURIComponent(v);

  // Recent searches stay in this browser only (localStorage).
  const RECENT_KEY = 'home-recent';
  const readRecent = () => { try { return JSON.parse(localStorage.getItem(RECENT_KEY)) || []; } catch { return []; } };
  const writeRecent = r => { try { localStorage.setItem(RECENT_KEY, JSON.stringify(r.slice(0, 50))); } catch {} };
  const remember = v => writeRecent([v, ...readRecent().filter(x => x.toLowerCase() !== v.toLowerCase())]);
  const forget = v => writeRecent(readRecent().filter(x => x !== v));

  form.addEventListener('submit', e => {
    const v = q.value.trim();
    closeSugg();
    if (!v) { e.preventDefault(); return; }
    // Looks like a URL → go there directly instead of searching.
    if (isUrlish(v)) { e.preventDefault(); location.href = toUrl(v); return; }
    remember(v);
  });

  // ---------- Autocomplete ----------
  const sugg = $('sugg');
  const remoteCache = new Map();
  let items = [], sel = -1, typed = '', reqId = 0, timer = 0;
  const ICONS = {
    google: '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.5"/><path d="M10.5 10.5 14 14"/></svg>',
    recent: '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M8 4.5V8l2.5 1.5"/></svg>',
    url: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8h10M9 4l4 4-4 4"/></svg>',
  };
  const KIND = { google: 'Google', recent: 'Recent', bookmark: 'Bookmark', url: 'Go to' };

  // Bookmarks rank first. A prefix match on the name or domain carries `fill`,
  // the text used for inline autofill ("ani" → "anilist").
  const bookmarkMatches = lv => {
    const out = [];
    for (const b of data.bookmarks) {
      const shown = b.name || hostOf(b.url), name = shown.toLowerCase(), host = hostOf(b.url);
      let score = -1, fill = null;
      if (name.startsWith(lv)) { score = 0; fill = shown; }
      else if (host.startsWith(lv)) { score = 1; fill = host; }
      else if (name.split(/\s+/).some(w => w.startsWith(lv))) score = 2;
      else if (host.includes('.' + lv)) score = 3;
      if (score >= 0) out.push({ kind: 'bookmark', text: shown, sub: host, url: b.url, fill, score });
    }
    return out.sort((a, b) => a.score - b.score).slice(0, 3);
  };
  const localMatches = v => {
    const lv = v.toLowerCase();
    const out = bookmarkMatches(lv);
    if (isUrlish(v)) out.push({ kind: 'url', text: v, url: toUrl(v) });
    readRecent().filter(r => r.toLowerCase().startsWith(lv) && r.toLowerCase() !== lv)
      .slice(0, 2).forEach(r => out.push({ kind: 'recent', text: r }));
    return out;
  };
  // The bookmark Enter opens when nothing is selected with the arrows.
  const autofill = () => {
    const it = items[0];
    if (sel !== -1 || !it || it.kind !== 'bookmark' || !it.fill) return null;
    if (typed !== typed.trimStart() || typed.trim().length < 2) return null;
    return it.fill.toLowerCase().startsWith(typed.toLowerCase()) ? it : null;
  };
  const merge = (v, remote) => {
    const local = localMatches(v);
    const seen = new Set([v.toLowerCase(), ...local.map(i => i.text.toLowerCase())]);
    const g = remote.filter(s => !seen.has(s.toLowerCase())).map(text => ({ kind: 'google', text }));
    return [...local, ...g].slice(0, 8);
  };

  const ghostRest = () => {
    if (sel !== -1 || !typed.trim() || q.selectionStart !== q.value.length) return '';
    const af = autofill();
    if (af) return af.fill.slice(typed.length);
    const lt = typed.toLowerCase();
    const it = items.find(i => (i.kind === 'google' || i.kind === 'recent')
      && i.text.toLowerCase().startsWith(lt) && i.text.length > typed.length);
    return it ? it.text.slice(typed.length) : '';
  };
  const renderGhost = () => {
    const rest = q.scrollWidth > q.clientWidth ? '' : ghostRest();
    $('ghost-typed').textContent = rest ? q.value : '';
    $('ghost-rest').textContent = rest;
  };
  const mark = () => {
    const af = autofill();
    [...sugg.children].forEach((li, i) => {
      li.setAttribute('aria-selected', i === sel);
      li.classList.toggle('is-default', !!af && i === 0);
    });
    if (sel >= 0) q.setAttribute('aria-activedescendant', 'sugg-' + sel);
    else q.removeAttribute('aria-activedescendant');
  };
  const renderSugg = () => {
    sugg.textContent = '';
    const lv = typed.toLowerCase();
    items.forEach((it, i) => {
      const li = el('li');
      li.id = 'sugg-' + i;
      li.setAttribute('role', 'option');
      const ico = el('span', it.kind === 'bookmark' ? 's-ico mono' : 's-ico');
      if (it.kind === 'bookmark') ico.textContent = it.text.charAt(0);
      else ico.innerHTML = ICONS[it.kind];
      const txt = el('span', 's-text');
      if (it.kind !== 'bookmark' && lv && it.text.toLowerCase().startsWith(lv)) {
        txt.append(el('span', 'typed', it.text.slice(0, typed.length)), it.text.slice(typed.length));
      } else txt.textContent = it.text;
      if (it.sub) txt.append(el('span', 's-sub', it.sub));
      li.append(ico, txt, el('span', 's-kind', KIND[it.kind]));
      li.addEventListener('mousedown', e => { e.preventDefault(); choose(it, e.ctrlKey || e.shiftKey || e.button === 1); });
      li.addEventListener('mousemove', () => { if (sel !== i) { sel = i; mark(); renderGhost(); } });
      sugg.append(li);
    });
    sugg.hidden = !items.length;
    q.setAttribute('aria-expanded', items.length > 0);
    mark(); renderGhost();
  };
  function closeSugg() {
    clearTimeout(timer); reqId++;
    items = []; sel = -1;
    renderSugg();
  }

  // Without the agent (e.g. GitHub Pages) fall back to Google Suggest's JSONP mode.
  let jsonpSeq = 0;
  const jsonpSuggest = v => new Promise(resolve => {
    const cb = `__sugg${++jsonpSeq}`, s = document.createElement('script');
    const done = list => { delete window[cb]; s.remove(); clearTimeout(t); resolve(list); };
    const t = setTimeout(() => done([]), 2500);
    window[cb] = d => done(Array.isArray(d && d[1]) ? d[1].filter(x => typeof x === 'string').slice(0, 8) : []);
    s.onerror = () => done([]);
    s.src = 'https://suggestqueries.google.com/complete/search?client=firefox&hl=es&ie=utf-8&oe=utf-8'
      + `&callback=${cb}&q=${encodeURIComponent(v)}`;
    document.head.append(s);
  });
  const fetchRemote = async v => {
    if (remoteCache.has(v)) return remoteCache.get(v);
    let list = null;
    if (agentOk || !IS_WEB) {
      try {
        const r = await fetch(`${API}/api/suggest?q=${encodeURIComponent(v)}`, { cache: 'no-store' });
        const j = r.ok ? await r.json() : null;
        if (Array.isArray(j)) list = j;
      } catch {}
    }
    if (!list && IS_WEB) list = await jsonpSuggest(v);
    list = list || [];
    remoteCache.set(v, list);
    return list;
  };
  const update = () => {
    typed = q.value; sel = -1;
    const v = typed.trim();
    if (!v) { closeSugg(); return; }
    items = merge(v, remoteCache.get(v) || []); // local results show instantly
    renderSugg();
    clearTimeout(timer);
    const id = ++reqId;
    timer = setTimeout(async () => {
      const remote = await fetchRemote(v);
      if (id !== reqId) return; // a newer keystroke won
      items = merge(v, remote);
      renderSugg();
    }, 120);
  };
  const choose = (it, newTab) => {
    closeSugg();
    if (it.url) { if (newTab) window.open(it.url, '_blank', 'noopener'); else location.href = it.url; return; }
    q.value = it.text;
    if (newTab) { remember(it.text); window.open(googleUrl(it.text), '_blank', 'noopener'); }
    else form.requestSubmit();
  };

  q.addEventListener('input', update);
  q.addEventListener('focus', () => { if (q.value.trim()) update(); });
  q.addEventListener('blur', closeSugg);
  q.addEventListener('keyup', e => { if (e.key.startsWith('Arrow') || e.key === 'Home' || e.key === 'End') renderGhost(); });
  q.addEventListener('click', renderGhost);
  q.addEventListener('keydown', e => {
    const open = items.length > 0;
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && open) {
      e.preventDefault();
      const n = items.length;
      sel = e.key === 'ArrowDown' ? (sel + 1 >= n ? -1 : sel + 1) : (sel - 1 < -1 ? n - 1 : sel - 1);
      q.value = sel === -1 || items[sel].kind === 'bookmark' ? typed : items[sel].text;
      mark(); renderGhost();
    } else if (e.key === 'Enter' && (sel >= 0 || autofill())) {
      e.preventDefault();
      choose(sel >= 0 ? items[sel] : autofill(), e.ctrlKey || e.shiftKey);
    } else if (e.key === 'Tab' || (e.key === 'ArrowRight' && q.selectionStart === q.value.length)) {
      const rest = ghostRest();
      if (rest) { e.preventDefault(); q.value += rest; update(); }
    } else if (e.key === 'Escape' && open) {
      e.preventDefault(); e.stopPropagation();
      q.value = typed;
      closeSugg();
    } else if (e.key === 'Delete' && e.shiftKey && sel >= 0 && items[sel].kind === 'recent') {
      e.preventDefault();
      forget(items[sel].text);
      items.splice(sel, 1); sel = -1; q.value = typed;
      renderSugg();
    }
  });
  document.addEventListener('keydown', e => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const a = document.activeElement;
    const typing = a && a.tagName === 'INPUT';
    if (e.key === 'Escape' && typing) { if (a === q) q.value = ''; a.blur(); return; }
    if (typing) return;
    if (e.key === '/') { e.preventDefault(); q.focus(); }
    else if (e.key === 't' || e.key === 'T') { e.preventDefault(); $('todo-input').focus(); }
    else if (e.key === 'f' || e.key === 'F') { e.preventDefault(); toggleFullscreen(); }
    else if (/^[0-9]$/.test(e.key)) {
      const b = data.bookmarks[e.key === '0' ? 9 : +e.key - 1]; // 1–9, 0 = 10th
      if (b) location.href = b.url;
    }
  });

  // ---------- Fullscreen ----------
  // Element fullscreen (Fullscreen API), unlike F11, never reveals the browser's
  // toolbar / URL bar when the pointer reaches the screen edge.
  const toggleFullscreen = () => {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else document.documentElement.requestFullscreen({ navigationUI: 'hide' }).catch(() => {});
  };
  const renderFullscreen = () => {
    const on = !!document.fullscreenElement;
    // SVG elements have no .hidden property: toggle the attribute the CSS matches.
    $('ico-fs-on').toggleAttribute('hidden', on);
    $('ico-fs-off').toggleAttribute('hidden', !on);
    $('fs').setAttribute('aria-pressed', on);
    $('fs').setAttribute('aria-label', on ? 'Salir de pantalla completa' : 'Pantalla completa');
  };
  $('fs').addEventListener('click', toggleFullscreen);
  document.addEventListener('fullscreenchange', renderFullscreen);

  // ---------- Clock ----------
  const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
  const MON = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'];
  const isoWeek = d => {
    const t = new Date(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()));
    const day = t.getUTCDay() || 7;
    t.setUTCDate(t.getUTCDate() + 4 - day);
    return Math.ceil(((t - Date.UTC(t.getUTCFullYear(), 0, 1)) / 864e5 + 1) / 7);
  };
  const DEMO_T0 = Date.now();
  const clock = () => {
    const d = DEMO ? new Date(2026, 2, 31, 9, 41, Math.floor((Date.now() - DEMO_T0) / 1000) % 60) : new Date();
    setText('hh', pad(d.getHours()));
    setText('mm', pad(d.getMinutes()));
    setText('day', DAYS[d.getDay()]);
    setText('date', `${pad(d.getDate())} ${MON[d.getMonth()]} ${d.getFullYear()}`);
    setText('week', `WK ${pad(isoWeek(d))}`);
    $('rec').classList.toggle('off', d.getSeconds() % 2 === 1);
  };

  // ---------- Weather (Open-Meteo, no key) ----------
  const WMO = {
    0: 'Clear sky', 1: 'Mainly clear', 2: 'Partly cloudy', 3: 'Overcast', 45: 'Fog', 48: 'Rime fog',
    51: 'Light drizzle', 53: 'Drizzle', 55: 'Heavy drizzle', 56: 'Freezing drizzle', 57: 'Freezing drizzle',
    61: 'Light rain', 63: 'Rain', 65: 'Heavy rain', 66: 'Freezing rain', 67: 'Freezing rain',
    71: 'Light snow', 73: 'Snow', 75: 'Heavy snow', 77: 'Snow grains',
    80: 'Showers', 81: 'Showers', 82: 'Heavy showers', 85: 'Snow showers', 86: 'Snow showers',
    95: 'Thunderstorm', 96: 'Storm · hail', 99: 'Storm · hail',
  };
  let wxOk = false;
  const loadConfig = async () => {
    if (DEMO) { setText('wx-city', WX.city); setText('wx-region', WX.region); return; }
    try {
      const ctl = new AbortController();
      setTimeout(() => ctl.abort(), 1500);
      const r = await fetch(`${API}/api/config`, { cache: 'no-store', signal: ctl.signal });
      const c = r.ok ? await r.json() : {};
      if (c.weather) WX = c.weather;
    } catch {}
    setText('wx-city', WX.city);
    setText('wx-region', WX.region || '');
  };
  const weather = async () => {
    if (DEMO) {
      setText('wx-temp', '21°');
      setText('wx-desc', 'Clear sky · H 24° L 12°');
      wxOk = true;
      renderNetTag();
      return;
    }
    try {
      const url = `https://api.open-meteo.com/v1/forecast?latitude=${WX.lat}&longitude=${WX.lon}`
        + '&current=temperature_2m,weather_code&daily=temperature_2m_max,temperature_2m_min'
        + '&timezone=auto&forecast_days=1';
      const r = await fetch(url, { cache: 'no-store' });
      if (!r.ok) throw new Error(r.status);
      const j = await r.json();
      setText('wx-temp', `${Math.round(j.current.temperature_2m)}°`);
      setText('wx-desc', `${WMO[j.current.weather_code] ?? '—'} · H ${Math.round(j.daily.temperature_2m_max[0])}° L ${Math.round(j.daily.temperature_2m_min[0])}°`);
      wxOk = true;
    } catch {
      wxOk = false;
      setText('wx-desc', '[Error: no data]');
    }
    renderNetTag();
  };

  // ---------- Formatters ----------
  const rate = bps => {
    const kb = bps / 1024;
    if (kb < 1000) return [kb < 10 ? kb.toFixed(1) : Math.round(kb), 'KB/S'];
    const mb = kb / 1024;
    return [mb < 100 ? mb.toFixed(1) : Math.round(mb), 'MB/S'];
  };
  const dur = s => {
    s = Math.max(0, Math.floor(s));
    return `${pad(Math.floor(s / 60))}:${pad(s % 60)}`;
  };
  const uptime = s => {
    const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    return d ? `${d}D ${h}H ${pad(m)}M` : `${h}H ${pad(m)}M`;
  };
  const size = gb => gb >= 1000 ? `${(gb / 1024).toFixed(1)} TB` : `${Math.round(gb)} GB`;
  const shortCpu = n => (n || '').replace(/\((R|TM)\)/gi, '').replace(/\b(Processor|CPU|with Radeon.*|\d+-Core)\b/gi, '')
    .replace(/@.*$/, '').replace(/\s+/g, ' ').trim();

  // ---------- Network sparkline ----------
  const NET_N = 40;
  let netHist = Array(NET_N).fill(0);
  const renderSpark = () => {
    const max = Math.max(64 * 1024, ...netHist) * 1.15;
    const pts = netHist.map((v, i) => `${(i / (NET_N - 1) * 100).toFixed(2)},${(40 - v / max * 40).toFixed(2)}`).join(' ');
    $('spark').setAttribute('points', pts);
  };

  // ---------- Now playing ----------
  const BARS = 48;
  const wave = $('wave');
  wave.innerHTML = '<i></i>'.repeat(BARS);
  let waveH = Array.from({ length: BARS }, () => .2 + Math.random() * .8);
  let media = null, mediaAt = 0, audioAt = 0;
  const renderWave = playing => {
    if (performance.now() - audioAt < 400) return; // real audio is driving the bars
    if (playing) waveH = waveH.slice(1).concat(.15 + Math.random() * .85);
    [...wave.children].forEach((b, i) => { b.style.height = (playing ? waveH[i] * 100 : 6) + '%'; });
    wave.classList.toggle('idle', !playing);
  };
  // Wallpaper Engine audio: a 128-value spectrum (64 left + 64 right, bass first)
  // at ~30 fps, from its own API on this page or posted by an embedding parent.
  if (WALLPAPER) {
    const drawAudio = bins => {
      let energy = 0;
      [...wave.children].forEach((b, i) => {
        const k = Math.min(63, Math.floor(i * 64 / BARS));
        const v = Math.min(1, Math.pow(Math.max(0, (bins[k] + bins[64 + k]) / 2), 0.7));
        energy += v;
        b.style.height = Math.max(4, v * 100).toFixed(1) + '%';
      });
      wave.classList.toggle('idle', energy / BARS < 0.02);
    };
    const onAudio = a => {
      if (!a || a.length < 128) return;
      audioAt = performance.now();
      drawAudio(Array.from(a, Number)); // already ~30 fps, draw straight away
    };
    if (typeof window.wallpaperRegisterAudioListener === 'function') window.wallpaperRegisterAudioListener(onAudio);
    addEventListener('message', e => {
      const d = e.data;
      if (e.source === window.parent && d && d.type === 'we-audio' && Array.isArray(d.bins)) onAudio(d.bins);
    });
  }

  const renderMedia = () => {
    const m = media;
    const has = !!(m && m.title);
    document.querySelectorAll('[data-media]').forEach(b => { b.disabled = !has; });
    $('np-title').classList.toggle('empty', !has);
    setText('np-title', has ? m.title : 'Nothing playing');
    setText('np-artist', has ? [m.artist, m.album].filter(Boolean).join(' · ') || '—' : '—');
    setText('np-label', has ? `${m.playing ? 'Now playing' : 'Paused'}${m.app ? ' · ' + m.app : ''}` : 'Now playing');
    $('ico-play').toggleAttribute('hidden', has && m.playing); // SVG: attribute, not .hidden
    $('ico-pause').toggleAttribute('hidden', !(has && m.playing));
    if (has && m.dur > 0) {
      const pos = Math.min(m.dur, m.pos + (m.playing ? (Date.now() - mediaAt) / 1000 : 0));
      setText('np-pos', dur(pos));
      setText('np-dur', dur(m.dur));
      $('np-bar').style.width = (pos / m.dur * 100).toFixed(2) + '%';
    } else {
      setText('np-pos', '--:--'); setText('np-dur', '--:--');
      $('np-bar').style.width = '0';
    }
  };
  // Duration bar on/off: a per-browser display preference, like the recent searches.
  const NP_BAR_KEY = 'home-np-bar';
  const setNpBar = show => {
    document.querySelector('.a-np').classList.toggle('no-progress', !show);
    const b = $('np-bar-toggle');
    b.setAttribute('aria-pressed', show);
    b.setAttribute('aria-label', show ? 'Ocultar barra de duración' : 'Mostrar barra de duración');
    $('ico-bar-on').toggleAttribute('hidden', !show); // SVG: attribute, not .hidden
    $('ico-bar-off').toggleAttribute('hidden', show);
  };
  try { setNpBar(localStorage.getItem(NP_BAR_KEY) !== 'off'); } catch { setNpBar(true); }
  $('np-bar-toggle').addEventListener('click', () => {
    const show = document.querySelector('.a-np').classList.contains('no-progress');
    setNpBar(show);
    try { localStorage.setItem(NP_BAR_KEY, show ? 'on' : 'off'); } catch {}
  });

  document.querySelectorAll('[data-media]').forEach(b => b.addEventListener('click', async () => {
    if (DEMO) { if (b.dataset.media === 'toggle') demo.playing = !demo.playing; else demo.pos = 0; poll(); return; }
    try {
      await fetch(`${API}/api/media/${b.dataset.media}`, { method: 'POST', headers: { 'X-Home': '1' } });
      setTimeout(poll, 250);
    } catch {}
  }));

  // ---------- Stats ----------
  let agentOk = false;
  const renderNetTag = () => {
    const online = navigator.onLine && (wxOk || agentOk);
    const t = $('tag-net');
    t.textContent = online ? 'Online' : 'Offline';
    t.className = 'tag ' + (online ? 'ok' : 'err');
  };
  const renderAgentTag = () => {
    const t = $('tag-agent');
    t.textContent = agentOk ? 'Agent live' : 'Agent offline';
    t.className = 'tag ' + (agentOk ? '' : 'warn');
  };

  let stoBuilt = '';
  const renderStats = s => {
    // CPU
    const cpu = Math.round(s.cpu);
    setText('cpu', cpu);
    $('cpu-arc').setAttribute('stroke-dashoffset', (276.46 * (1 - cpu / 100)).toFixed(2));
    setText('cpu-name', `${shortCpu(s.cpuName)} · ${s.threads}T`);

    // Memory
    setText('mem', s.memUsed.toFixed(1));
    setText('mem-total', `/ ${Math.round(s.memTotal)} GB used`);
    fillSegs($('mem-segs'), s.memUsed / s.memTotal);

    // Network
    const [dv, du] = rate(s.down), [uv, uu] = rate(s.up);
    setText('net', dv); setText('net-unit', du);
    setText('net-up', `↑ ${uv} ${uu}`);
    setText('net-iface', s.iface || '—');
    netHist = netHist.slice(1).concat(s.down);
    renderSpark();

    // System
    setText('sys-host', s.host);
    setText('sys-up', uptime(s.uptime));
    setText('sys-ip', s.ip || '—');
    setText('sys-procs', s.procs);

    // Storage
    const disks = s.disks || [];
    const key = disks.map(d => d.name).join();
    const box = $('sto-rows');
    if (key !== stoBuilt) {
      box.innerHTML = disks.map(d => `<div class="sto-row"><div class="head"><span class="label">${d.name}</span><span class="v"></span></div><div class="segs" data-n="40"></div></div>`).join('');
      stoBuilt = key;
    }
    setText('sto-label', `Storage · ${size(disks.reduce((a, d) => a + d.total, 0))}`);
    [...box.children].forEach((row, i) => {
      const d = disks[i], r = d.used / d.total;
      const cls = r > .92 ? 'red' : r > .8 ? 'amber' : '';
      const v = row.querySelector('.v'), segs = row.querySelector('.segs');
      v.textContent = `${size(d.used)} / ${size(d.total)}`;
      v.className = 'v ' + cls;
      segs.className = 'segs ' + cls;
      fillSegs(segs, r);
    });

    // Status
    setText('tag-os', `${s.os} · ${s.build}`);
    const mbps = s.linkMbps;
    setText('tag-link', mbps ? `${/wi-?fi|wlan|inal/i.test(s.iface || '') ? 'WLAN' : 'ETH'} ${mbps >= 1000 ? (mbps / 1000).toFixed(1).replace('.0', '') + 'G' : mbps + 'M'}` : 'No link');

    // GPU
    const g = s.gpu;
    if (g) {
      setText('gpu-label', `GPU · ${g.name}`);
      setText('gpu', g.util);
      setText('gpu-eng', g.engine ? `${g.engine} · ` : '');
      fillSegs($('gpu-segs'), g.util / 100);
      const t = $('gpu-temp');
      t.textContent = `${g.temp}°C`;
      t.className = g.temp >= 85 ? 'crit' : g.temp >= 75 ? 'hot' : '';
      setText('gpu-vram', `${g.vramUsed.toFixed(1)} / ${Math.round(g.vramTotal)} GB VRAM`);
    }

    // Media
    media = s.media; mediaAt = Date.now();
    renderMedia();
  };

  // Demo machine: plausible values that drift a little every second.
  const demo = { cpu: 23, mem: 11.4, down: 2.4e6, gpu: 34, pos: 71, playing: true, t: 0 };
  const drift = (v, step, lo, hi) => Math.min(hi, Math.max(lo, v + (Math.random() - .5) * step));
  const demoStats = () => {
    demo.t++;
    demo.cpu = drift(demo.cpu, 10, 8, 64);
    demo.mem = drift(demo.mem, .3, 9.5, 14);
    demo.down = drift(demo.down, 1.6e6, 2e5, 9e6);
    demo.gpu = Math.round(drift(demo.gpu, 8, 12, 78));
    if (demo.playing) demo.pos = (demo.pos + 1) % 214;
    return {
      ts: Date.now() / 1000, cpu: demo.cpu, cpuName: 'AMD Ryzen 7 7800X3D 8-Core Processor', threads: 16,
      memUsed: demo.mem, memTotal: 32, down: demo.down, up: demo.down / 14, iface: 'Ethernet', linkMbps: 1000,
      host: 'SYSTEM-01', uptime: 3 * 3600 + 42 * 60 + demo.t, ip: '192.168.1.20', procs: 241,
      os: 'Windows 11', build: '26100',
      disks: [{ name: 'C:', used: 412, total: 931 }, { name: 'D:', used: 1240, total: 1863 }],
      gpu: { name: 'RTX 4080', util: demo.gpu, temp: 52, vramUsed: 6.1, vramTotal: 16, engine: '3D' },
      media: { title: 'Neon Avenue', artist: 'Midnight Static', album: 'Night Drive', app: 'Spotify',
        playing: demo.playing, pos: demo.pos, dur: 214 },
    };
  };

  // 1 s while the agent answers; back off to 5 s when it doesn't (e.g. on GitHub Pages).
  const poll = async () => {
    clearTimeout(poll.t);
    // One request in flight at a time: a media button asking for a refresh while one is running
    // used to start a second polling loop (and every click another), until sockets ran out.
    if (poll.busy) { poll.again = true; return; }
    poll.busy = true;
    if (DEMO) {
      poll.busy = false;
      agentOk = true;
      renderStats(demoStats());
      renderAgentTag(); renderNetTag();
      poll.t = setTimeout(poll, 1000);
      return;
    }
    try {
      const r = await fetch(`${API}/api/stats`, { cache: 'no-store' });
      if (!r.ok) throw new Error(r.status);
      const s = await r.json();
      agentOk = true;
      if (s.ts) renderStats(s);
      if (pendingSync && !saveTimer) pushRemote(); // edits made while the agent was down
    } catch {
      agentOk = false;
      setText('cpu-name', '[Agent offline]');
    }
    poll.busy = false;
    renderAgentTag();
    renderNetTag();
    poll.t = setTimeout(poll, poll.again ? 50 : agentOk ? 1000 : 5000);
    poll.again = false;
  };

  // ---------- Bookmarks + tasks (persisted by the agent in data.json, cached in localStorage) ----------
  const LS_KEY = 'home-data';
  const uid = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2));
  const DEFAULT_MARKS = [
    ['YouTube', 'https://www.youtube.com/'], ['Gmail', 'https://mail.google.com/'], ['GitHub', 'https://github.com/'],
    ['Claude', 'https://claude.ai/'], ['X', 'https://x.com/'], ['Reddit', 'https://www.reddit.com/'],
  ].map(([name, url]) => ({ id: uid(), name, url }));

  let data = { bookmarks: [], todos: [] };
  let pendingSync = false, saveTimer = 0;

  const valid = d => d && Array.isArray(d.bookmarks) && Array.isArray(d.todos);
  const readLocal = () => { try { return JSON.parse(localStorage.getItem(LS_KEY)); } catch { return null; } };
  const writeLocal = () => { try { localStorage.setItem(LS_KEY, JSON.stringify(data)); } catch {} };

  const pushRemote = async () => {
    saveTimer = 0;
    try {
      const r = await fetch(`${API}/api/data`, {
        method: 'PUT', headers: { 'X-Home': '1', 'Content-Type': 'application/json' }, body: JSON.stringify(data),
      });
      pendingSync = !r.ok;
    } catch { pendingSync = true; }
  };
  const save = () => {
    if (DEMO) return; // demo edits live only on screen
    writeLocal();
    pendingSync = true;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(pushRemote, 250);
  };
  let rendered = '';
  const DEMO_DATA = () => ({
    bookmarks: [['YouTube', 'https://www.youtube.com/'], ['GitHub', 'https://github.com/'], ['Gmail', 'https://mail.google.com/'],
      ['Reddit', 'https://www.reddit.com/'], ['Wikipedia', 'https://www.wikipedia.org/'], ['Figma', 'https://www.figma.com/'],
      ['Spotify', 'https://open.spotify.com/'], ['Notion', 'https://www.notion.so/']].map(([name, url]) => ({ id: uid(), name, url })),
    todos: [['Review pull requests', false, '2026-03-31T17:30'], ['Buy coffee beans', false, ''],
      ['Book dentist appointment', false, '2026-04-02T10:00'], ['Water the plants', true, '']]
      .map(([text, done, due], i) => ({ id: uid(), text, done, created: i, due })),
  });
  const loadData = async () => {
    if (DEMO) {
      if (!rendered) { data = DEMO_DATA(); rendered = 'demo'; renderTodos(); renderMarks(); }
      return;
    }
    let remote = null;
    try {
      const r = await fetch(`${API}/api/data`, { cache: 'no-store' });
      if (r.ok) remote = await r.json();
    } catch {}
    if (valid(remote)) {
      data = remote;
      writeLocal();
    } else {
      const local = readLocal();
      data = valid(local) ? local : { bookmarks: DEFAULT_MARKS, todos: [] };
      if (remote) save(); // agent reachable but no data.json yet → seed it
    }
    // Only redraw when something changed, so a periodic refresh never eats a click.
    const now = JSON.stringify(data);
    if (now === rendered) return;
    rendered = now;
    renderTodos(); renderMarks();
  };

  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };
  const ICON_X = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8"/></svg>';
  const ICON_CHECK = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5l3 3 6-7"/></svg>';
  const delBtn = (cls, label) => {
    const x = el('button', cls);
    x.innerHTML = ICON_X;
    x.setAttribute('aria-label', label);
    x.dataset.act = 'del';
    return x;
  };

  // Tasks
  const ICON_EDIT = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M10.5 3.5l2 2L6 12H4v-2zM9 5l2 2"/></svg>';
  const ICON_DUE = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3 4h10v9H3zM3 7h10M6 2v3M10 2v3"/></svg>';
  const nowDate = () => (DEMO ? new Date(2026, 2, 31, 9, 41) : new Date());
  const dayStart = d => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const toDue = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const dueDay = d => {
    const diff = Math.round((dayStart(d) - dayStart(nowDate())) / 864e5);
    if (diff === 0) return 'Today';
    if (diff === 1) return 'Tomorrow';
    if (diff === -1) return 'Yesterday';
    const year = d.getFullYear() === nowDate().getFullYear() ? '' : ` ${d.getFullYear()}`;
    return `${pad(d.getDate())} ${MON[d.getMonth()]}${year}`;
  };
  const dueLabel = due => { const d = new Date(due); return `${dueDay(d)} ${pad(d.getHours())}:${pad(d.getMinutes())}`; };
  const paintDue = (chip, t) => {
    chip.textContent = dueLabel(t.due);
    chip.classList.toggle('overdue', !t.done && new Date(t.due) <= nowDate());
  };
  // The date picker works with the mouse alone: the wallpaper has no native pop-ups.
  let dueEdit = null; // { id, draft: Date }
  const duePicker = () => {
    const li = el('li', 'due-picker');
    const d = dueEdit.draft;
    const step = (label, act, text) => {
      const b = el('button', 'due-step', text);
      b.type = 'button';
      b.dataset.due = act;
      b.setAttribute('aria-label', label);
      return b;
    };
    const row = cls => el('div', cls);
    const wheelVal = (text, unit, cls = '') => { const v = el('span', 'due-val' + cls, text); v.dataset.wheel = unit; return v; };
    const date = row('due-row');
    date.append(step('Día anterior', 'day:-1', '‹'), wheelVal(dueDay(d), 'day', ' due-date'), step('Día siguiente', 'day:1', '›'));
    const time = row('due-row');
    time.append(step('Hora anterior', 'hour:-1', '‹'), wheelVal(pad(d.getHours()), 'hour'), step('Hora siguiente', 'hour:1', '›'),
      el('span', 'due-sep', ':'), step('Minuto anterior', 'min:-1', '‹'), wheelVal(pad(d.getMinutes()), 'min'), step('Minuto siguiente', 'min:1', '›'));
    const quick = row('due-row due-actions');
    const action = (text, act) => { const b = step(text, act, text); b.className = 'txt-btn'; return b; };
    quick.append(action('Today', 'today'), action('Tomorrow', 'tomorrow'), el('span', 'due-gap'));
    if (data.todos.find(t => t.id === dueEdit.id)?.due) quick.append(action('Remove', 'clear'));
    const save = action('Save', 'save');
    save.classList.add('strong');
    quick.append(action('Cancel', 'cancel'), save);
    li.append(date, time, quick);
    return li;
  };
  const renderTodos = () => {
    const list = $('todo-list');
    list.textContent = '';
    for (const t of data.todos) {
      const li = el('li', t.done ? 'done' : '');
      li.dataset.id = t.id;
      const chk = el('button', 'chk');
      chk.innerHTML = ICON_CHECK;
      chk.setAttribute('role', 'checkbox');
      chk.setAttribute('aria-checked', t.done);
      chk.setAttribute('aria-label', t.text);
      chk.dataset.act = 'toggle';
      const body = el('div', 'task-body');
      const txt = el('span', 'task-text', t.text);
      body.append(txt);
      if (t.due) {
        const chip = el('button', 'task-due');
        chip.dataset.act = 'due';
        chip.setAttribute('aria-label', 'Cambiar fecha');
        paintDue(chip, t);
        body.append(chip);
      }
      const grip = el('span', 'grip');
      grip.setAttribute('aria-hidden', 'true');
      const dueBtn = el('button', 'x edit');
      dueBtn.innerHTML = ICON_DUE;
      dueBtn.setAttribute('aria-label', 'Añadir fecha y aviso');
      dueBtn.dataset.act = 'due';
      const edit = el('button', 'x edit');
      edit.innerHTML = ICON_EDIT;
      edit.setAttribute('aria-label', 'Editar tarea');
      edit.dataset.act = 'edit';
      const actions = el('div', 'task-actions');
      actions.append(grip, dueBtn, edit, delBtn('x', 'Borrar tarea'));
      li.append(chk, body, actions);
      list.append(li);
      if (dueEdit && dueEdit.id === t.id) {
        const picker = duePicker();
        list.append(picker);
        picker.scrollIntoView({ block: 'nearest' }); // short screens: keep Save reachable
      }
    }
    const total = data.todos.length, done = data.todos.filter(t => t.done).length;
    setText('todo-count', `${done}/${total}`);
    fillSegs($('todo-segs'), total ? done / total : 0);
    $('todo-clear').hidden = !done;
    $('todo-empty').hidden = total > 0;
  };
  const findTodo = node => data.todos.find(t => t.id === node.closest('li').dataset.id);

  // Wallpaper Engine never forwards the keyboard. When a text field in the wallpaper
  // gets focus, the agent reads keystrokes for us (only while the desktop is in front)
  // and streams them here; they are applied to the field as if typed.
  let capEl = null, capRun = 0;
  const applyKey = (inp, kind, value) => {
    const s = inp.selectionStart ?? inp.value.length, e = inp.selectionEnd ?? s;
    const edit = (text, from, to) => { inp.setRangeText(text, from, to, 'end'); inp.dispatchEvent(new Event('input', { bubbles: true })); };
    if (kind === 'text') edit(value.replace(/[\r\n\t]+/g, ' ').slice(0, Math.max(0, inp.maxLength > 0 ? inp.maxLength - inp.value.length + (e - s) : 500)), s, e);
    else if (value === 'Backspace') { if (s !== e) edit('', s, e); else if (s > 0) edit('', s - 1, s); }
    else if (value === 'Delete') { if (s !== e) edit('', s, e); else if (s < inp.value.length) edit('', s, s + 1); }
    else if (value === 'ArrowLeft') inp.setSelectionRange(Math.max(0, s === e ? s - 1 : s), Math.max(0, s === e ? s - 1 : s));
    else if (value === 'ArrowRight') inp.setSelectionRange(Math.min(inp.value.length, s === e ? e + 1 : e), Math.min(inp.value.length, s === e ? e + 1 : e));
    else if (value === 'Home' || value === 'ArrowUp') inp.setSelectionRange(0, 0);
    else if (value === 'End' || value === 'ArrowDown') inp.setSelectionRange(inp.value.length, inp.value.length);
    else if (value === 'SelectAll') inp.select();
    else if (value === 'Enter') { if (inp.form) inp.form.requestSubmit(); else inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); }
    else if (value === 'Escape') { inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); if (document.activeElement === inp) inp.blur(); }
  };
  const startCapture = async inp => {
    const run = ++capRun;
    capEl = inp;
    let since;
    try {
      const r = await (await fetch(`${API}/api/keys/start`, { method: 'POST', headers: { 'X-Home': '1' } })).json();
      if (!r.ok) return; // not clicked from the wallpaper (e.g. a normal browser): native typing works
      since = r.seq;
    } catch { return; }
    while (run === capRun && document.activeElement === inp) {
      let j;
      try { j = await (await fetch(`${API}/api/keys?since=${since}`, { headers: { 'X-Home': '1' }, cache: 'no-store' })).json(); }
      catch { break; }
      for (const [seq, kind, value] of j.events) {
        since = seq;
        if (run !== capRun || document.activeElement !== inp) break;
        applyKey(inp, kind, value);
      }
      if (!j.active) break;
    }
    if (run === capRun && document.activeElement === inp) inp.blur(); // capture ended by the agent (Esc, Alt+Tab…)
  };
  const stopCapture = () => {
    capRun++;
    capEl = null;
    fetch(`${API}/api/keys/stop`, { method: 'POST', headers: { 'X-Home': '1' } }).catch(() => {});
  };
  if (WALLPAPER) {
    document.addEventListener('focusin', e => { if (e.target.matches('#todo-input, .task-edit')) startCapture(e.target); });
    document.addEventListener('focusout', e => { if (e.target === capEl) stopCapture(); });
  }

  $('todo-form').addEventListener('submit', e => {
    e.preventDefault();
    const inp = $('todo-input'), v = inp.value.trim();
    if (!v) return;
    data.todos.unshift({ id: uid(), text: v, done: false, created: Date.now() });
    inp.value = '';
    save(); renderTodos();
  });

  const startEdit = span => {
    const t = findTodo(span);
    if (!t) return;
    const inp = el('input', 'task-edit');
    inp.value = t.text;
    inp.maxLength = 500;
    inp.setAttribute('aria-label', 'Editar tarea');
    span.replaceWith(inp);
    inp.focus(); inp.select();
    let closed = false;
    const finish = commit => {
      if (closed) return;
      closed = true;
      const v = inp.value.trim();
      if (commit && v && v !== t.text) { t.text = v; save(); }
      renderTodos();
    };
    inp.addEventListener('keydown', ev => {
      if (ev.key === 'Enter') finish(true);
      if (ev.key === 'Escape') { ev.stopPropagation(); finish(false); }
    });
    inp.addEventListener('blur', () => finish(true));
  };
  const dueAction = act => {
    const t = data.todos.find(x => x.id === dueEdit.id);
    const d = dueEdit.draft;
    const [kind, n] = act.split(':');
    if (kind === 'day') d.setDate(d.getDate() + +n);
    else if (kind === 'hour') d.setHours(d.getHours() + +n);
    else if (kind === 'min') d.setMinutes(d.getMinutes() + +n);
    else if (kind === 'today' || kind === 'tomorrow') {
      const base = nowDate();
      d.setFullYear(base.getFullYear(), base.getMonth(), base.getDate() + (kind === 'tomorrow' ? 1 : 0));
    } else {
      if (t && kind === 'save') { t.due = toDue(d); save(); }
      if (t && kind === 'clear') { t.due = ''; save(); }
      dueEdit = null;
    }
    renderTodos();
  };
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && dueEdit) { dueEdit = null; renderTodos(); }
  });
  // Mouse wheel over the day, hour or minutes: much quicker than clicking the arrows.
  $('todo-list').addEventListener('wheel', e => {
    const v = e.target.closest('[data-wheel]');
    if (!v || !dueEdit) return;
    e.preventDefault();
    dueAction(`${v.dataset.wheel}:${e.deltaY < 0 ? 1 : -1}`);
  }, { passive: false });
  setInterval(() => {
    document.querySelectorAll('#todo-list .task-due').forEach(chip => {
      const t = findTodo(chip);
      if (t && t.due) paintDue(chip, t);
    });
  }, 30000);
  $('todo-list').addEventListener('click', e => {
    if (sortTodos.justDragged()) return;
    const step = e.target.closest('[data-due]');
    if (step) { dueAction(step.dataset.due); return; }
    const b = e.target.closest('[data-act]');
    if (!b) return;
    const t = findTodo(b);
    if (!t) return;
    if (b.dataset.act === 'due') {
      if (dueEdit && dueEdit.id === t.id) dueEdit = null;
      else {
        const draft = t.due ? new Date(t.due) : new Date(nowDate().getTime() + 864e5);
        if (!t.due) draft.setHours(9, 0, 0, 0);
        dueEdit = { id: t.id, draft };
      }
      renderTodos();
      return;
    }
    if (b.dataset.act === 'edit') { startEdit(b.closest('li').querySelector('.task-text')); return; }
    if (b.dataset.act === 'toggle') t.done = !t.done;
    else data.todos = data.todos.filter(x => x !== t);
    save(); renderTodos();
  });
  $('todo-list').addEventListener('dblclick', e => {
    const span = e.target.closest('.task-text');
    if (span) startEdit(span);
  });
  $('todo-clear').addEventListener('click', () => {
    data.todos = data.todos.filter(t => !t.done);
    save(); renderTodos();
  });

  // Bookmarks
  const hostOf = u => { try { return new URL(u).hostname.replace(/^www\./, ''); } catch { return u; } };
  const normUrl = v => {
    v = v.trim();
    if (!/^https?:\/\//i.test(v)) v = 'https://' + v;
    const u = new URL(v); // throws on garbage
    if (!/^https?:$/.test(u.protocol) || !(u.hostname.includes('.') || u.hostname === 'localhost')) throw new Error('bad url');
    return u.href;
  };
  const nameFrom = url => {
    const parts = hostOf(url).split('.');
    const base = parts.length > 2 ? parts[parts.length - 2] : parts[0];
    return base.charAt(0).toUpperCase() + base.slice(1);
  };
  const renderMarks = () => {
    const list = $('bm-list');
    list.textContent = '';
    data.bookmarks.forEach((b, i) => {
      if (!/^https?:\/\//i.test(b.url)) return;
      const li = el('li');
      li.dataset.id = b.id;
      // Not an <a href>: links make the browser pop its URL status bar on hover.
      const a = el('div', 'bm');
      a.setAttribute('role', 'link');
      a.tabIndex = 0;
      a.dataset.url = b.url;
      const name = b.name || hostOf(b.url);
      const txt = el('span', 'bm-text');
      txt.append(el('span', 'bm-name', name), el('span', 'bm-host', hostOf(b.url)));
      a.append(el('span', 'mono', name.trim().charAt(0) || '•'), txt);
      const grip = el('span', 'grip');
      grip.setAttribute('aria-hidden', 'true');
      li.append(a, el('span', 'key', String(i + 1)), grip, delBtn('x bm-x', `Borrar ${name}`));
      list.append(li);
    });
    setText('bm-count', data.bookmarks.length);
    $('bm-empty').hidden = data.bookmarks.length > 0;
  };

  const bmForm = $('bm-form'), bmAdd = $('bm-add');
  const toggleBmForm = open => {
    bmForm.hidden = !open;
    bmAdd.setAttribute('aria-expanded', open);
    setText('bm-msg', '');
    if (open) $('bm-url').focus(); else bmForm.reset();
  };
  bmAdd.addEventListener('click', () => toggleBmForm(bmForm.hidden));
  $('bm-cancel').addEventListener('click', () => toggleBmForm(false));
  bmForm.addEventListener('keydown', e => { if (e.key === 'Escape') { e.stopPropagation(); toggleBmForm(false); } });
  bmForm.addEventListener('submit', e => {
    e.preventDefault();
    let url;
    try { url = normUrl($('bm-url').value); } catch { setText('bm-msg', '[Invalid URL]'); return; }
    data.bookmarks.push({ id: uid(), name: $('bm-name').value.trim() || nameFrom(url), url });
    save(); renderMarks();
    toggleBmForm(false);
  });
  const openMark = (url, newTab) => {
    if (!/^https?:\/\//i.test(url)) return;
    if (newTab) window.open(url, '_blank', 'noopener');
    else location.href = url;
  };
  $('bm-list').addEventListener('auxclick', e => {
    const m = e.target.closest('.bm');
    if (m && e.button === 1) { e.preventDefault(); openMark(m.dataset.url, true); }
  });
  $('bm-list').addEventListener('keydown', e => {
    const m = e.target.closest('.bm');
    if (m && e.key === 'Enter') openMark(m.dataset.url, e.ctrlKey || e.metaKey);
  });

  // Reorder bookmarks and tasks: drag with the mouse or Alt+↑/↓ on a focused row.
  // A 6px threshold keeps plain clicks as clicks; an orange marker shows the landing spot.
  const makeSortable = (list, key, render, focusSel) => {
    let drag = null, suppressClick = false;
    list.classList.add('sortable');
    const move = (id, delta) => {
      const i = data[key].findIndex(x => x.id === id), j = i + delta;
      if (i < 0 || j < 0 || j >= data[key].length) return;
      const items = data[key].slice();
      [items[i], items[j]] = [items[j], items[i]];
      data[key] = items;
      save(); render();
      list.querySelector(`li[data-id="${id}"] ${focusSel}`)?.focus();
    };
    list.addEventListener('keydown', e => {
      if (!e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') || e.target.matches('input')) return;
      const li = e.target.closest('li[data-id]');
      if (!li) return;
      e.preventDefault();
      move(li.dataset.id, e.key === 'ArrowUp' ? -1 : 1);
    });
    const endDrag = commit => {
      const d = drag;
      drag = null;
      if (!d || !d.active) return;
      suppressClick = true;
      setTimeout(() => { suppressClick = false; }, 0);
      list.classList.remove('is-dragging');
      d.li.classList.remove('dragging');
      if (commit && d.marker.parentNode) {
        list.insertBefore(d.li, d.marker);
        const order = [...list.querySelectorAll('li[data-id]')].map(li => li.dataset.id);
        const byId = new Map(data[key].map(x => [x.id, x]));
        const next = order.map(id => byId.get(id)).filter(Boolean);
        if (next.length === data[key].length && next.some((x, i) => x !== data[key][i])) {
          data[key] = next;
          save();
        }
      }
      d.marker.remove();
      render();
    };
    list.addEventListener('pointerdown', e => {
      if (e.button !== 0 || e.target.closest('button, input')) return;
      const li = e.target.closest('li[data-id]');
      if (li) drag = { li, startY: e.clientY, pointerId: e.pointerId, active: false };
    });
    list.addEventListener('pointermove', e => {
      if (!drag) return;
      if (!drag.active) {
        if (Math.abs(e.clientY - drag.startY) < 6) return;
        drag.active = true;
        drag.marker = el('li', 'drop-marker');
        drag.marker.setAttribute('aria-hidden', 'true');
        list.setPointerCapture(drag.pointerId);
        list.classList.add('is-dragging');
        drag.li.classList.add('dragging');
      }
      e.preventDefault();
      const box = list.getBoundingClientRect();
      if (e.clientY < box.top + 28) list.scrollTop -= 8;
      else if (e.clientY > box.bottom - 28) list.scrollTop += 8;
      const before = [...list.querySelectorAll('li[data-id]')].find(li => {
        const r = li.getBoundingClientRect();
        return e.clientY < r.top + r.height / 2;
      });
      if (before) { if (drag.marker.nextSibling !== before) list.insertBefore(drag.marker, before); }
      else if (list.lastChild !== drag.marker) list.append(drag.marker);
    });
    list.addEventListener('pointerup', () => endDrag(true));
    list.addEventListener('pointercancel', () => endDrag(false));
    document.addEventListener('keydown', e => { if (drag && drag.active && e.key === 'Escape') endDrag(false); }, true);
    return { justDragged: () => suppressClick };
  };
  const bmList = $('bm-list');
  const sortMarks = makeSortable(bmList, 'bookmarks', renderMarks, '.bm');
  const sortTodos = makeSortable($('todo-list'), 'todos', renderTodos, '.chk');

  bmList.addEventListener('click', e => {
    if (sortMarks.justDragged()) return;
    const m = e.target.closest('.bm');
    if (m) { openMark(m.dataset.url, e.ctrlKey || e.metaKey || e.shiftKey); return; }
    const b = e.target.closest('[data-act="del"]');
    if (!b) return;
    const id = b.closest('li').dataset.id;
    data.bookmarks = data.bookmarks.filter(x => x.id !== id);
    save(); renderMarks();
  });

  const listsBusy = () => pendingSync || dueEdit || document.querySelector('.task-edit, .is-dragging');

  // Another tab (or the extension) may have changed things → refresh when we come back.
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && !listsBusy()) loadData();
  });

  // ---------- Loops ----------
  loadData();
  if (!WALLPAPER) q.focus(); // after everything above exists (focus may trigger autocomplete)
  // The wallpaper never becomes "visible again", so pick up browser edits periodically.
  if (WALLPAPER) setInterval(() => { if (!listsBusy()) loadData(); }, 10000);

  // Switching tabs / windows: leaving releases the search box (no caret left
  // blinking, no highlighted card); coming back puts the caret straight in it —
  // unless you were in another field (task, bookmark form), which keeps focus.
  let restoreSearch = true;
  const leave = () => {
    if (document.activeElement === q) { restoreSearch = true; q.blur(); }
    else restoreSearch = !document.activeElement || document.activeElement === document.body;
  };
  const enter = () => {
    if (document.visibilityState !== 'visible' || !restoreSearch) return;
    const a = document.activeElement;
    if (!a || a === document.body) q.focus({ preventScroll: true });
  };
  if (!WALLPAPER) {
    addEventListener('blur', leave);
    addEventListener('focus', enter);
    document.addEventListener('visibilitychange', () => (document.visibilityState === 'visible' ? enter() : leave()));
  }
  clock(); loadConfig().then(weather); poll(); renderSpark(); renderMedia(); renderWave(false);
  setInterval(clock, 1000);
  setInterval(() => { renderMedia(); }, 250);
  setInterval(() => renderWave(!!(media && media.playing)), 140);
  setInterval(weather, 15 * 60 * 1000);
  addEventListener('online', weather);
  addEventListener('offline', renderNetTag);
})();
