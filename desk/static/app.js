import { BoardCanvas, uid } from "./canvas.js";
import { setupSchool } from "./school.js";
import * as storage from "./storage.js";

const el = (id) => document.getElementById(id);
const show = (target, visible = true) => { el(target).hidden = !visible; };
const feedback = (target, text) => {
  el(target).textContent = text;
  show(target, Boolean(text));
};
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const GRIDS = [
  ["dots", "∷ Точки"],
  ["grid", "⊞ Клетка"],
  ["lines", "☰ Линейка"],
  ["blank", "▢ Чистый"],
];
const path = location.pathname.split("/");
const participantPlural = new Intl.PluralRules("ru");
const participantLabels = { one: "участник", few: "участника", many: "участников" };
let editorAction;
let noticeTimer;

function getClientId() {
  let id = sessionStorage.getItem("desk-client");
  if (!id) {
    id = uid();
    sessionStorage.setItem("desk-client", id);
  }
  return id;
}

class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(url, payload, headers = {}) {
  const options = { headers, cache: "no-store", signal: AbortSignal.timeout(8500) };
  if (payload !== undefined) {
    options.method = "POST";
    options.headers = { ...headers, "Content-Type": "application/json" };
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(url, options);
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new RequestError(response.status, error.error || "Сервер временно недоступен.");
  }
  return response.json();
}

function entrance(title, note, login = false, retry = false) {
  show("dashboard", false);
  show("student-portal", false);
  show("workspace", false);
  show("entrance");
  el("entrance-title").textContent = title;
  el("entrance-note").textContent = note;
  show("login", login);
  show("student-login", false);
  show("student-register", false);
  show("login-switch", login);
  el("login-switch").textContent = "Вход для ученика";
  el("login-switch").href = "/student";
  feedback("login-error", "");
  show("retry", retry);
  if (login) el("password").focus();
}

function notice(message) {
  clearTimeout(noticeTimer);
  feedback("board-notice", message);
  if (message) noticeTimer = setTimeout(() => feedback("board-notice", ""), 5000);
}

function editTitle({ title, value = "", action }) {
  const input = el("editor-input");
  el("editor-title").textContent = title;
  feedback("editor-error", "");
  input.value = value;
  editorAction = { input, action };
  el("editor").showModal();
  input.select();
  input.focus();
}

el("editor-cancel").onclick = () => el("editor").close();
el("editor-form").onsubmit = async (event) => {
  event.preventDefault();
  const { input, action } = editorAction;
  if (!input.value.trim()) {
    feedback("editor-error", "Введите название.");
    input.focus();
    return;
  }
  el("editor-save").disabled = true;
  try {
    await action(input.value.trim());
    el("editor").close();
  } catch (error) {
    feedback("editor-error", error.status ? error.message : "Нет связи с сервером.");
  } finally {
    el("editor-save").disabled = false;
  }
};

el("retry").onclick = () => location.reload();
el("login").onsubmit = async (event) => {
  event.preventDefault();
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  feedback("login-error", "");
  try {
    await api("/api/login", { password: el("password").value });
    el("password").value = "";
    await start();
  } catch (error) {
    feedback("login-error", error.status ? error.message : "Нет связи с сервером. Попробуйте ещё раз.");
  } finally {
    button.disabled = false;
  }
};

function createBoard() {
  editTitle({
    title: "Новая доска",
    action: async (title) => {
      const { id } = await api("/api/boards", { title });
      location.assign("/board/" + id);
    },
  });
}

el("empty-create").onclick = el("new-board").onclick = createBoard;
el("logout").onclick = async () => {
  try {
    await api("/api/logout", {});
    localStorage.removeItem("desk-teacher-session");
    await start();
  } catch (error) {
    feedback(path[1] === "students" ? "roster-error" : "library-error", error.status ? error.message : "Нет связи с сервером.");
  }
};

function enableTeacherCache() {
  let key = localStorage.getItem("desk-teacher-session");
  if (!key) {
    key = uid();
    localStorage.setItem("desk-teacher-session", key);
  }
  return key;
}

let deleteBoardAction = null;
el("delete-cancel").onclick = () => el("confirm-delete").close();
el("delete-ok").onclick = async () => {
  if (!deleteBoardAction) return;
  el("delete-ok").disabled = true;
  feedback("delete-error", "");
  try {
    await deleteBoardAction();
    el("confirm-delete").close();
  } catch (error) {
    feedback("delete-error", error.status ? error.message : "Нет связи с сервером.");
  } finally {
    el("delete-ok").disabled = false;
  }
};

function promptDeleteBoard(board) {
  el("delete-title").textContent = `Удалить «${board.title}»?`;
  feedback("delete-error", "");
  deleteBoardAction = async () => {
    await api(`/api/boards/${board.id}/delete`, {}, { "X-Desk-Client": getClientId() });
    localStorage.removeItem("desk-cam:" + board.id);
    await dashboard();
  };
  el("confirm-delete").showModal();
}

