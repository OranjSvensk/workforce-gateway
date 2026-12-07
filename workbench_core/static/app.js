"use strict";
// Generic local Workbench client. State lives on the local server, so both views
// and every restart share the same conversations.

const $ = (id) => document.getElementById(id);
const app = {
  project: null, state: null, ui: {}, open: null, lastId: 0, timer: null, statusTimer: null,
  meetingAttendees: [], meetingWorking: {}, seenLatest: {}, unread: {},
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

// Clean, neutral geometric monogram avatar (no external images or provider marks).
function avatarSvg(desk) {
  const color = desk.color || "#5b6d92";
  const initials = (desk.name || desk.id || "?").trim().split(/\s+/).map((p) => p[0]).join("").slice(0, 2).toUpperCase();
  const safe = initials.replace(/[^A-Z0-9]/g, "") || "?";
  return `<svg viewBox="0 0 64 64" aria-hidden="true">
    <rect x="8" y="8" width="48" height="48" rx="14" fill="${color}" stroke="currentColor" stroke-width="2.5"/>
    <circle cx="24" cy="24" r="2.2" fill="#fff" opacity=".85"/>
    <circle cx="40" cy="24" r="2.2" fill="#fff" opacity=".85"/>
    <text x="32" y="45" text-anchor="middle" fill="#fff" font-size="18" font-weight="700" font-family="Segoe UI, system-ui, sans-serif">${safe}</text>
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
      copy.onclick = async () => {
        try { await navigator.clipboard.writeText(codeText); copy.textContent = "Copied!"; }
        catch { copy.textContent = "Copy failed"; }
        setTimeout(() => { copy.textContent = "Copy"; }, 1400);
      };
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

    const info = el("div");
    const state = el("div", "state");
    state.append(el("span", `dot ${desk.status.connection}`), el("span", "", statusLabel(desk)));
    info.append(plate, state);
    if (desk.status.connection === "stand-in") info.append(el("div", "badge", "Stand-in"));
    node.append(station, info);
    wrap.append(node);
  });
  renderVisitor();
  renderMeetingTable();
}

function renderVisitor() {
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
    const slot = el("div", `m-seat${seated && inMeeting ? "" : " empty"}${app.meetingWorking[desk.id] ? " working" : ""}`);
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
    ["Branch", desk.branch || "unknown"],
    ["Status", `${statusLabel(desk)}${desk.status.detail ? ` — ${desk.status.detail}` : ""}`],
    ["Checked", when(desk.checked_at)],
  ];
  for (const [k, v] of rows) dl.append(el("dt", "", k), el("dd", "", v));
  card.append(dl);
  const row = el("div", "row");
  const close = el("button", "ghost", "Close");
  close.type = "button";
  close.onclick = () => { card.hidden = true; anchor.focus(); };
  const talk = el("button", "", "Talk at my desk");
  talk.type = "button";
  talk.onclick = () => { card.hidden = true; openConversation(desk.id); };
  row.append(close, talk);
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
  item.append(el("time", "", `${who} · ${when(m.at)}${m.seconds ? ` · ${m.seconds}s` : ""}`));
  $("messages").append(item);
}

async function openConversation(deskId) {
  app.open = deskId;
  app.lastId = 0;
  delete app.unread[deskId];
  if (app.state?.latest?.[deskId] !== undefined) app.seenLatest[deskId] = app.state.latest[deskId];
  saveUi({ open_agent: deskId });
  $("messages").replaceChildren();
  const inMeeting = deskId === "meeting";
  $("meeting-bar").hidden = !inMeeting;
  $("new-thread").hidden = inMeeting;
  if (inMeeting) {
    app.meetingAttendees = defaultAttendees();
    renderMeetingPicks();
    $("chat-who").textContent = "Meeting room";
    $("chat-status").textContent = "Shared planning chat · use @name to address one attendee";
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

function renderMeetingStatus(workingMap) {
  app.meetingWorking = workingMap || {};
  const busy = Object.entries(app.meetingWorking).filter(([, w]) => w).map(([id]) => deskById(id)?.name || id);
  const list = $("messages");
  list.querySelector(".typing")?.remove();
  if (busy.length) {
    list.append(el("li", "typing", `${busy.join(", ")} ${busy.length === 1 ? "is" : "are"} replying…`));
    $("chat-status").textContent = `Waiting on ${busy.join(", ")}`;
  } else {
    $("chat-status").textContent = "Shared planning chat · use @name to address one attendee";
  }
  $("send").disabled = app.meetingAttendees.some((id) => app.meetingWorking[id]);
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
    app.seenLatest[target] = Math.max(app.seenLatest[target] || 0, app.lastId);
    delete app.unread[target];
    let anyWorking = false;
    if (target === "meeting") {
      renderMeetingStatus(data.working);
      anyWorking = Object.values(data.working || {}).some(Boolean);
      renderDesks();
    } else {
      renderChatStatus(data.status);
      anyWorking = !!data.status.working;
      const wasWorking = document.querySelector(".desk.working") !== null;
      if (wasWorking !== anyWorking) renderDesks();
    }
    if (atBottom || data.messages.length) list.scrollTop = list.scrollHeight;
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

async function refreshState() {
  const project = app.project;
  try {
    const data = await api("/api/state");
    if (project !== app.project) return;
    app.state = data;
    updateUnread(data.latest);
    renderHeader(data);
    renderDesks();
    renderCi(data.ci);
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
    $("meeting-bar").hidden = true;
    $("chat-who").textContent = "Everyone is at their desk";
    $("chat-status").textContent = "Click any desk or the Meeting room to talk";
    $("input").disabled = $("send").disabled = $("new-thread").disabled = true;
    renderDesks();
    renderCi(data.ci);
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
$("refresh-desks").onclick = () => refreshState();
$("open-meeting").onclick = () => openConversation("meeting");
$("meeting-table-btn").onclick = () => openConversation("meeting");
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
  saveUi({ pr_number: number });
  const body = $("ci-pr").querySelector(".ci-body");
  body.replaceChildren(el("div", "muted", "Reading via Workforce Gateway…"));
  try { renderCi(await api("/api/ci/pr", { number: Number(number) })); }
  catch (error) { body.replaceChildren(el("div", "ci-result failure", error.message)); }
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
  try {
    await navigator.clipboard.writeText(starter);
    $("copy-starter").textContent = "Copied!";
  } catch {
    $("copy-starter").textContent = "See workbench.example.toml";
  }
  setTimeout(() => { $("copy-starter").textContent = "Copy starter config"; }, 1800);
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
document.addEventListener("keydown", (event) => {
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

start().catch((error) => { $("project").textContent = `Server unreachable · ${error.message}`; });
