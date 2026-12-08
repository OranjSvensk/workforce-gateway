"use strict";
// Generic local Workbench client. State lives on the local server, so both views
// and every restart share the same conversations.

const $ = (id) => document.getElementById(id);
const app = {
  project: null, state: null, ui: {}, open: null, lastId: 0, timer: null, statusTimer: null,
  lastFocusRefresh: 0, chatQuery: "",
  meetingAttendees: [], meetingWorking: {}, meetingRoundtable: false, meetingSpeaker: null,
  seenLatest: {}, unread: {},
  usageData: null, contribData: null, contribActor: "all", contribProject: "",
  assetData: null, assetSource: "all", assetStage: "", assetCat: "", assetOnlyNew: false, assetQuery: "",
};

const api = async (path, body) => {
  const project = app.project || "";
  if (body === undefined && project) path += `${path.includes("?") ? "&" : "?"}project=${encodeURIComponent(project)}`;
  const options = body === undefined ? {} : {
    method: "POST", body: JSON.stringify({ project, ...body }),
    headers: { "Content-Type": "application/json", "X-Workbench": "1" },
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
};

const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
const when = (iso) => {
  if (!iso) return "never";
  return new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
};
const short = (sha) => (sha ? sha.slice(0, 10) : "—");
const deskById = (id) => app.state?.desks?.find((d) => d.id === id);

async function copyText(text, button, doneLabel = "Copied!") {
  const prev = button ? button.textContent : "";
  try {
    await navigator.clipboard.writeText(text);
    if (button) button.textContent = doneLabel;
  } catch {
    if (button) button.textContent = "Copy failed";
  }
  if (button) setTimeout(() => { button.textContent = prev; }, 1400);
}

const fmtTok = (n) => {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}k`;
  return String(v);
};

// Clean, neutral geometric monogram avatar & neutral faceless operator silhouette (no provider logos or personal marks).
function ownerAvatarSvg() {
  return `<svg viewBox="0 0 64 64" aria-hidden="true">
    <path d="M13 58 C14 45 22 41 32 41 C42 41 50 45 51 58 Z" fill="#525a70" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
    <path d="M26 41 L32 48 L38 41 Z" fill="#f4efe6" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>
    <circle cx="32" cy="24" r="12" fill="#d9d4e4" stroke="currentColor" stroke-width="2"/>
    <path d="M23 19 C26 15 34 14.5 39 17.5" fill="none" stroke="#ffffff" stroke-width="1.8" stroke-linecap="round" opacity=".75"/>
  </svg>`;
}

function avatarSvg(desk) {
  const color = desk.color || "#5b6d92";
  const initials = (desk.name || desk.id || "?").trim().split(/\s+/).map((p) => p[0]).join("").slice(0, 2).toUpperCase();
  const safe = initials.replace(/[^A-Z0-9]/g, "") || "?";
  return `<svg viewBox="0 0 64 64" aria-hidden="true">
    <rect x="9" y="9" width="46" height="46" rx="14" fill="${color}" stroke="currentColor" stroke-width="2.2"/>
    <path d="M16 14 H48" stroke="#ffffff" stroke-width="2" stroke-linecap="round" opacity=".38"/>
    <circle cx="24.5" cy="23.5" r="2.2" fill="#fff" opacity=".9"/>
    <circle cx="39.5" cy="23.5" r="2.2" fill="#fff" opacity=".9"/>
    <text x="32" y="45" text-anchor="middle" fill="#fff" font-size="17" font-weight="700" font-family="Segoe UI, system-ui, sans-serif">${safe}</text>
  </svg>`;
}

const STATE_TEXT = {
  "stand-in": "Stand-in · not connected",
  ready: "CLI ready · no reply confirmed yet",
  connected: "Connected",
  disconnected: "Disconnected",
  demo: "Demo adapter",
};

const GAMES = [
  { kind: "solitaire", label: "playing Solitaire" },
  { kind: "pong", label: "playing Pong" },
  { kind: "blocks", label: "stacking blocks" },
];
const gameForDesk = (idx) => GAMES[idx % GAMES.length];

function buildMiniGame(kind) {
  const wrap = el("div", `minigame ${kind}`);
  if (kind === "solitaire") {
    for (const c of ["c1", "c2", "c3", "c4"]) wrap.append(el("div", `sol-col ${c}`));
    wrap.append(el("div", "sol-fly"));
  } else if (kind === "pong") {
    wrap.append(el("div", "pong-net"), el("div", "pong-pad l"), el("div", "pong-pad r"), el("div", "pong-ball"));
  } else {
    for (const b of ["b1", "b2", "b3", "b4", "b5", "fall"]) wrap.append(el("div", `blk ${b}`));
  }
  return wrap;
}

// Safe DOM Markdown renderer (no innerHTML on untrusted content).
function appendInline(parent, text) {
  const token = /(\*\*[^*\n]+?\*\*|`[^`\n]+?`|https?:\/\/[^\s<>()]+)/g;
  let last = 0, m;
  while ((m = token.exec(text)) !== null) {
    if (m.index > last) parent.append(document.createTextNode(text.slice(last, m.index)));
    const part = m[0];
    if (part.startsWith("**")) parent.append(el("strong", "", part.slice(2, -2)));
    else if (part.startsWith("`")) parent.append(el("code", "", part.slice(1, -1)));
    else {
      const a = el("a", "", part);
      a.href = part; a.target = "_blank"; a.rel = "noopener";
      parent.append(a);
    }
    last = m.index + part.length;
  }
  if (last < text.length) parent.append(document.createTextNode(text.slice(last)));
}

function renderMarkdown(text) {
  const root = el("div", "msg-body");
  const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      const lang = line.trim().slice(3).trim() || "code";
      const buf = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) { buf.push(lines[i]); i += 1; }
      if (i < lines.length) i += 1;
      const codeText = buf.join("\n");
      const box = el("div", "md-code");
      const head = el("div", "md-code-head");
      head.append(el("span", "", lang));
      const copy = el("button", "ghost copy-btn", "Copy");
      copy.type = "button";
      copy.onclick = () => copyText(codeText, copy);
      head.append(copy);
      const pre = el("pre"), code = el("code", "", codeText);
      pre.append(code);
      box.append(head, pre);
      root.append(box);
      continue;
    }
    if (!line.trim()) { i += 1; continue; }
    const h = line.match(/^(#{1,3})\s+(.+)$/);
    if (h) {
      const heading = el(h[1].length === 1 ? "h3" : "h4");
      appendInline(heading, h[2]);
      root.append(heading);
      i += 1;
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const ul = el("ul");
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        const li = el("li");
        appendInline(li, lines[i].replace(/^\s*[-*]\s+/, ""));
        ul.append(li);
        i += 1;
      }
      root.append(ul);
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const ol = el("ol");
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        const li = el("li");
        appendInline(li, lines[i].replace(/^\s*\d+\.\s+/, ""));
        ol.append(li);
        i += 1;
      }
      root.append(ol);
      continue;
    }
    const para = [];
    while (i < lines.length && lines[i].trim()
           && !lines[i].trim().startsWith("```")
           && !/^#{1,3}\s+/.test(lines[i])
           && !/^\s*[-*]\s+/.test(lines[i])
           && !/^\s*\d+\.\s+/.test(lines[i])) {
      para.push(lines[i]);
      i += 1;
    }
    const p = el("p");
    appendInline(p, para.join("\n"));
    root.append(p);
  }
  return root;
}

function saveUi(changes) {
  Object.assign(app.ui, changes);
  api("/api/ui", changes).catch(() => {});
}

function applyView() {
  const companion = app.ui.view === "companion";
  document.body.classList.toggle("companion", companion);
  $("switch").textContent = companion ? "Full app" : "Companion";
  const reduced = !!app.ui.reduced_motion;
  document.body.classList.toggle("reduced", reduced);
  $("motion").textContent = reduced ? "Motion: off" : "Motion: on";
  $("motion").setAttribute("aria-pressed", String(reduced));
  const theme = app.ui.theme || "auto";
  if (theme === "auto") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", theme);
  $("theme-toggle").textContent = `Theme: ${theme}`;
  const sound = !!app.ui.sound;
  $("sound-toggle").textContent = sound ? "Chime: on" : "Chime: off";
  $("sound-toggle").setAttribute("aria-pressed", String(sound));
}

