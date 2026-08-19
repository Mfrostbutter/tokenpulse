/* TokenPulse panel logic. No dependencies, no network beyond this daemon. */
(function () {
  "use strict";

  var PAGES = ["pulse", "quota", "spend", "heat", "sys"];
  var LABELS = { pulse: "PULSE", quota: "QUOTA", spend: "SPEND", heat: "HEAT", sys: "SYS" };
  var GAUGE_CIRCUMFERENCE = 2 * Math.PI * 84;

  var state = {
    data: null,
    ui: { rotateSec: 24, rotateEnabled: true, pollSec: 5, currency: "USD",
          warnPct: 75, criticalPct: 90, backlight: false },
    page: 0,
    rotate: true,
    lastTouch: 0,
    heatProvider: null,
    linkOk: false,
    failures: 0
  };

  var el = function (id) { return document.getElementById(id); };

  /* Formatting */

  function money(value, currency) {
    if (value === null || value === undefined || isNaN(value)) return "--";
    var symbol = { USD: "$", EUR: "€", GBP: "£" }[currency || "USD"] || "";
    var abs = Math.abs(value);
    if (abs >= 1000) return symbol + value.toFixed(0);
    if (abs >= 100) return symbol + value.toFixed(1);
    return symbol + value.toFixed(2);
  }

  function compact(value) {
    if (value === null || value === undefined || isNaN(value)) return "--";
    var abs = Math.abs(value);
    if (abs >= 1e9) return (value / 1e9).toFixed(1) + "B";
    if (abs >= 1e6) return (value / 1e6).toFixed(1) + "M";
    if (abs >= 1e3) return (value / 1e3).toFixed(1) + "K";
    return String(Math.round(value));
  }

  function duration(seconds) {
    if (seconds === null || seconds === undefined || seconds < 0) return "";
    var d = Math.floor(seconds / 86400);
    var h = Math.floor((seconds % 86400) / 3600);
    var m = Math.floor((seconds % 3600) / 60);
    if (d > 0) return d + "d " + h + "h";
    if (h > 0) return h + "h " + m + "m";
    return m + "m";
  }

  function severity(pct) {
    if (pct === null || pct === undefined) return "";
    if (pct >= state.ui.criticalPct) return "crit";
    if (pct >= state.ui.warnPct) return "warn";
    return "";
  }

  function text(node, value) { if (node && node.textContent !== value) node.textContent = value; }

  /* Chrome */

  function buildChrome() {
    var dots = el("dots");
    var tabs = el("tabs");
    dots.innerHTML = "";
    tabs.innerHTML = "";
    PAGES.forEach(function (name, index) {
      var dot = document.createElement("i");
      dots.appendChild(dot);
      var button = document.createElement("button");
      button.type = "button";
      button.textContent = LABELS[name];
      button.setAttribute("role", "tab");
      button.addEventListener("click", function () { go(index, true); });
      tabs.appendChild(button);
    });
  }

  function go(index, manual) {
    var count = PAGES.length;
    index = ((index % count) + count) % count;
    var pages = document.querySelectorAll(".page");
    for (var i = 0; i < pages.length; i++) {
      pages[i].classList.toggle("on", i === index);
      pages[i].classList.toggle("leaving", i < index);
    }
    var dots = el("dots").children;
    var tabs = el("tabs").children;
    for (var j = 0; j < count; j++) {
      if (dots[j]) dots[j].classList.toggle("on", j === index);
      if (tabs[j]) tabs[j].classList.toggle("on", j === index);
    }
    state.page = index;
    if (manual) state.lastTouch = Date.now();
    if (PAGES[index] === "heat") loadHeatmap();
    if (PAGES[index] === "spend") loadTrend();
    if (PAGES[index] === "sys") loadSystem();
  }

  function toast(message) {
    var node = el("toast");
    text(node, message);
    node.classList.add("on");
    clearTimeout(node._timer);
    node._timer = setTimeout(function () { node.classList.remove("on"); }, 1800);
  }

  /* Touch */

  function bindTouch() {
    var deck = el("deck");
    var startX = 0, startY = 0, tracking = false;

    deck.addEventListener("pointerdown", function (event) {
      startX = event.clientX; startY = event.clientY; tracking = true;
      state.lastTouch = Date.now();
    });
    deck.addEventListener("pointerup", function (event) {
      if (!tracking) return;
      tracking = false;
      var dx = event.clientX - startX;
      var dy = event.clientY - startY;
      // Horizontal intent only, so a vertical list scroll never flips the page.
      if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.6) {
        go(state.page + (dx < 0 ? 1 : -1), true);
      }
    });
    deck.addEventListener("pointercancel", function () { tracking = false; });

    document.addEventListener("pointerdown", function () { state.lastTouch = Date.now(); }, true);
  }

  /* Rendering */

  function renderPulse(data) {
    var overview = data.overview;
    var worst = overview.worstQuota;
    var fill = el("gaugeFill");

    if (worst && worst.pct !== null && worst.pct !== undefined) {
      var pct = Math.max(0, Math.min(100, worst.pct));
      fill.style.strokeDashoffset = String(GAUGE_CIRCUMFERENCE * (1 - pct / 100));
      fill.className.baseVal = "gauge-fill " + severity(pct);
      el("gaugePct").innerHTML = Math.round(pct) + '<span class="u">%</span>';
      text(el("gaugeLabel"), (worst.provider + " · " + worst.label).toUpperCase());
      var resetBits = [];
      if (worst.remainingUsd !== null && worst.remainingUsd !== undefined) {
        resetBits.push(money(worst.remainingUsd, "USD") + " LEFT");
      }
      if (worst.resetsInSec) resetBits.push("RESETS IN " + duration(worst.resetsInSec));
      text(el("gaugeReset"), resetBits.join(" · "));
    } else {
      fill.style.strokeDashoffset = String(GAUGE_CIRCUMFERENCE);
      fill.className.baseVal = "gauge-fill";
      el("gaugePct").innerHTML = "--";
      text(el("gaugeLabel"), "NO QUOTA DATA");
      text(el("gaugeReset"), "");
    }

    text(el("spendToday"), money(overview.spend.today, overview.currency));
    text(el("spendMtd"), money(overview.spend.mtd, overview.currency));

    var burn = 0;
    data.providers.forEach(function (provider) {
      provider.counters.forEach(function (counter) {
        if (counter.key === "tokens_per_hour") burn += counter.value;
      });
    });
    text(el("burnRate"), burn > 0 ? compact(burn) : "IDLE");
    text(el("sourceCount"), overview.healthyCount + "/" + overview.providerCount);

    var chip = el("alertChip");
    var alerts = overview.alerts || [];
    if (alerts.length) {
      chip.hidden = false;
      chip.textContent = alerts.length + " · " + alerts[0].title.toUpperCase();
      chip.classList.toggle("warn", alerts[0].level === "warn");
    } else {
      chip.hidden = true;
    }
  }

  function renderQuota(data) {
    var host = el("quotaList");
    var rows = [];
    data.providers.forEach(function (provider) {
      provider.quotas.forEach(function (quota) {
        rows.push({ provider: provider, quota: quota });
      });
    });
    // Loudest first: a full window is the thing you need to see from across the room.
    rows.sort(function (a, b) { return (b.quota.pct || 0) - (a.quota.pct || 0); });

    if (!rows.length) {
      host.innerHTML = '<div class="empty">NO QUOTA-CAPABLE SOURCES CONFIGURED</div>';
      return;
    }
    host.innerHTML = rows.map(function (row) {
      var quota = row.quota;
      var pct = quota.pct;
      var level = severity(pct);
      var shown = pct === null || pct === undefined ? "--" : Math.round(pct) + "%";
      var reset = quota.resetsInSec ? duration(quota.resetsInSec) : "";
      var extra = "";
      if (quota.used !== null && quota.limit) {
        if (quota.unit === "usd" || quota.unit === "credits") {
          extra = money(quota.limit - quota.used, "USD") + " LEFT OF " +
                  money(quota.limit, "USD");
        } else if (quota.unit !== "pct") {
          extra = compact(quota.used) + " / " + compact(quota.limit);
        }
      }
      return '<div class="qrow' + (quota.stale ? " is-stale" : "") + '" style="--accent-col:' +
        escapeAttr(row.provider.accent) + '">' +
        '<div class="who"><div class="prov">' + escapeHtml(row.provider.displayName) + '</div>' +
        '<div class="lbl">' + escapeHtml(quota.label) +
        (quota.stale ? ' <span class="stale-tag">STALE</span>' : "") +
        (extra ? " · " + escapeHtml(extra) : "") + '</div></div>' +
        '<div class="track"><div class="fill ' + level + '" style="width:' +
        (pct === null || pct === undefined ? 0 : Math.max(0, Math.min(100, pct))) + '%"></div></div>' +
        '<div><div class="num">' + shown + '</div><div class="rst">' + reset + '</div></div>' +
        '</div>';
    }).join("");
  }

  function renderSpend(data) {
    var host = el("spendTiles");
    var providers = data.providers.slice().sort(function (a, b) {
      return spendOf(b, "today") - spendOf(a, "today");
    });
    if (!providers.length) {
      host.innerHTML = '<div class="empty">NO SOURCES CONFIGURED</div>';
      return;
    }
    host.innerHTML = providers.map(function (provider) {
      var today = provider.spend.filter(function (s) { return s.window === "today"; })[0];
      var mtd = provider.spend.filter(function (s) { return s.window === "mtd"; })[0];
      var tokens = provider.counters.filter(function (c) { return c.key === "total_tokens"; })[0];
      var sub = mtd ? "MTD " + money(mtd.amount, mtd.currency) : "";
      if (tokens) sub += (sub ? " · " : "") + compact(tokens.value) + " TOK";
      if (today && today.estimated) sub += " · EST";
      var dim = provider.health !== "ok" ? " dim" : "";
      return '<div class="tile' + dim + '" style="--accent-col:' + escapeAttr(provider.accent) + '">' +
        '<div class="name">' + escapeHtml(provider.displayName) + '</div>' +
        '<div class="today">' + (today ? money(today.amount, today.currency) : "--") + '</div>' +
        '<div class="sub">' + escapeHtml(sub || provider.health.toUpperCase()) + '</div></div>';
    }).join("");
  }

  function spendOf(provider, window) {
    var found = provider.spend.filter(function (s) { return s.window === window; })[0];
    return found ? found.amount : 0;
  }

  function renderHealth(data, system) {
    var host = el("healthList");
    if (!data.providers.length) {
      host.innerHTML = '<div class="empty">NO SOURCES CONFIGURED</div>';
      return;
    }
    var disabled = (system && system.disabled) || [];
    var rows = data.providers.map(function (provider) {
      var detail = provider.error || (provider.meta.topModel || "");
      return '<div class="hrow"><div class="led ' + escapeAttr(provider.health) + '"></div>' +
        '<div><div class="nm">' + escapeHtml(provider.displayName) + '</div>' +
        '<div class="dt">' + escapeHtml(provider.health.toUpperCase() +
          (detail ? " · " + detail : "")) + '</div></div>' +
        '<div class="age">' + duration(provider.ageSec) + '</div></div>';
    });
    disabled.forEach(function (entry) {
      rows.push('<div class="hrow"><div class="led unconfigured"></div>' +
        '<div><div class="nm">' + escapeHtml(entry.id) + '</div>' +
        '<div class="dt">' + escapeHtml("NOT STARTED · " + entry.reason) + '</div></div>' +
        '<div class="age">--</div></div>');
    });
    host.innerHTML = rows.join("");
  }

  /* Charts */

  function renderTrend(series, currency, todayStr) {
    var svg = el("trendChart");
    if (!series || !series.length) {
      svg.innerHTML = '<text x="150" y="58" fill="#9aa0ab" font-size="11" ' +
        'font-family="JetBrains Mono, monospace" text-anchor="middle">COLLECTING</text>';
      text(el("trendTotal"), "");
      return;
    }
    var max = Math.max.apply(null, series.map(function (p) { return p.amount; })) || 1;
    var total = series.reduce(function (sum, p) { return sum + p.amount; }, 0);
    var width = 300, height = 110, gap = 2, slots = 30;
    var barWidth = (width - gap * (slots - 1)) / slots;

    // Always draw the full window of day slots, newest on the right. One day of
    // history is a single thin bar, not a block that fills the panel.
    var byDay = {};
    series.forEach(function (point) { byDay[point.day] = point.amount; });
    var bars = [];
    var anchor = dayAnchor(todayStr);
    for (var i = 0; i < slots; i++) {
      var cursor = new Date(anchor.getTime());
      cursor.setDate(cursor.getDate() - (slots - 1 - i));
      var amount = byDay[isoDay(cursor)];
      var x = i * (barWidth + gap);
      if (amount === undefined) {
        bars.push('<rect x="' + x.toFixed(1) + '" y="' + (height - 2) +
          '" width="' + barWidth.toFixed(1) + '" height="2" rx="1" fill="#16323c"/>');
        continue;
      }
      var h = Math.max(2, (amount / max) * (height - 8));
      bars.push('<rect x="' + x.toFixed(1) + '" y="' + (height - h).toFixed(1) +
        '" width="' + barWidth.toFixed(1) + '" height="' + h.toFixed(1) +
        '" rx="1" fill="#57b6bb" opacity="' +
        (0.45 + 0.55 * (amount / max)).toFixed(2) + '"/>');
    }
    svg.innerHTML = bars.join("");
    text(el("trendTotal"), money(total, currency));
  }

  function renderHeat(payload) {
    var svg = el("heatGrid");
    var days = (payload && payload.days) || [];
    if (!days.length) {
      svg.innerHTML = '<text x="380" y="95" fill="#9aa0ab" font-size="12" ' +
        'font-family="JetBrains Mono, monospace" text-anchor="middle">NO HISTORY YET</text>';
      text(el("heatFoot"), "History builds as the daemon runs.");
      return;
    }
    var byDay = {};
    days.forEach(function (entry) { byDay[entry.day] = entry.peak; });

    // 20 week columns x 7 day rows, most recent week on the right. Sized to
    // fill the panel so a cell is readable from across the room.
    var weeks = 20, cell = 34, gap = 4;
    var end = dayAnchor(payload && payload.endDay);
    end.setDate(end.getDate() + (6 - end.getDay()));
    var cells = [];
    var peakSeen = 0, active = 0;
    for (var w = 0; w < weeks; w++) {
      for (var d = 0; d < 7; d++) {
        var cursor = new Date(end);
        cursor.setDate(end.getDate() - ((weeks - 1 - w) * 7 + (6 - d)));
        var key = isoDay(cursor);
        var peak = byDay[key];
        var color = "#16323c";
        if (peak !== undefined && peak !== null) {
          active++;
          if (peak > peakSeen) peakSeen = peak;
          color = peak >= 90 ? "#e0563e" : peak >= 70 ? "#57b6bb"
                : peak >= 40 ? "#2b7a76" : peak > 0 ? "#1d4f52" : "#16323c";
        }
        cells.push('<rect x="' + (w * (cell + gap)) + '" y="' + (d * (cell + gap)) +
          '" width="' + cell + '" height="' + cell + '" rx="4" fill="' + color + '"><title>' +
          key + (peak === undefined ? "" : " · " + Math.round(peak) + "%") + '</title></rect>');
      }
    }
    svg.setAttribute("viewBox", "0 0 " + (weeks * (cell + gap) - gap) +
                                 " " + (7 * (cell + gap) - gap));
    svg.innerHTML = cells.join("");
    text(el("heatFoot"), active + (active === 1 ? " ACTIVE DAY" : " ACTIVE DAYS") +
                         " · PEAK " + Math.round(peakSeen) + "%");
  }

  function dayAnchor(text) {
    // The store buckets days in the daemon host's timezone; anchor charts to
    // its idea of today so a browser in another zone draws the same picture.
    if (typeof text === "string" && /^\d{4}-\d{2}-\d{2}$/.test(text)) {
      var parts = text.split("-");
      return new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]));
    }
    var now = new Date();
    return new Date(now.getFullYear(), now.getMonth(), now.getDate());
  }

  function isoDay(date) {
    return date.getFullYear() + "-" +
      String(date.getMonth() + 1).padStart(2, "0") + "-" +
      String(date.getDate()).padStart(2, "0");
  }

  /* Escaping */

  function escapeHtml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
  function escapeAttr(value) {
    return String(value === null || value === undefined ? "" : value).replace(/[^#\w.,() -]/g, "");
  }

  /* Data */

  function fetchJson(url, options) {
    return fetch(url, options || {}).then(function (response) {
      if (!response.ok) throw new Error(response.status + " " + response.statusText);
      return response.json();
    });
  }

  function tick() {
    fetchJson("/api/v1/state").then(function (data) {
      state.data = data;
      state.ui = data.ui;
      state.failures = 0;
      schedule();
      setLink(true);
      renderPulse(data);
      renderQuota(data);
      renderSpend(data);
      renderHealth(data, state.system);
    }).catch(function () {
      state.failures++;
      // Two misses is a real outage, not a blip; only then does the panel say so.
      if (state.failures >= 2) setLink(false);
    });
  }

  function setLink(ok) {
    if (state.linkOk === ok) return;
    state.linkOk = ok;
    el("linkdot").classList.toggle("down", !ok);
    if (!ok) toast("DAEMON UNREACHABLE");
  }

  function loadTrend() {
    fetchJson("/api/v1/spend-trend?window=today&days=30").then(function (payload) {
      renderTrend(payload.series, state.ui.currency, payload.today);
    }).catch(function () { renderTrend([], state.ui.currency); });
  }

  function loadSystem() {
    fetchJson("/api/v1/system").then(function (system) {
      state.system = system;
      if (state.data) renderHealth(state.data, system);
      var host = system.host || {};
      var lines = [];
      if (host.cpuTempC !== undefined) lines.push("CPU " + host.cpuTempC + "°C");
      if (host.loadavg) lines.push("LOAD " + host.loadavg.join(" "));
      if (host.memUsedPct !== undefined) lines.push("MEM " + host.memUsedPct + "%");
      if (host.uptimeSec !== undefined) lines.push("UP " + duration(host.uptimeSec));
      if (system.store) lines.push("DB " + compact(system.store.bytes) + "B · " +
        compact(system.store.quotaSamples + system.store.spendSamples) + " PTS");
      el("hostFacts").innerHTML = lines.map(escapeHtml).join("<br>");
    }).catch(function () {});
  }

  function heatCandidates() {
    if (!state.data) return [];
    var out = [];
    state.data.providers.forEach(function (provider) {
      provider.quotas.forEach(function (quota) {
        out.push({ id: provider.providerId, name: provider.displayName,
                   scope: quota.scope, label: quota.label });
      });
    });
    return out;
  }

  function loadHeatmap() {
    var options = heatCandidates();
    var picker = el("heatPicker");
    if (!options.length) {
      picker.innerHTML = "";
      renderHeat(null);
      return;
    }
    if (!state.heatProvider || !options.some(function (o) {
      return o.id === state.heatProvider.id && o.scope === state.heatProvider.scope;
    })) {
      state.heatProvider = options[0];
    }
    picker.innerHTML = "";
    options.slice(0, 4).forEach(function (option) {
      var button = document.createElement("button");
      button.type = "button";
      button.textContent = (option.name + " " + option.label).toUpperCase().slice(0, 18);
      button.className = (option.id === state.heatProvider.id &&
                          option.scope === state.heatProvider.scope) ? "on" : "";
      button.addEventListener("click", function () {
        state.heatProvider = option;
        state.lastTouch = Date.now();
        loadHeatmap();
      });
      picker.appendChild(button);
    });
    fetchJson("/api/v1/heatmap?provider=" + encodeURIComponent(state.heatProvider.id) +
              "&scope=" + encodeURIComponent(state.heatProvider.scope))
      .then(renderHeat).catch(function () { renderHeat(null); });
  }

  /* Controls */

  function bindControls() {
    var bright = el("bright");
    var brightVal = el("brightVal");
    bright.addEventListener("input", function () {
      text(brightVal, bright.value + "%");
      state.lastTouch = Date.now();
    });
    bright.addEventListener("change", function () {
      fetch("/api/v1/backlight", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ level: Number(bright.value) })
      }).then(function (response) {
        toast(response.ok ? "BRIGHTNESS " + bright.value + "%" : "BACKLIGHT NOT WRITABLE");
      }).catch(function () { toast("BACKLIGHT FAILED"); });
    });

    el("rotateBtn").addEventListener("click", function () {
      state.rotate = !state.rotate;
      el("rotateBtn").textContent = "AUTO-ROTATE: " + (state.rotate ? "ON" : "OFF");
      state.lastTouch = Date.now();
      toast("AUTO-ROTATE " + (state.rotate ? "ON" : "OFF"));
    });

    el("refreshBtn").addEventListener("click", function () {
      state.lastTouch = Date.now();
      fetch("/api/v1/refresh", { method: "POST" })
        .then(function () { toast("REFRESH REQUESTED"); setTimeout(tick, 1200); })
        .catch(function () { toast("REFRESH FAILED"); });
    });

    el("alertChip").addEventListener("click", function () { go(PAGES.indexOf("quota"), true); });

    fetchJson("/api/v1/backlight").then(function (payload) {
      bright.value = String(Math.round(payload.level));
      text(brightVal, Math.round(payload.level) + "%");
    }).catch(function () { text(brightVal, "N/A"); });
  }

  function clock() {
    var now = new Date();
    text(el("clock"), String(now.getHours()).padStart(2, "0") + ":" +
                      String(now.getMinutes()).padStart(2, "0"));
  }

  function autoRotate() {
    if (!state.rotate || !state.ui.rotateEnabled) return;
    // A touch pins the current page for two full rotation periods.
    if (Date.now() - state.lastTouch < state.ui.rotateSec * 2000) return;
    go(state.page + 1, false);
  }

  /* Boot */

  var timers = { poll: null, pollMs: 0, rotate: null, rotateMs: 0 };

  function schedule() {
    // Config is read from the daemon, so a console change lands mid-session.
    var pollMs = Math.max(2, state.ui.pollSec) * 1000;
    if (pollMs !== timers.pollMs) {
      clearInterval(timers.poll);
      timers.poll = setInterval(tick, pollMs);
      timers.pollMs = pollMs;
    }
    var rotateMs = Math.max(6, state.ui.rotateSec) * 1000;
    if (rotateMs !== timers.rotateMs) {
      clearInterval(timers.rotate);
      timers.rotate = setInterval(autoRotate, rotateMs);
      timers.rotateMs = rotateMs;
    }
  }

  function start() {
    buildChrome();
    bindTouch();
    bindControls();
    go(0, false);
    clock();
    tick();
    loadSystem();

    setInterval(clock, 10000);
    schedule();
    setInterval(function () { if (PAGES[state.page] === "sys") loadSystem(); }, 15000);

    document.addEventListener("contextmenu", function (event) { event.preventDefault(); });
    document.addEventListener("dblclick", function (event) { event.preventDefault(); });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
