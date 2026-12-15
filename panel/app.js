// CadyBot web paneli. gui.py'deki sekmelerin web hali.
// Güvenlik: sayfada gizli bilgi yok. Oturum HttpOnly çerezde (JS göremez), yazma isteklerinde
// /api/me'den alınan X-CSRF-Token başlığı gönderilir. Sunucudan gelen her metin textContent ile
// yazılır (innerHTML yok), böylece chat'ten eklenen bir kelime sayfaya kod sokamaz.
"use strict";

(() => {
  const BOT_NAME = "CadyBot";
  const MAX_BODY_BYTES = 256 * 1024;
  const POLL_MS = 20000; // Ayarlar başka yerden değişti mi diye bakma aralığı
  const LIMITS = { words: 500, domains: 100, customs: 100, timeoutMinutes: 10080, response: 500, cooldown: 3600 };
  const BUILTIN_COMMANDS = ["ban", "timeout", "unban", "kelimeekle", "kelimesil", "temizle"];
  const COMMAND_HELP = {
    ban: "!ban kişi [sebep]  →  kalıcı ban",
    timeout: "!timeout kişi dakika [sebep]  →  süreli susturma",
    unban: "!unban kişi  →  ban veya timeout kaldır",
    kelimeekle: "!kelimeekle kelime sil|ban|timeout dakika  →  yasaklı listeye ekle",
    kelimesil: "!kelimesil kelime  →  yasaklı listeden çıkar",
    temizle: "!temizle kişi  →  kişinin son mesajlarını sil",
  };
  const PENALTY_LABELS = { none: "Sadece sil", timeout: "Timeout", ban: "Kalıcı ban" };
  // Kick'in izin verdiği timeout: 1 dakika - 7 gün (gui.py'deki listeyle aynı)
  const TIMEOUT_PRESETS = [1, 5, 10, 30, 60, 360, 1440, 4320, 10080];
  const DURATION_UNITS = { dk: 1, dakika: 1, saat: 60, sa: 60, "gün": 1440, gun: 1440 };
  const INVALID_DURATION_TEXT = "Süre 1 dakika ile 7 gün arasında olmalı (ör. 5 dk, 45, 6 saat, 1 gün). Daha uzun bir ceza için \"Kalıcı ban\" seç.";
  const ACTION_LABELS = {
    "settings.update": "Ayarları değiştirdi",
    "bot.add": "Botu ekledi",
    "bot.remove": "Botu çıkardı",
    "editor.add": "Editör ekledi",
    "editor.remove": "Editör çıkardı",
  };

  const state = {
    me: null, // {user_id, username}
    csrf: "",
    channels: [],
    own: null, // {broadcaster_user_id, registered, active}
    current: null, // seçili kanalın görünümü (role, needs_mod, ...)
    settings: null,
    version: null,
    stale: false,
    pendingSaves: 0,
    saveChain: Promise.resolve(),
    loadToken: 0, // kanal değişince eski cevapları yok saymak için
    pollTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  /** Güvenli eleman oluşturucu: metinler her zaman textContent olarak girer. */
  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (key === "text") node.textContent = value;
      else if (key === "className") node.className = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value);
    }
    for (const child of children) node.append(child);
    return node;
  }

  const clone = (value) => (typeof structuredClone === "function" ? structuredClone(value) : JSON.parse(JSON.stringify(value)));
  const lower = (s) => s.toLocaleLowerCase("tr-TR");

  function formatTime(value) {
    if (typeof value !== "number" || !Number.isFinite(value)) return "";
    const ms = value > 1e12 ? value : value * 1000; // saniye veya milisaniye gelebilir
    return new Date(ms).toLocaleString("tr-TR");
  }

  // ---------- Bildirimler ----------
  let noticeTimer = null;
  function notify(message, isError = false) {
    const box = $("notice");
    box.textContent = message;
    box.classList.toggle("error", isError);
    box.hidden = false;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { box.hidden = true; }, isError ? 8000 : 4000);
  }

  function setSaveStatus(text) {
    $("save-status").textContent = text;
  }

  // ---------- API ----------
  class ApiError extends Error {
    constructor(status, message, data) {
      super(message);
      this.status = status;
      this.data = data || {};
    }
  }

  async function api(method, path, body, retried = false) {
    const headers = { Accept: "application/json" };
    const options = { method, headers, credentials: "same-origin", cache: "no-store" };
    if (method !== "GET") headers["X-CSRF-Token"] = state.csrf;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
      if (new Blob([options.body]).size > MAX_BODY_BYTES) {
        throw new ApiError(413, "Ayarlar çok büyük (256 KB sınırı). Bazı kelimeleri veya komutları sil.");
      }
    }
    let response;
    try {
      response = await fetch(path, options);
    } catch {
      throw new ApiError(0, "Sunucuya ulaşılamadı. İnternet bağlantını kontrol edip tekrar dene.");
    }
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null; // Bazı hatalar (ör. ters vekilden) JSON olmayabilir
    }
    if (response.ok) return data && typeof data === "object" ? data : {};

    // CSRF anahtarı eskidiyse (ör. sunucu yeniden başladı) yenisini alıp bir kez tekrar dene
    if (response.status === 403 && data && data.code === "csrf" && !retried && method !== "GET") {
      await loadMe();
      return api(method, path, body, true);
    }
    const message = data && typeof data.error === "string" ? data.error : `Beklenmeyen bir hata oldu (${response.status}).`;
    if (response.status === 401) showLogin(message);
    throw new ApiError(response.status, message, data);
  }

  async function loadMe() {
    const me = await api("GET", "/api/me");
    if (typeof me.csrf_token !== "string" || !me.csrf_token) throw new ApiError(500, "Sunucu güvenlik anahtarı göndermedi.");
    state.me = { user_id: me.user_id, username: String(me.username || "") };
    state.csrf = me.csrf_token;
  }

  // ---------- Ekranlar ----------
  function showView(name) {
    $("loading-view").hidden = name !== "loading";
    $("login-view").hidden = name !== "login";
    $("app-view").hidden = name !== "app";
    $("user-box").hidden = name !== "app";
  }

  function showLogin(message) {
    stopPolling();
    state.me = null;
    state.csrf = "";
    state.settings = null;
    $("stale-banner").hidden = true;
    const msg = $("login-message");
    // Sadece oturum düştüyse göster (ilk açılışta "oturum yok" demeye gerek yok)
    msg.hidden = !message;
    msg.textContent = message || "";
    showView("login");
  }

  function selectTab(name) {
    for (const button of document.querySelectorAll(".tabs button")) {
      button.classList.toggle("active", button.dataset.tab === name);
      button.setAttribute("aria-selected", String(button.dataset.tab === name));
    }
    for (const panel of document.querySelectorAll(".tab-panel")) {
      panel.hidden = panel.id !== `tab-${name}`;
    }
    if (name === "perms") loadPermissions();
  }

  function updateTabAvailability() {
    const hasSettings = state.settings !== null;
    for (const button of document.querySelectorAll(".tabs button[data-needs-settings]")) {
      button.disabled = !hasSettings;
    }
    const active = document.querySelector(".tabs button.active");
    if (active && active.disabled) selectTab("status");
  }

  // ---------- Kanallar ----------
  async function loadChannels(preferredId) {
    const data = await api("GET", "/api/channels");
    state.channels = Array.isArray(data.channels) ? data.channels : [];
    state.own = data.own_channel || null;

    const select = $("channel-select");
    select.replaceChildren();
    for (const ch of state.channels) {
      const role = ch.role === "owner" ? "sahip" : "editör";
      const extra = ch.active ? "" : ", bot kapalı";
      select.append(el("option", { value: String(ch.broadcaster_user_id), text: `${ch.slug} (${role}${extra})` }));
    }
    select.disabled = state.channels.length === 0;

    const wanted = preferredId ?? state.current?.broadcaster_user_id ?? state.own?.broadcaster_user_id;
    const found = state.channels.find((c) => c.broadcaster_user_id === wanted) || state.channels[0] || null;
    if (found) {
      select.value = String(found.broadcaster_user_id);
      await openChannel(found.broadcaster_user_id);
    } else {
      state.current = null;
      state.settings = null;
      state.version = null;
      renderAll();
    }
  }

  async function openChannel(channelId) {
    const token = ++state.loadToken;
    state.current = state.channels.find((c) => c.broadcaster_user_id === channelId) || null;
    state.settings = null;
    state.version = null;
    state.stale = false;
    $("stale-banner").hidden = true;
    renderAll();
    if (!state.current) return;
    try {
      const data = await api("GET", `/api/channels/${channelId}/settings`);
      if (token !== state.loadToken) return; // Bu arada başka kanal seçildi
      applyServerSettings(data);
      setSaveStatus("");
    } catch (err) {
      if (token !== state.loadToken) return;
      setSaveStatus("");
      notify(err.message, true);
    }
    renderAll();
    if (!$("tab-perms").hidden) loadPermissions();
  }

  function applyServerSettings(data) {
    if (!data || typeof data.settings !== "object" || typeof data.version !== "number") {
      throw new ApiError(500, "Sunucudan beklenmeyen ayar cevabı geldi.");
    }
    state.settings = data.settings;
    state.version = data.version;
    if (data.channel && state.current && data.channel.broadcaster_user_id === state.current.broadcaster_user_id) {
      Object.assign(state.current, data.channel);
    }
  }

  // ---------- Kaydetme ----------
  /**
   * Ayarlara bir değişiklik uygular ve kaydeder. Kayıtlar sırayla gider (her biri bir öncekinin
   * yeni sürüm numarasını kullanır), böylece hızlı iki tıklama birbiriyle çakışmaz.
   * Döndürdüğü söz (Promise): kaydedilen ayarlar veya hata olursa null.
   */
  function saveChange(mutate) {
    const run = async () => {
      if (!state.settings || !state.current) return null;
      if (state.stale) {
        notify("Ayarlar başka yerden değişti. Önce yukarıdaki 'Yenile' düğmesine bas.", true);
        renderSettings();
        return null;
      }
      const channelId = state.current.broadcaster_user_id;
      const token = state.loadToken;
      const draft = clone(state.settings);
      try {
        mutate(draft);
      } catch {
        notify("Ayarlar beklenmeyen biçimde, sayfayı yenile.", true);
        return null;
      }
      state.pendingSaves++;
      setSaveStatus("Kaydediliyor…");
      try {
        const data = await api("PUT", `/api/channels/${channelId}/settings`, { settings: draft, version: state.version });
        if (token !== state.loadToken) return null;
        applyServerSettings(data); // Sunucunun doğruladığı hali göster
        setSaveStatus("Kaydedildi ✓");
        return state.settings;
      } catch (err) {
        if (token !== state.loadToken) return null;
        if (err.data && err.data.code === "version_conflict") {
          markStale(true);
        } else {
          setSaveStatus("Kaydedilemedi.");
          notify(err.message, true);
        }
        return null;
      } finally {
        state.pendingSaves--;
        if (token === state.loadToken) renderSettings();
      }
    };
    state.saveChain = state.saveChain.then(run, run);
    return state.saveChain;
  }

  /** fromSave: kendi kaydımız reddedildi mi (true) yoksa arka plan kontrolü mü fark etti (false)? */
  function markStale(fromSave) {
    state.stale = true;
    $("stale-text").textContent = fromSave
      ? "Ayarlar başka bir yerden değişti (chat komutu veya başka bir editör). Son değişikliğin kaydedilmedi; yenileyip tekrar yap."
      : "Ayarlar başka bir yerden değişti (chat komutu veya başka bir editör). Görmek için yenile.";
    $("stale-banner").hidden = false;
    if (fromSave) setSaveStatus("Kaydedilmedi: ayarlar başka yerden değişti.");
  }

  async function reloadSettings() {
    if (!state.current) return;
    $("stale-reload").disabled = true;
    try {
      await loadChannels(state.current.broadcaster_user_id);
      if (state.settings) {
        state.stale = false;
        $("stale-banner").hidden = true;
        notify("Ayarlar yenilendi.");
      }
    } catch (err) {
      notify(err.message, true);
    } finally {
      $("stale-reload").disabled = false;
    }
  }

  // Başka yerden (chat komutu, başka editör) değişiklik var mı? Varsa uyarı göster.
  async function poll() {
    if (document.hidden || !state.current || !state.settings || state.stale || state.pendingSaves > 0) return;
    const channelId = state.current.broadcaster_user_id;
    const token = state.loadToken;
    try {
      const data = await api("GET", `/api/channels/${channelId}/settings`);
      if (token !== state.loadToken || state.pendingSaves > 0) return;
      if (data.channel && state.current) {
        Object.assign(state.current, data.channel);
        renderStatus();
      }
      // Sadece daha yeni bir sürüm uyarı sebebi (kendi kaydımızın cevabı GET'ten önce gelmiş olabilir)
      if (typeof data.version === "number" && data.version > state.version) markStale(false);
    } catch {
      // Arka plan kontrolü: hata olursa sessizce bir sonrakini bekle (401 zaten giriş ekranını açar)
    }
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = setInterval(poll, POLL_MS);
  }
  function stopPolling() {
    if (state.pollTimer) clearInterval(state.pollTimer);
    state.pollTimer = null;
  }

  // ---------- Ceza seçici ----------
  /** Dakikayı okunur yazar: 1440 -> "1 gün", 360 -> "6 saat", 45 -> "45 dk". */
  function durationText(minutes) {
    if (minutes % 1440 === 0) return `${minutes / 1440} gün`;
    if (minutes % 60 === 0) return `${minutes / 60} saat`;
    return `${minutes} dk`;
  }

  /** "1 gün", "6 saat", "30 dk", "45" -> dakika. Geçersiz veya 1 dk-7 gün dışındaysa null. */
  function parseDuration(text) {
    const match = /^([0-9]{1,6})\s*([^\s0-9]*)$/.exec(String(text).trim().toLocaleLowerCase("tr-TR"));
    if (!match) return null;
    const factor = DURATION_UNITS[match[2] || "dk"];
    if (!factor) return null;
    const minutes = Number(match[1]) * factor;
    return minutes >= 1 && minutes <= LIMITS.timeoutMinutes ? minutes : null;
  }

  function penaltyText(penalty) {
    if (!penalty || typeof penalty !== "object") return PENALTY_LABELS.none; // Bot da böyle davranır
    if (penalty.type === "timeout") return Number.isInteger(penalty.minutes) && penalty.minutes >= 1 ? `Timeout ${durationText(penalty.minutes)}` : "Timeout";
    return PENALTY_LABELS[penalty.type] || PENALTY_LABELS.none;
  }

  /** Süre kutusu: hazır süreler listesinden seçilir (datalist) veya elle yazılır. */
  function makeDurationInput(minutes) {
    return el("input", {
      type: "text", list: "timeout-presets", value: durationText(minutes), size: "8",
      maxlength: "12", autocomplete: "off", "aria-label": "Süre", title: "Ör. 5 dk, 45, 6 saat, 1 gün",
    });
  }

  function makePenaltySelect(current) {
    const select = el("select", { "aria-label": "Ceza türü" });
    for (const [value, label] of Object.entries(PENALTY_LABELS)) select.append(el("option", { value, text: label }));
    select.value = PENALTY_LABELS[current] ? current : "none";
    return select;
  }

  function makePenaltyPicker(container, onChange) {
    const select = makePenaltySelect("none");
    const minutes = makeDurationInput(5);
    const wrap = el("span", { className: "penalty" }, select, minutes);
    container.replaceChildren(wrap);

    // Süre sadece Timeout'ta anlamlı: diğer seçeneklerde kutu gizlenir ("Sadece sil · 5 dk" yanıltmasın)
    const updateMinutes = () => {
      const isTimeout = select.value === "timeout";
      minutes.disabled = !isTimeout;
      minutes.hidden = !isTimeout;
    };
    const picker = {
      /** Seçili ceza. Timeout süresi geçersizse null (çağıran uyarır, kaydetmez). */
      get() {
        if (select.value !== "timeout") return { type: select.value };
        const m = parseDuration(minutes.value);
        if (m === null) return null;
        minutes.value = durationText(m);
        return { type: "timeout", minutes: m };
      },
      set(penalty) {
        if (document.activeElement === minutes) return; // Yazdığı değeri ezmeyelim
        const p = penalty || { type: "none" };
        select.value = PENALTY_LABELS[p.type] ? p.type : "none";
        if (p.type === "timeout" && Number.isInteger(p.minutes) && p.minutes >= 1) minutes.value = durationText(p.minutes);
        updateMinutes();
      },
    };
    const changed = () => {
      updateMinutes();
      if (!onChange) return;
      const p = picker.get();
      if (p === null) {
        notify(INVALID_DURATION_TEXT, true);
        renderSettings(); // Ekrana kayıttaki değeri geri koy
        return;
      }
      onChange(p);
    };
    select.addEventListener("change", changed);
    minutes.addEventListener("change", changed); // change: kutudan çıkınca veya Enter'da
    updateMinutes();
    return picker;
  }

  let wordPenalty, linkPenalty;

  // ---------- Kelime listesinde hücre içi ceza seçici ----------
  // Ceza hücresine tıklayınca veya Tab ile gelip Enter'a basınca hücrenin içinde açılır:
  // Sadece sil / Kalıcı ban seçilince hemen kaydeder; Timeout seçilince süre kutusu açılır,
  // süre listeden seçilince, Enter'a veya ✓'ye basılınca kaydeder. Esc veya dışarı tıklama vazgeçer.
  let penaltyEditor = null; // {cell, word, penalty} : aynı anda tek seçici
  let focusPenaltyWord = null; // kayıttan sonra klavye odağı bu kelimenin hücresine dönsün

  function fillPenaltyCell(cell, word, penalty) {
    const text = penaltyText(penalty);
    cell.replaceChildren(text);
    cell.setAttribute("aria-label", `${word} cezası: ${text}. Değiştirmek için Enter.`);
  }

  function makePenaltyCell(word, penalty) {
    const cell = el("td", {
      className: "penalty-cell", tabindex: "0", role: "button", title: "Cezayı değiştirmek için tıkla",
    });
    cell.dataset.word = word;
    fillPenaltyCell(cell, word, penalty);
    cell.addEventListener("click", () => { if (!cell.contains(penaltyEditor?.box || null)) openPenaltyEditor(cell, word, penalty); });
    cell.addEventListener("keydown", (e) => {
      if (e.target === cell && (e.key === "Enter" || e.key === " ")) {
        e.preventDefault();
        openPenaltyEditor(cell, word, penalty);
      }
    });
    return cell;
  }

  function closePenaltyEditor({ restoreFocus = false } = {}) {
    const editor = penaltyEditor;
    if (!editor) return;
    penaltyEditor = null;
    if (editor.cell.isConnected) {
      fillPenaltyCell(editor.cell, editor.word, editor.penalty);
      if (restoreFocus) editor.cell.focus();
    }
  }

  function openPenaltyEditor(cell, word, penalty) {
    closePenaltyEditor();
    const currentType = penalty && PENALTY_LABELS[penalty.type] ? penalty.type : "none";
    const select = makePenaltySelect(currentType);
    const minutes = makeDurationInput(currentType === "timeout" && Number.isInteger(penalty.minutes) ? penalty.minutes : 5);
    const ok = el("button", { type: "button", className: "small-btn", text: "✓", title: "Kaydet", "aria-label": "Süreyi kaydet" });
    const box = el("span", { className: "penalty inline-editor" }, select, minutes, ok);
    const showMinutes = () => {
      const isTimeout = select.value === "timeout";
      minutes.hidden = !isTimeout;
      ok.hidden = !isTimeout;
    };
    showMinutes();
    penaltyEditor = { cell, word, penalty, box };
    cell.replaceChildren(box);

    const commit = ({ quiet = false } = {}) => {
      let chosen;
      if (select.value === "timeout") {
        const m = parseDuration(minutes.value);
        if (m === null) {
          if (!quiet) { notify(INVALID_DURATION_TEXT, true); minutes.focus(); } // Seçici açık kalır
          return;
        }
        chosen = { type: "timeout", minutes: m };
      } else {
        chosen = { type: select.value };
      }
      closePenaltyEditor();
      saveWordPenalty(word, chosen);
    };

    select.addEventListener("change", () => {
      showMinutes();
      if (select.value === "timeout") minutes.focus();
      else commit();
    });
    minutes.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); commit(); }
    });
    // Hazır süreler listesinden seçim (yazarken değil): hemen kaydet
    minutes.addEventListener("input", (e) => {
      if (!e.inputType || e.inputType === "insertReplacementText") commit({ quiet: true });
    });
    ok.addEventListener("mousedown", (e) => e.preventDefault()); // Tıklarken odak kaybolup "vazgeç" sayılmasın
    ok.addEventListener("click", () => commit());
    box.addEventListener("keydown", (e) => {
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closePenaltyEditor({ restoreFocus: true }); }
    });
    box.addEventListener("focusout", () => {
      setTimeout(() => {
        if (penaltyEditor && penaltyEditor.box === box && !box.contains(document.activeElement)) closePenaltyEditor();
      }, 0);
    });
    select.focus();
  }

  async function saveWordPenalty(word, penalty) {
    const key = lower(word);
    let ran = false; // Ayarlar eskiyse saveChange değişikliği hiç çalıştırmaz; o zaman "silinmiş" demeyelim
    let found = false;
    focusPenaltyWord = key;
    await saveChange((s) => {
      ran = true;
      found = false;
      for (const w of s.word_filter.words) {
        if (lower(w.word) === key) { w.penalty = penalty; found = true; }
      }
    });
    if (ran && !found) notify(`"${word}" bu arada listeden silinmiş.`, true);
  }

  // ---------- Çizim ----------
  function renderAll() {
    renderStatus();
    renderSettings();
    updateTabAvailability();
  }

  function renderStatus() {
    $("user-name").textContent = state.me ? `Giriş: ${state.me.username}` : "";

    const own = state.own;
    const ownChannel = own ? state.channels.find((c) => c.broadcaster_user_id === own.broadcaster_user_id) : null;
    const ownActive = Boolean(own && own.active);
    $("own-status").textContent = !own
      ? ""
      : ownActive
        ? `Bot kanalında çalışıyor${ownChannel ? ` (kick.com/${ownChannel.slug})` : ""}.`
        : own.registered
          ? "Bot kanalından çıkarılmış. İstersen tekrar ekleyebilirsin."
          : "Bot henüz kanalında değil.";
    $("add-bot-btn").hidden = !own || ownActive;
    $("remove-bot-btn").hidden = !ownActive;
    $("mod-hint").hidden = !ownActive;

    const cur = state.current;
    $("current-box").hidden = !cur;
    $("no-channel").hidden = Boolean(cur) || ownActive;
    if (cur) {
      $("current-slug").textContent = cur.slug;
      $("current-role").textContent = cur.role === "owner" ? "Bu kanalın sahibisin." : "Bu kanalda editörsün.";
      $("current-active").textContent = cur.active ? "Bot bu kanalda açık." : "Bot bu kanalda kapalı (ayarlar saklanıyor).";
      $("forbidden-warn").hidden = !cur.needs_mod;
      const when = formatTime(cur.last_forbidden_at);
      $("forbidden-time").textContent = when ? `Son ret: ${when}.` : "";
    }
  }

  function renderSettings() {
    const s = state.settings;
    if (!s) return;
    const wf = s.word_filter || {};
    $("word-enabled").checked = Boolean(wf.enabled);
    // Liste yeniden çiziliyor: açık seçici eski satırın üstünde asılı kalmasın
    const editorHadFocus = Boolean(penaltyEditor && penaltyEditor.box.contains(document.activeElement));
    if (penaltyEditor) {
      if (editorHadFocus && !focusPenaltyWord) focusPenaltyWord = lower(penaltyEditor.word);
      penaltyEditor = null;
    }
    const words = Array.isArray(wf.words) ? wf.words : [];
    $("word-rows").replaceChildren(
      ...words.map((w) =>
        el("tr", {},
          el("td", { className: "break", text: w.word }),
          makePenaltyCell(w.word, w.penalty),
          el("td", {}, el("button", { type: "button", className: "secondary small-btn", text: "Sil", onclick: () => removeWord(w.word) })),
        ),
      ),
    );
    if (words.length === 0) $("word-rows").append(el("tr", {}, el("td", { colspan: "3", className: "muted", text: "Liste boş." })));
    $("word-count").textContent = `${words.length} / ${LIMITS.words} kelime`;
    if (focusPenaltyWord !== null) {
      const key = focusPenaltyWord;
      focusPenaltyWord = null;
      // Klavye kullanıcısı kaldığı yerden devam etsin (odak başka bir kutudaysa çalmayız)
      const active = document.activeElement;
      if (!active || active === document.body || editorHadFocus) {
        const cell = [...$("word-rows").querySelectorAll("td.penalty-cell")].find((c) => lower(c.dataset.word) === key);
        if (cell) cell.focus();
      }
    }

    const lf = s.link_filter || {};
    $("link-enabled").checked = Boolean(lf.enabled);
    linkPenalty.set(lf.penalty);
    const domains = Array.isArray(lf.allowed_domains) ? lf.allowed_domains : [];
    $("domain-rows").replaceChildren(
      ...domains.map((d) =>
        el("li", {}, el("span", { text: d }),
          el("button", { type: "button", className: "secondary small-btn", text: "Sil", onclick: () => removeDomain(d) })),
      ),
    );
    if (domains.length === 0) $("domain-rows").append(el("li", { className: "muted", text: "İzinli site yok: tüm linkler silinir." }));

    const commands = s.commands || {};
    for (const name of BUILTIN_COMMANDS) $(`cmd-${name}`).checked = commands[name] !== false;
    $("chat-replies").checked = s.chat_replies !== false;

    const customs = Array.isArray(s.custom_commands) ? s.custom_commands : [];
    $("custom-rows").replaceChildren(
      ...customs.map((c) =>
        el("tr", { className: "clickable", title: "Düzenlemek için tıkla", onclick: () => fillCustomForm(c) },
          el("td", { text: `!${c.name}` }),
          el("td", { className: "break", text: c.response }),
          el("td", { text: `${c.cooldown_seconds} sn` }),
          el("td", { text: c.mod_only ? "Evet" : "Hayır" }),
          el("td", { text: c.enabled ? "Açık" : "Kapalı" }),
          el("td", {}, el("button", {
            type: "button", className: "secondary small-btn", text: "Sil",
            onclick: (e) => { e.stopPropagation(); removeCustom(c.name); },
          })),
        ),
      ),
    );
    if (customs.length === 0) $("custom-rows").append(el("tr", {}, el("td", { colspan: "6", className: "muted", text: "Henüz özel komut yok." })));
    $("custom-count").textContent = `${customs.length} / ${LIMITS.customs} komut`;
  }

  // ---------- Kelimeler ----------
  async function addWord(event) {
    event.preventDefault();
    const word = $("new-word").value.split(/\s+/).filter(Boolean).join(" ");
    if (!word) return notify("Önce bir kelime yaz.", true);
    const penalty = wordPenalty.get();
    if (penalty === null) return notify(INVALID_DURATION_TEXT, true); // Kelime kutuda kalır, süre düzeltilir
    const key = lower(word);
    const exists = (state.settings?.word_filter?.words || []).some((w) => lower(w.word) === key);
    if (!exists && (state.settings?.word_filter?.words || []).length >= LIMITS.words) {
      return notify(`En fazla ${LIMITS.words} kelime eklenebilir.`, true);
    }
    const saved = await saveChange((s) => {
      const list = s.word_filter.words.filter((w) => lower(w.word) !== key);
      list.push({ word, penalty }); // Zaten varsa eski davranış: cezası güncellenir
      s.word_filter.words = list;
    });
    if (saved) {
      $("new-word").value = "";
      if (!saved.word_filter.words.some((w) => lower(w.word) === key)) notify("Kelime sunucu tarafından kabul edilmedi (çok uzun veya geçersiz olabilir).", true);
    }
  }

  function removeWord(word) {
    const key = lower(word);
    saveChange((s) => { s.word_filter.words = s.word_filter.words.filter((w) => lower(w.word) !== key); });
  }

  // ---------- Siteler ----------
  async function addDomain(event) {
    event.preventDefault();
    const domain = $("new-domain").value.trim();
    if (!domain) return;
    const domains = state.settings?.link_filter?.allowed_domains || [];
    if (domains.length >= LIMITS.domains) return notify(`En fazla ${LIMITS.domains} site eklenebilir.`, true);
    const before = domains.length;
    const saved = await saveChange((s) => { s.link_filter.allowed_domains.push(domain); });
    if (saved) {
      $("new-domain").value = "";
      if (saved.link_filter.allowed_domains.length === before) notify("Site eklenmedi: geçersiz site adı veya zaten listede.", true);
    }
  }

  function removeDomain(domain) {
    saveChange((s) => { s.link_filter.allowed_domains = s.link_filter.allowed_domains.filter((d) => d !== domain); });
  }

  // ---------- Özel komutlar ----------
  function fillCustomForm(c) {
    $("c-name").value = c.name;
    $("c-response").value = c.response;
    $("c-cooldown").value = String(c.cooldown_seconds);
    $("c-mod").checked = Boolean(c.mod_only);
    $("c-enabled").checked = Boolean(c.enabled);
    $("c-name").focus();
  }

  function clearCustomForm() {
    $("custom-form").reset();
    $("c-cooldown").value = "10";
    $("c-enabled").checked = true;
  }

  async function saveCustom(event) {
    event.preventDefault();
    const name = lower($("c-name").value.trim().replace(/^!+/, ""));
    const response = $("c-response").value.trim();
    if (!name || !/^[\p{L}\p{N}]+$/u.test(name)) return notify("Komut adı sadece harf ve rakamdan oluşmalı (ör. discord).", true);
    if (BUILTIN_COMMANDS.includes(name)) return notify(`'${name}' hazır bir komutun adı, başka bir ad seç.`, true);
    if (!response) return notify("Komutun cevabını yaz.", true);
    if (response.length > LIMITS.response) return notify("Kick mesajları en fazla 500 karakter olabilir.", true);
    let cooldown = parseInt($("c-cooldown").value, 10);
    if (!Number.isFinite(cooldown)) cooldown = 10;
    const item = {
      name,
      response,
      cooldown_seconds: Math.max(0, Math.min(LIMITS.cooldown, cooldown)),
      mod_only: $("c-mod").checked,
      enabled: $("c-enabled").checked,
    };
    const customs = state.settings?.custom_commands || [];
    if (!customs.some((c) => c.name === name) && customs.length >= LIMITS.customs) {
      return notify(`En fazla ${LIMITS.customs} özel komut eklenebilir.`, true);
    }
    const saved = await saveChange((s) => {
      s.custom_commands = s.custom_commands.filter((c) => c.name !== name).concat([item]);
    });
    if (saved) {
      if (saved.custom_commands.some((c) => c.name === name)) clearCustomForm();
      else notify("Komut sunucu tarafından kabul edilmedi (geçersiz ad veya cevap).", true);
    }
  }

  function removeCustom(name) {
    saveChange((s) => { s.custom_commands = s.custom_commands.filter((c) => c.name !== name); });
    if (lower($("c-name").value.trim()) === name) clearCustomForm();
  }

  // ---------- Botu ekle / çıkar ----------
  async function addBot() {
    if (!state.own) return;
    const button = $("add-bot-btn");
    button.disabled = true;
    try {
      const data = await api("POST", `/api/channels/${state.own.broadcaster_user_id}/bot`);
      notify(typeof data.message === "string" ? data.message : `Bot eklendi. Chat'e /mod ${BOT_NAME} yazmayı unutma.`);
      await loadChannels(state.own.broadcaster_user_id);
    } catch (err) {
      notify(err.message, true);
    } finally {
      button.disabled = false;
    }
  }

  async function removeBot() {
    if (!state.own) return;
    if (!window.confirm("Bot kanalından çıkarılsın mı? Ayarların silinmez, sonra tekrar ekleyebilirsin.")) return;
    const button = $("remove-bot-btn");
    button.disabled = true;
    try {
      await api("DELETE", `/api/channels/${state.own.broadcaster_user_id}/bot`);
      notify("Bot kanalından çıkarıldı.");
      await loadChannels(state.own.broadcaster_user_id);
    } catch (err) {
      notify(err.message, true);
    } finally {
      button.disabled = false;
    }
  }

  // ---------- Yetkiler ----------
  async function loadPermissions() {
    const cur = state.current;
    const isOwner = Boolean(cur && cur.role === "owner");
    $("perm-role").textContent = !cur ? "Kanal seçilmedi." : isOwner ? "Bu kanalın sahibisin." : "Bu kanalda editörsün; editörleri sadece sahip görebilir.";
    $("owner-perms").hidden = !isOwner;
    if (!isOwner) return;
    const channelId = cur.broadcaster_user_id;
    const token = state.loadToken;
    try {
      const [editors, audit] = await Promise.all([
        api("GET", `/api/channels/${channelId}/editors`),
        api("GET", `/api/channels/${channelId}/audit`),
      ]);
      if (token !== state.loadToken) return;
      renderEditors(Array.isArray(editors.editors) ? editors.editors : [], channelId);
      renderAudit(Array.isArray(audit.entries) ? audit.entries : []);
    } catch (err) {
      if (token === state.loadToken) notify(err.message, true);
    }
  }

  function renderEditors(editors, channelId) {
    $("editor-rows").replaceChildren(
      ...editors.map((e) =>
        el("li", {}, el("span", { text: e.username || String(e.user_id) }),
          el("button", { type: "button", className: "secondary small-btn", text: "Kaldır", onclick: () => removeEditor(channelId, e) })),
      ),
    );
    if (editors.length === 0) $("editor-rows").append(el("li", { className: "muted", text: "Editör yok." }));
  }

  function renderAudit(entries) {
    $("audit-rows").replaceChildren(
      ...entries.map((a) => {
        let what = ACTION_LABELS[a.action] || String(a.action);
        const d = a.details && typeof a.details === "object" ? a.details : {};
        if (d.username) what += `: ${d.username}`;
        else if (d.slug) what += `: ${d.slug}`;
        return el("tr", {}, el("td", { text: formatTime(a.created_at) }), el("td", { text: a.actor_name || "" }), el("td", { className: "break", text: what }));
      }),
    );
    if (entries.length === 0) $("audit-rows").append(el("tr", {}, el("td", { colspan: "3", className: "muted", text: "Kayıt yok." })));
  }

  async function addEditor(event) {
    event.preventDefault();
    if (!state.current) return;
    const slug = lower($("new-editor").value.trim().replace(/^https?:\/\/(www\.)?kick\.com\//i, "").replace(/\/+$/, ""));
    if (!/^[a-z0-9_-]{1,25}$/.test(slug)) return notify("Kanal adı geçersiz (kick.com/ sonrasındaki kısmı yaz).", true);
    try {
      await api("POST", `/api/channels/${state.current.broadcaster_user_id}/editors`, { slug });
      $("new-editor").value = "";
      notify(`${slug} editör olarak eklendi.`);
      loadPermissions();
    } catch (err) {
      notify(err.message, true);
    }
  }

  async function removeEditor(channelId, editor) {
    if (!window.confirm(`${editor.username || editor.user_id} editörlükten çıkarılsın mı?`)) return;
    try {
      await api("DELETE", `/api/channels/${channelId}/editors/${encodeURIComponent(editor.user_id)}`);
      notify("Editör çıkarıldı.");
      loadPermissions();
    } catch (err) {
      notify(err.message, true);
    }
  }

  // ---------- Çıkış ----------
  async function logout() {
    try {
      await api("POST", "/auth/logout");
    } catch (err) {
      if (err.status !== 401) return notify(err.message, true);
    }
    showLogin("");
  }

  // ---------- Başlangıç ----------
  function buildStaticParts() {
    // Süre kutularının ortak hazır süre listesi (1 dk - 7 gün)
    document.body.append(el("datalist", { id: "timeout-presets" },
      ...TIMEOUT_PRESETS.map((m) => el("option", { value: durationText(m) }))));
    wordPenalty = makePenaltyPicker($("word-penalty"), null); // Ön seçim: Sadece sil
    wordPenalty.set({ type: "none" });
    linkPenalty = makePenaltyPicker($("link-penalty"), (p) => saveChange((s) => { s.link_filter.penalty = p; }));

    const box = $("command-checks");
    for (const name of BUILTIN_COMMANDS) {
      const input = el("input", { type: "checkbox", id: `cmd-${name}` });
      // Değer tıklama anında alınır: sıradaki kayıt beklerken ekran yeniden çizilip kutu değişebilir
      input.addEventListener("change", () => {
        const value = input.checked;
        saveChange((s) => { s.commands[name] = value; });
      });
      box.append(el("label", { className: "check" }, input, ` ${COMMAND_HELP[name]}`));
    }

    const bindCheck = (id, apply) => $(id).addEventListener("change", (e) => {
      const value = e.target.checked; // tıklama anındaki değer (yukarıdaki nedenle)
      saveChange((s) => apply(s, value));
    });
    bindCheck("word-enabled", (s, v) => { s.word_filter.enabled = v; });
    bindCheck("link-enabled", (s, v) => { s.link_filter.enabled = v; });
    bindCheck("chat-replies", (s, v) => { s.chat_replies = v; });

    $("word-form").addEventListener("submit", addWord);
    $("domain-form").addEventListener("submit", addDomain);
    $("custom-form").addEventListener("submit", saveCustom);
    $("c-clear").addEventListener("click", clearCustomForm);
    $("editor-form").addEventListener("submit", addEditor);
    $("audit-reload").addEventListener("click", loadPermissions);
    $("add-bot-btn").addEventListener("click", addBot);
    $("remove-bot-btn").addEventListener("click", removeBot);
    $("logout-btn").addEventListener("click", logout);
    $("stale-reload").addEventListener("click", reloadSettings);
    $("channel-select").addEventListener("change", (e) => openChannel(Number(e.target.value)));
    for (const button of document.querySelectorAll(".tabs button")) {
      button.addEventListener("click", () => selectTab(button.dataset.tab));
    }
    document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
  }

  async function start() {
    buildStaticParts();
    showView("loading");
    try {
      await loadMe();
    } catch (err) {
      if (err.status === 401) return showLogin("");
      $("loading-view").replaceChildren(el("p", { className: "error", text: err.message }),
        el("button", { type: "button", text: "Tekrar dene", onclick: () => window.location.reload() }));
      return;
    }
    showView("app");
    renderAll();
    try {
      await loadChannels();
    } catch (err) {
      notify(err.message, true);
    }
    startPolling();
  }

  document.addEventListener("DOMContentLoaded", start);
})();