function playChime() {
  if (!app.ui.sound) return;
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const now = ctx.currentTime;
    for (const [freq, start] of [[523.25, 0], [659.25, 0.11]]) {
      const osc = ctx.createOscillator(), gain = ctx.createGain();
      osc.type = "sine"; osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.001, now + start);
      gain.gain.exponentialRampToValueAtTime(0.06, now + start + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + start + 0.22);
      osc.connect(gain); gain.connect(ctx.destination);
      osc.start(now + start); osc.stop(now + start + 0.24);
    }
  } catch {}
}

function statusLabel(desk) {
  const s = desk.status;
  let text = STATE_TEXT[s.connection] || s.connection;
  if (s.working) text = "Working";
  if (s.confirmed_at && s.connection !== "connected") text += ` · last confirmed ${when(s.confirmed_at)}`;
  if (s.connection === "connected" && !s.working) text += ` · ${when(s.confirmed_at)}`;
  return text;
}

function defaultAttendees() {
  const desks = app.state?.desks || [];
  const saved = Array.isArray(app.ui.meeting_attendees)
    ? app.ui.meeting_attendees.filter((id) => desks.some((d) => d.id === id))
    : [];
  if (saved.length) return saved;
  const live = desks.filter((d) => d.status.connection !== "stand-in").map((d) => d.id);
  return live.length ? live : desks.map((d) => d.id);
}

function renderPills(container, pills) {
  container.replaceChildren();
  for (const p of pills || []) {
    const icon = p.level === "ok" ? "✓" : p.level === "warn" ? "!" : "✕";
    const chip = el("span", `pill ${p.level}`, `${icon} ${p.label}`);
    chip.title = p.detail || p.label;
    container.append(chip);
  }
}

function prResultBadge(result) {
  if (result === "success") return { icon: "✓", cls: "ok" };
  if (result === "failure") return { icon: "✕", cls: "bad" };
  if (result === "pending") return { icon: "…", cls: "warn" };
  return { icon: "", cls: "focus" };
}

async function inspectPr(prNumber) {
  if (!prNumber) return;
  $("pr-number").value = String(prNumber);
  saveUi({ pr_number: String(prNumber) });
  const body = $("ci-pr").querySelector(".ci-body");
  body.replaceChildren(el("div", "muted", `Reading PR #${prNumber} via Workforce Gateway…`));
  try {
    renderCi(await api("/api/ci/pr", { number: Number(prNumber) }));
    refreshState();
  } catch (error) {
    body.replaceChildren(el("div", "ci-result failure", error.message));
  }
}

async function openGitInspector(desk) {
  $("git-dialog-title").textContent = `${desk.name} · Branch & diff`;
  $("git-dialog-meta").textContent = desk.workspace;
  $("git-dialog-out").textContent = "Reading Git status and diff…";
  $("git-dialog").showModal();
  try {
    const info = await api(`/api/desks/${desk.id}/git`);
    if (!info.ok) {
      $("git-dialog-out").textContent = info.error || "Workspace unavailable.";
      return;
    }
    const parts = [
      `Branch: ${info.branch}`,
      `\nStatus:\n${info.status}`,
      `\nUnstaged diff stat:\n${info.diff_stat}`,
      info.ahead_commits?.length ? `\nCommits ahead of default:\n${info.ahead_commits.join("\n")}` : "",
      info.recent_commits?.length ? `\nRecent commits:\n${info.recent_commits.join("\n")}` : "",
    ].filter(Boolean);
    $("git-dialog-out").textContent = parts.join("\n");
  } catch (error) {
    $("git-dialog-out").textContent = error.message;
  }
}
$("git-dialog-close").onclick = () => $("git-dialog").close();

function buildDeskStrip(desk) {
  const strip = el("div", "desk-strip");
  if (desk.folder) {
    const f = el("span", "d-chip mono folder", desk.folder);
    f.title = `Workspace folder: ${desk.workspace}`;
    strip.append(f);
  }
  const branchText = desk.detached ? "detached" : (desk.branch || "unknown");
  const branchBtn = el("button", "d-chip mono", branchText);
  branchBtn.type = "button";
  branchBtn.title = `Branch: ${branchText} — click to inspect diff & commits`;
  branchBtn.onclick = () => openGitInspector(desk);
  strip.append(branchBtn);

  if (desk.dirty_count > 0) {
    const dirty = el("button", "d-chip warn", `● ${desk.dirty_count} modified`);
    dirty.type = "button";
    dirty.title = `${desk.dirty_count} uncommitted file${desk.dirty_count === 1 ? "" : "s"} — click to inspect`;
    dirty.onclick = () => openGitInspector(desk);
    strip.append(dirty);
  }
  if (desk.unpushed > 0) {
    const up = el("span", `d-chip ${desk.dirty_count === 0 ? "ok" : "muted"}`, `↑${desk.unpushed} unpushed`);
    strip.append(up);
  } else if (desk.ahead > 0) {
    strip.append(el("span", "d-chip muted", `↑${desk.ahead}`));
  }
  if (desk.behind > 0) {
    const behind = el("span", "d-chip warn", `↓${desk.behind}`);
    behind.title = `${desk.behind} commit${desk.behind === 1 ? "" : "s"} behind ${app.state.default_branch}`;
    strip.append(behind);
  }
  if (desk.pr) {
    const badge = prResultBadge(desk.pr.result);
    const prWrap = el("span", "pr-pill-wrap");
    const label = `PR #${desk.pr.number}${desk.pr.state ? ` · ${desk.pr.state}` : ""}${badge.icon ? ` · ${badge.icon}` : ""}`;
    const prBtn = el("button", `d-chip ${badge.cls}`, label);
    prBtn.type = "button";
    prBtn.onclick = () => inspectPr(desk.pr.number);
    prWrap.append(prBtn);
    if (desk.pr.url) {
      const ext = el("a", "d-chip pr-ext muted", "↗");
      ext.href = desk.pr.url; ext.target = "_blank"; ext.rel = "noopener";
      prWrap.append(ext);
    }
    strip.append(prWrap);
  }
  return strip;
}

function renderDesks() {
  const wrap = $("desks");
  wrap.replaceChildren();
  const inMeeting = app.open === "meeting";
  $("back-desks").disabled = !app.open;
  app.state.desks.forEach((desk, idx) => {
    const node = el("div", "desk");
    node.style.setProperty("--agent", desk.color);
    const working = desk.status.working || !!app.meetingWorking[desk.id];
    const offline = ["stand-in", "disconnected"].includes(desk.status.connection) && !working;
    const away = app.open === desk.id || (inMeeting && app.meetingAttendees.includes(desk.id));
    if (working) node.classList.add("working");
    if (offline) node.classList.add("offline");
    if (away) node.classList.add("away");
    if (app.unread[desk.id]) node.classList.add("has-unread");

    const station = el("button", "station");
    station.type = "button";
    const game = gameForDesk(idx);
    station.setAttribute("aria-label", `Talk with ${desk.name}`);
    station.title = working
      ? `${desk.name} is working — click to view chat`
      : offline
        ? `${desk.name} is offline — click to open desk`
        : `${desk.name} is ${game.label} while waiting — click to talk`;
    station.addEventListener("click", () => openConversation(desk.id));
    const monitor = el("div", "monitor");
    if (working) {
      const code = el("div", "code");
      for (const w of ["70%", "45%", "60%"]) { const i = el("i"); i.style.setProperty("--w", w); code.append(i); }
      monitor.append(code);
    } else if (offline) {
      const sleep = el("div", "sleep-screen");
      sleep.append(el("span", "sleep-led"));
      monitor.append(sleep);
    } else {
      monitor.append(buildMiniGame(game.kind));
    }
    const chair = el("div", "chair");
    chair.setAttribute("aria-hidden", "true");
    const seat = el("div", "seat");
    seat.style.color = "var(--line)";
    seat.innerHTML = avatarSvg(desk);
    station.append(monitor, el("div", "tabletop"), chair, seat);
    if (offline && !away) {
      const zzz = el("div", "zzz");
      zzz.setAttribute("aria-hidden", "true");
      zzz.append(el("span", "", "z"), el("span", "", "z"), el("span", "", "Z"));
      station.append(zzz);
    }

    const plate = el("button", "plate");
    plate.type = "button";
    plate.setAttribute("aria-label", `${desk.name}, ${desk.label}. Show details`);
    plate.append(el("strong", "", desk.name), el("small", "", desk.label));
    plate.addEventListener("click", (event) => showCard(desk, event.currentTarget));

    const info = el("div", "desk-info");
    const state = el("div", "state");
    state.append(el("span", `dot ${desk.status.connection}`), el("span", "", statusLabel(desk)));
    info.append(plate, state, buildDeskStrip(desk));
    if (desk.status.connection === "stand-in") info.append(el("div", "badge", "Stand-in"));
    node.append(station, info);
    wrap.append(node);
  });
  renderVisitor();
  renderMeetingTable();
}