async function dashboard() {
  try {
    const { boards } = await api("/api/boards");
    enableTeacherCache();
    show("entrance", false);
    show("dashboard");
    show("board-library");
    show("student-roster", false);
    el("nav-boards").setAttribute("aria-current", "page");
    el("nav-students").removeAttribute("aria-current");
    feedback("library-error", "");
    show("empty", !boards.length);
    const format = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });
    el("board-list").replaceChildren(...boards.map((board) => {
      const wrap = document.createElement("div");
      wrap.className = "board-card-wrap";
      const link = document.createElement("a");
      link.className = "board-card";
      link.href = "/board/" + board.id;
      const preview = document.createElement("span");
      preview.className = "card-preview";
      preview.setAttribute("aria-hidden", "true");
      preview.textContent = "∿";
      const info = document.createElement("span");
      info.className = "card-info";
      const title = document.createElement("strong");
      title.textContent = board.title;
      const updated = document.createElement("time");
      updated.dateTime = new Date(board.updated).toISOString();
      updated.textContent = format.format(board.updated);
      info.append(title, updated);
      link.append(preview, info);
      const del = document.createElement("button");
      del.type = "button";
      del.className = "board-delete";
      del.title = "Удалить доску";
      del.setAttribute("aria-label", `Удалить доску ${board.title}`);
      del.textContent = "×";
      del.onclick = (event) => {
        event.preventDefault();
        event.stopPropagation();
        promptDeleteBoard(board);
      };
      const notes = document.createElement("button");
      notes.type = "button";
      notes.className = "small card-notes";
      notes.textContent = "Заметки";
      notes.setAttribute("aria-label", "Заметки к доске " + board.title);
      notes.onclick = () => school.editNotes(board, (error) => feedback("library-error", error));
      wrap.append(link, del, notes);
      return wrap;
    }));
  } catch (error) {
    if (error.status === 401) {
      localStorage.removeItem("desk-teacher-session");
      entrance("Доска для уроков", "Войдите, чтобы открыть свои доски.", true);
    } else {
      entrance("Сервер недоступен", "Не удалось загрузить список досок.", false, true);
    }
  }
}

async function tokenScope(token) {
  if (globalThis.crypto?.subtle) {
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(token));
    return [...new Uint8Array(hash)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  }
  let h1 = 0xdeadbeef, h2 = 0x41c6ce57;
  for (let i = 0; i < token.length; i++) {
    const ch = token.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  return (h1 >>> 0).toString(16).padStart(8, "0") + (h2 >>> 0).toString(16).padStart(8, "0");
}

async function compressImage(file) {
  const url = URL.createObjectURL(file);
  try {
    const img = await new Promise((resolve, reject) => {
      const image = new Image();
      image.onload = () => resolve(image);
      image.onerror = () => reject(new Error("Не удалось прочитать изображение."));
      image.src = url;
    });
    const maxSide = 1400;
    let scale = Math.min(1, maxSide / Math.max(img.naturalWidth, img.naturalHeight));
    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d");
    let quality = 0.84;
    let src = "";
    for (let attempt = 0; attempt < 4; attempt++) {
      canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
      canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);
      src = canvas.toDataURL("image/webp", quality);
      if (!src.startsWith("data:image/webp;base64,")) {
        src = canvas.toDataURL("image/jpeg", quality);
      }
      if (src.length <= 1_050_000) break;
      scale *= 0.78;
      quality *= 0.85;
    }
    if (src.length > 1_150_000) throw new Error("Изображение слишком большое.");
    return { src, w: canvas.width, h: canvas.height };
  } finally {
    URL.revokeObjectURL(url);
  }
}

class Workspace {
  constructor(id, mode, token) {
    Object.assign(this, {
      id, guest: mode === "guest", student: mode === "student", teacher: mode === "teacher", token, endpoint: "/api/boards/" + id, cursor: null, live: "",
      base: new Map(), observed: new Map(), queue: [], previews: [], cursors: [], lasers: [],
      connected: false, saving: false, stopped: false, shown: false,
      localWrites: 0, previewWait: 0, presenceWait: 0, cameraSaveTimer: 0,
      lastFollowId: null, cameraInitialized: false, inlineEdit: null,
      committedUndo: [], committedRedo: [], serverGrid: null,
    });
    this.client = getClientId();
    this.writeChain = Promise.resolve();
  }

  async connect() {
    if (this.student) {
      const knownStudent = localStorage.getItem("desk-student");
      if (knownStudent) await this.setStudentScope(knownStudent);
    } else {
      this.scope = this.guest ? await tokenScope(this.token) : "teacher";
      const key = this.guest ? this.scope : localStorage.getItem("desk-teacher-session");
      this.cacheKey = key ? this.id + ":" + key : null;
      await this.loadQueue();
    }
    window.addEventListener("pagehide", () => {
      if (this.connection && !this.stopped) this.leave();
      this.connection = null;
      this.connected = false;
    });
    window.addEventListener("pageshow", ({ persisted }) => {
      if (persisted && !this.stopped && !this.connection) void this.join();
    });
    await this.join();
  }

  join() {
    this.connection = uid();
    this.renderParticipants();
    return this.poll(this.connection);
  }

  leave() {
    const url = this.endpoint + "/leave";
    const role = this.guest ? "guest" : this.student ? "student" : "teacher";
    // A plain string lets the browser send a same-origin beacon without CORS mode.
    const body = JSON.stringify({
      role, client: this.client, connection: this.connection, invite: this.guest ? this.token : undefined,
    });
    const worker = navigator.serviceWorker?.controller;
    if (worker) {
      worker.postMessage({ type: "desk-leave", url, body });
    } else if (!navigator.sendBeacon?.(url, body)) {
      void fetch(url, { method: "POST", body, keepalive: true }).catch(() => {});
    }
  }

