import { BoardCanvas, uid } from "./canvas.js";
import { exportNotesPdf } from "./pdf-notes.js";
import { loadPdfJs, openPdfDocument, renderPdfPage } from "./pdf-preview.js";
import { setupSchool } from "./school.js";
import { clearSelfStudy } from "./self-study.js";
import { BoardSocket } from "./socket.js";
import * as storage from "./storage.js";

const el = (id) => document.getElementById(id);
const show = (target, visible = true) => { el(target).hidden = !visible; };
const isPinnedImage = (value) => value?.type === "image" && value.pinned === true;
const feedback = (target, text) => {
  el(target).textContent = text;
  show(target, Boolean(text));
};
const MAX_BATCH_OBJECTS = 1000;
const MAX_PDF_IMPORT_PAGES = 20;
const MAX_PDF_PAGE_BYTES = 890_000;
const BOARD_CLIPBOARD_TYPE = "application/x-online-desk-selection";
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
  constructor(status, message, code = null) {
    super(message);
    this.status = status;
    this.code = code;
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
    throw new RequestError(response.status, error.error || "Сервер временно недоступен.", error.code || null);
  }
  return response.json();
}

function entrance(title, note, login = false, retry = false) {
  clearSelfStudy();
  show("dashboard", false);
  show("student-portal", false);
  show("workspace", false);
  show("entrance");
  el("entrance-title").textContent = title;
  el("entrance-note").textContent = note;
  show("login", login);
  show("student-login", false);
  show("student-register", false);
  show("student-recovery", false);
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

function createBoard(student = null) {
  let id;
  editTitle({
    title: "Новая доска",
    value: student?.name || "",
    action: async (title) => {
      if (!id) ({ id } = await api("/api/boards", { title }));
      if (student) await api("/api/boards/" + id + "/assignment", { student: student.id }, { "X-Desk-Client": getClientId() });
      location.assign("/board/" + id);
    },
  });
}

el("empty-create").onclick = el("new-board").onclick = () => createBoard();
el("logout").onclick = async () => {
  try {
    await api("/api/logout", {});
    localStorage.removeItem("desk-teacher-session");
    clearSelfStudy();
    await start();
  } catch (error) {
    feedback("teacher-error", error.status ? error.message : "Нет связи с сервером.");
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
    const { items: boards, more } = await school.cabinet(true, "boards", school.filterValues());
    school.showTeacher("boards");
    school.listFilters("board-filters", "boards", [["q", "Название доски"], ["person", "Ученик"]], more);
    feedback("library-error", "");
    show("empty", !boards.length);
    el("empty").querySelector("h2").textContent = location.search.includes("q=") || location.search.includes("person=")
      ? "Доски по этим условиям не найдены" : "Пока нет досок";
    const format = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });
    el("board-list").replaceChildren(...boards.map((board) => {
      const wrap = document.createElement("div");
      wrap.className = "board-card-wrap";
      const link = document.createElement("a");
      link.className = "board-card";
      link.href = "/board/" + board.id;
      const info = document.createElement("span");
      info.className = "card-info";
      const title = document.createElement("strong");
      title.textContent = board.title;
      const updated = document.createElement("time");
      updated.dateTime = new Date(board.updated).toISOString();
      updated.textContent = format.format(board.updated);
      const owner = document.createElement("small");
      owner.textContent = board.student_name || "Без ученика";
      info.append(title, owner, updated);
      link.append(info);
      const del = document.createElement("button");
      del.type = "button";
      del.className = "board-delete";
      del.title = "Удалить доску";
      del.setAttribute("aria-label", `Удалить доску ${board.title}`);
      del.textContent = "Удалить";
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
      const actions = document.createElement("div");
      actions.className = "cabinet-row-actions";
      actions.append(notes, del);
      wrap.append(link, actions);
      return wrap;
    }));
  } catch (error) {
    if (error.status === 401) {
      localStorage.removeItem("desk-teacher-session");
      entrance("Кабинет преподавателя", "Войдите, чтобы открыть свои доски.", true);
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

function parsePdfPageRange(text, totalPages, maxPages = MAX_PDF_IMPORT_PAGES) {
  const trimmed = String(text || "").trim();
  if (!trimmed) return { error: "Укажите номера страниц, например: 1, 3-5." };
  const pages = new Set();
  for (const raw of trimmed.split(",")) {
    const token = raw.trim();
    if (!token) return { error: "Некорректный диапазон страниц. Используйте формат вроде 1, 3-5." };
    let match = /^(\d+)$/.exec(token);
    if (match) {
      const n = Number(match[1]);
      if (n < 1 || n > totalPages) return { error: `Страница ${n} вне диапазона 1–${totalPages}.` };
      pages.add(n);
      if (pages.size > maxPages) return { error: `За один раз можно импортировать не более ${maxPages} страниц.` };
      continue;
    }
    match = /^(\d+)\s*-\s*(\d+)$/.exec(token);
    if (!match) return { error: "Некорректный диапазон страниц. Используйте формат вроде 1, 3-5." };
    const start = Number(match[1]);
    const end = Number(match[2]);
    if (start < 1 || end > totalPages || start > end) {
      return { error: `Диапазон ${start}-${end} вне допустимых границ 1–${totalPages}.` };
    }
    for (let n = start; n <= end; n++) {
      pages.add(n);
      if (pages.size > maxPages) return { error: `За один раз можно импортировать не более ${maxPages} страниц.` };
    }
  }
  return { pages: [...pages].sort((a, b) => a - b) };
}

function formatPdfPageRange(pages) {
  if (!pages.length) return "";
  const sorted = [...new Set(pages)].sort((a, b) => a - b);
  const ranges = [];
  let start = sorted[0];
  let end = sorted[0];
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i] === end + 1) {
      end = sorted[i];
    } else {
      ranges.push(start === end ? String(start) : `${start}-${end}`);
      start = end = sorted[i];
    }
  }
  ranges.push(start === end ? String(start) : `${start}-${end}`);
  return ranges.join(", ");
}

function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(new Error("Не удалось прочитать изображение."));
    reader.readAsDataURL(blob);
  });
}

async function compressCanvasImage(sourceCanvas, maxBytes = MAX_PDF_PAGE_BYTES) {
  const encode = async (canvas, quality) => {
    let blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/webp", quality));
    if (!blob || blob.type !== "image/webp") {
      blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
    }
    return blob;
  };
  let work = sourceCanvas;
  let owned = false;
  let scale = 1;
  let quality = 0.86;
  try {
    for (let attempt = 0; attempt < 6; attempt++) {
      if (scale < 1) {
        const next = document.createElement("canvas");
        next.width = Math.max(1, Math.round(sourceCanvas.width * scale));
        next.height = Math.max(1, Math.round(sourceCanvas.height * scale));
        const ctx = next.getContext("2d");
        ctx.fillStyle = "#ffffff";
        ctx.fillRect(0, 0, next.width, next.height);
        ctx.drawImage(sourceCanvas, 0, 0, next.width, next.height);
        if (owned) work.width = work.height = 0;
        work = next;
        owned = true;
      }
      const blob = await encode(work, quality);
      if (blob && blob.size > 0 && blob.size <= maxBytes) {
        const src = await blobToDataUrl(blob);
        if (src.length <= 1_200_000) {
          return { src, w: sourceCanvas.width, h: sourceCanvas.height };
        }
      }
      if (attempt < 2) {
        quality = Math.max(0.54, quality - 0.14);
      } else {
        scale *= 0.78;
        quality = Math.max(0.5, quality - 0.06);
      }
    }
    throw new Error("Страница PDF превышает допустимый размер.");
  } finally {
    if (owned) work.width = work.height = 0;
  }
}