function renderVisitor() {
  const owner = $("owner-avatar");
  if (owner && !owner.dataset.ready) {
    owner.style.color = "var(--line)";
    owner.innerHTML = ownerAvatarSvg();
    owner.dataset.ready = "1";
  }
  const visitor = $("visitor");
  const desk = app.open && app.open !== "meeting" ? deskById(app.open) : null;
  visitor.hidden = !desk;
  if (desk) { visitor.style.color = "var(--line)"; visitor.innerHTML = avatarSvg(desk); }
}

function renderMeetingTable() {
  const seats = $("meeting-seats");
  const btn = $("meeting-table-btn");
  const wallBtn = $("open-meeting");
  const inMeeting = app.open === "meeting";
  btn.classList.toggle("active", inMeeting);
  wallBtn.classList.toggle("active", inMeeting);
  wallBtn.classList.toggle("has-unread", !!app.unread.meeting && !inMeeting);
  wallBtn.textContent = inMeeting ? `Meeting room (${app.meetingAttendees.length})` : "Meeting room";
  seats.replaceChildren();
  for (const desk of app.state.desks) {
    const seated = app.meetingAttendees.includes(desk.id);
    const slot = el("div", `m-seat${seated && inMeeting ? "" : " empty"}${app.meetingWorking[desk.id] ? " working" : ""}${app.meetingSpeaker === desk.id ? " speaking" : ""}`);
    slot.style.setProperty("--agent", desk.color);
    slot.title = seated ? `${desk.name} (seated in meeting)` : `${desk.name} (at desk)`;
    slot.append(el("div", "m-chair"));
    if (seated) {
      const av = el("div", "m-avatar");
      av.style.color = "var(--line)";
      av.innerHTML = avatarSvg(desk);
      slot.append(av);
    }
    seats.append(slot);
  }
}

function renderMeetingPicks() {
  const picks = $("meeting-picks");
  picks.replaceChildren();
  for (const desk of app.state.desks) {
    const label = el("label", "pick-chip");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = app.meetingAttendees.includes(desk.id);
    box.onchange = () => {
      const next = box.checked
        ? [...new Set([...app.meetingAttendees, desk.id])]
        : app.meetingAttendees.filter((id) => id !== desk.id);
      if (!next.length) { box.checked = true; return; }
      app.meetingAttendees = next;
      saveUi({ meeting_attendees: next });
      renderDesks();
    };
    const dot = el("span", "speaker-dot");
    dot.style.background = desk.color;
    label.append(box, dot, document.createTextNode(desk.name));
    picks.append(label);
  }
}

function showCard(desk, anchor) {
  const card = $("card");
  card.replaceChildren();
  card.append(el("div", "who", `${desk.name} · ${desk.label}`));
  const pills = el("div", "pills");
  pills.append(el("span", "muted", "Checking setup…"));
  card.append(pills);
  const dl = el("dl");
  const rows = [
    ["Role", desk.role || "—"],
    ["Adapter", desk.adapter],
    ["Workspace", desk.workspace],
    ["Branch", desk.detached ? "detached" : (desk.branch || "unknown")],
    ["Status", `${statusLabel(desk)}${desk.status.detail ? ` — ${desk.status.detail}` : ""}`],
    ["Checked", when(desk.checked_at)],
  ];
  for (const [k, v] of rows) dl.append(el("dt", "", k), el("dd", "", v));
  card.append(dl);
  const row = el("div", "row");
  const copyPath = el("button", "ghost small", "Copy path");
  copyPath.type = "button";
  copyPath.onclick = () => copyText(desk.workspace, copyPath);
  const inspect = el("button", "ghost small", "Branch diff");
  inspect.type = "button";
  inspect.onclick = () => { card.hidden = true; openGitInspector(desk); };
  const close = el("button", "ghost small", "Close");
  close.type = "button";
  close.onclick = () => { card.hidden = true; anchor.focus(); };
  const talk = el("button", "small", "Talk");
  talk.type = "button";
  talk.onclick = () => { card.hidden = true; openConversation(desk.id); };
  row.append(copyPath, inspect, close, talk);
  card.append(row);
  const box = anchor.getBoundingClientRect();
  card.style.left = `${Math.max(16, Math.min(box.left, innerWidth - 356))}px`;
  card.style.top = `${Math.min(box.bottom + 8, innerHeight - 320)}px`;
  card.hidden = false;
  talk.focus();
  api(`/api/setup-check/${desk.id}`)
    .then((res) => renderPills(pills, res.pills))
    .catch(() => pills.replaceChildren());
}

function applyChatFilter() {
  const q = (app.chatQuery || "").trim().toLowerCase();
  const items = [...$("messages").querySelectorAll("li.msg")];
  let shown = 0;
  for (const li of items) {
    const match = !q || (li.dataset.searchText || "").includes(q);
    li.classList.toggle("filtered-out", !match);
    if (match) shown += 1;
  }
  const count = $("chat-search-count");
  if (!q) {
    count.hidden = true;
    count.textContent = "";
  } else {
    count.hidden = false;
    count.textContent = `${shown} / ${items.length}`;
  }
}

function addMessage(m) {
  const item = el("li", `msg ${m.role}${m.demo ? " demo" : ""}`);
  const inMeeting = app.open === "meeting";
  if (inMeeting && m.role === "agent") {
    const speaker = deskById(m.speaker);
    const tag = el("div", "speaker-tag");
    const dot = el("span", "speaker-dot");
    dot.style.background = speaker?.color || "var(--line)";
    tag.append(dot, document.createTextNode(m.speaker_name || speaker?.name || m.speaker || "Desk"));
    item.append(tag);
  }
  if (m.role === "agent") item.append(renderMarkdown(m.text));
  else item.append(document.createTextNode(m.text));
  const owner = app.state?.owner_label || "You";
  const who = m.role === "user"
    ? (inMeeting && m.attendees?.length ? `${owner} → ${m.attendees.map((a) => deskById(a)?.name || a).join(", ")}` : owner)
    : m.role === "agent"
      ? (m.speaker_name || deskById(m.speaker || app.open)?.name || "Desk")
      : "Workbench";
  const tokNote = m.usage?.total_tokens ? ` · ${fmtTok(m.usage.total_tokens)} tok` : "";
  item.append(el("time", "", `${who} · ${when(m.at)}${m.seconds ? ` · ${m.seconds}s` : ""}${tokNote}`));
  item.dataset.searchText = `${who} ${m.text || ""}`.toLowerCase();
  if (m.role === "agent") {
    const actions = el("div", "msg-actions");
    const copy = el("button", "msg-action-btn", "Copy reply");
    copy.type = "button";
    copy.onclick = () => copyText(m.text || "", copy);
    actions.append(copy);
    item.append(actions);
  }
  if (app.chatQuery && !item.dataset.searchText.includes(app.chatQuery.trim().toLowerCase())) {
    item.classList.add("filtered-out");
  }
  $("messages").append(item);
}

async function openConversation(deskId) {
  app.open = deskId;
  app.lastId = 0;
  delete app.unread[deskId];
  if (app.state?.latest?.[deskId] !== undefined) app.seenLatest[deskId] = app.state.latest[deskId];
  saveUi({ open_agent: deskId });
  $("messages").replaceChildren();
  app.chatQuery = "";
  $("chat-search").value = "";
  $("chat-search-count").hidden = true;
  const inMeeting = deskId === "meeting";
  $("meeting-bar").hidden = !inMeeting;
  $("new-thread").hidden = inMeeting;
  if (inMeeting) {
    app.meetingAttendees = defaultAttendees();
    renderMeetingPicks();
    $("meeting-agenda").value = app.ui.meeting_agenda || "";
    $("chat-who").textContent = "Meeting room";
    $("chat-status").textContent = "Shared planning chat · use @name or Discuss (1 round)";
    $("input").placeholder = "Message the meeting room (or @builder / @reviewer)…";
  } else {
    const desk = deskById(deskId);
    $("chat-who").textContent = desk ? `${desk.name} at your desk` : "Pick a desk to talk";
    $("input").placeholder = "Message";
  }
  $("input").disabled = false;
  $("send").disabled = false;
  renderDesks();
  await poll();
}