  async loadQueue() {
    try {
      this.queue = await storage.pending(this.id + ":" + this.scope);
    } catch {
      this.localUnavailable = true;
    }
  }

  async setStudentScope(student) {
    this.scope = "student:" + student;
    this.cacheKey = this.id + ":" + this.scope;
    localStorage.setItem("desk-student", student);
    await this.loadQueue();
  }

  cameraKey() {
    return "desk-cam:" + this.id + (this.student ? ":" + this.scope : "");
  }

  request(action, payload, actor = this.client) {
    const headers = { "X-Desk-Client": actor };
    if (this.guest) headers.Authorization = "Bearer " + this.token;
    if (this.student) headers["X-Desk-Role"] = "student";
    if (this.connection) headers["X-Desk-Connection"] = this.connection;
    return api(this.endpoint + "/" + action, payload, headers);
  }

  async poll(connection) {
    while (!this.stopped && this.connection === connection) {
      try {
        const query = this.cursor === null ? "" : "?after=" + this.cursor + "&live=" + encodeURIComponent(this.live);
        const state = await this.request("sync" + query);
        if (this.connection !== connection || this.stopped) return;
        if (state.schema !== 1) throw new RequestError(422, "Обновите страницу для работы с этой версией доски.");
        if (this.student && !UUID.test(state.student || "")) {
          throw new RequestError(422, "Обновите страницу для работы с этой версией доски.");
        }
        if (this.student && this.scope !== "student:" + state.student) {
          if (this.shown) {
            localStorage.setItem("desk-student", state.student);
            location.reload();
            return;
          }
          await this.setStudentScope(state.student);
          if (this.connection !== connection || this.stopped) return;
        }
        if (this.teacher && !this.cacheKey) this.cacheKey = this.id + ":" + enableTeacherCache();
        this.connected = true;
        const changed = state.objects
          || state.events?.some((event) => event.change || event.changes)
          || state.title !== this.title;
        this.accept(state);
        this.ready();
        this.applyInitialView(state.view);
        if (state.grid && state.grid !== this.serverGrid) {
          this.serverGrid = state.grid;
          this.applyGridMode?.(state.grid, false);
        }
        if (state.follow && state.follow.id !== this.lastFollowId) {
          this.lastFollowId = state.follow.id;
          this.canvas.fitBox(state.follow);
          this.saveLocalCamera();
          notice("Преподаватель показал свой экран.");
        }
        this.render();
        if (changed) void this.cache();
        void this.flush();
      } catch (error) {
        if (this.connection !== connection || this.stopped) return;
        if (this.deny(error)) break;
        this.connected = false;
        this.previews = [];
        this.cursors = [];
        this.lasers = [];
        if (!this.shown && this.cacheKey) {
          const saved = await storage.snapshot(this.cacheKey).catch(() => null);
          if (this.connection !== connection || this.stopped) return;
          if (saved) {
            this.accept(saved);
            this.ready();
            this.applyInitialView(null);
          }
        }
        this.render();
        if (!this.shown) {
          entrance("Нет связи с сервером", "Доска откроется, когда связь восстановится.", false, true);
        }
        await wait(navigator.onLine ? 900 : 650);
      }
    }
  }

  applyInitialView(serverView) {
    if (this.cameraInitialized || !this.canvas) return;
    this.cameraInitialized = true;
    try {
      const saved = JSON.parse(localStorage.getItem(this.cameraKey()) || "null");
      if (saved && typeof saved.x === "number") {
        this.canvas.setCamera(saved);
        return;
      }
    } catch {}
    if (serverView) {
      requestAnimationFrame(() => this.canvas.fitBox(serverView));
    }
  }

  saveLocalCamera() {
    if (!this.canvas) return;
    try {
      localStorage.setItem(this.cameraKey(), JSON.stringify(this.canvas.camera));
    } catch {}
  }

  scheduleCameraSave() {
    this.saveLocalCamera();
    if (!this.teacher || !this.connected) return;
    clearTimeout(this.cameraSaveTimer);
    this.cameraSaveTimer = setTimeout(() => {
      if (this.connected && !this.stopped) {
        void this.request("presence", { save_view: this.canvas.getViewBox() }).catch(() => {});
      }
    }, 1500);
  }

  deny(error) {
    if (![401, 403, 404, 422].includes(error.status)) return false;
    this.stopped = true;
    this.connected = false;
    this.closeInlineText();
    this.canvas?.abort();
    if (this.cacheKey) void storage.forgetSnapshot(this.cacheKey).catch(() => {});
    if (error.status === 401 && this.student) {
      school.requireStudent();
    } else if (error.status === 401 && this.teacher) {
      localStorage.removeItem("desk-teacher-session");
      entrance("Доска для уроков", "Войдите, чтобы открыть доску.", true);
    } else {
      entrance(this.guest || this.student ? "Доска недоступна" : "Не удалось открыть доску", error.message);
      if (this.student) {
        el("login-switch").textContent = "Кабинет ученика";
        show("login-switch");
      }
    }
    for (const id of ["editor", "invite", "export-dialog", "notes-dialog", "assignment-dialog", "homework-dialog"]) {
      if (el(id).open) el(id).close();
    }
    return true;
  }