class Workspace {
  constructor(id, mode, token) {
    Object.assign(this, {
      id, guest: mode === "guest", student: mode === "student", teacher: mode === "teacher", token, endpoint: "/api/boards/" + id, cursor: null,
      resume: null, resumeBoard: null, resumeIdentity: null, hasServerBase: false,
      base: new Map(), observed: new Map(), queue: [], previews: [], cursors: [], lasers: [],
      connected: false, saving: false, stopped: false, shown: false,
      localWrites: 0, previewWait: 0, presenceWait: 0, cameraSaveTimer: 0,
      lastFollowId: null, cameraInitialized: false, inlineEdit: null,
      committedUndo: [], committedRedo: [], serverGrid: null, confirmed: [],
      accessScope: "board", accessMode: "edit", readOnly: false, scopeReady: false, appliedAccessMode: null,
    });
    this.client = getClientId();
    this.writeChain = Promise.resolve();
    this.cacheChain = Promise.resolve();
  }

  async initScope() {
    if (this.scopeReady) return;
    this.scopeReady = true;
    if (this.student) {
      const knownStudent = localStorage.getItem("desk-student");
      if (knownStudent) await this.setStudentScope(knownStudent);
    } else {
      this.scope = this.guest ? await tokenScope(this.token) : "teacher";
      const key = this.guest ? this.scope : localStorage.getItem("desk-teacher-session");
      this.cacheKey = key ? this.id + ":" + key : null;
      await this.loadQueue();
    }
  }

  async connect() {
    await this.initScope();
    if (this.stopped) return;
    this.socket = new BoardSocket(this.endpoint + "/ws", () => this.buildHello(), {
      state: (state, current) => this.receiveState(state, current),
      offline: () => void this.onDisconnect(),
      error: (error) => this.deny(error),
      resetPreview: (id) => {
        if (this.activePreview?.id === id) {
          this.sentPreview = null;
          this.preview(id, this.activePreview.item);
        }
      },
    });
    window.addEventListener("pagehide", () => {
      if (!this.stopped && this.shown && (this.cacheTimer || this.confirmed.length)) this.saveCache();
      this.socket.suspend();
      this.connected = false;
    });
    window.addEventListener("pageshow", ({ persisted }) => {
      if (persisted && !this.stopped) {
        void this.onDisconnect();
        this.socket.start();
      }
    });
    window.addEventListener("offline", () => this.socket.offline());
    window.addEventListener("online", () => this.socket.resume());
    this.socket.start();
  }

  identityKey() {
    const role = this.guest ? "guest" : this.student ? "student" : "teacher";
    return `${this.id}:${role}:${this.scope || ""}`;
  }

  buildHello() {
    const hello = {
      type: "hello",
      client: this.client,
      role: this.guest ? "guest" : this.student ? "student" : "teacher",
    };
    if (this.guest) hello.invite = this.token;
    if (this.hasServerBase && Number.isInteger(this.cursor) && this.cursor >= 0
        && typeof this.resume === "string" && this.resume
        && this.resumeBoard === this.id && this.resumeIdentity === this.identityKey()) {
      hello.cursor = this.cursor;
      hello.resume = this.resume;
    }
    return hello;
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

  headers() {
    const headers = { "X-Desk-Client": this.client };
    if (this.guest) headers.Authorization = "Bearer " + this.token;
    if (this.student) headers["X-Desk-Role"] = "student";
    return headers;
  }

  async request(action, payload) {
    try {
      return await api(this.endpoint + "/" + action, payload, this.headers());
    } catch (error) {
      const fatal = error.status === 401
        || ((this.guest || this.student) && (error.status === 403 || error.status === 404))
        || (action === "lessons" && error.status === 404);
      if (fatal) this.deny(error);
      throw error;
    }
  }

  async loadAsset(id) {
    const key = this.cacheKey + ":" + id;
    const cached = await storage.asset(key).catch(() => null);
    if (cached) return cached;
    const response = await fetch(this.endpoint + "/assets/" + id, { headers: this.headers() });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      const error = new RequestError(response.status, data?.error || "Изображение недоступно.", data?.code || null);
      if (response.status === 401 || response.status === 403) this.deny(error);
      throw error;
    }
    const blob = await response.blob();
    void storage.saveAsset(key, blob).catch(() => {});
    return blob;
  }