function sendBackToDesks() {
  clearTimeout(app.timer);
  app.open = null;
  app.lastId = 0;
  saveUi({ open_agent: "" });
  $("messages").replaceChildren();
  app.chatQuery = "";
  $("chat-search").value = "";
  $("chat-search-count").hidden = true;
  $("meeting-bar").hidden = true;
  $("new-thread").hidden = false;
  $("chat-who").textContent = "Everyone is at their desk";
  $("chat-status").textContent = "Click any desk or the Meeting room to talk";
  $("input").disabled = $("send").disabled = $("new-thread").disabled = true;
  renderDesks();
}

function renderChatStatus(status) {
  const desk = deskById(app.open);
  if (!desk) return;
  desk.status = status;
  $("chat-status").textContent = statusLabel(desk) + (status.detail && !status.working ? ` — ${status.detail}` : "");
  const list = $("messages");
  list.querySelector(".typing")?.remove();
  if (status.working) list.append(el("li", "typing", `${desk.name} is replying…`));
  $("send").disabled = status.working;
  $("new-thread").disabled = status.working || status.connection === "stand-in";
}

function renderMeetingStatus(data) {
  app.meetingWorking = data.working || {};
  app.meetingRoundtable = !!data.roundtable;
  app.meetingSpeaker = data.active_speaker || null;
  const busy = Object.entries(app.meetingWorking).filter(([, w]) => w).map(([id]) => deskById(id)?.name || id);
  const list = $("messages");
  list.querySelector(".typing")?.remove();
  if (app.meetingSpeaker) {
    const sp = deskById(app.meetingSpeaker)?.name || app.meetingSpeaker;
    list.append(el("li", "typing", `Roundtable: ${sp} is speaking…`));
    $("chat-status").textContent = `Roundtable in progress · ${sp} has the floor`;
  } else if (busy.length) {
    list.append(el("li", "typing", `${busy.join(", ")} ${busy.length === 1 ? "is" : "are"} replying…`));
    $("chat-status").textContent = `Waiting on ${busy.join(", ")}`;
  } else {
    $("chat-status").textContent = "Shared brainstorming room · @name or click Discuss (1 round)";
  }
  const anyBusy = app.meetingRoundtable || app.meetingAttendees.some((id) => app.meetingWorking[id]);
  const liveCount = app.meetingAttendees.filter((id) => deskById(id)?.status?.connection !== "stand-in").length;
  $("send").disabled = anyBusy;
  $("meeting-discuss").disabled = anyBusy || liveCount < 2;
  $("meeting-summarize").disabled = anyBusy || liveCount < 1;
}

async function poll() {
  clearTimeout(app.timer);
  if (!app.open) return;
  const target = app.open, project = app.project;
  try {
    const endpoint = target === "meeting"
      ? `/api/meeting?after=${app.lastId}`
      : `/api/conversations/${target}?after=${app.lastId}`;
    const data = await api(endpoint);
    if (target !== app.open || project !== app.project) return;
    const list = $("messages");
    const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    list.querySelector(".typing")?.remove();
    for (const m of data.messages) { addMessage(m); app.lastId = m.id; }
    if (data.messages.length && app.chatQuery) applyChatFilter();
    app.seenLatest[target] = Math.max(app.seenLatest[target] || 0, app.lastId);
    delete app.unread[target];
    let anyWorking = false;
    if (target === "meeting") {
      renderMeetingStatus(data);
      anyWorking = !!data.roundtable || Object.values(data.working || {}).some(Boolean);
      renderDesks();
    } else {
      renderChatStatus(data.status);
      anyWorking = !!data.status.working;
      const wasWorking = document.querySelector(".desk.working") !== null;
      if (wasWorking !== anyWorking) renderDesks();
    }
    if (atBottom || data.messages.length) list.scrollTop = list.scrollHeight;
    if (data.messages.some((m) => m.role === "agent")) { loadUsageStats(); playChime(); }
    app.timer = setTimeout(poll, anyWorking ? 1000 : 3000);
  } catch (error) {
    $("chat-status").textContent = `Workbench server unreachable · ${error.message}`;
    app.timer = setTimeout(poll, 5000);
  }
}

function renderCi(ci) {
  const pr = ci.pr || {};
  const prBody = $("ci-pr").querySelector(".ci-body");
  prBody.replaceChildren();
  if (pr.number) {
    prBody.append(el("div", `ci-result ${pr.result}`, `#${pr.number} · ${pr.result}`));
    prBody.append(el("div", "", pr.title || ""));
    const sha = el("div"); sha.append("head ", el("span", "sha", short(pr.head_sha))); prBody.append(sha);
    prBody.append(el("div", "muted", `${pr.merged ? "merged" : pr.state} · ${when(pr.checked_at)}`));
  } else {
    prBody.append(el("div", "muted", app.state?.has_gateway ? "Not read yet." : "Set gateway_config in workbench.local.toml for live CI."));
  }
  if (pr.error) prBody.append(el("div", "ci-result failure", `Last read failed ${when(pr.error_at)}: ${pr.error}`));

  const master = ci.master || {};
  const mBody = $("ci-master").querySelector(".ci-body");
  mBody.replaceChildren();
  if (master.live) {
    mBody.append(el("div", `ci-result ${master.result}`, `${master.branch} · ${master.result}`));
    const sha = el("div"); sha.append("head ", el("span", "sha", short(master.head_sha))); mBody.append(sha);
    const failing = (master.runs || []).filter((r) => r.status === "completed" && !["success", "skipped", "neutral"].includes(r.conclusion));
    if (failing.length) mBody.append(el("div", "", `Failing: ${failing.map((r) => r.name).join(", ")}`));
    mBody.append(el("div", "muted", when(master.checked_at)));
  } else {
    mBody.append(el("div", "muted", app.state?.has_gateway ? "Not read yet." : "Optional gateway CI card."));
  }
  if (master.error) mBody.append(el("div", "ci-result failure", `Last read failed ${when(master.error_at)}: ${master.error}`));
}

function updateUnread(latest) {
  if (!latest) return;
  for (const [key, id] of Object.entries(latest)) {
    const prev = app.seenLatest[key];
    if (prev !== undefined && id > prev && app.open !== key) app.unread[key] = true;
    if (prev === undefined || app.open === key) app.seenLatest[key] = id;
  }
}

function visibleProjects(allProjects) {
  const hidden = new Set(Array.isArray(app.ui.hidden_projects) ? app.ui.hidden_projects : []);
  const shown = allProjects.filter((p) => !hidden.has(p) || p === app.project);
  return shown.length ? shown : allProjects;
}

function renderHeader(data) {
  $("brand").textContent = data.title || "Workforce Workbench";
  $("owner-plate").textContent = data.owner_label || "You";
  $("demo-banner").hidden = !data.demo_mode;
  const select = $("project-select");
  const shown = visibleProjects(data.projects);
  if ([...select.options].map((o) => o.value).join() !== shown.join()) {
    select.replaceChildren(...shown.map((p) => { const o = el("option", "", p); o.value = p; return o; }));
  }
  select.value = data.project;
  $("project").textContent = data.repository;
  document.title = `${data.project} · ${data.title || "Workforce Workbench"}`;
}

function deskGitSignature(data) {
  return (data?.desks || []).map((d) => `${d.id}:${d.branch}:${d.dirty_count}:${d.ahead}:${d.behind}`).join("|");
}

async function refreshState(forceAssets = false) {
  const project = app.project;
  const prevSig = deskGitSignature(app.state);
  try {
    const data = await api("/api/state");
    if (project !== app.project) return;
    app.state = data;
    updateUnread(data.latest);
    renderHeader(data);
    renderDesks();
    renderCi(data.ci);
    loadUsageStats();
    if (forceAssets || !app.assetData || deskGitSignature(data) !== prevSig) loadAssets(forceAssets);
    if (!app.contribData) loadContribStats();
    if (app.open && app.open !== "meeting") renderChatStatus(deskById(app.open)?.status || {});
  } catch (error) {
    $("project").textContent = `Server unreachable · ${error.message}`;
  }
  clearTimeout(app.statusTimer);
  app.statusTimer = setTimeout(refreshState, 15000);
}