  accept(state) {
    if (state.objects) {
      this.base = new Map(state.objects.map((item) => [item.id, item]));
      this.observed.clear();
    } else {
      for (const event of state.events) this.apply(event);
    }
    if (state.cursor !== undefined) this.cursor = state.cursor;
    this.live = state.live || "";
    this.participants = state.participants;
    this.title = state.title;
    this.invite = state.invite || this.invite;
    this.previews = state.previews || [];
    this.cursors = state.cursors || [];
    this.lasers = state.lasers || [];
  }

  apply({ seq, change, changes }) {
    const list = changes || (change ? [change] : []);
    for (const item of list) {
      if (!item || seq <= (this.observed.get(item.id) || 0)) continue;
      this.observed.set(item.id, seq);
      if (item.value === null) this.base.delete(item.id);
      else this.base.set(item.id, item);
    }
  }

  cache() {
    if (!this.cacheKey || this.localUnavailable || this.stopped) return Promise.resolve();
    return storage.saveSnapshot(this.cacheKey, { title: this.title, objects: [...this.base.values()] }).catch(() => {
      this.localUnavailable = true;
      this.render();
    });
  }

  ready() {
    if (this.shown) return;
    this.shown = true;
    show("entrance", false);
    show("workspace");
    show("back", !this.guest);
    el("back").href = this.student ? "/student" : "/";
    el("back").textContent = this.student ? "Мои уроки" : "Мои доски";
    show("rename", this.teacher);
    show("share", this.teacher);
    show("follow-me", this.teacher);
    show("board-notes", this.teacher);
    show("board-assignment", this.teacher);
    show("board-homework", !this.guest);
    show("guest-mark", this.guest);
    this.canvas ||= new BoardCanvas(el("canvas"), {
      put: (id, expected, value) => this.record("put", { object: id, expected, value }),
      putMany: (items) => this.record("batch", {
        ops: items.map((item) => ({ kind: "put", object: item.id, expected: item.expected, value: item.value })),
      }),
      eraseMany: (ids) => this.eraseIds(ids),
      text: (point, item) => this.openInlineText(point, item),
      selected: (items) => {
        el("erase").disabled = !items.length;
        el("edit-selected").disabled = !(items.length === 1 && items[0].value.type === "text");
      },
      zoomed: (scale) => { el("zoom-reset").textContent = Math.round(scale * 100) + "%"; },
      cameraMoved: () => this.scheduleCameraSave(),
      preview: (id, item) => this.preview(id, item),
      clearPreview: (id, cancel) => this.clearPreview(id, cancel),
      cursor: (point) => this.sendPresence({ cursor: point }),
      laser: (points) => this.sendPresence({ laser: points }),
      stylusDetected: () => {
        el("stylus-only").setAttribute("aria-pressed", "true");
        notice("Включён режим iPad: стилус рисует, палец двигает холст.");
      },
    });
    this.wire();
  }

  renderParticipants() {
    const visible = this.connected && navigator.onLine && Number.isInteger(this.participants);
    show("participants", visible);
    if (!visible) return;
    const label = this.participants + " " + participantLabels[participantPlural.select(this.participants)];
    if (el("participants").textContent !== label) el("participants").textContent = label;
  }

  render() {
    if (!this.shown || this.stopped) return;
    this.renderParticipants();
    const objects = new Map(this.base);
    let nextPosition = Number.MAX_SAFE_INTEGER - this.queue.length * 200;

    // Simulate queued operations (including offline undo/redo) for instant visual feedback
    const undoStack = this.committedUndo.map((entry) => ({ ...entry }));
    const redoStack = this.committedRedo.map((entry) => ({ ...entry }));

    const applyLocal = (sub, opId) => {
      const old = objects.get(sub.object) || null;
      if ((old?.revision || null) !== sub.expected) return null;
      let after = null;
      if (sub.kind === "delete") {
        objects.delete(sub.object);
      } else {
        after = { id: sub.object, value: sub.value, revision: opId, position: old?.position ?? nextPosition++ };
        objects.set(sub.object, after);
      }
      return { id: sub.object, before: old, after };
    };

    for (const { op } of this.queue) {
      if (op.kind === "undo") {
        const entry = undoStack.pop();
        if (!entry) continue;
        for (const rec of entry.records) {
          if (rec.before) objects.set(rec.id, rec.before);
          else objects.delete(rec.id);
        }
        redoStack.push(entry);
      } else if (op.kind === "redo") {
        const entry = redoStack.pop();
        if (!entry) continue;
        for (const rec of entry.records) {
          if (rec.after) objects.set(rec.id, rec.after);
          else objects.delete(rec.id);
        }
        undoStack.push(entry);
      } else if (op.kind === "batch") {
        const recs = [];
        let ok = true;
        for (const sub of op.ops) {
          const old = objects.get(sub.object) || null;
          if ((old?.revision || null) !== sub.expected) { ok = false; break; }
        }
        if (ok) {
          for (const sub of op.ops) {
            const r = applyLocal(sub, op.id);
            if (r) recs.push(r);
          }
          if (recs.length) {
            undoStack.push({ records: recs });
            redoStack.length = 0;
          }
        }
      } else {
        const r = applyLocal(op, op.id);
        if (r) {
          undoStack.push({ records: [r] });
          redoStack.length = 0;
        }
      }
    }

    const ordered = [...objects].sort((a, b) => a[1].position - b[1].position);
    this.canvas.content(new Map(ordered), this.previews, this.cursors, this.lasers);
    if (el("board-title").textContent !== this.title) {
      el("board-title").textContent = this.title;
      document.title = this.title + " · Онлайн-доска";
    }
    const [state, label] = !this.connected || !navigator.onLine
      ? ["offline", this.localUnavailable ? "Нет связи · локальное сохранение недоступно" : "Нет связи"]
      : this.queue.length ? ["working", "Сохранение…"] : ["saved", "Сохранено"];
    if (el("status").textContent !== label) {
      el("status").dataset.state = state;
      el("status").textContent = label;
    }
  }

