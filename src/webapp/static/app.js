"use strict";

const tg = window.Telegram?.WebApp;
const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";
const PLATFORMS = { youtube: "YouTube", instagram: "Instagram", x: "X", facebook: "Facebook", tiktok: "TikTok" };
const ERRORS = {
  unsupported: "unsupported", tiktok_off: "tiktokOff", chat_only: "chatOnly", fetch_failed: "fetchFail",
  busy: "busy", too_big: "tooBig", blocked: "blocked", expired: "expired", unauthorized: "expired",
  unreachable: "unreachable", not_feed: "notFeed", limit: "limit",
};

/* The person's own pick wins over the language of their Telegram app. */
const picked = () => { try { return localStorage.getItem("lang"); } catch { return null; } };
const code = picked() || tg?.initDataUnsafe?.user?.language_code?.slice(0, 2);
const lang = I18N[code] ? code : "uz";
const state = { maxClip: 900, card: null, choice: null, clip: null, jobs: [], history: [], q: "", lookup: 0 };
const dismissed = new Set();
/* delivery.py MAX_TELEGRAM_SIZE; a trimmed clip can be sent from any quality */
const MAX_BYTES = 2000 * 1024 * 1024;
const oversized = (option) => !state.clip && option.size > MAX_BYTES;

const t = (key, vars = {}) => String(I18N[lang][key]).replace(/\{(\w+)\}/g, (_, name) => vars[name]);
const errorText = (error) => t(ERRORS[error?.code] || "fail");

/* ---------- DOM ---------- */
function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else if (key in node && key !== "list") node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

function icon(name) {
  const svg = document.createElementNS(SVG, "svg");
  const use = document.createElementNS(SVG, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

const haptic = (kind) => {
  if (kind === "ok") tg?.HapticFeedback?.notificationOccurred("success");
  else if (kind === "error") tg?.HapticFeedback?.notificationOccurred("error");
  else tg?.HapticFeedback?.selectionChanged();
};

let toastTimer;
function toast(text) {
  const node = $("toast");
  node.textContent = text;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 3200);
}

/* ---------- formatting ---------- */
function clock(seconds) {
  const s = Math.max(0, Math.round(seconds));
  const parts = [Math.floor(s / 3600), Math.floor((s % 3600) / 60), s % 60];
  if (!parts[0]) parts.shift();
  return parts.map((p, i) => (i ? String(p).padStart(2, "0") : p)).join(":");
}

function parseClock(text) {
  const parts = text.trim().split(":");
  if (parts.length > 3 || !parts.every((p) => /^\d+$/.test(p))) return null;
  return parts.reduce((total, p) => total * 60 + Number(p), 0);
}

function size(bytes) {
  if (!bytes) return "";
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  while (bytes >= 1024 && i < 3) { bytes /= 1024; i++; }
  return `${bytes >= 10 || i === 0 ? Math.round(bytes) : bytes.toFixed(1)} ${units[i]}`;
}

function day(seconds) {
  const date = new Date(seconds * 1000);
  const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(date).setHours(0, 0, 0, 0)) / 86400000);
  if (days === 0) return t("today");
  if (days === 1) return t("yesterday");
  return `${date.getDate()} ${I18N[lang].months[date.getMonth()]}`;
}

const choiceLabel = (choice) =>
  choice === "audio" ? t("audio") : choice === "cover" ? t("cover") : choice === "video" ? t("video") : `${choice}p`;
const choiceIcon = (choice) => (choice === "audio" ? "music" : choice === "cover" ? "image" : "video");
const shortUrl = (url) => url.replace(/^https:\/\/(www\.)?/, "");