async function loadProject(project) {
  clearTimeout(app.timer);
  clearTimeout(app.statusTimer);
  document.body.classList.add("switching");
  app.project = project;
  try {
    const data = await api("/api/state");
    if (project && project !== app.project) return;
    app.project = data.project;
    app.state = data;
    const view = app.ui.view;
    app.ui = data.ui || {};
    if (view) app.ui.view = view;
    applyView();
    renderHeader(data);
    $("pr-number").value = app.ui.pr_number || "";
    $("master-label").textContent = data.default_branch;
    const url = new URL(location.href); url.searchParams.set("project", data.project);
    history.replaceState(null, "", url);
    app.open = null;
    app.seenLatest = { ...(data.latest || {}) };
    app.unread = {};
    app.meetingAttendees = defaultAttendees();
    app.meetingWorking = {};
    $("messages").replaceChildren();
    app.chatQuery = "";
    $("chat-search").value = "";
    $("chat-search-count").hidden = true;
    $("meeting-bar").hidden = true;
    $("chat-who").textContent = "Everyone is at their desk";
    $("chat-status").textContent = "Click any desk or the Meeting room to talk";
    $("input").disabled = $("send").disabled = $("new-thread").disabled = true;
    renderDesks();
    renderCi(data.ci);
    loadUsageStats();
    loadAssets();
    if (!app.contribData) loadContribStats();
    const saved = app.ui.open_agent;
    if (saved !== "") {
      const first = saved === "meeting" ? "meeting"
        : (saved && deskById(saved)) ? saved
        : data.desks.find((d) => d.status.connection !== "stand-in")?.id;
      if (first) await openConversation(first);
    }
    clearTimeout(app.statusTimer);
    app.statusTimer = setTimeout(refreshState, 15000);
  } finally {
    document.body.classList.remove("switching");
  }
}

async function switchProject(project) {
  if (!project || project === app.project) return;
  const draft = $("input").value;
  saveUi({ project });
  await loadProject(project);
  $("input").value = draft;
}

async function start() {
  const params = new URLSearchParams(location.search);
  if (params.get("view")) app.ui.view = params.get("view");
  await loadProject(params.get("project") || null);
  if (params.get("view")) saveUi({ view: params.get("view") });
}

$("switch").onclick = () => {
  saveUi({ view: app.ui.view === "companion" ? "full" : "companion" });
  const url = new URL(location.href); url.searchParams.delete("view"); history.replaceState(null, "", url);
  applyView(); renderDesks();
};
$("sound-toggle").onclick = () => { saveUi({ sound: !app.ui.sound }); applyView(); if (app.ui.sound) playChime(); };
$("theme-toggle").onclick = () => {
  const order = ["auto", "light", "dark"];
  const next = order[(order.indexOf(app.ui.theme || "auto") + 1) % order.length];
  saveUi({ theme: next });
  applyView();
};
$("motion").onclick = () => { saveUi({ reduced_motion: !app.ui.reduced_motion }); applyView(); };
$("back-desks").onclick = () => sendBackToDesks();
$("office").addEventListener("click", (event) => {
  if (["office", "desks"].includes(event.target.id) || event.target.classList.contains("floor-bottom")) {
    if (app.open) sendBackToDesks();
  }
});
$("refresh-desks").onclick = () => refreshState(true);
$("open-meeting").onclick = () => openConversation("meeting");
$("meeting-table-btn").onclick = () => openConversation("meeting");
$("meeting-agenda").onchange = () => saveUi({ meeting_agenda: $("meeting-agenda").value.trim() });
$("meeting-discuss").onclick = async () => {
  $("meeting-discuss").disabled = true;
  try { await api("/api/meeting/discuss", { attendees: app.meetingAttendees }); }
  catch (error) { $("chat-status").textContent = error.message; }
  poll();
};
$("meeting-summarize").onclick = async () => {
  $("meeting-summarize").disabled = true;
  try { await api("/api/meeting/summarize", { attendees: app.meetingAttendees }); }
  catch (error) { $("chat-status").textContent = error.message; }
  poll();
};
$("chat-search").oninput = (event) => {
  app.chatQuery = event.target.value;
  applyChatFilter();
};
$("new-thread").onclick = async () => {
  if (!app.open || app.open === "meeting") return;
  $("new-thread").disabled = true;
  try { await api(`/api/conversations/${app.open}/reset`, {}); }
  catch (error) { $("chat-status").textContent = error.message; }
  poll();
};
$("composer").onsubmit = async (event) => {
  event.preventDefault();
  const text = $("input").value.trim();
  if (!text || !app.open) return;
  $("send").disabled = true;
  try {
    if (app.open === "meeting") await api("/api/meeting", { text, attendees: app.meetingAttendees });
    else await api(`/api/conversations/${app.open}`, { text });
    $("input").value = "";
  } catch (error) {
    $("chat-status").textContent = error.message;
  }
  poll();
};
$("input").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) { event.preventDefault(); $("composer").requestSubmit(); }
});
$("pr-form").onsubmit = async (event) => {
  event.preventDefault();
  const number = $("pr-number").value.trim();
  if (!/^\d+$/.test(number)) return;
  await inspectPr(Number(number));
};
$("master-form").onsubmit = async (event) => {
  event.preventDefault();
  const body = $("ci-master").querySelector(".ci-body");
  body.replaceChildren(el("div", "muted", "Reading via Workforce Gateway…"));
  try { renderCi(await api("/api/ci/master", {})); }
  catch (error) { body.replaceChildren(el("div", "ci-result failure", error.message)); }
};
$("copy-starter").onclick = async () => {
  const starter = `[workbench]\ntitle = "Workforce Workbench"\nowner_label = "You"\n\n[projects.myrepo]\nrepository = "org/repo"\ndefault_branch = "main"\n# gateway_config = "settings.local.toml"\n# gateway_profile = "example"\n\n[projects.myrepo.desks.builder]\nname = "Builder"\nlabel = "Codex"\nadapter = "demo"   # codex | claude | agy | demo | stand-in\nrole = "Implementation and tests"\nworkspace = "."\ncolor = "#2e8b57"\n`;
  await copyText(starter, $("copy-starter"));
};
$("manage-projects").onclick = () => {
  if (!app.state) return;
  $("projects-error").hidden = true;
  const hidden = new Set(Array.isArray(app.ui.hidden_projects) ? app.ui.hidden_projects : []);
  const list = $("projects-list");
  list.replaceChildren();
  for (const p of app.state.projects) {
    const label = el("label");
    const box = document.createElement("input");
    box.type = "checkbox"; box.value = p; box.checked = !hidden.has(p);
    label.append(box, document.createTextNode(p));
    list.append(label);
  }
  $("projects-dialog").showModal();
};
$("projects-cancel").onclick = () => $("projects-dialog").close();
$("projects-form").onsubmit = async (event) => {
  event.preventDefault();
  const boxes = [...$("projects-list").querySelectorAll("input[type=checkbox]")];
  const visible = boxes.filter((b) => b.checked).map((b) => b.value);
  if (!visible.length) {
    $("projects-error").textContent = "Keep at least one project visible.";
    $("projects-error").hidden = false;
    return;
  }
  const hidden = boxes.filter((b) => !b.checked).map((b) => b.value);
  saveUi({ hidden_projects: hidden });
  $("projects-dialog").close();
  if (hidden.includes(app.project)) await switchProject(visible[0]);
  else renderHeader(app.state);
};
$("quit-server").onclick = () => $("quit-dialog").showModal();
$("quit-cancel").onclick = () => $("quit-dialog").close();
$("quit-form").onsubmit = async (event) => {
  event.preventDefault();
  $("quit-confirm").disabled = true;
  try {
    await api("/api/server/shutdown", {});
    clearTimeout(app.timer); clearTimeout(app.statusTimer);
    $("quit-dialog").close();
    $("project").textContent = "Server stopped — you can close this window.";
    $("chat-status").textContent = "Workbench server stopped cleanly.";
    $("input").disabled = $("send").disabled = true;
  } catch (error) {
    $("quit-confirm").disabled = false;
    $("chat-status").textContent = error.message;
    $("quit-dialog").close();
  }
};

// Activity & Usage: Token Meters + Contributions Heatmap
function renderUsageMeters(data) {
  app.usageData = data;
  const wrap = $("usage-meters");
  wrap.replaceChildren();
  for (const a of data.agents || []) {
    const card = el("div", "usage-card");
    card.style.setProperty("--agent", a.color);
    const top = el("div", "usage-top");
    top.append(el("strong", "", a.name), el("span", "muted", `${fmtTok(a.today.total_tokens)} / ${fmtTok(a.budget)}`));
    const track = el("div", "meter-track");
    const fill = el("div", `meter-fill${a.pct >= 100 ? " over" : a.pct >= 75 ? " warn" : ""}`);
    fill.style.width = `${Math.max(a.today.total_tokens > 0 ? 4 : 0, a.pct)}%`;
    track.append(fill);
    const meta = el("div", "usage-meta");
    meta.append(
      el("span", "", `7d: ${fmtTok(a.week.total_tokens)}${a.week.cache_pct ? ` (${a.week.cache_pct}% cached)` : ""}`),
      el("span", "", `Thread: ${fmtTok(a.thread.total_tokens)}`),
    );
    card.append(top, track, meta);
    wrap.append(card);
  }
}