  record(kind, fields = {}) {
    if (this.stopped) return;
    const item = { board: this.id + ":" + this.scope, actor: this.client, op: { id: uid(), kind, ...fields } };
    this.queue.push(item);
    this.localWrites++;
    this.render();
    this.writeChain = this.writeChain.then(async () => {
      try {
        item.index = await storage.enqueue(item);
      } catch {
        item.index = null;
        this.localUnavailable = true;
        notice("Браузер не смог сохранить действие на устройстве.");
      } finally {
        this.localWrites--;
        this.render();
        void this.flush();
      }
    });
  }

  async flush() {
    if (this.saving || this.stopped || !this.connected) return;
    this.saving = true;
    try {
      while (this.queue.length && this.queue[0].index !== undefined && this.connected && !this.stopped) {
        const { op, actor, index } = this.queue[0];
        const beforeSnap = new Map();
        if (op.kind === "put" || op.kind === "delete") {
          beforeSnap.set(op.object, this.base.get(op.object) || null);
        } else if (op.kind === "batch") {
          for (const sub of op.ops) beforeSnap.set(sub.object, this.base.get(sub.object) || null);
        }
        let result;
        try {
          result = await this.request("operation", op, actor);
        } catch (error) {
          if (this.deny(error)) return;
          if (error.status && error.status < 500) {
            notice(error.message);
            result = {};
          } else {
            this.connected = false;
            return;
          }
        }
        const changedList = result.changes || (result.change ? [result.change] : []);
        if (result.status === "applied") {
          if (op.kind === "undo") {
            const prev = this.committedUndo.pop();
            if (prev) this.committedRedo.push(prev);
          } else if (op.kind === "redo") {
            const prev = this.committedRedo.pop();
            if (prev) this.committedUndo.push(prev);
          } else if (changedList.length) {
            this.committedUndo.push({
              records: changedList.map((after) => ({
                id: after.id,
                before: beforeSnap.get(after.id) || null,
                after: after.value === null ? null : after,
              })),
            });
            if (this.committedUndo.length > 50) this.committedUndo.shift();
            this.committedRedo.length = 0;
          }
        }
        if (changedList.length && result.seq > (this.cursor || 0)) this.apply(result);
        if (result.status === "conflict") notice("Действие не применилось: объект уже изменился.");
        if (result.skipped) notice("Изменённый собеседником объект пропущен, отменено предыдущее действие.");
        if (result.status === "empty") notice(op.kind === "redo" ? "Нечего повторять." : "Нет действий для отмены.");
        await this.cache();
        if (index !== null) await storage.remove(index).catch(() => {
          notice("Не удалось очистить очередь на устройстве. Сервер уже получил действие.");
        });
        this.queue.shift();
        this.render();
      }
    } finally {
      this.saving = false;
      this.render();
    }
  }

  preview(id, item) {
    if (!this.connected || this.stopped) return;
    this.previewItem = { id, item };
    if (!this.previewWait && !this.previewSending) {
      this.previewWait = setTimeout(() => this.sendPreview(), 65);
    }
  }

  async sendPreview() {
    this.previewWait = 0;
    const payload = this.previewItem;
    this.previewItem = null;
    if (!payload || !this.connected || this.stopped) return;
    this.previewSending = true;
    try {
      await this.request("preview", payload);
    } catch (error) {
      this.deny(error);
    } finally {
      this.previewSending = false;
      if (this.previewItem) this.preview(this.previewItem.id, this.previewItem.item);
    }
  }

  clearPreview(id, cancel) {
    clearTimeout(this.previewWait);
    this.previewWait = 0;
    this.previewItem = null;
    if (cancel) this.preview(id, null);
  }

  sendPresence(patch) {
    if (!this.connected || this.stopped) return;
    this.pendingPresence = { ...(this.pendingPresence || {}), ...patch };
    if (!this.presenceWait && !this.presenceSending) {
      this.presenceWait = setTimeout(() => this.flushPresence(), 90);
    }
  }

  async flushPresence() {
    this.presenceWait = 0;
    const payload = this.pendingPresence;
    this.pendingPresence = null;
    if (!payload || !this.connected || this.stopped) return;
    this.presenceSending = true;
    try {
      await this.request("presence", payload);
    } catch (error) {
      this.deny(error);
    } finally {
      this.presenceSending = false;
      if (this.pendingPresence) this.sendPresence({});
    }
  }