/* ---------- API ---------- */
async function call(path, { method = "GET", body } = {}) {
  const response = await fetch(path, {
    method,
    headers: { Authorization: `tma ${tg.initData}`, ...(body && { "Content-Type": "application/json" }) },
    body: body && JSON.stringify(body),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw Object.assign(new Error("request failed"), { code: data.error });
  return data;
}

/* ---------- link field ---------- */
function extractUrl(text) {
  let url = text.match(/https?:\/\/\S+/)?.[0] || text.trim();
  if (/^(www\.|m\.|youtu\.be|youtube\.com|instagram\.com|x\.com|twitter\.com|facebook\.com|tiktok\.com)/.test(url)) url = `https://${url}`;
  return url.replace(/^http:/, "https:");
}

function hint(text = "", isError = false) {
  $("hint").textContent = text;
  $("hint").classList.toggle("error", isError);
}

async function lookup(raw) {
  const url = extractUrl(raw);
  const turn = ++state.lookup;
  $("clear").hidden = !raw;
  $("paste-btn").hidden = Boolean(raw);
  state.card = null;
  hint();
  if (!url.startsWith("https://")) { $("result").replaceChildren(); return; }
  $("result").replaceChildren(skeleton());
  try {
    const card = await call("/api/info", { method: "POST", body: { url } });
    if (turn !== state.lookup) return;
    state.card = card;
    const heights = card.qualities?.map((q) => q.height) || [];
    const fits = card.qualities?.filter((q) => !(q.size > MAX_BYTES)).map((q) => q.height) || [];
    state.choice = card.kind === "direct" || card.kind === "instagram" ? "video"
      : fits.includes(720) ? "720" : String(fits.at(-1) || heights[0] || 720);
    state.clip = null;
    renderCard();
  } catch (error) {
    if (turn !== state.lookup) return;
    $("result").replaceChildren();
    hint(errorText(error), true);
    haptic("error");
  }
}

function setUrl(value) {
  $("url").value = value;
  lookup(value);
}

async function pasteFromClipboard() {
  try {
    const text = await navigator.clipboard.readText();
    if (text) return setUrl(extractUrl(text));
  } catch { /* the webview refused; fall back to a manual paste */ }
  $("url").focus();
  hint(t("pasteManual"));
}

/* ---------- result card ---------- */
function ssLoader() {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 48 48");
  svg.setAttribute("class", "ss-loader");
  svg.setAttribute("aria-hidden", "true");
  for (const d of ["M22.86 12.5A7 7 0 1 0 17.5 24A7 7 0 1 1 12.14 35.5", "M36.36 12.5A7 7 0 1 0 31 24A7 7 0 1 1 25.64 35.5"]) {
    const path = document.createElementNS(SVG, "path");
    path.setAttribute("d", d);
    path.setAttribute("pathLength", "1");
    svg.append(path);
  }
  return svg;
}

const skeleton = () => h("div", { class: "card skeleton", "aria-busy": "true" },
  h("div", { class: "thumb" }, ssLoader()), h("div", { class: "line wide" }), h("div", { class: "line" }));

function options(card) {
  if (card.kind === "direct") return [];
  if (card.kind === "instagram") return [{ value: "video" }, { value: "audio" }];
  const heights = card.qualities.length ? card.qualities : [{ height: 360 }, { height: 720 }];
  return [
    ...heights.map((q) => ({ value: String(q.height), size: q.size })),
    { value: "audio", size: card.audio_size },
    { value: "cover" },
  ];
}

function renderCard() {
  const card = state.card;
  const list = options(card);
  const meta = [card.channel, card.duration && clock(card.duration),
    card.views && t("views", { n: new Intl.NumberFormat(lang, { notation: "compact" }).format(card.views) })];

  const head = card.kind === "youtube" || card.kind === "instagram"
    ? [
      card.thumb ? h("div", { class: "thumb" }, h("img", { src: card.thumb, alt: "", referrerPolicy: "no-referrer" }),
        card.duration ? h("span", {}, clock(card.duration)) : null) : null,
      h("h2", {}, card.title),
      h("p", { class: "meta" }, meta.filter(Boolean).join(" · ")),
    ]
    : [
      h("h2", {}, `${PLATFORMS[card.platform]} ${t("video")}`),
      h("p", { class: "meta url" }, shortUrl(card.url)),
      h("p", { class: "meta" }, t("direct")),
    ];

  const formats = list.length ? h("fieldset", { class: "formats" },
    h("legend", {}, t("quality")),
    list.map((option) => {
      const input = h("input", {
        type: "radio", name: "format", value: option.value, checked: option.value === state.choice,
        onchange: () => { state.choice = option.value; haptic(); renderCard(); },
      });
      return h("label", { class: oversized(option) && "over" }, input, icon(choiceIcon(option.value)),
        h("span", { class: "name" }, choiceLabel(option.value)),
        h("span", { class: "bytes" },
          [size(option.size), oversized(option) && t("over")].filter(Boolean).join(" · ")));
    })) : null;

  const canTrim = card.duration > 1 && /^\d+$/.test(state.choice);
  const chosen = list.find((o) => o.value === state.choice);
  const bytes = !state.clip && chosen?.size ? size(chosen.size) : "";
  const parts = [t("download"), card.kind === "youtube" || card.kind === "instagram" ? choiceLabel(state.choice) : null, bytes];
  const blocked = Boolean(chosen) && oversized(chosen);
  const button = h("button", { type: "button", class: "btn wide", id: "go", onclick: start, disabled: blocked },
    icon("down"), parts.filter(Boolean).join(" · "));

  const channel = card.channel_id
    ? h("button", {
      type: "button", class: "link subscribe",
      onclick: (e) => follow(`https://www.youtube.com/channel/${card.channel_id}`, e.currentTarget),
    }, icon("bell"), t("followChannel"))
    : null;
  $("result").replaceChildren(h("article", { class: "card" }, head, formats,
    canTrim ? trimControls(card.duration) : null,
    blocked ? h("p", { class: "hint error" }, t("tooBig")) : null, button, channel));
}

function trimControls(duration) {
  const toggle = h("input", {
    type: "checkbox", class: "switch", checked: Boolean(state.clip),
    onchange: (e) => {
      state.clip = e.target.checked ? [0, Math.min(duration, 60)] : null;
      haptic();
      renderCard();
    },
  });
  const box = h("div", { class: "trim" }, h("label", { class: "row" }, icon("scissors"), h("span", {}, t("trim")), toggle));
  if (!state.clip) return box;

  const track = h("div", { class: "track" });
  const note = h("p", { class: "meta" });
  const sliders = [0, 1].map((side) => h("input", {
    type: "range", min: 0, max: duration, step: 1, "aria-label": t(side ? "to" : "from"),
    oninput: (e) => move(side, Number(e.target.value)),
  }));
  const fields = [0, 1].map((side) => h("input", {
    type: "text", inputMode: "numeric", class: "time",
    onchange: (e) => move(side, parseClock(e.target.value) ?? state.clip[side]),
  }));

  // the handle being moved wins; the other one follows to keep 1 s <= length <= max
  function move(side, value) {
    const clip = [...state.clip];
    clip[side] = Math.min(Math.max(value, side), duration - 1 + side);
    const other = 1 - side;
    const sign = side ? -1 : 1;
    const gap = (clip[other] - clip[side]) * sign;
    if (gap < 1) clip[other] = clip[side] + sign;
    if (gap > state.maxClip) clip[other] = clip[side] + sign * state.maxClip;
    state.clip = clip;
    paint();
  }

  function paint() {
    state.clip.forEach((value, i) => { sliders[i].value = value; fields[i].value = clock(value); });
    track.style.setProperty("--a", state.clip[0] / duration);
    track.style.setProperty("--b", state.clip[1] / duration);
    note.textContent = t("length", { t: clock(state.clip[1] - state.clip[0]) });
  }

  track.append(...sliders);
  box.append(track,
    h("div", { class: "times" }, fields.map((f, i) => h("label", {}, h("span", {}, t(i ? "to" : "from")), f))),
    note);
  paint();
  return box;
}

/* ---------- downloads ---------- */
async function request(body) {
  try {
    const job = await call("/api/download", { method: "POST", body });
    dismissed.delete(job.id);
    state.jobs = [job, ...state.jobs.filter((j) => j.id !== job.id)];
    renderJobs();
    poll();
    return true;
  } catch (error) {
    toast(errorText(error));
    haptic("error");
    return false;
  }
}

async function start() {
  const button = $("go");
  button.disabled = true;
  // lets the bot write to someone who opened the app without ever sending /start
  if (tg.isVersionAtLeast?.("6.9") && !tg.initDataUnsafe?.user?.allows_write_to_pm) tg.requestWriteAccess?.();
  if (await request({ url: state.card.url, choice: state.choice, clip: state.clip })) {
    haptic("ok");
    $("jobs").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
  button.disabled = false;
}

function renderJobs() {
  const visible = state.jobs.filter((j) => !dismissed.has(j.id));
  $("jobs").replaceChildren(...visible.map((job) => {
    const running = job.status === "running";
    const measurable = running && job.stage.endsWith("downloading");
    const detail = measurable
      ? [`${job.percent}%`, job.speed && `${size(job.speed)}/s`, job.eta != null && clock(job.eta)].filter(Boolean).join(" · ")
      : "";
    const title = job.status === "done" ? t("done")
      : job.status === "error" ? t(ERRORS[job.error] || "fail") : t(job.stage);
    const bar = h("div", {
      class: `bar${running && !measurable ? " waiting" : ""}`, role: "progressbar",
      "aria-valuenow": job.percent, "aria-valuemin": 0, "aria-valuemax": 100, "aria-label": title,
    }, h("i"));
    bar.style.setProperty("--done", measurable ? job.percent / 100 : 0);
    return h("div", { class: `job ${job.status}` },
      h("span", { class: "badge" }, icon(job.status === "done" ? "check" : job.status === "error" ? "x" : choiceIcon(job.choice))),
      h("div", { class: "body" },
        h("strong", {}, title),
        h("span", { class: "meta" }, [job.title || shortUrl(job.url), choiceLabel(job.choice)].join(" · ")),
        running ? bar : null,
        detail ? h("span", { class: "meta numbers" }, detail) : null,
        job.status === "done" && tg.initData ? h("button", { type: "button", class: "link", onclick: () => tg.close() }, t("openChat")) : null,
        job.status === "error" ? h("button", { type: "button", class: "link", onclick: () => {
          dismissed.add(job.id);
          request({ url: job.url, choice: job.choice, clip: job.clip });
          renderJobs();
        } }, t("retry")) : null),
      running ? null : h("button", {
        type: "button", class: "icon-btn", "aria-label": t("dismiss"),
        onclick: () => { dismissed.add(job.id); renderJobs(); },
      }, icon("x")));
  }));
}

let pollTimer = null;
function poll() {
  if (pollTimer || !state.jobs.some((j) => j.status === "running")) return;
  pollTimer = setTimeout(async () => {
    try {
      const wasRunning = new Set(state.jobs.filter((j) => j.status === "running").map((j) => j.id));
      state.jobs = (await call("/api/jobs")).items;
      const finished = state.jobs.filter((j) => wasRunning.has(j.id) && j.status !== "running");
      if (finished.length) {
        haptic(finished.some((j) => j.status === "error") ? "error" : "ok");
        loadHistory();
      }
      renderJobs();
    } catch { /* keep the last picture and try again */ }
    pollTimer = null;
    poll();
  }, 1200);
}

/* ---------- history ---------- */
async function loadHistory() {
  try {
    state.history = (await call("/api/history")).items;
    renderHistory();
  } catch (error) {
    $("history").replaceChildren(h("li", { class: "empty" }, t("loadFail"),
      h("button", { type: "button", class: "link", onclick: loadHistory }, t("retry"))));
  }
}

function cover(item) {
  const box = h("span", { class: "cover" }, icon(choiceIcon(item.choice)));
  if (item.thumb) {
    box.append(h("img", {
      src: item.thumb, alt: "", loading: "lazy", referrerPolicy: "no-referrer",
      onerror: (e) => e.target.remove(),
    }));
  }
  return box;
}

const itemTitle = (item) => item.title || shortUrl(item.url);
const itemMeta = (item) => [
  PLATFORMS[item.platform], choiceLabel(item.choice),
  item.clip ? `${clock(item.clip[0])}–${clock(item.clip[1])}` : null, size(item.size), day(item.at),
].filter(Boolean).join(" · ");

function renderHistory() {
  const q = state.q.toLowerCase();
  const items = state.history.filter((i) => `${i.title || ""} ${i.url}`.toLowerCase().includes(q));
  $("total").textContent = state.history.length || "";
  $("search").hidden = state.history.length < 6;
  if (!items.length) {
    $("history").replaceChildren(h("li", { class: "empty" }, t(state.history.length ? "emptySearch" : "empty")));
    return;
  }
  $("history").replaceChildren(...items.map((item) => h("li", {},
    h("button", { type: "button", class: "entry", onclick: () => openSheet(item) },
      cover(item), h("span", { class: "body" }, h("strong", {}, itemTitle(item)), h("span", { class: "meta" }, itemMeta(item)))),
    h("button", { type: "button", class: "icon-btn", "aria-label": t("send"), title: t("send"), onclick: (e) => resend(item, e.currentTarget) },
      icon("send")))));
}

async function resend(item, button) {
  button.disabled = true;
  try {
    await call(`/api/history/${item.id}/send`, { method: "POST" });
    toast(t("sent"));
    haptic("ok");
  } catch (error) {
    toast(errorText(error));
    haptic("error");
  }
  button.disabled = false;
}

function openSheet(item) {
  const sheet = $("sheet");
  const close = () => sheet.close();
  const action = (name, label, onclick, cls = "") =>
    h("button", { type: "button", class: `action ${cls}`, onclick }, icon(name), h("span", {}, label));
  let armed = false;
  const remove = action("trash", t("remove"), async () => {
    if (!armed) {
      armed = true;
      remove.lastChild.textContent = t("removeSure");
      return;
    }
    try {
      await call(`/api/history/${item.id}`, { method: "DELETE" });
      state.history = state.history.filter((i) => i.id !== item.id);
      renderHistory();
      close();
      toast(t("removed"));
    } catch (error) { toast(errorText(error)); }
  }, "danger");

  sheet.replaceChildren(
    h("div", { class: "sheet-head" }, cover(item),
      h("div", { class: "body" }, h("strong", {}, itemTitle(item)), h("span", { class: "meta" }, itemMeta(item))),
      h("button", { type: "button", class: "icon-btn", "aria-label": t("dismiss"), onclick: close }, icon("x"))),
    action("send", t("send"), (e) => resend(item, e.currentTarget).then(close), "primary"),
    action("down", t("again"), () => { close(); setUrl(item.url); window.scrollTo({ top: 0, behavior: "smooth" }); }),
    action("open", t("open"), () => (tg.openLink ? tg.openLink(item.url) : window.open(item.url, "_blank", "noopener"))),
    action("share", t("share"), () => tg.openTelegramLink?.(`https://t.me/share/url?url=${encodeURIComponent(item.url)}`)),
    remove);
  sheet.showModal();
}

/* ---------- subscriptions ---------- */
async function loadSubs() {
  try {
    renderSubs((await call("/api/subs")).items);
  } catch {
    $("subs").replaceChildren(h("li", { class: "empty" }, t("fail"),
      h("button", { type: "button", class: "link", onclick: loadSubs }, t("retry"))));
  }
}

function renderSubs(items) {
  $("sub-total").textContent = items.length || "";
  $("subs").replaceChildren(...items.map((item) => {
    let armed = false;
    return h("li", {},
      h("span", { class: "entry" },
        h("span", { class: "cover small" }, item.icon
          ? h("img", { src: item.icon, alt: "", loading: "lazy" })
          : icon(item.youtube ? "video" : item.instagram ? "image" : "rss")),
        h("span", { class: "body" }, h("strong", {}, item.title),
          h("span", { class: "meta" }, item.youtube ? "YouTube" : item.instagram ? "Instagram" : shortUrl(item.url)))),
      h("button", {
        type: "button", class: "icon-btn", "aria-label": t("unfollow"), title: t("unfollow"),
        onclick: async (e) => {
          const button = e.currentTarget;
          if (!armed) {
            armed = true;
            button.replaceChildren(icon("trash"));
            toast(t("removeSure"));
            return;
          }
          try {
            await call(`/api/subs/${item.id}`, { method: "DELETE" });
            loadSubs();
          } catch (error) { toast(errorText(error)); }
        },
      }, icon("x")));
  }));
}

async function follow(url, button) {
  button.disabled = true;
  try {
    const feed = await call("/api/subs", { method: "POST", body: { url } });
    toast(t("followed", { name: feed.title }));
    haptic("ok");
    if (tg.isVersionAtLeast?.("6.9") && !tg.initDataUnsafe?.user?.allows_write_to_pm) tg.requestWriteAccess?.();
    loadSubs();
    return true;
  } catch (error) {
    toast(errorText(error));
    haptic("error");
    return false;
  } finally {
    button.disabled = false;
  }
}

/* ---------- language ---------- */
const languages = () => h("div", { class: "langs", role: "group", "aria-label": "Til / Язык / Language" },
  Object.keys(I18N).map((id) => h("button", { type: "button", lang: id, "aria-pressed": String(id === lang),
    onclick: () => {
      if (id === lang) return;
      try { localStorage.setItem("lang", id); } catch { return; }
      location.reload();
    } }, id.toUpperCase())));

/* ---------- boot ---------- */
function theme() {
  document.documentElement.dataset.theme = tg?.colorScheme === "dark" ? "dark" : "light";
  if (tg?.isVersionAtLeast?.("6.1")) {
    const background = getComputedStyle(document.body).backgroundColor.match(/\d+/g)
      .slice(0, 3).map((n) => Number(n).toString(16).padStart(2, "0")).join("");
    tg.setHeaderColor(`#${background}`);
    tg.setBackgroundColor(`#${background}`);
  }
}

function boot() {
  document.documentElement.lang = lang;
  document.querySelector(".brand").append(languages());
  for (const node of document.querySelectorAll("[data-t]")) node.textContent = t(node.dataset.t);
  $("url").placeholder = t("placeholder");
  $("url").setAttribute("aria-label", t("placeholder"));
  $("q").placeholder = t("search");
  $("q").setAttribute("aria-label", t("search"));
  $("feed").placeholder = t("feedPlaceholder");
  $("feed").setAttribute("aria-label", t("feedPlaceholder"));
  $("clear").setAttribute("aria-label", t("clear"));
  theme();

  if (!tg?.initData) {
    $("app").replaceChildren(h("p", { class: "outside" }, t("outside")));
    return;
  }
  tg.ready();
  tg.expand();
  tg.onEvent("themeChanged", theme);

  let typing;
  $("url").addEventListener("input", (e) => {
    clearTimeout(typing);
    const value = e.target.value;
    // a paste arrives whole and is looked up at once; typing waits for a pause
    typing = setTimeout(() => lookup(value), e.inputType === "insertFromPaste" ? 0 : 700);
  });
  $("paste").addEventListener("submit", (e) => { e.preventDefault(); clearTimeout(typing); lookup($("url").value); });
  $("clear").addEventListener("click", () => { clearTimeout(typing); setUrl(""); $("url").focus(); });
  $("paste-btn").addEventListener("click", pasteFromClipboard);
  $("q").addEventListener("input", (e) => { state.q = e.target.value; renderHistory(); });
  $("sheet").addEventListener("click", (e) => { if (e.target === $("sheet")) $("sheet").close(); });

  call("/api/me").then((me) => { state.maxClip = me.max_clip; }).catch((error) => hint(errorText(error), true));
  call("/api/jobs").then((data) => { state.jobs = data.items; renderJobs(); poll(); }).catch(() => {});
  $("follow").addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = $("feed").value.trim();
    if (url && await follow(url, e.submitter || $("follow").querySelector("button"))) $("feed").value = "";
  });
  loadHistory();
  loadSubs();
}

boot();