  async uploadImages(operation) {
    const upload = async (item) => {
      if (item.value?.type !== "image" || !item.value.src) return item;
      const { src, ...value } = item.value;
      const [metadata, base64] = src.split(",");
      const mime = metadata.slice(5, metadata.indexOf(";"));
      const blob = new Blob([Uint8Array.from(atob(base64), (char) => char.charCodeAt(0))], { type: mime });
      const response = await fetch(this.endpoint + "/assets", {
        method: "POST", headers: this.headers(), body: blob,
        signal: AbortSignal.timeout(8500),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new RequestError(response.status, data?.error || "Не удалось загрузить изображение.", data?.code || null);
      if (typeof data?.asset !== "string" || !/^[a-f0-9]{64}$/.test(data.asset)) {
        throw new RequestError(502, "Сервер вернул неверный ответ при загрузке изображения.");
      }
      await storage.saveAsset(this.cacheKey + ":" + data.asset, blob).catch(() => {});
      return { ...item, value: { ...value, asset: data.asset } };
    };
    if (operation.kind !== "batch") return upload(operation);
    const ops = [];
    for (const item of operation.ops) ops.push(await upload(item));
    return { ...operation, ops };
  }

  async receiveState(state, current) {
    if (this.stopped) return;
    if (state.schema !== 1 || (this.student && !UUID.test(state.student || ""))) {
      this.deny(new RequestError(422, "Обновите страницу для работы с этой версией доски."));
      return;
    }
    if (this.student && this.scope !== "student:" + state.student) {
      if (this.shown) {
        localStorage.setItem("desk-student", state.student);
        location.reload();
        return;
      }
      await this.setStudentScope(state.student);
      if (!current() || this.stopped) return;
    }
    if (this.teacher && !this.cacheKey) this.cacheKey = this.id + ":" + enableTeacherCache();
    const reconnecting = !this.connected;
    const opening = !this.shown;
    this.connected = true;
    const titleChanged = state.title !== this.title;
    const changed = this.accept(state, true);
    this.ready();
    this.applyAccessMode();
    if (reconnecting) this.canvas.retryImages();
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
    this.render(changed);
    if (opening) this.saveCache();
    else if (changed || titleChanged || reconnecting) this.scheduleCache();
    if (reconnecting && this.activePreview) this.sendPreview();
    void this.flush();
  }

  async onDisconnect() {
    if (this.stopped) return;
    this.connected = false;
    this.sentPreview = null;
    this.pendingPresence = null;
    this.previews = [];
    this.cursors = [];
    this.lasers = [];
    if (this.shown && (this.cacheTimer || this.confirmed.length) && !this.canvas.drag) this.saveCache();
    if (!this.shown && this.cacheKey) {
      const saved = await storage.snapshot(this.cacheKey).catch(() => null);
      if (this.connected || this.stopped) return;
      if (saved && !this.shown) {
        this.accept(saved, false);
        this.ready();
        this.applyAccessMode();
        this.applyInitialView(null);
      }
    }
    this.render();
    if (!this.shown) entrance("Нет связи с сервером", "Доска откроется, когда связь восстановится.", false, true);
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
        this.socket.send("presence", { save_view: this.canvas.getViewBox() });
      }
    }, 1500);
  }

  deny(error) {
    if (![401, 403, 404, 422].includes(error.status)) return false;
    if (this.stopped) return true;
    this.stopped = true;
    this.connected = false;
    this.hasServerBase = false;
    this.cursor = null;
    this.resume = null;
    this.resumeBoard = null;
    this.resumeIdentity = null;
    clearTimeout(this.cacheTimer);
    clearTimeout(this.previewWait);
    clearTimeout(this.presenceWait);
    clearTimeout(this.cameraSaveTimer);
    this.cacheTimer = null;
    this.previewWait = this.presenceWait = this.cameraSaveTimer = 0;
    this.queue = [];
    this.confirmed = [];
    this.socket?.suspend();
    this.closeInlineText();
    this.cancelPaste();
    this.canvas?.abort();
    const scopeDenied = error.status === 403 && error.code === "scope_denied";
    const key = this.cacheKey;
    const queueKey = this.scope ? this.id + ":" + this.scope : null;
    const guestHash = this.guest && error.code === "link_revoked" ? this.scope : null;
    if (!scopeDenied && (key || queueKey || guestHash)) {
      const cleanup = () => storage.forgetBoardData(key, queueKey, guestHash);
      void cleanup().catch(() => {});
      this.cacheChain = Promise.allSettled([this.cacheChain, this.writeChain])
        .then(cleanup)
        .catch(() => {});
    }
    if (error.status === 401 && this.student) {
      school.requireStudent();
    } else if (error.status === 401 && this.teacher) {
      localStorage.removeItem("desk-teacher-session");
      void api("/api/student").then(
        () => location.replace("/student/board/" + this.id + location.search),
        () => entrance("Доска для уроков", "Войдите, чтобы открыть доску.", true),
      );
    } else {
      entrance(this.guest || this.student ? "Доска недоступна" : "Не удалось открыть доску", error.message);
      if (this.student) {
        el("login-switch").textContent = "Кабинет ученика";
        show("login-switch");
      }
    }
    this.resetPdfImport?.();
    for (const id of ["editor", "invite", "export-dialog", "pdf-import-dialog", "notes-dialog", "assignment-dialog", "homework-photo-dialog", "homework-pdf-dialog", "homework-files-dialog", "homework-dialog", "profile-dialog", "lessons-dialog"]) {
      if (el(id).open) el(id).close();
    }
    return true;
  }

  accept(state, fromServer = false) {
    let changed = Boolean(state.objects);
    if (state.objects) {
      this.base = new Map(state.objects.map((item) => [item.id, item]));
      this.observed.clear();
      if (fromServer) this.hasServerBase = true;
    } else if (Array.isArray(state.events)) {
      for (const event of state.events) {
        const applied = this.apply(event);
        // The ack will reconcile the operation with the optimistic queue.
        if (applied && event.id !== this.queue[0]?.op.id) changed = true;
      }
    }
    if (fromServer) {
      if (Number.isInteger(state.cursor) && state.cursor >= 0) this.cursor = state.cursor;
      if (this.hasServerBase && Number.isInteger(state.cursor) && state.cursor >= 0
          && typeof state.resume === "string" && state.resume) {
        this.resume = state.resume;
        this.resumeBoard = this.id;
        this.resumeIdentity = this.identityKey();
      } else {
        this.resume = null;
        this.resumeBoard = null;
        this.resumeIdentity = null;
      }
    }
    this.participants = state.participants;
    this.title = state.title;
    this.root = state.root || this.root || this.id;
    this.invite = state.invite || this.invite;
    if (this.guest) {
      if (state.scope) this.accessScope = state.scope;
      if (state.mode) this.accessMode = state.mode;
      this.readOnly = this.accessMode === "view";
      if (this.readOnly) this.queue = [];
    }
    this.previews = state.previews || [];
    this.cursors = state.cursors || [];
    this.lasers = state.lasers || [];
    return changed;
  }

  apply({ seq, change, changes }) {
    const list = changes || (change ? [change] : []);
    let changed = false;
    for (const item of list) {
      if (!item || seq <= (this.observed.get(item.id) || 0)) continue;
      changed = true;
      this.observed.set(item.id, seq);
      if (item.value === null) this.base.delete(item.id);
      else this.base.set(item.id, item);
    }
    return changed;
  }

  scheduleCache() {
    if (!this.cacheKey || this.localUnavailable || this.stopped) return;
    clearTimeout(this.cacheTimer);
    this.cacheTimer = setTimeout(() => {
      this.cacheTimer = null;
      if (this.stopped || this.localUnavailable) return;
      if (this.canvas?.drag?.kind === "stroke" || this.localWrites) {
        this.scheduleCache();
        return;
      }
      this.saveCache();
    }, 1500);
  }

  saveCache() {
    clearTimeout(this.cacheTimer);
    this.cacheTimer = null;
    if (!this.cacheKey || this.localUnavailable || this.stopped) return;
    const key = this.cacheKey;
    const snapshot = {
      title: this.title,
      objects: [...this.base.values()],
      ...(this.guest ? { scope: this.accessScope, mode: this.accessMode } : {}),
    };
    const confirmed = this.confirmed.splice(0);
    this.cacheChain = this.cacheChain.then(() => {
      if (this.stopped) return;
      return storage.saveSnapshot(key, snapshot, confirmed);
    }).catch(() => {
      if (this.stopped) return;
      this.confirmed.unshift(...confirmed);
      this.localUnavailable = true;
      notice("Браузер не смог сохранить копию доски на устройстве.");
      this.render(false);
    });
  }

  ready() {
    if (this.shown) return;
    this.shown = true;
    show("entrance", false);
    show("workspace");
    show("back", !this.guest);
    const role = this.student ? "student" : "teacher";
    const previous = sessionStorage.getItem("desk-cabinet-" + role);
    el("back").href = previous && /^\/(?:student|teacher|students)(?:\?|$)/.test(previous)
      ? previous : (this.student ? "/student?section=lessons" : "/teacher?section=boards");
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
      place: (point) => this.placeCopy(point),
      eraseMany: (ids) => this.eraseIds(ids),
      text: (point, item) => this.openInlineText(point, item),
      selected: (items) => {
        el("erase").disabled = !items.some(({ value }) => !isPinnedImage(value));
        el("copy-selection").disabled = !items.some(({ value }) => value.type !== "image");
        el("edit-selected").disabled = !(items.length === 1 && items[0].value.type === "text");
        const pinButton = el("pin-image");
        const singleImage = items.length === 1 && items[0].value.type === "image" ? items[0] : null;
        const pinned = Boolean(singleImage && isPinnedImage(singleImage.value));
        pinButton.hidden = !singleImage;
        pinButton.disabled = !singleImage;
        pinButton.setAttribute("aria-pressed", String(pinned));
        pinButton.querySelector(".pin-label").textContent = pinned ? "Открепить" : "Закрепить";
        pinButton.title = pinned ? "Открепить изображение, чтобы перемещать или удалять" : "Закрепить изображение на фоне";
        this.updateExportScope?.(false);
      },
      zoomed: (scale) => { el("zoom-reset").textContent = Math.round(scale * 100) + "%"; },
      cameraMoved: () => this.scheduleCameraSave(),
      preview: (id, item) => this.preview(id, item),
      clearPreview: (id, cancel) => this.clearPreview(id, cancel),
      cursor: (point) => this.sendPresence({ cursor: point }),
      laser: (points) => this.sendPresence({ laser: points }),
      asset: (id) => this.loadAsset(id),
    });
    this.wire();
    this.applyAccessMode();
  }

  applyAccessMode() {
    if (!this.shown) return;
    const readOnly = this.readOnly;
    const modeKey = `${this.accessScope}:${readOnly ? "view" : "edit"}`;
    if (this.appliedAccessMode === modeKey) return;
    this.appliedAccessMode = modeKey;
    el("workspace").classList.toggle("read-only", readOnly);
    show("readonly-badge", readOnly);
    show("board-lessons", !(this.guest && this.accessScope === "lesson"));
    const gestures = el("navigation-gestures");
    gestures.hidden = readOnly;
    gestures.disabled = readOnly;
    for (const button of document.querySelectorAll("[data-tool][aria-pressed]")) {
      const allowed = !readOnly || button.dataset.tool === "hand" || button.dataset.tool === "laser";
      button.hidden = !allowed;
      button.disabled = !allowed;
    }
    el("add-image").hidden = readOnly;
    el("add-image").disabled = readOnly;
    el("import-pdf").hidden = readOnly;
    el("import-pdf").disabled = readOnly;
    for (const selector of [".shape-row", ".tool-options", ".tool-row.actions"]) {
      const section = document.querySelector("#tool-tray " + selector);
      if (!section) continue;
      section.hidden = readOnly;
      for (const control of section.querySelectorAll("button, input, select")) {
        if (readOnly) control.disabled = true;
      }
    }
    if (!readOnly) {
      for (const control of document.querySelectorAll(
        "#tool-tray .shape-row button, #tool-tray .tool-options button, #tool-tray .tool-options input, #tool-tray .tool-options select, #undo, #redo",
      )) {
        control.disabled = false;
      }
      this.canvas?.emitSelection();
      el("paste-selection").disabled = !this.boardClipboard;
    } else {
      this.closeInlineText();
      this.cancelPaste();
    }
    if (this.canvas) {
      this.canvas.setReadOnly(readOnly);
      const active = this.canvas.tool;
      for (const button of document.querySelectorAll("[data-tool][aria-pressed]")) {
        button.setAttribute("aria-pressed", String(button.dataset.tool === active));
      }
    }
  }

  renderParticipants() {
    const visible = this.connected && navigator.onLine && Number.isInteger(this.participants);
    show("participants", visible);
    if (!visible) return;
    const label = this.participants + " " + participantLabels[participantPlural.select(this.participants)];
    if (el("participants").textContent !== label) el("participants").textContent = label;
  }

  render(rebuild = true) {
    if (!this.shown || this.stopped) return;
    const objects = rebuild ? this.renderObjects() : this.canvas.objects;
    this.canvas.content(objects, this.previews, this.cursors, this.lasers);
    this.renderParticipants();
    if (el("board-title").textContent !== this.title) {
      el("board-title").textContent = this.title;
      document.title = this.title + " · Онлайн-доска";
    }
    const count = this.queue.length;
    const pending = count ? " · " + count : "";
    const online = this.connected && navigator.onLine;
    let state = "saved";
    let label = "Сохранено";
    if (this.saveError || (!online && count && this.localUnavailable)) {
      state = "error";
      label = "Ошибка сохранения";
    } else if (!online) {
      state = "offline";
      label = (count && !this.localWrites ? "Офлайн" : "Нет связи") + pending;
    } else if (count) {
      state = "working";
      label = "Сохранение…" + pending;
    }

    const status = el("status");
    const detail = this.saveError || (state === "offline" && this.localUnavailable
      ? "Нет связи · локальное сохранение недоступно" : label);
    if (status.title !== detail) status.title = detail;
    if (status.getAttribute("aria-label") !== detail) status.setAttribute("aria-label", detail);
    if (status.textContent !== label) {
      status.dataset.state = state;
      status.textContent = label;
    }
  }

  renderObjects() {
    const objects = new Map(this.base);
    let nextPosition = Number.MAX_SAFE_INTEGER - this.queue.length * MAX_BATCH_OBJECTS;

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
          if (rec.before) objects.set(rec.id, { ...rec.before, revision: op.id });
          else objects.delete(rec.id);
        }
        redoStack.push(entry);
      } else if (op.kind === "redo") {
        const entry = redoStack.pop();
        if (!entry) continue;
        for (const rec of entry.records) {
          if (rec.after) objects.set(rec.id, { ...rec.after, revision: op.id });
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

    const ordered = [...objects.values()];
    if (ordered.some((item, index) => index > 0 && item.position < ordered[index - 1].position)) {
      ordered.sort((a, b) => a.position - b.position);
    }
    const previous = this.canvas.objects;
    const entries = previous.values();
    let sceneChanged = previous.size !== ordered.length;
    for (const item of ordered) {
      const old = entries.next().value;
      if (old?.id !== item.id || old.revision !== item.revision ||
          (item.value.type === "image" && (old.value.asset !== item.value.asset
            || Boolean(old.value.pinned) !== Boolean(item.value.pinned)))) {
        sceneChanged = true;
      }
    }
    if (sceneChanged) return new Map(ordered.map((item) => [item.id, item]));
    for (const item of ordered) previous.set(item.id, item);
    return previous;
  }

  record(kind, fields = {}) {
    if (this.stopped || this.readOnly) return false;
    if (kind === "batch" && fields.ops.length > MAX_BATCH_OBJECTS) {
      notice("За один раз можно изменить до " + MAX_BATCH_OBJECTS + " объектов. Уменьшите выделение.");
      return false;
    }
    this.saveError = null;
    const item = { board: this.id + ":" + this.scope, actor: this.client, op: { id: uid(), kind, ...fields } };
    this.queue.push(item);
    this.localWrites++;
    if (this.cacheTimer) this.scheduleCache();
    const newStroke = kind === "put" && fields.expected === null && fields.value?.type === "stroke"
      && !this.canvas.objects.has(fields.object);
    if (newStroke) {
      this.canvas.addStroke({ id: fields.object, value: fields.value, revision: item.op.id,
        position: Number.MAX_SAFE_INTEGER });
    }
    this.render(!newStroke);
    const pendingWrite = storage.enqueue(item);
    pendingWrite.catch(() => {});
    this.writeChain = this.writeChain.then(async () => {
      try {
        item.index = await pendingWrite;
      } catch {
        item.index = null;
        this.localUnavailable = true;
        notice("Браузер не смог сохранить действие на устройстве.");
      } finally {
        this.localWrites--;
        this.render(false);
        void this.flush();
      }
    });
    return true;
  }

  async flush() {
    if (this.saving || this.stopped || !this.connected || this.readOnly) return;
    this.saving = true;
    let retry = false;
    try {
      while (this.queue.length && this.queue[0].index !== undefined && this.connected && !this.stopped) {
        const entry = this.queue[0];
        const { op, actor, index } = entry;
        const ws = this.socket.ws;
        const beforeSnap = new Map();
        if (op.kind === "put" || op.kind === "delete") {
          beforeSnap.set(op.object, this.base.get(op.object) || null);
        } else if (op.kind === "batch") {
          for (const sub of op.ops) beforeSnap.set(sub.object, this.base.get(sub.object) || null);
        }
        let result;
        try {
          result = await this.socket.request("operation", await this.uploadImages(op), actor);
        } catch (error) {
          if (this.deny(error)) return;
          if (error.status && error.status < 500) {
            this.saveError = error.message;
            notice(this.saveError);
            result = {};
          } else {
            if (ws && this.socket.ws === ws) {
              this.socket.drop(ws);
              this.connected = false;
            } else if (this.connected && this.socket.ws) {
              retry = true;
            }
            return;
          }
        }
        const changedList = result.changes || (result.change ? [result.change] : []);
        const stale = this.cursor !== null && result.seq !== undefined && result.seq <= this.cursor
          && changedList.some((after) => (this.observed.get(after.id) || 0) > result.seq
            || (after.value !== null && this.base.get(after.id)?.revision !== op.id));
        if (result.status === "applied" && !stale) {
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
        if (result.status === "conflict") {
          this.saveError = "Действие не применилось: объект уже изменился.";
          notice(this.saveError);
        }
        if (result.skipped) notice("Изменённый собеседником объект пропущен, отменено предыдущее действие.");
        if (result.status === "empty") notice(op.kind === "redo" ? "Нечего повторять." : "Нет действий для отмены.");
        const pos = this.queue.indexOf(entry);
        if (pos !== -1) {
          this.queue.splice(pos, 1);
          if (index !== null) this.confirmed.push(index);
        }
        this.scheduleCache();
        // Acknowledging a stroke already on the canvas does not need to rebuild the scene.
        const visible = this.canvas.objects.get(op.object);
        const strokeAcknowledged = result.status === "applied" && op.kind === "put" && op.expected === null
          && op.value.type === "stroke" && visible?.value === op.value
          && this.base.get(op.object)?.revision === op.id;
        if (strokeAcknowledged) {
          this.canvas.objects.set(op.object, this.base.get(op.object));
        }
        this.render(!strokeAcknowledged);
      }
    } finally {
      this.saving = false;
      this.render(false);
      if (retry && this.connected && !this.stopped) void this.flush();
    }
  }

  preview(id, item) {
    if (this.stopped || this.readOnly) return;
    this.activePreview = { id, item };
    if (this.connected && !this.previewWait) this.previewWait = setTimeout(() => this.sendPreview(), 16);
  }

  sendPreview() {
    clearTimeout(this.previewWait);
    this.previewWait = 0;
    const current = this.activePreview;
    if (!current || !this.connected || this.stopped || this.readOnly) return;
    const { id, item } = current;
    const points = item.type === "stroke" ? item.points : null;
    const sent = this.sentPreview;
    let payload = { id, item };
    if (points && sent?.id === id && sent.points === points) {
      if (points.length <= sent.count) return;
      payload = { id, offset: sent.count, points: points.slice(sent.count) };
    }
    if (this.socket.send("preview", payload)) this.sentPreview = { id, points, count: points?.length };
  }

  clearPreview(id, cancel) {
    clearTimeout(this.previewWait);
    this.previewWait = 0;
    if (!cancel && this.activePreview?.id === id) this.sendPreview();
    this.activePreview = this.sentPreview = null;
    if (cancel) this.socket.send("preview", { id, item: null });
  }

  sendPresence(patch) {
    if (!this.connected || this.stopped) return;
    this.pendingPresence = { ...(this.pendingPresence || {}), ...patch };
    if (!this.presenceWait) {
      this.presenceWait = setTimeout(() => {
        this.presenceWait = 0;
        const payload = this.pendingPresence;
        this.pendingPresence = null;
        if (payload && this.connected && !this.stopped) this.socket.send("presence", payload);
      }, 30);
    }
  }

  openInlineText(point, item) {
    if (this.stopped || this.readOnly) return;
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
    if (!this.inlineEdit || this.readOnly) return;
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
    if (this.readOnly) return;
    const items = ids
      .map((id) => this.canvas.objects.get(id))
      .filter((item) => item && !isPinnedImage(item.value));
    if (!items.length) return;
    if (items.length === 1) {
      this.record("delete", { object: items[0].id, expected: items[0].revision });
    } else {
      this.record("batch", {
        ops: items.map((item) => ({ kind: "delete", object: item.id, expected: item.revision })),
      });
    }
  }

  copySelection() {
    if (this.readOnly) return false;
    const values = [...this.canvas.objects.values()]
      .filter(item => this.canvas.selection.has(item.id) && item.value.type !== "image")
      .map(item => item.value);
    if (!values.length) return false;
    const origin = values.reduce(([left, top], value) => {
      const [x, y] = this.canvas.bounds(value);
      return [Math.min(left, x), Math.min(top, y)];
    }, [Infinity, Infinity]);
    this.boardClipboard = { marker: uid(), values, origin };
    el("paste-selection").disabled = false;
    notice("Выделение скопировано.");
    return true;
  }

  startPaste() {
    if (this.readOnly || !this.boardClipboard) return;
    this.pasting = true;
    el("paste-selection").setAttribute("aria-pressed", "true");
    notice("Нажмите на доску в месте вставки. Esc — отмена.");
  }

  cancelPaste() {
    this.pasting = false;
    el("paste-selection").setAttribute("aria-pressed", "false");
  }

  placeCopy(point) {
    if (this.readOnly || !this.pasting || this.stopped) return false;
    this.cancelPaste();
    const { values, origin } = this.boardClipboard;
    const ops = values.map(value => ({
      kind: "put", object: uid(), expected: null,
      value: this.canvas.translateObject(value, point[0] - origin[0], point[1] - origin[1]),
    }));
    if (this.record("batch", { ops })) this.canvas.select(ops.map(op => op.object));
    return true;
  }

  removeSelection() {
    this.eraseIds([...this.canvas.selection]);
  }

  togglePinSelectedImage() {
    if (this.canvas.selection.size !== 1) return;
    const [id] = this.canvas.selection;
    const item = this.canvas.objects.get(id);
    if (!item || item.value.type !== "image") return;
    const value = { ...item.value };
    if (isPinnedImage(value)) delete value.pinned;
    else value.pinned = true;
    this.record("put", { object: item.id, expected: item.revision, value });
  }

  recolorSelection(color) {
    if (this.readOnly) return;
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
    if (this.readOnly || !file || !file.type.startsWith("image/")) return;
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
    el("board-lessons").onclick = () => school.openLessons({
      request: (action, payload) => this.request(action, payload),
      teacher: this.teacher, href: (id) => lessonUrl(id, this.student, this.guest, this.token),
      active: this.id,
    }, notice);
    el("board-notes").onclick = () => school.editNotes({ id: this.id, title: this.title }, notice);
    el("board-assignment").onclick = () => school.assign(this.id, notice, (result) => {
      if (result?.invite) this.invite = result.invite;
      if (result?.revokedGuestLinks) notice("Гостевые ссылки отключены.");
    });
    el("board-homework").onclick = () => school.openHomework(this.id, this.student, notice);
    const tools = [...document.querySelectorAll("[data-tool][aria-pressed]")];
    const colors = [...document.querySelectorAll("[data-color]")];
    const setTool = (tool) => {
      if (this.readOnly && tool !== "hand" && tool !== "laser") return;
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

    const gestures = el("navigation-gestures");
    this.canvas.setNavigationGestures(localStorage.getItem("desk-navigation-gestures") === "1");
    gestures.setAttribute("aria-pressed", String(this.canvas.navigationGestures));
    gestures.onclick = () => {
      if (this.readOnly) return;
      const enabled = !this.canvas.navigationGestures;
      this.canvas.setNavigationGestures(enabled);
      gestures.setAttribute("aria-pressed", String(enabled));
      localStorage.setItem("desk-navigation-gestures", enabled ? "1" : "0");
      notice(enabled ? "Мышь и палец двигают холст и изображения." : "Мышью снова можно рисовать.");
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
    el("add-image").onclick = () => { if (!this.readOnly) el("image-file").click(); };
    el("image-file").onchange = (event) => {
      const file = event.target.files?.[0];
      event.target.value = "";
      if (file && !this.readOnly) void this.insertImageFile(file);
    };
    this.onCopy = (event) => {
      if (this.stopped || this.readOnly || document.querySelector("dialog[open]") || this.inlineEdit
          || event.target.closest("input, textarea, [contenteditable]") || getSelection()?.toString()) return;
      if (!this.copySelection()) return;
      event.preventDefault();
      event.clipboardData?.setData(BOARD_CLIPBOARD_TYPE, this.boardClipboard.marker);
    };
    this.onPaste = (event) => {
      if (this.stopped || this.readOnly || document.querySelector("dialog[open]") || this.inlineEdit
          || event.target.closest("input, textarea, [contenteditable]")) return;
      const data = event.clipboardData;
      const image = [...(data?.items || [])].find(item => item.type.startsWith("image/"));
      if (image) {
        event.preventDefault();
        this.cancelPaste();
        void this.insertImageFile(image.getAsFile());
      } else if (this.boardClipboard && (data?.getData(BOARD_CLIPBOARD_TYPE) === this.boardClipboard.marker
                 || !data?.types.length)) {
        event.preventDefault();
        this.startPaste();
      }
    };
    const stage = el("stage");
    stage.addEventListener("dragover", (event) => { event.preventDefault(); });
    stage.addEventListener("drop", (event) => {
      event.preventDefault();
      if (this.readOnly) return;
      const files = [...(event.dataTransfer?.files || [])];
      const image = files.find((f) => f.type.startsWith("image/"));
      if (image) {
        void this.insertImageFile(image);
        return;
      }
      const pdf = files.find((f) => f.type === "application/pdf" || f.name?.toLowerCase().endsWith(".pdf"));
      if (pdf) this.openPdfImport?.(pdf);
    });

    // Follow-me button (teacher)
    el("follow-me").onclick = async () => {
      if (!this.connected) return notice("Нет связи с сервером.");
      try {
        await this.socket.request("presence", { follow: { id: uid(), ...this.canvas.getViewBox() } });
        notice("Экран синхронизирован с учеником.");
      } catch {
        notice("Не удалось отправить позицию экрана.");
      }
    };

    this.wirePdfImport();
    this.wireExport();

    el("zoom-in").onclick = () => this.canvas.zoom(Math.SQRT2);
    el("zoom-out").onclick = () => this.canvas.zoom(1 / Math.SQRT2);
    el("zoom-reset").onclick = () => this.canvas.zoom(1 / this.canvas.camera.scale);
    el("fit").onclick = () => this.canvas.fit();
    el("copy-selection").onclick = () => this.copySelection();
    el("paste-selection").onclick = () => this.pasting ? this.cancelPaste() : this.startPaste();
    el("erase").onclick = () => this.removeSelection();
    el("pin-image").onclick = () => this.togglePinSelectedImage();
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
      } else if (!this.readOnly && (event.ctrlKey || event.metaKey) && event.code === "KeyZ") {
        event.preventDefault();
        if (!event.repeat) this.record(event.shiftKey ? "redo" : "undo");
      } else if (!this.readOnly && (event.ctrlKey || event.metaKey) && event.code === "KeyY") {
        event.preventDefault();
        if (!event.repeat) this.record("redo");
      } else if (!event.ctrlKey && !event.metaKey && !event.altKey) {
        const shortcuts = this.readOnly
          ? { KeyH: "hand", KeyL: "laser" }
          : {
            KeyP: "pen", KeyM: "highlighter", KeyE: "eraser", KeyT: "text",
            KeyV: "select", KeyH: "hand", KeyL: "laser",
          };
        if (shortcuts[event.code]) setTool(shortcuts[event.code]);
        if (!this.readOnly && (event.key === "Delete" || event.key === "Backspace")) this.removeSelection();
        if (event.key === "Escape") {
          this.cancelPaste();
          this.closeInlineText();
          this.canvas.abort();
          this.canvas.select([]);
        }
      }
    };
    this.clearSpace = () => { this.canvas.space = false; };
    this.beforeUnload = (event) => {
      if (this.localWrites) {
        event.preventDefault();
        event.returnValue = "";
      }
    };
    window.addEventListener("keydown", this.keys);
    window.addEventListener("keyup", this.clearSpace);
    window.addEventListener("blur", this.clearSpace);
    window.addEventListener("copy", this.onCopy);
    window.addEventListener("paste", this.onPaste);
    window.addEventListener("beforeunload", this.beforeUnload);
  }

  wirePdfImport() {
    const dialog = el("pdf-import-dialog");
    const fileInput = el("pdf-import-file");
    const pagesInput = el("pdf-import-pages");
    const picker = el("pdf-import-picker");
    const pinInput = el("pdf-import-pin");
    const submitBtn = el("pdf-import-submit");
    let pdfjs = null;
    let activeTask = null;
    let activePdf = null;
    let loadController = null;
    let importController = null;
    let importing = false;

    const setBusy = (busy) => {
      importing = busy;
      fileInput.disabled = busy;
      pagesInput.disabled = busy;
      pinInput.disabled = busy;
      submitBtn.disabled = busy || !activePdf;
      for (const box of picker.querySelectorAll("input")) box.disabled = busy;
    };

    const releasePdf = () => {
      loadController?.abort();
      importController?.abort();
      loadController = null;
      importController = null;
      const task = activeTask;
      activeTask = null;
      activePdf = null;
      if (task) void task.destroy().catch(() => {});
    };
    this.resetPdfImport = releasePdf;

    const syncPickerFromInput = () => {
      if (!activePdf || picker.hidden) return;
      const parsed = parsePdfPageRange(pagesInput.value, activePdf.numPages);
      const selected = new Set(parsed.pages || []);
      for (const box of picker.querySelectorAll("input")) {
        box.checked = selected.has(Number(box.value));
      }
    };

    const renderPicker = (numPages) => {
      picker.replaceChildren();
      if (numPages > 30) {
        picker.hidden = true;
        return;
      }
      for (let n = 1; n <= numPages; n++) {
        const label = document.createElement("label");
        label.className = "pdf-page-chip";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.value = String(n);
        box.onchange = () => {
          const checked = [...picker.querySelectorAll("input:checked")].map((input) => Number(input.value));
          if (checked.length > MAX_PDF_IMPORT_PAGES) {
            box.checked = false;
            feedback("pdf-import-error", `За один раз можно импортировать не более ${MAX_PDF_IMPORT_PAGES} страниц.`);
            return;
          }
          feedback("pdf-import-error", "");
          pagesInput.value = formatPdfPageRange(checked);
        };
        const span = document.createElement("span");
        span.textContent = String(n);
        label.append(box, span);
        picker.append(label);
      }
      picker.hidden = false;
    };

    const loadSelectedFile = async (file) => {
      releasePdf();
      show("pdf-import-options", false);
      picker.hidden = true;
      picker.replaceChildren();
      feedback("pdf-import-meta", "");
      feedback("pdf-import-error", "");
      submitBtn.disabled = true;
      if (!file) {
        feedback("pdf-import-status", "");
        return;
      }
      const controller = loadController = new AbortController();
      feedback("pdf-import-status", "Чтение PDF…");
      try {
        const data = new Uint8Array(await file.arrayBuffer());
        if (controller.signal.aborted) return;
        pdfjs ||= await loadPdfJs();
        if (controller.signal.aborted) return;
        const task = activeTask = openPdfDocument(pdfjs, { data });
        const pdf = await task.promise;
        if (controller.signal.aborted || !dialog.open) return;
        activePdf = pdf;
        feedback("pdf-import-meta", `${file.name} · страниц: ${pdf.numPages}`);
        pagesInput.value = pdf.numPages === 1 ? "1" : `1-${Math.min(pdf.numPages, MAX_PDF_IMPORT_PAGES)}`;
        renderPicker(pdf.numPages);
        syncPickerFromInput();
        show("pdf-import-options", true);
        feedback("pdf-import-status", "");
        submitBtn.disabled = false;
      } catch {
        if (controller.signal.aborted) return;
        releasePdf();
        feedback("pdf-import-status", "");
        feedback("pdf-import-error", "Не удалось открыть PDF-файл.");
      }
    };

    const openDialog = (file = null) => {
      if (dialog.open) return;
      releasePdf();
      fileInput.value = "";
      pagesInput.value = "";
      pinInput.checked = false;
      show("pdf-import-options", false);
      picker.hidden = true;
      picker.replaceChildren();
      feedback("pdf-import-meta", "");
      feedback("pdf-import-status", "");
      feedback("pdf-import-error", "");
      setBusy(false);
      dialog.showModal();
      if (file) void loadSelectedFile(file);
    };
    this.openPdfImport = (file) => {
      if (this.readOnly) return;
      openDialog(file);
    };

    el("import-pdf").onclick = () => this.openPdfImport();
    const cancelImport = () => {
      releasePdf();
      dialog.close();
    };
    el("pdf-import-cancel").onclick = cancelImport;
    dialog.oncancel = (event) => {
      event.preventDefault();
      cancelImport();
    };
    dialog.addEventListener("close", () => {
      if (dialog.open) return;
      releasePdf();
      fileInput.value = "";
      feedback("pdf-import-status", "");
      setBusy(false);
    });
    fileInput.onchange = (event) => {
      const file = event.target.files?.[0] || null;
      void loadSelectedFile(file);
    };
    pagesInput.oninput = () => {
      feedback("pdf-import-error", "");
      syncPickerFromInput();
    };
    el("pdf-import-form").onsubmit = async (event) => {
      event.preventDefault();
      if (importing) return;
      if (!activePdf) {
        feedback("pdf-import-error", "Выберите PDF-файл.");
        return;
      }
      const parsed = parsePdfPageRange(pagesInput.value, activePdf.numPages);
      if (parsed.error) {
        feedback("pdf-import-error", parsed.error);
        pagesInput.focus();
        return;
      }
      const controller = importController = new AbortController();
      const pdf = activePdf;
      const cancelled = () => controller.signal.aborted || this.stopped || !dialog.open;
      const offscreen = document.createElement("canvas");
      const rendered = [];
      feedback("pdf-import-error", "");
      setBusy(true);
      try {
        for (let index = 0; index < parsed.pages.length; index++) {
          if (cancelled()) return;
          const pageNum = parsed.pages[index];
          feedback("pdf-import-status", `Подготовка страницы ${index + 1} из ${parsed.pages.length}…`);
          const page = await pdf.getPage(pageNum);
          if (cancelled()) {
            page.cleanup();
            return;
          }
          await renderPdfPage(pdfjs, page, offscreen, { maxSide: 2400, signal: controller.signal });
          if (cancelled()) return;
          const compressed = await compressCanvasImage(offscreen);
          if (cancelled()) return;
          rendered.push(compressed);
        }
        const view = this.canvas.getViewBox();
        const viewW = Math.max(240, view.right - view.left);
        const viewH = Math.max(180, view.bottom - view.top);
        const maxW = viewW * 0.65;
        const maxH = viewH * 0.82;
        const gap = Math.max(24, Math.round(Math.min(48, viewH * 0.05)));
        const centerX = (view.left + view.right) / 2;
        const placed = rendered.map(({ src, w, h }) => {
          const k = Math.min(1, maxW / w, maxH / h);
          return { src, fw: Math.max(1, Math.round(w * k)), fh: Math.max(1, Math.round(h * k)) };
        });
        let y = Math.round(view.top + Math.max(24, (viewH - placed[0].fh) / 2));
        const pinned = pinInput.checked;
        const ops = placed.map(({ src, fw, fh }) => {
          const x = Math.round(centerX - fw / 2);
          const value = { type: "image", x, y, w: fw, h: fh, src };
          if (pinned) value.pinned = true;
          y += fh + gap;
          return { kind: "put", object: uid(), expected: null, value };
        });
        if (this.record("batch", { ops })) {
          dialog.close();
          notice(`Импортировано страниц: ${ops.length}.`);
        }
      } catch (error) {
        if (!cancelled()) {
          feedback("pdf-import-error", error?.message || "Не удалось импортировать страницы PDF.");
        }
      } finally {
        offscreen.width = offscreen.height = 0;
        if (importController === controller) {
          importController = null;
          feedback("pdf-import-status", "");
          setBusy(false);
        }
      }
    };
  }

  wireExport() {
    const dialog = el("export-dialog");
    const allRadio = el("export-scope-all");
    const selRadio = el("export-scope-selection");
    let exportBusy = false;

    const downloadBlob = (blob, filename) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 4000);
    };

    const baseName = () => (this.title || "board").replace(/[\\/:*?"<>|]+/g, "_");

    this.updateExportScope = (reset = false) => {
      const hasSelection = this.canvas.hasSelection();
      selRadio.disabled = exportBusy || !hasSelection;
      if (reset) allRadio.checked = true;
    };

    const setBusy = (busy, message = "") => {
      exportBusy = busy;
      for (const id of ["export-png", "export-pdf", "export-notes-pdf", "export-scope-all"]) {
        el(id).disabled = busy;
      }
      selRadio.disabled = busy || !this.canvas.hasSelection();
      feedback("export-status", message);
    };

    const resolveScope = () => {
      const scope = selRadio.checked ? "selection" : "all";
      if (scope === "selection" && !this.canvas.hasSelection()) {
        feedback("export-error", "Выделенные объекты больше не доступны на доске.");
        return null;
      }
      feedback("export-error", "");
      return scope;
    };

    allRadio.onchange = selRadio.onchange = () => feedback("export-error", "");
    el("export-btn").onclick = () => {
      feedback("export-error", "");
      feedback("export-status", "");
      this.updateExportScope(true);
      dialog.showModal();
    };
    el("export-close").onclick = () => dialog.close();
    el("export-png").onclick = async () => {
      const scope = resolveScope();
      if (!scope) return;
      setBusy(true, "Подготовка PNG…");
      try {
        const blob = await this.canvas.exportPng({ scope });
        if (!blob) {
          feedback("export-error", "Выделенные объекты больше не доступны на доске.");
          return;
        }
        downloadBlob(blob, baseName() + ".png");
        dialog.close();
      } catch (error) {
        feedback("export-error", error?.message || "Не удалось сохранить PNG.");
      } finally {
        setBusy(false);
      }
    };
    el("export-pdf").onclick = async () => {
      const scope = resolveScope();
      if (!scope) return;
      setBusy(true, "Подготовка к печати…");
      try {
        const blob = await this.canvas.exportPng({ scope });
        if (!blob) {
          feedback("export-error", "Выделенные объекты больше не доступны на доске.");
          return;
        }
        const url = URL.createObjectURL(blob);
        const img = el("print-sheet");
        try {
          await new Promise((resolve, reject) => {
            img.onload = resolve;
            img.onerror = () => reject(new Error("Не удалось подготовить страницу для печати."));
            img.src = url;
          });
        } catch (error) {
          URL.revokeObjectURL(url);
          throw error;
        }
        dialog.close();
        window.print();
        setTimeout(() => URL.revokeObjectURL(url), 4000);
      } catch (error) {
        feedback("export-error", error?.message || "Не удалось подготовить печать.");
      } finally {
        setBusy(false);
      }
    };
    el("export-notes-pdf").onclick = async () => {
      const scope = resolveScope();
      if (!scope) return;
      setBusy(true, "Создание многостраничного PDF…");
      try {
        const result = await exportNotesPdf(this.canvas, {
          scope,
          onProgress: (page, total) => feedback("export-status", `Подготовка страницы ${page} из ${total}…`),
        });
        if (!result?.blob) {
          feedback("export-error", "Выделенные объекты больше не доступны на доске.");
          return;
        }
        downloadBlob(result.blob, baseName() + ".pdf");
        dialog.close();
      } catch (error) {
        feedback("export-error", error?.message || "Не удалось создать PDF.");
      } finally {
        setBusy(false);
      }
    };
  }

  wireInvite() {
    let lessonMap = new Map();
    let inviteRequest = 0;

    const refreshLink = () => {
      el("invite-link").value = location.origin + "/join/" + (this.root || this.id) + "#" + this.invite;
    };

    const linkUrl = (link) => (link.scope === "lesson" && link.lesson
      ? location.origin + "/join/" + link.lesson + "?lesson=1#" + link.token
      : location.origin + "/join/" + (this.root || this.id) + "#" + link.token);

    const formatLesson = (lesson) => {
      if (!lesson) return "Выбранное занятие";
      const day = lesson.day ? new Date(lesson.day + "T12:00").toLocaleDateString("ru") : "";
      return day ? `${lesson.title} · ${day}` : lesson.title;
    };

    const syncLessonField = () => {
      const lessonScope = el("invite-scope").value === "lesson";
      const hasLessons = el("invite-lesson").options.length > 0;
      show("invite-lesson-wrap", lessonScope);
      show("invite-lesson-empty", lessonScope && !hasLessons);
      el("invite-lesson").hidden = !hasLessons;
      el("invite-lesson").disabled = !hasLessons;
      el("invite-create").disabled = lessonScope && !hasLessons;
    };

    const copyText = async (url, input) => {
      try {
        await navigator.clipboard.writeText(url);
        feedback("invite-feedback", "Ссылка скопирована.");
      } catch {
        input.select();
        feedback("invite-feedback", "Ссылка выделена. Скопируйте её вручную.");
      }
    };

    const renderExtraLinks = (links) => {
      const primary = links.find((item) => item.id === "default");
      if (primary) {
        this.invite = primary.token;
        refreshLink();
      }
      const extras = links.filter((item) => item.id !== "default");
      if (!extras.length) {
        const empty = document.createElement("p");
        empty.textContent = "Дополнительных ссылок пока нет.";
        el("invite-links-list").replaceChildren(empty);
        return;
      }
      el("invite-links-list").replaceChildren(...extras.map((link) => {
        const card = document.createElement("article");
        card.className = "invite-link-card";
        card.dataset.linkId = link.id;
        card.dataset.linkScope = link.scope;
        card.dataset.linkMode = link.mode;
        const meta = document.createElement("div");
        meta.className = "invite-link-meta";
        const scopeBadge = document.createElement("span");
        scopeBadge.className = "invite-badge";
        scopeBadge.textContent = link.scope === "lesson"
          ? "Занятие: " + formatLesson(lessonMap.get(link.lesson))
          : "Вся доска";
        const modeBadge = document.createElement("span");
        modeBadge.className = "invite-badge";
        modeBadge.dataset.mode = link.mode;
        modeBadge.textContent = link.mode === "view" ? "Только просмотр" : "Редактирование";
        meta.append(scopeBadge, modeBadge);

        const urlInput = document.createElement("input");
        urlInput.type = "url";
        urlInput.readOnly = true;
        urlInput.value = linkUrl(link);
        urlInput.setAttribute("aria-label", "Дополнительная ссылка");

        const actions = document.createElement("div");
        actions.className = "invite-link-actions";
        const copyBtn = document.createElement("button");
        copyBtn.type = "button";
        copyBtn.className = "small";
        copyBtn.textContent = "Копировать";
        copyBtn.onclick = () => void copyText(urlInput.value, urlInput);

        const rotateBtn = document.createElement("button");
        rotateBtn.type = "button";
        rotateBtn.className = "small";
        rotateBtn.textContent = "Обновить";
        rotateBtn.onclick = async () => {
          rotateBtn.disabled = revokeBtn.disabled = true;
          try {
            const { links: next } = await this.request("invite", { action: "rotate", id: link.id });
            renderExtraLinks(next);
            feedback("invite-feedback", "Ссылка заменена.");
          } catch (error) {
            feedback("invite-feedback", error.status ? error.message : "Нет связи с сервером.");
          } finally {
            rotateBtn.disabled = revokeBtn.disabled = false;
          }
        };

        const revokeBtn = document.createElement("button");
        revokeBtn.type = "button";
        revokeBtn.className = "small danger-quiet";
        revokeBtn.textContent = "Отключить";
        revokeBtn.onclick = async () => {
          rotateBtn.disabled = revokeBtn.disabled = true;
          try {
            const { links: next } = await this.request("invite", { action: "revoke", id: link.id });
            renderExtraLinks(next);
            feedback("invite-feedback", "Ссылка отключена.");
          } catch (error) {
            feedback("invite-feedback", error.status ? error.message : "Нет связи с сервером.");
            rotateBtn.disabled = revokeBtn.disabled = false;
          }
        };

        actions.append(copyBtn, rotateBtn, revokeBtn);
        card.append(meta, urlInput, actions);
        return card;
      }));
    };

    const loadInviteData = async () => {
      const current = ++inviteRequest;
      try {
        const [inviteData, lessonData] = await Promise.all([
          this.request("invite"),
          this.request("lessons"),
        ]);
        if (current !== inviteRequest || !el("invite").open) return;
        const rootId = inviteData.root || lessonData.root || this.root || this.id;
        this.root = rootId;
        const separate = lessonData.lessons.filter((item) => item.id !== rootId);
        lessonMap = new Map(separate.map((item) => [item.id, item]));
        el("invite-lesson").replaceChildren(...separate.map((item) => new Option(formatLesson(item), item.id)));
        if (lessonMap.has(this.id)) el("invite-lesson").value = this.id;
        syncLessonField();
        renderExtraLinks(inviteData.links || []);
      } catch (error) {
        if (current === inviteRequest && el("invite").open) {
          feedback("invite-feedback", error.status ? error.message : "Нет связи с сервером.");
        }
      }
    };

    el("invite-scope").onchange = syncLessonField;
    el("invite-create-form").onsubmit = async (event) => {
      event.preventDefault();
      const scope = el("invite-scope").value;
      const mode = el("invite-mode").value;
      const lesson = scope === "lesson" ? el("invite-lesson").value : null;
      if (scope === "lesson" && !lesson) return;
      el("invite-create").disabled = true;
      try {
        const { links } = await this.request("invite", { action: "create", scope, mode, lesson });
        renderExtraLinks(links);
        feedback("invite-feedback", "Ссылка создана.");
      } catch (error) {
        feedback("invite-feedback", error.status ? error.message : "Нет связи с сервером.");
      } finally {
        syncLessonField();
      }
    };

    el("share").onclick = () => {
      if (!this.invite) return notice("Ссылка появится после подключения к серверу.");
      refreshLink();
      feedback("invite-feedback", "");
      show("invite-confirm", false);
      el("invite-scope").value = "board";
      el("invite-mode").value = "view";
      syncLessonField();
      el("invite").showModal();
      void loadInviteData();
    };
    el("invite-close").onclick = () => el("invite").close();
    el("invite-copy").onclick = () => void copyText(el("invite-link").value, el("invite-link"));
    el("invite-rotate").onclick = () => {
      show("invite-confirm");
      feedback("invite-feedback", "Ученику понадобится новая ссылка, даже если его вкладка уже открыта.");
    };
    el("invite-confirm").onclick = async () => {
      el("invite-confirm").disabled = true;
      try {
        const result = await this.request("invite", {});
        this.invite = result.invite;
        refreshLink();
        if (result.links) renderExtraLinks(result.links);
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

const school = setupSchool({ api, getClientId, entrance, teacherSession: enableTeacherCache, createBoard });

function lessonUrl(id, student, guest, token) {
  const prefix = guest ? "/join/" : student ? "/student/board/" : "/board/";
  return prefix + id + "?lesson=1" + (guest ? "#" + token : "");
}

async function start() {
  switch (location.pathname) {
    case "/teacher": {
      const section = new URLSearchParams(location.search).get("section");
      return section === "boards" ? dashboard()
        : school.teacherPortal(["homework", "profile", "lessons", "self-study"].includes(section) ? section : "today");
    }
    case "/students": return school.roster();
    case "/":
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
  const workspace = new Workspace(id, student ? "student" : guest ? "guest" : "teacher", token);
  await workspace.initScope();
  if (!new URLSearchParams(location.search).has("lesson") && navigator.onLine) {
    let catalog = null;
    try {
      catalog = await workspace.request("lessons");
    } catch {
      if (workspace.stopped) return;
    }
    const latest = catalog?.lessons[0]?.id;
    if (catalog?.root === id && latest && latest !== id) {
      location.replace(lessonUrl(latest, student, guest, token));
      return;
    }
  }
  await workspace.connect();
}

if (path[1] === "join" || location.pathname === "/student/register") {
  window.addEventListener("hashchange", () => location.reload());
}

if (["/", "/student", "/teacher", "/students"].includes(location.pathname)) {
  const role = ["/teacher", "/students"].includes(location.pathname) ? "teacher" : "student";
  const url = (location.pathname === "/" ? "/student" : location.pathname) + location.search;
  const scrollKey = "desk-scroll:" + url;
  sessionStorage.setItem("desk-cabinet-" + role, url);
  window.addEventListener("pagehide", () => sessionStorage.setItem(scrollKey, String(window.scrollY)));
  window.addEventListener("pageshow", event => { if (event.persisted) location.reload(); });
  start().then(() => window.scrollTo(0, Number(sessionStorage.getItem(scrollKey)) || 0))
    .catch(() => entrance("Кабинет недоступен", "Повторите попытку.", false, true));
} else {
  void start().catch(() => entrance("Не удалось открыть доску", "Обновите страницу и попробуйте ещё раз.", false, true));
}

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