  openInlineText(point, item) {
    this.closeInlineText();
    const box = el("inline-editor");
    const area = el("inline-text");
    const [sx, sy] = this.canvas.worldToScreen(point);
    const stageW = this.canvas.widthPx || 800;
    const stageH = this.canvas.height || 600;
    const left = Math.max(12, Math.min(stageW - 260, sx));
    const top = Math.max(12, Math.min(stageH - 130, sy));
    const size = item?.value.size || this.canvas.fontSize;
    const color = item?.value.color || this.canvas.color;

    box.style.left = left + "px";
    box.style.top = top + "px";
    area.style.color = color;
    area.style.fontSize = Math.max(14, Math.min(36, Math.round(size * this.canvas.camera.scale))) + "px";
    area.value = item?.value.text || "";
    this.inlineEdit = { point, item, size, color };
    show("inline-editor", true);
    area.focus();
    area.setSelectionRange(area.value.length, area.value.length);
  }

  commitInlineText() {
    if (!this.inlineEdit) return;
    const { point, item, size, color } = this.inlineEdit;
    const text = el("inline-text").value.trim();
    this.closeInlineText();
    if (!text) return;
    const val = { type: "text", x: point[0], y: point[1], text, color: this.canvas.color || color };
    const finalSize = this.canvas.fontSize || size;
    if (finalSize !== 23) val.size = finalSize;
    this.record("put", {
      object: item?.id || uid(),
      expected: item?.revision || null,
      value: val,
    });
  }

  closeInlineText() {
    this.inlineEdit = null;
    show("inline-editor", false);
  }

  eraseIds(ids) {
    const items = ids.map((id) => this.canvas.objects.get(id)).filter(Boolean);
    if (!items.length) return;
    if (items.length === 1) {
      this.record("delete", { object: items[0].id, expected: items[0].revision });
    } else {
      this.record("batch", {
        ops: items.map((item) => ({ kind: "delete", object: item.id, expected: item.revision })),
      });
    }
  }

  removeSelection() {
    this.eraseIds([...this.canvas.selection]);
  }

  recolorSelection(color) {
    const items = [...this.canvas.selection]
      .map((id) => this.canvas.objects.get(id))
      .filter((item) => item && item.value.type !== "image" && item.value.color !== color);
    if (!items.length) return;
    if (items.length === 1) {
      this.record("put", { object: items[0].id, expected: items[0].revision, value: { ...items[0].value, color } });
    } else {
      this.record("batch", {
        ops: items.map((item) => ({
          kind: "put", object: item.id, expected: item.revision, value: { ...item.value, color },
        })),
      });
    }
  }

  async insertImageFile(file) {
    if (!file || !file.type.startsWith("image/")) return;
    notice("Подготовка изображения…");
    try {
      const { src, w, h } = await compressImage(file);
      const view = this.canvas.getViewBox();
      const maxW = Math.max(200, (view.right - view.left) * 0.65);
      const maxH = Math.max(150, (view.bottom - view.top) * 0.65);
      const k = Math.min(1, maxW / w, maxH / h);
      const fw = Math.round(w * k);
      const fh = Math.round(h * k);
      const x = Math.round((view.left + view.right) / 2 - fw / 2);
      const y = Math.round((view.top + view.bottom) / 2 - fh / 2);
      this.record("put", {
        object: uid(),
        expected: null,
        value: { type: "image", x, y, w: fw, h: fh, src },
      });
      notice("");
    } catch (error) {
      notice(error.message || "Не удалось вставить изображение.");
    }
  }