function heatColorForActor(actorId) {
  if (actorId === "all") return "var(--ok)";
  return app.contribData?.actors?.find((a) => a.id === actorId)?.color || "var(--ok)";
}

function countForDay(day) {
  const actor = app.contribActor, proj = app.contribProject;
  if (actor === "all" && !proj) return day.total || 0;
  if (actor === "all" && proj) return day.by_project?.[proj] || 0;
  if (actor !== "all" && !proj) return day.by_agent?.[actor] || 0;
  return day.matrix?.[actor]?.[proj] || 0;
}

function renderContribGrid() {
  const data = app.contribData;
  if (!data) return;
  const pills = $("contrib-actors");
  pills.replaceChildren();
  const options = [{ id: "all", name: "All desks", color: "var(--ok)" }, ...data.actors];
  for (const opt of options) {
    const btn = el("button", `actor-pill${app.contribActor === opt.id ? " active" : ""}`, opt.name);
    btn.type = "button";
    btn.style.setProperty("--agent", opt.color);
    btn.onclick = () => { app.contribActor = opt.id; renderContribGrid(); };
    pills.append(btn);
  }
  const sel = $("contrib-project");
  const wanted = ["", ...data.projects];
  if ([...sel.options].map((o) => o.value).join("|") !== wanted.join("|")) {
    sel.replaceChildren(...wanted.map((p) => { const o = el("option", "", p || "All repos"); o.value = p; return o; }));
  }
  sel.value = app.contribProject;

  const counts = data.days.map(countForDay);
  const total = counts.reduce((acc, n) => acc + n, 0);
  const max = Math.max(1, ...counts);
  const whoLabel = options.find((o) => o.id === app.contribActor)?.name || "All desks";
  $("heatmap-summary").textContent = `${total} commit${total === 1 ? "" : "s"} · ${whoLabel} · ${app.contribProject || "all repos"} (${data.weeks}w)`;

  const color = heatColorForActor(app.contribActor);
  const grid = $("contrib-grid");
  grid.style.setProperty("--heat", color);
  document.querySelector(".contrib-legend").style.setProperty("--heat", color);
  grid.replaceChildren();
  data.days.forEach((day, idx) => {
    const n = counts[idx];
    const lv = n === 0 ? 0 : n >= Math.ceil(max * 0.75) ? 4 : n >= Math.ceil(max * 0.45) ? 3 : n >= Math.ceil(max * 0.2) ? 2 : 1;
    const cell = el("div", `contrib-cell lv${lv}`);
    const tip = `${day.date} · ${n} commit${n === 1 ? "" : "s"}`;
    cell.title = tip;
    cell.onmouseenter = () => { $("contrib-hover").textContent = tip; };
    grid.append(cell);
  });
}

async function loadUsageStats() {
  try { renderUsageMeters(await api("/api/stats/usage")); } catch {}
}
async function loadContribStats(fresh = false) {
  try { app.contribData = await api(`/api/stats/contributions?weeks=20${fresh ? "&fresh=1" : ""}`); renderContribGrid(); } catch {}
}
$("contrib-project").onchange = (event) => { app.contribProject = event.target.value; renderContribGrid(); };
$("refresh-stats").onclick = () => { loadUsageStats(); loadContribStats(true); };
$("edit-budgets").onclick = () => {
  if (!app.usageData) return;
  const fields = $("budgets-fields");
  fields.replaceChildren();
  for (const a of app.usageData.agents) {
    const label = el("label", "", `${a.name} daily token budget`);
    const input = document.createElement("input");
    input.type = "number"; input.min = "1000"; input.step = "10000";
    input.dataset.agent = a.id; input.value = String(a.budget);
    label.append(input);
    fields.append(label);
  }
  $("budgets-dialog").showModal();
};
$("budgets-cancel").onclick = () => $("budgets-dialog").close();
$("budgets-form").onsubmit = async (event) => {
  event.preventDefault();
  const budgets = {};
  for (const inp of $("budgets-fields").querySelectorAll("input[data-agent]")) {
    const n = Number(inp.value);
    if (Number.isFinite(n) && n >= 1000) budgets[inp.dataset.agent] = Math.round(n);
  }
  await api("/api/ui", { token_budgets: budgets });
  $("budgets-dialog").close();
  loadUsageStats();
};

// Art Wall & High-Detail Lightbox Inspector
function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${n} B`;
}
function assetRawUrl(item) {
  const p = encodeURIComponent(app.project || "");
  return `/api/assets/raw?project=${p}&source=${encodeURIComponent(item.source)}&path=${encodeURIComponent(item.rel_path)}&v=${Math.round(Number(item.mtime || 0) * 1000)}`;
}
function selectedDropSource() {
  if (app.assetSource && app.assetSource !== "all") return app.assetSource;
  return (app.open && app.open !== "meeting") ? app.open : (app.assetData?.sources?.[0]?.source || "");
}
function computeDropPath() {
  const srcId = selectedDropSource();
  const src = app.assetData?.sources?.find((s) => s.source === srcId) || app.assetData?.sources?.[0];
  if (!src) return "";
  const cat = $("art-drop-cat").value;
  if (!cat) return src.drop_path;
  const sep = src.drop_path.includes("\\") ? "\\" : "/";
  return `${src.drop_path.replace(/[\\/]+$/, "")}${sep}${cat}`;
}
function filteredAssets() {
  const list = app.assetData?.assets || [];
  const q = (app.assetQuery || "").trim().toLowerCase();
  return list.filter((a) => {
    if (app.assetSource !== "all" && a.source !== app.assetSource) return false;
    if (app.assetStage && a.stage !== app.assetStage) return false;
    if (app.assetCat && a.category !== app.assetCat) return false;
    if (app.assetOnlyNew && !a.is_new) return false;
    if (q && !`${a.name} ${a.rel_path} ${a.source_label}`.toLowerCase().includes(q)) return false;
    return true;
  });
}
function renderArtWall() {
  const data = app.assetData;
  if (!data) return;
  const cfg = data.config || {};
  const all = data.assets || [];
  const newCount = all.filter((a) => a.is_new).length;
  $("art-sub").textContent = `Drop folder: ${cfg.drop_dir || "assets/drafts"} · ${all.length} asset${all.length === 1 ? "" : "s"}${newCount ? ` (${newCount} new/modified)` : ""}`;

  const dropCat = $("art-drop-cat");
  const cats = ["", ...(cfg.categories || [])];
  if ([...dropCat.options].map((o) => o.value).join("|") !== cats.join("|")) {
    dropCat.replaceChildren(...cats.map((c) => { const o = el("option", "", c ? `${cfg.drop_dir}/${c}` : `${cfg.drop_dir} (root)`); o.value = c; return o; }));
  }
  const srcWrap = $("art-sources");
  srcWrap.replaceChildren();
  const srcOpts = [{ source: "all", label: "All workspaces", color: "var(--line)" }, ...(data.sources || [])];
  if (!srcOpts.some((s) => s.source === app.assetSource)) app.assetSource = "all";
  for (const s of srcOpts) {
    const btn = el("button", `actor-pill${app.assetSource === s.source ? " active" : ""}`, s.label);
    btn.type = "button";
    btn.style.setProperty("--agent", s.color || "var(--line)");
    btn.onclick = () => { app.assetSource = s.source; renderArtWall(); };
    srcWrap.append(btn);
  }
  const stages = ["", ...new Set(all.map((a) => a.stage).filter(Boolean))];
  const stageSel = $("art-stage");
  if ([...stageSel.options].map((o) => o.value).join("|") !== stages.join("|")) {
    stageSel.replaceChildren(...stages.map((st) => { const o = el("option", "", st ? `Stage: ${st}` : "All stages"); o.value = st; return o; }));
  }
  stageSel.value = stages.includes(app.assetStage) ? app.assetStage : "";

  const foundCats = ["", ...new Set([...(cfg.categories || []), ...all.map((a) => a.category).filter(Boolean)])];
  const catSel = $("art-category");
  if ([...catSel.options].map((o) => o.value).join("|") !== foundCats.join("|")) {
    catSel.replaceChildren(...foundCats.map((c) => { const o = el("option", "", c ? `Category: ${c}` : "All categories"); o.value = c; return o; }));
  }
  catSel.value = foundCats.includes(app.assetCat) ? app.assetCat : "";

  const shown = filteredAssets();
  const grid = $("art-grid");
  grid.replaceChildren();
  if (!shown.length) {
    const hint = all.length
      ? "No assets match the current filters."
      : `No images found under ${(cfg.roots || [cfg.drop_dir]).join(", ")} yet. Click "Copy drop path" or "Asset folders…" to set your repo's asset directories.`;
    grid.append(el("div", "art-empty", hint));
    return;
  }
  shown.forEach((item, index) => {
    const card = el("button", `art-card${item.is_new ? " is-new" : ""}`);
    card.type = "button";
    card.title = `${item.rel_path} (${item.source_label})`;
    const thumbWrap = el("div", "art-thumb-wrap");
    const img = document.createElement("img");
    img.loading = "lazy"; img.alt = item.name; img.src = assetRawUrl(item);
    const isSmall = (item.width && item.height && item.width <= 256 && item.height <= 256);
    img.className = `art-thumb${isSmall ? " pixelated" : ""}`;
    thumbWrap.append(img);
    const badges = el("div", "art-badges");
    const leftB = el("span"), rightB = el("span");
    if (item.is_new) leftB.append(el("span", "art-badge new", item.git_status === "untracked" ? "NEW" : "MOD"));
    if (item.companion) rightB.append(el("span", "art-badge card", "BRIEF"));
    if (item.metadata_flags?.length) rightB.append(el("span", "art-badge warn", "META"));
    badges.append(leftB, rightB);
    thumbWrap.append(badges);
    const meta = el("div", "art-card-meta");
    meta.append(el("div", "art-card-name", item.name));
    const sub = el("div", "art-card-sub");
    const srcSpan = el("span", "art-src");
    const dot = el("span", "speaker-dot");
    dot.style.background = item.color || "var(--line)";
    srcSpan.append(dot, document.createTextNode(item.source_label));
    sub.append(srcSpan, el("span", "", (item.width && item.height) ? `${item.width}×${item.height}` : item.format));
    meta.append(sub);
    card.append(thumbWrap, meta);
    card.onclick = () => openLightbox(shown, index);
    grid.append(card);
  });
}

