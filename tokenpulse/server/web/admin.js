/* TokenPulse management console. Same daemon, desktop-friendly settings UI. */
(function () {
  "use strict";

  var TOKEN_KEY = "tokenpulse.apiToken";
  var state = { settings: null, providerEdits: {}, dirty: false };

  var el = function (id) { return document.getElementById(id); };

  function token() { return localStorage.getItem(TOKEN_KEY) || ""; }

  function headers(extra) {
    var out = extra || {};
    var value = token();
    if (value) out["Authorization"] = "Bearer " + value;
    return out;
  }

  function toast(message) {
    var node = el("toast");
    node.textContent = message;
    node.classList.add("on");
    clearTimeout(node._timer);
    node._timer = setTimeout(function () { node.classList.remove("on"); }, 2400);
  }

  function askToken() {
    var value = prompt("API token (from API_TOKEN in secrets.env):", token());
    if (value === null) return;
    localStorage.setItem(TOKEN_KEY, value.trim());
    load();
  }

  function api(path, options) {
    options = options || {};
    options.headers = headers(options.headers);
    return fetch(path, options).then(function (response) {
      el("linkdot").classList.remove("down");
      if (response.status === 401) {
        el("authNote").hidden = false;
        throw new Error("unauthorized");
      }
      el("authNote").hidden = true;
      return response.json().then(function (body) {
        if (!response.ok) throw new Error(body.error || response.status);
        return body;
      });
    }, function (err) {
      el("linkdot").classList.add("down");
      throw err;
    });
  }

  /* Populate */

  function fill(data) {
    state.settings = data;
    state.providerEdits = {};
    state.dirty = false;
    var inputs = document.querySelectorAll("[data-path]");
    for (var i = 0; i < inputs.length; i++) {
      var input = inputs[i];
      var entry = data.settings[input.getAttribute("data-path")];
      if (!entry) continue;
      if (input.type === "checkbox") input.checked = !!entry.value;
      else input.value = entry.value === null || entry.value === undefined ? "" : entry.value;
    }
    renderProviders(data.providers);
    el("sysline").textContent =
      "config " + (data.configSource || "defaults") +
      " · overrides " + data.overridesPath +
      " · api token " + (data.apiTokenConfigured ? "SET" : "NOT SET (writes open on the LAN)");
    updateDirty();
  }

  function renderProviders(providers) {
    var host = el("providers");
    host.innerHTML = "";
    if (!providers.length) {
      host.innerHTML = '<div class="hint">No providers in config.toml.</div>';
      return;
    }
    providers.forEach(function (provider) {
      var row = document.createElement("div");
      row.className = "prov-row";

      var led = document.createElement("span");
      led.className = "led " + provider.health;
      row.appendChild(led);

      var name = document.createElement("div");
      name.className = "prov-name";
      name.textContent = provider.displayName;
      var sub = document.createElement("div");
      sub.className = "prov-sub mono";
      sub.textContent = provider.id + " · " + provider.type +
        (provider.overridden ? " · overridden" : "");
      name.appendChild(sub);
      row.appendChild(name);

      var interval = document.createElement("input");
      interval.type = "number";
      interval.min = "30";
      interval.className = "prov-interval";
      interval.value = provider.intervalSec === null ? "" : provider.intervalSec;
      interval.placeholder = "default";
      interval.title = "poll interval, seconds";
      interval.addEventListener("change", function () {
        var raw = parseInt(interval.value, 10);
        if (!isNaN(raw) && raw >= 30) edit(provider.id).interval_sec = raw;
        markDirty();
      });
      row.appendChild(interval);

      var toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "a-btn small " + (provider.enabled ? "" : "ghost");
      toggle.textContent = provider.enabled ? "ENABLED" : "DISABLED";
      toggle.addEventListener("click", function () {
        var current = edit(provider.id);
        var enabled = "enabled" in current ? current.enabled : provider.enabled;
        current.enabled = !enabled;
        toggle.textContent = current.enabled ? "ENABLED" : "DISABLED";
        toggle.className = "a-btn small " + (current.enabled ? "" : "ghost");
        markDirty();
      });
      row.appendChild(toggle);

      host.appendChild(row);
    });
  }

  function edit(providerId) {
    if (!state.providerEdits[providerId]) state.providerEdits[providerId] = {};
    return state.providerEdits[providerId];
  }

  /* Dirty tracking + save */

  function collectSettings() {
    var out = {};
    var inputs = document.querySelectorAll("[data-path]");
    for (var i = 0; i < inputs.length; i++) {
      var input = inputs[i];
      var path = input.getAttribute("data-path");
      var entry = state.settings && state.settings.settings[path];
      if (!entry) continue;
      var value;
      if (input.type === "checkbox") value = input.checked;
      else if (input.type === "number") {
        if (input.value === "") continue;
        value = Number(input.value);
        if (isNaN(value)) continue;
      } else value = input.value;
      var current = entry.value === null || entry.value === undefined ? "" : entry.value;
      if (input.type === "checkbox" ? value !== !!current : String(value) !== String(current)) {
        out[path] = value;
      }
    }
    return out;
  }

  function markDirty() { state.dirty = true; updateDirty(); }

  function updateDirty() {
    var changed = Object.keys(collectSettings()).length ||
                  Object.keys(state.providerEdits).length;
    el("saveBtn").disabled = !changed;
    el("restartHint").hidden = !Object.keys(state.providerEdits).length;
  }

  function save() {
    var body = { settings: collectSettings(), providers: state.providerEdits };
    if (!Object.keys(body.settings).length && !Object.keys(body.providers).length) {
      toast("NOTHING TO SAVE");
      return;
    }
    api("/api/v1/admin/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    }).then(function (result) {
      var note = "SAVED";
      if (result.restartNeeded && result.restartNeeded.length) {
        note += " · RESTART NEEDED FOR " + result.restartNeeded.length + " CHANGE(S)";
      }
      toast(note);
      load();
    }).catch(function (err) { toast("SAVE FAILED: " + err.message); });
  }

  function restart() {
    if (!confirm("Restart the TokenPulse daemon now?")) return;
    api("/api/v1/admin/restart", { method: "POST" }).then(function () {
      toast("RESTARTING");
      setTimeout(load, 4000);
    }).catch(function (err) { toast("RESTART FAILED: " + err.message); });
  }

  /* Brightness applies live, outside the save cycle. */

  function bindBrightness() {
    var slider = el("s-bright");
    slider.addEventListener("input", function () {
      el("brightVal").textContent = slider.value + "%";
    });
    slider.addEventListener("change", function () {
      api("/api/v1/backlight", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ level: Number(slider.value) })
      }).then(function () { toast("BRIGHTNESS " + slider.value + "%"); })
        .catch(function (err) {
          toast(err.message === "unauthorized" ? "TOKEN REQUIRED" : "NO BACKLIGHT ON THIS HOST");
        });
    });
    api("/api/v1/backlight").then(function (payload) {
      slider.value = String(Math.round(payload.level));
      el("brightVal").textContent = Math.round(payload.level) + "%";
    }).catch(function () {
      el("brightVal").textContent = "N/A";
      slider.disabled = true;
    });
  }

  function load() {
    api("/api/v1/admin/settings").then(fill).catch(function (err) {
      if (err.message !== "unauthorized") toast("LOAD FAILED: " + err.message);
    });
  }

  function start() {
    el("tokenBtn").addEventListener("click", askToken);
    el("saveBtn").addEventListener("click", save);
    el("reloadBtn").addEventListener("click", load);
    el("restartBtn").addEventListener("click", restart);
    el("refreshBtn").addEventListener("click", function () {
      api("/api/v1/refresh", { method: "POST" })
        .then(function () { toast("POLL REQUESTED"); })
        .catch(function (err) { toast("FAILED: " + err.message); });
    });
    document.addEventListener("input", function (event) {
      if (event.target.hasAttribute && event.target.hasAttribute("data-path")) updateDirty();
    });
    bindBrightness();
    load();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