  wire() {
    el("board-notes").onclick = () => school.editNotes({ id: this.id, title: this.title }, notice);
    el("board-assignment").onclick = () => school.assign(this.id, notice);
    el("board-homework").onclick = () => school.openHomework(this.id, this.student, notice);
    const tools = [...document.querySelectorAll("[data-tool][aria-pressed]")];
    const colors = [...document.querySelectorAll("[data-color]")];
    const setTool = (tool) => {
      this.closeInlineText();
      this.canvas.setTool(tool);
      for (const button of tools) button.setAttribute("aria-pressed", button.dataset.tool === tool);
    };
    const setColor = (color) => {
      this.canvas.color = el("color").value = color;
      for (const button of colors) button.setAttribute("aria-pressed", button.dataset.color === color);
      if (this.inlineEdit) el("inline-text").style.color = color;
      if (this.canvas.tool === "select" && this.canvas.selection.size) this.recolorSelection(color);
    };
    for (const button of tools) button.onclick = () => setTool(button.dataset.tool);
    for (const button of colors) button.onclick = () => setColor(button.dataset.color);
    el("color").oninput = (event) => setColor(event.target.value);
    el("width").onchange = (event) => { this.canvas.width = Number(event.target.value); };
    el("font-size").onchange = (event) => {
      const size = Number(event.target.value);
      this.canvas.fontSize = size;
      if (this.inlineEdit) {
        this.inlineEdit.size = size;
        el("inline-text").style.fontSize = Math.max(14, Math.min(36, Math.round(size * this.canvas.camera.scale))) + "px";
      }
    };

    // Stylus-only toggle (iPad palm rejection + 1-finger pan)
    const savedStylus = localStorage.getItem("desk-stylus-only");
    if (savedStylus === "1") {
      this.canvas.setStylusOnly(true, true);
      el("stylus-only").setAttribute("aria-pressed", "true");
    }
    el("stylus-only").onclick = () => {
      const next = !this.canvas.stylusOnly;
      this.canvas.setStylusOnly(next, true);
      el("stylus-only").setAttribute("aria-pressed", String(next));
      localStorage.setItem("desk-stylus-only", next ? "1" : "0");
      notice(next ? "Стилус рисует, палец двигает холст." : "Рисование доступно и пальцем, и стилусом.");
    };

    // Collapsible & dockable toolbar (left / right for right-handed / left-handed iPad users)
    const tray = el("tool-tray");
    const savedSide = localStorage.getItem("desk-tray-side");
    if (savedSide === "right") tray.dataset.side = "right";
    el("tray-dock").onclick = () => {
      const next = tray.dataset.side === "right" ? "left" : "right";
      tray.dataset.side = next;
      localStorage.setItem("desk-tray-side", next);
    };
    el("tray-collapse").onclick = () => {
      const collapsed = tray.classList.toggle("collapsed");
      show("tray-body", !collapsed);
      el("tray-collapse").setAttribute("aria-expanded", String(!collapsed));
      el("tray-collapse").textContent = collapsed ? "+" : "−";
      el("tray-collapse").title = collapsed ? "Развернуть панель" : "Свернуть панель";
    };

    // Grid switcher (synced per board for teacher, instant locally)
    const gridButtons = [...document.querySelectorAll("[data-grid]")];
    let currentGrid = this.serverGrid || localStorage.getItem("desk-grid:" + this.id) || localStorage.getItem("desk-grid") || "dots";
    this.applyGridMode = (mode, persist = false) => {
      const entry = GRIDS.find(([k]) => k === mode) || GRIDS[0];
      currentGrid = entry[0];
      this.canvas.setGrid(currentGrid);
      el("grid-mode").textContent = entry[1];
      for (const btn of gridButtons) btn.setAttribute("aria-pressed", String(btn.dataset.grid === currentGrid));
      localStorage.setItem("desk-grid:" + this.id, currentGrid);
      localStorage.setItem("desk-grid", currentGrid);
      if (persist && this.teacher && this.connected) {
        this.serverGrid = currentGrid;
        void this.request("grid", { grid: currentGrid }).catch(() => {});
      }
    };
    this.applyGridMode(currentGrid, false);
    for (const btn of gridButtons) btn.onclick = () => this.applyGridMode(btn.dataset.grid, true);
    el("grid-mode").onclick = () => {
      const idx = Math.max(0, GRIDS.findIndex(([k]) => k === currentGrid));
      this.applyGridMode(GRIDS[(idx + 1) % GRIDS.length][0], true);
    };

    // Inline text controls
    el("inline-save").onclick = () => this.commitInlineText();
    el("inline-cancel").onclick = () => this.closeInlineText();
    el("inline-text").onkeydown = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        this.closeInlineText();
      } else if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
        event.preventDefault();
        this.commitInlineText();
      }
    };

    // Image insert via button, paste, drag-drop
    el("add-image").onclick = () => el("image-file").click();
    el("image-file").onchange = (event) => {
      const file = event.target.files?.[0];
      event.target.value = "";
      if (file) void this.insertImageFile(file);
    };
    this.onPaste = (event) => {
      if (this.stopped || el("editor").open || el("invite").open || this.inlineEdit) return;
      const item = [...(event.clipboardData?.items || [])].find((i) => i.type.startsWith("image/"));
      if (item) {
        event.preventDefault();
        void this.insertImageFile(item.getAsFile());
      }
    };
    const stage = el("stage");
    stage.addEventListener("dragover", (event) => { event.preventDefault(); });
    stage.addEventListener("drop", (event) => {
      event.preventDefault();
      const file = [...(event.dataTransfer?.files || [])].find((f) => f.type.startsWith("image/"));
      if (file) void this.insertImageFile(file);
    });

    // Follow-me button (teacher)
    el("follow-me").onclick = async () => {
      if (!this.connected) return notice("Нет связи с сервером.");
      try {
        await this.request("presence", { follow: { id: uid(), ...this.canvas.getViewBox() } });
        notice("Экран синхронизирован с учеником.");
      } catch {
        notice("Не удалось отправить позицию экрана.");
      }
    };

    // Export dialog (PNG / Print-PDF)
    el("export-btn").onclick = () => el("export-dialog").showModal();
    el("export-close").onclick = () => el("export-dialog").close();
    el("export-png").onclick = async () => {
      const blob = await this.canvas.exportPng();
      if (!blob) return;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = (this.title || "board").replace(/[\\/:*?"<>|]+/g, "_") + ".png";
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
      el("export-dialog").close();
    };
    el("export-pdf").onclick = async () => {
      const blob = await this.canvas.exportPng();
      if (!blob) return;
      const url = URL.createObjectURL(blob);
      const img = el("print-sheet");
      img.onload = () => {
        el("export-dialog").close();
        window.print();
        setTimeout(() => URL.revokeObjectURL(url), 4000);
      };
      img.src = url;
    };

    el("zoom-in").onclick = () => this.canvas.zoom(Math.SQRT2);
    el("zoom-out").onclick = () => this.canvas.zoom(1 / Math.SQRT2);
    el("zoom-reset").onclick = () => this.canvas.zoom(1 / this.canvas.camera.scale);
    el("fit").onclick = () => this.canvas.fit();
    el("erase").onclick = () => this.removeSelection();
    el("edit-selected").onclick = () => {
      if (this.canvas.selection.size !== 1) return;
      const [id] = this.canvas.selection;
      const item = this.canvas.objects.get(id);
      if (item?.value.type === "text") this.openInlineText([item.value.x, item.value.y], item);
    };
    el("undo").onclick = () => this.record("undo");
    el("redo").onclick = () => this.record("redo");
    el("rename").onclick = () => editTitle({
      title: "Переименовать доску", value: this.title,
      action: async (title) => {
        await this.request("name", { title });
        this.title = title;
        this.render();
      },
    });
    this.wireInvite();

    this.keys = (event) => {
      if (this.stopped || document.querySelector("dialog[open]")
          || event.target.matches("input, select, textarea")) return;
      if (event.code === "Space" && !event.target.matches("button, a")) {
        this.canvas.space = true;
        event.preventDefault();
      } else if ((event.ctrlKey || event.metaKey) && event.code === "KeyZ") {
        event.preventDefault();
        if (!event.repeat) this.record(event.shiftKey ? "redo" : "undo");
      } else if ((event.ctrlKey || event.metaKey) && event.code === "KeyY") {
        event.preventDefault();
        if (!event.repeat) this.record("redo");
      } else if (!event.ctrlKey && !event.metaKey && !event.altKey) {
        const shortcuts = {
          KeyP: "pen", KeyM: "highlighter", KeyE: "eraser", KeyT: "text",
          KeyV: "select", KeyH: "hand", KeyL: "laser",
        };
        if (shortcuts[event.code]) setTool(shortcuts[event.code]);
        if (event.key === "Delete" || event.key === "Backspace") this.removeSelection();
        if (event.key === "Escape") {
          this.closeInlineText();
          this.canvas.abort();
          this.canvas.select([]);
        }
      }
    };
    this.clearSpace = () => { this.canvas.space = false; };
    this.offline = () => {
      this.connected = false;
      this.previews = [];
      this.cursors = [];
      this.lasers = [];
      this.render();
    };
    this.beforeUnload = (event) => {
      if (this.localWrites) {
        event.preventDefault();
        event.returnValue = "";
      }
    };
    window.addEventListener("keydown", this.keys);
    window.addEventListener("keyup", this.clearSpace);
    window.addEventListener("blur", this.clearSpace);
    window.addEventListener("offline", this.offline);
    window.addEventListener("paste", this.onPaste);
    window.addEventListener("beforeunload", this.beforeUnload);
  }

  wireInvite() {
    const refreshLink = () => {
      el("invite-link").value = location.origin + "/join/" + this.id + "#" + this.invite;
    };
    el("share").onclick = () => {
      if (!this.invite) return notice("Ссылка появится после подключения к серверу.");
      refreshLink();
      feedback("invite-feedback", "");
      show("invite-confirm", false);
      el("invite").showModal();
    };
    el("invite-close").onclick = () => el("invite").close();
    el("invite-copy").onclick = async () => {
      try {
        await navigator.clipboard.writeText(el("invite-link").value);
        feedback("invite-feedback", "Ссылка скопирована.");
      } catch {
        el("invite-link").select();
        feedback("invite-feedback", "Ссылка выделена. Скопируйте её вручную.");
      }
    };
    el("invite-rotate").onclick = () => {
      show("invite-confirm");
      feedback("invite-feedback", "Ученику понадобится новая ссылка, даже если его вкладка уже открыта.");
    };
    el("invite-confirm").onclick = async () => {
      el("invite-confirm").disabled = true;
      try {
        const { invite } = await this.request("invite", {});
        this.invite = invite;
        refreshLink();
        show("invite-confirm", false);
        feedback("invite-feedback", "Ссылка заменена.");
      } catch (error) {
        feedback("invite-feedback", error.status ? error.message : "Нет связи с сервером.");
      } finally {
        el("invite-confirm").disabled = false;
      }
    };
  }
}

const school = setupSchool({ api, getClientId, entrance, teacherSession: enableTeacherCache });

async function start() {
  switch (location.pathname) {
    case "/": return dashboard();
    case "/students": return school.roster();
    case "/student": return school.portal();
    case "/student/register": return school.register();
  }
  const guest = path[1] === "join";
  const student = path[1] === "student" && path[2] === "board" && path.length === 4;
  const ordinary = path.length === 3 && (guest || path[1] === "board");
  const id = student ? path[3] : path[2];
  if ((!student && !ordinary) || !UUID.test(id)) {
    entrance("Доска недоступна", "Проверьте адрес доски.");
    return;
  }
  const token = guest ? location.hash.slice(1) : null;
  if (guest && !/^[A-Za-z0-9_-]{43}$/.test(token)) {
    entrance("Доска недоступна", "Попросите преподавателя прислать полную ссылку.");
    return;
  }
  await new Workspace(id, student ? "student" : guest ? "guest" : "teacher", token).connect();
}

if (path[1] === "join" || location.pathname === "/student/register") {
  window.addEventListener("hashchange", () => location.reload());
}

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
void start().catch(() => entrance("Не удалось открыть доску", "Обновите страницу и попробуйте ещё раз.", false, true));