async function loadAssets(fresh = false) {
  if (!app.project) return;
  const proj = app.project;
  try {
    const data = await api(`/api/assets${fresh ? "?fresh=1" : ""}`);
    if (proj !== app.project) return;
    app.assetData = data;
    renderArtWall();
  } catch {}
}
$("art-copy-drop").onclick = () => {
  const target = computeDropPath();
  if (target) copyText(target, $("art-copy-drop"), "Copied drop path!");
};
$("art-refresh-btn").onclick = () => loadAssets(true);
$("art-stage").onchange = (e) => { app.assetStage = e.target.value; renderArtWall(); };
$("art-category").onchange = (e) => { app.assetCat = e.target.value; renderArtWall(); };
$("art-only-new").onchange = (e) => { app.assetOnlyNew = e.target.checked; renderArtWall(); };
$("art-search").oninput = (e) => { app.assetQuery = e.target.value; renderArtWall(); };

$("art-config-btn").onclick = () => {
  const cfg = app.assetData?.config || { drop_dir: "assets/drafts", roots: ["assets/drafts", "assets/audited-sources", "assets/final"], categories: ["sprites", "cards", "tilesets"] };
  $("ac-drop").value = cfg.drop_dir || "assets/drafts";
  $("ac-roots").value = (cfg.roots || []).join(", ");
  $("ac-cats").value = (cfg.categories || []).join(", ");
  $("ac-error").hidden = true;
  $("asset-config-dialog").showModal();
};
$("ac-cancel").onclick = () => $("asset-config-dialog").close();
$("asset-config-form").onsubmit = async (event) => {
  event.preventDefault();
  $("ac-error").hidden = true;
  try {
    await api("/api/ui", {
      asset_config: {
        drop_dir: $("ac-drop").value.trim(),
        roots: $("ac-roots").value.trim(),
        categories: $("ac-cats").value.trim(),
      },
    });
    $("asset-config-dialog").close();
    await loadAssets(true);
  } catch (error) {
    $("ac-error").textContent = error.message;
    $("ac-error").hidden = false;
  }
};

const lb = {
  list: [], index: 0, item: null, detail: null, compareItem: null,
  zoomMode: "fit", zoom: 1, panX: 0, panY: 0,
  pixelated: true, tile3x3: false, gridPx: 0, bg: "checker-dark",
  dragging: false, dragStartX: 0, dragStartY: 0, startPanX: 0, startPanY: 0,
};
function computeFitZoom(item) {
  const stage = $("lb-stage");
  const w = item?.width || 256, h = item?.height || 256;
  const panes = lb.compareItem ? 2 : 1;
  const availW = Math.max(180, (stage.clientWidth / panes) - 48);
  const availH = Math.max(180, stage.clientHeight - 48);
  const mult = lb.tile3x3 ? 3 : 1;
  const raw = Math.min(availW / (w * mult), availH / (h * mult));
  if (raw >= 1 && lb.pixelated && w <= 256 && h <= 256) return Math.max(1, Math.min(16, Math.floor(raw)));
  return Math.max(0.1, Math.min(16, Number(raw.toFixed(2))));
}
function populateCanvas(canvasEl, item) {
  canvasEl.replaceChildren();
  if (!item) return;
  canvasEl.className = `lb-canvas${lb.pixelated ? " pixelated" : ""}${lb.tile3x3 ? " tile-3x3" : ""}`;
  const count = lb.tile3x3 ? 9 : 1;
  const url = assetRawUrl(item);
  for (let i = 0; i < count; i += 1) {
    const img = document.createElement("img");
    img.src = url; img.alt = item.name;
    if (item.width) img.width = item.width;
    if (item.height) img.height = item.height;
    canvasEl.append(img);
  }
  if (lb.gridPx > 0) canvasEl.append(el("div", "lb-grid-overlay"));
}
function applyLightboxTransform() {
  if (lb.zoomMode === "fit") lb.zoom = computeFitZoom(lb.item);
  const z = lb.zoom;
  $("lb-zoom-readout").textContent = `${Math.round(z * 100)}%`;
  for (const btn of document.querySelectorAll(".lb-zoom-btn")) {
    const target = btn.dataset.zoom;
    btn.classList.toggle("active", lb.zoomMode === target || (lb.zoomMode === "num" && Number(target) === z));
  }
  $("lb-pixel-toggle").classList.toggle("active", lb.pixelated);
  $("lb-pixel-toggle").textContent = lb.pixelated ? "Pixelated" : "Smooth";
  $("lb-tile-toggle").classList.toggle("active", lb.tile3x3);
  for (const cid of ["lb-canvas-a", "lb-canvas-b"]) {
    const c = $(cid);
    c.style.transform = `translate(${lb.panX}px, ${lb.panY}px) scale(${z})`;
    const overlay = c.querySelector(".lb-grid-overlay");
    if (overlay && lb.gridPx > 0) {
      overlay.style.backgroundSize = `${lb.gridPx}px ${lb.gridPx}px`;
      overlay.style.opacity = z >= 1 ? "1" : "0.45";
    }
  }
}
function renderLightboxStage() {
  const stage = $("lb-stage");
  stage.className = `lb-stage bg-${lb.bg}${lb.dragging ? " dragging" : ""}`;
  const hasCompare = !!lb.compareItem;
  $("lb-pane-b").hidden = !hasCompare;
  $("lb-tag-a").hidden = !hasCompare;
  if (hasCompare) {
    $("lb-tag-a").textContent = `A · ${lb.item.source_label} · ${lb.item.name}`;
    $("lb-tag-b").textContent = `B · ${lb.compareItem.source_label} · ${lb.compareItem.name}`;
  }
  populateCanvas($("lb-canvas-a"), lb.item);
  populateCanvas($("lb-canvas-b"), lb.compareItem);
  applyLightboxTransform();
}
function renderLightboxMeta(item, detail) {
  $("lb-title").textContent = item.name;
  $("lb-sub").textContent = `${item.rel_path} · ${item.source_label}`;
  $("lb-prev").disabled = lb.index <= 0;
  $("lb-next").disabled = lb.index >= lb.list.length - 1;
  const hdr = detail?.hdr || item;
  const dims = (hdr.width && hdr.height) ? `${hdr.width} × ${hdr.height} px` : "Vector / auto";
  const flags = hdr.metadata_flags || item.metadata_flags || [];
  const rows = [
    ["Workspace", `${item.source_label}${item.branch ? ` (${item.branch})` : ""}`],
    ["Path", item.rel_path],
    ["Stage", `${item.stage} / ${item.category}`],
    ["Git state", item.git_status],
    ["Dimensions", dims],
    ["File size", `${fmtBytes(detail?.size_bytes ?? item.size_bytes)}${detail?.sha256 ? ` · sha ${detail.sha256}` : ""}`],
    ["Color / Alpha", `${hdr.color_mode || item.format}${hdr.has_alpha !== null && hdr.has_alpha !== undefined ? (hdr.has_alpha ? " · Alpha" : " · Opaque") : ""}`],
    ["Metadata", flags.length ? `⚠ ${flags.join(", ")}` : "✓ Clean"],
  ];
  const dl = $("lb-meta");
  dl.replaceChildren();
  for (const [k, v] of rows) dl.append(el("dt", "", k), el("dd", "", v));
  const brief = detail?.companion;
  $("lb-brief-wrap").hidden = !brief?.text;
  if (brief?.text) {
    $("lb-brief-title").textContent = `Paired brief · ${brief.name}`;
    $("lb-brief-out").textContent = brief.text;
  }
}
function populateCompareOptions(current) {
  const sel = $("lb-compare");
  const all = (app.assetData?.assets || []).filter((a) => a.id !== current.id);
  const stem = current.name.replace(/\.[^.]+$/, "").toLowerCase();
  all.sort((a, b) => (a.name.toLowerCase().includes(stem) ? 0 : 1) - (b.name.toLowerCase().includes(stem) ? 0 : 1));
  sel.replaceChildren();
  const off = el("option", "", "Compare: off"); off.value = ""; sel.append(off);
  for (const cand of all.slice(0, 80)) {
    const o = el("option", "", `vs ${cand.source_label} · ${cand.rel_path}`);
    o.value = cand.id;
    sel.append(o);
  }
  sel.value = "";
}
async function openLightbox(list, index) {
  if (!list?.length) return;
  lb.list = list;
  lb.index = Math.max(0, Math.min(index, list.length - 1));
  const item = list[lb.index];
  lb.item = item; lb.detail = null; lb.compareItem = null;
  lb.panX = lb.panY = 0; lb.zoomMode = "fit";
  lb.pixelated = !(item.width > 256 || item.height > 256);
  $("lb-audit-wrap").hidden = true;
  populateCompareOptions(item);
  renderLightboxMeta(item, null);
  if (!$("lightbox-dialog").open) $("lightbox-dialog").showModal();
  requestAnimationFrame(() => renderLightboxStage());
  try {
    const detail = await api(`/api/assets/detail?source=${encodeURIComponent(item.source)}&path=${encodeURIComponent(item.rel_path)}`);
    if (lb.item?.id === item.id) { lb.detail = detail; renderLightboxMeta(item, detail); }
  } catch {}
}
$("lb-prev").onclick = () => { if (lb.index > 0) openLightbox(lb.list, lb.index - 1); };
$("lb-next").onclick = () => { if (lb.index < lb.list.length - 1) openLightbox(lb.list, lb.index + 1); };
$("lb-close").onclick = () => $("lightbox-dialog").close();
for (const btn of document.querySelectorAll(".lb-zoom-btn")) {
  btn.onclick = () => {
    lb.panX = lb.panY = 0;
    if (btn.dataset.zoom === "fit") lb.zoomMode = "fit";
    else { lb.zoomMode = "num"; lb.zoom = Number(btn.dataset.zoom); }
    applyLightboxTransform();
  };
}
$("lb-pixel-toggle").onclick = () => { lb.pixelated = !lb.pixelated; renderLightboxStage(); };
$("lb-tile-toggle").onclick = () => { lb.tile3x3 = !lb.tile3x3; lb.panX = lb.panY = 0; renderLightboxStage(); };
$("lb-bg").onchange = (e) => { lb.bg = e.target.value; renderLightboxStage(); };
$("lb-grid").onchange = (e) => { lb.gridPx = Number(e.target.value || 0); renderLightboxStage(); };
$("lb-compare").onchange = (e) => {
  lb.compareItem = e.target.value ? (app.assetData?.assets || []).find((a) => a.id === e.target.value) || null : null;
  lb.panX = lb.panY = 0;
  renderLightboxStage();
};
$("lb-stage").addEventListener("wheel", (event) => {
  if (!lb.item) return;
  event.preventDefault();
  lb.zoomMode = "num";
  lb.zoom = Math.max(0.1, Math.min(24, Number((lb.zoom * (event.deltaY < 0 ? 1.25 : 0.8)).toFixed(2))));
  applyLightboxTransform();
}, { passive: false });
$("lb-stage").addEventListener("pointerdown", (event) => {
  if (event.button !== 0) return;
  lb.dragging = true; lb.dragStartX = event.clientX; lb.dragStartY = event.clientY;
  lb.startPanX = lb.panX; lb.startPanY = lb.panY;
  $("lb-stage").classList.add("dragging"); $("lb-stage").setPointerCapture(event.pointerId);
});
$("lb-stage").addEventListener("pointermove", (event) => {
  if (!lb.dragging) return;
  lb.panX = lb.startPanX + (event.clientX - lb.dragStartX);
  lb.panY = lb.startPanY + (event.clientY - lb.dragStartY);
  applyLightboxTransform();
});
for (const evName of ["pointerup", "pointercancel"]) {
  $("lb-stage").addEventListener(evName, () => { lb.dragging = false; $("lb-stage").classList.remove("dragging"); });
}
$("lb-copy-path").onclick = () => {
  const p = lb.detail?.full_path || lb.item?.full_path;
  if (p) copyText(p, $("lb-copy-path"));
};
$("lb-copy-brief").onclick = () => {
  if (lb.detail?.companion?.text) copyText(lb.detail.companion.text, $("lb-copy-brief"));
};
$("lb-run-audit").onclick = async () => {
  if (!lb.item) return;
  $("lb-run-audit").disabled = true;
  $("lb-audit-wrap").hidden = false;
  $("lb-audit-out").textContent = "Running pixel, seam & metadata audit…";
  try {
    const res = await api("/api/assets/audit", {
      source: lb.item.source, path: lb.item.rel_path,
      compare_source: lb.compareItem?.source || null, compare_path: lb.compareItem?.rel_path || null,
    });
    $("lb-audit-out").textContent = res.report;
  } catch (error) {
    $("lb-audit-out").textContent = `Audit failed: ${error.message}`;
  } finally {
    $("lb-run-audit").disabled = false;
  }
};
$("lb-discuss").onclick = async () => {
  if (!lb.item) return;
  const item = lb.item;
  const dims = (item.width && item.height) ? `, ${item.width}×${item.height}px` : "";
  const ref = `[Asset: \`${item.rel_path}\`${dims} in ${item.source_label}] `;
  $("lightbox-dialog").close();
  const target = (app.open === "meeting") ? "meeting" : (deskById(item.source) ? item.source : (app.state.desks[0]?.id || "meeting"));
  if (app.open !== target) await openConversation(target);
  const input = $("input");
  input.value = input.value ? `${input.value.trimEnd()}\n${ref}` : ref;
  input.focus();
};

document.addEventListener("keydown", (event) => {
  if ($("lightbox-dialog").open) {
    if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
    if (event.key === "ArrowLeft" && lb.index > 0) { event.preventDefault(); openLightbox(lb.list, lb.index - 1); }
    else if (event.key === "ArrowRight" && lb.index < lb.list.length - 1) { event.preventDefault(); openLightbox(lb.list, lb.index + 1); }
    else if (event.key === "0") { lb.zoomMode = "fit"; lb.panX = lb.panY = 0; applyLightboxTransform(); }
    return;
  }
  if (event.key === "Escape") {
    if (!$("card").hidden) { $("card").hidden = true; return; }
    const anyDialog = [...document.querySelectorAll("dialog")].some((d) => d.open);
    if (!anyDialog && app.open && document.activeElement?.tagName !== "TEXTAREA") sendBackToDesks();
  }
  if (event.altKey && /^[1-9]$/.test(event.key) && app.state) {
    const project = visibleProjects(app.state.projects)[Number(event.key) - 1];
    if (project) { event.preventDefault(); switchProject(project); }
  }
});
$("project-select").onchange = (event) => switchProject(event.target.value);

function triggerFocusRefresh() {
  if (!app.project || document.visibilityState === "hidden") return;
  const nowMs = Date.now();
  if (nowMs - app.lastFocusRefresh < 2000) return;
  app.lastFocusRefresh = nowMs;
  refreshState(true);
}
window.addEventListener("focus", triggerFocusRefresh);
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") triggerFocusRefresh();
});

start().catch((error) => { $("project").textContent = `Server unreachable · ${error.message}`; });
