import { uid } from "./canvas.js";
import { renderPdf } from "./pdf-preview.js";

const el = id => document.getElementById(id);
export const DEFAULT_HOMEWORK_LIMITS = { maxFile: 10 * 1024 * 1024, maxDocuments: 5 };
const PHOTO_MIMES = new Set(["image/jpeg", "image/png"]);
const ALLOWED_EXT = /\.(?:pdf|docx|jpe?g|png)$/i;
export const isPhoto = file => file.mime ? PHOTO_MIMES.has(file.mime) : /\.(?:jpe?g|png)$/i.test((file.name || "").trim());
const dueDateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });
const attemptDateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "short", timeStyle: "short" });

export function normalizeLimits(raw) {
  const maxFile = Number.isInteger(raw?.maxFile) && raw.maxFile > 0 ? raw.maxFile : DEFAULT_HOMEWORK_LIMITS.maxFile;
  const maxDocuments = Number.isInteger(raw?.maxDocuments) && raw.maxDocuments > 0
    ? raw.maxDocuments
    : DEFAULT_HOMEWORK_LIMITS.maxDocuments;
  return { maxFile, maxDocuments };
}

export function formatSizeLimit(bytes) {
  if (bytes % (1024 * 1024) === 0) return (bytes / (1024 * 1024)) + " МиБ";
  if (bytes % 1024 === 0) return (bytes / 1024) + " КиБ";
  return bytes + " Б";
}

export function formatLimitsHint(limits, { student = false } = {}) {
  const current = normalizeLimits(limits);
  const sizeText = formatSizeLimit(current.maxFile);
  if (student) {
    return `Фото JPG и PNG без ограничения по количеству. До ${current.maxDocuments} документов PDF или DOCX. Каждый файл до ${sizeText}.`;
  }
  return `До ${current.maxDocuments} файлов, каждый до ${sizeText}. PDF, DOCX, JPG или PNG.`;
}

export function documentLimitError(student, maxDocuments) {
  if (maxDocuments === 5) {
    return student ? "Можно прикрепить до пяти документов." : "Можно прикрепить до пяти файлов.";
  }
  return student
    ? `Можно прикрепить не более ${maxDocuments} документов.`
    : `Можно прикрепить не более ${maxDocuments} файлов.`;
}

export function validateUploadFile(file, limits) {
  const current = normalizeLimits(limits);
  const name = (file?.name || "").trim();
  if (!file || !name || !ALLOWED_EXT.test(name)) {
    return "Выберите PDF, PNG, JPEG или DOCX.";
  }
  if (name.length > 200 || /[\x00-\x1f/\\]/.test(name)) {
    return "Имя файла слишком длинное (до 200 символов) или содержит недопустимые символы.";
  }
  if (!file.size || file.size > current.maxFile) {
    return `Размер файла должен быть от 1 байта до ${formatSizeLimit(current.maxFile)}.`;
  }
  return "";
}

export function bindDropzone(zone, onFiles, canDrop = () => true) {
  zone.ondragover = event => {
    event.preventDefault();
    if (canDrop()) zone.classList.add("drag-over");
  };
  zone.ondragenter = event => {
    event.preventDefault();
    if (canDrop()) zone.classList.add("drag-over");
  };
  zone.ondragleave = event => {
    if (!zone.contains(event.relatedTarget)) zone.classList.remove("drag-over");
  };
  zone.ondrop = event => {
    event.preventDefault();
    zone.classList.remove("drag-over");
    if (!canDrop()) return;
    if (event.dataTransfer?.files?.length) onFiles(event.dataTransfer.files);
  };
}

export function uploadHomeworkFile(basePath, item, { attempt = null } = {}, progress = () => {}) {
  const headers = { "X-Desk-File-Name": encodeURIComponent(item.file.name) };
  if (attempt) headers["X-Desk-Attempt"] = attempt;
  if (item.replaceId) headers["X-Desk-Replace"] = item.replaceId;
  return upload(basePath + "/" + item.id + "?upload", item.file, headers, progress);
}

export function createUploadQueue({ list, onRetry, onRemove }) {
  let items = [];

  function render(disabled = false) {
    list.hidden = !items.length;
    list.replaceChildren(...items.map(item => {
      const row = node("li");
      row.className = "homework-upload-item";
      row.dataset.status = item.status;
      row.dataset.uploadId = item.id;

      const head = node("div");
      head.className = "homework-upload-head";
      const label = item.replaceName ? `Замена «${item.replaceName}» → ${item.name}` : item.name;
      const nameNode = node("span", label);
      nameNode.className = "homework-upload-name";
      const sizeText = item.size ? Math.max(1, Math.ceil(item.size / 1024)) + " КБ" : "0 Б";
      head.append(nameNode, node("small", sizeText));
      row.append(head);

      if (item.status === "uploading" || item.status === "done") {
        const meter = node("div");
        meter.className = "homework-upload-progress";
        const bar = node("progress");
        bar.max = 100;
        bar.value = item.status === "done" ? 100 : item.progress;
        const pct = node("small", (item.status === "done" ? 100 : item.progress) + "%");
        meter.append(bar, pct);
        row.append(meter);
      }

      if (item.status === "error") {
        const err = node("p", item.error || "Не удалось загрузить файл.");
        err.className = "error homework-upload-error";
        err.setAttribute("role", "alert");
        row.append(err);
      } else if (item.status === "pending") {
        const stateText = node("small", "Ожидает загрузки");
        stateText.className = "homework-upload-state";
        row.append(stateText);
      } else if (item.status === "uploading") {
        const stateText = node("small", `Загрузка · ${item.progress}%`);
        stateText.className = "homework-upload-state";
        row.append(stateText);
      } else if (item.status === "done") {
        const stateText = node("small", "Загружен");
        stateText.className = "homework-upload-state";
        row.append(stateText);
      }

      const actions = node("div");
      actions.className = "homework-upload-actions";
      if (item.status === "error" && onRetry) {
        const retry = button("Повторить", () => onRetry(item));
        retry.className = "small";
        retry.disabled = disabled;
        retry.setAttribute("aria-label", "Повторить загрузку " + item.name);
        actions.append(retry);
      }
      if (item.status !== "done" && onRemove) {
        const remove = button("Убрать", () => onRemove(item));
        remove.className = "small";
        remove.disabled = disabled;
        remove.setAttribute("aria-label", "Убрать из очереди " + item.name);
        actions.append(remove);
      }
      if (actions.childNodes.length) row.append(actions);
      return row;
    }));
  }

  return {
    enqueue(files, { replaceId = null, replaceName = "" } = {}) {
      const created = [...files].map(file => ({
        id: uid(),
        file,
        name: file.name,
        size: file.size,
        replaceId,
        replaceName,
        status: "pending",
        progress: 0,
        error: "",
      }));
      items.push(...created);
      render(false);
      return created;
    },
    remove(id) {
      items = items.filter(item => item.id !== id);
      render(false);
    },
    clearDone() {
      items = items.filter(item => item.status !== "done");
      render(false);
    },
    reconcile(uploadedFiles) {
      const uploadedIds = new Set((uploadedFiles || []).map(file => file.id));
      const reconciled = new Set();
      for (const item of items) {
        if (item.status !== "done" && uploadedIds.has(item.id)) {
          item.status = "done";
          item.progress = 100;
          item.error = "";
          reconciled.add(item.id);
        }
      }
      return reconciled;
    },
    clear() {
      items = [];
      render(false);
    },
    hasErrors() {
      return items.some(item => item.status === "error");
    },
    hasPending() {
      return items.some(item => item.status === "pending" || item.status === "error");
    },
    getItems() {
      return items;
    },
    render,
  };
}

export const HOMEWORK_STATUSES = {
  assigned: "Назначено",
  submitted: "На проверке",
  returned: "На доработке",
  accepted: "Принято",
};

export function homeworkStatus(task) {
  if (task?.status && HOMEWORK_STATUSES[task.status]) return task.status;
  if (task?.completed) return "accepted";
  if (task?.submission_status === "submitted" || task?.submission_status === "returned") {
    return task.submission_status;
  }
  return "assigned";
}

export function statusBadge(status) {
  const key = HOMEWORK_STATUSES[status] ? status : "assigned";
  const badge = document.createElement("span");
  badge.className = "homework-status-badge";
  badge.dataset.status = key;
  badge.textContent = HOMEWORK_STATUSES[key];
  return badge;
}

export function overdueBadge() {
  const badge = document.createElement("span");
  badge.className = "homework-overdue-badge";
  badge.textContent = "Срок прошёл";
  return badge;
}

function node(tag, text) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  return item;
}

function button(text, action) {
  const item = node("button", text);
  item.type = "button";
  item.onclick = action;
  return item;
}

export function upload(url, body, headers, progress) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", url);
    request.responseType = "json";
    request.timeout = 90000;
    for (const [name, value] of Object.entries(headers)) request.setRequestHeader(name, value);
    request.upload.onprogress = event => {
      if (event.lengthComputable) progress(Math.round(event.loaded * 100 / event.total));
    };
    request.onload = () => {
      if (request.status >= 200 && request.status < 300) resolve(request.response);
      else reject(Object.assign(new Error(request.response?.error || "Не удалось загрузить файл."),
        { status: request.status }));
    };
    request.onerror = request.ontimeout = () => reject(new Error("Связь прервалась. Повторите загрузку."));
    request.send(body);
  });
}

export function saveHomeworkWithFile(board, data, file, attachment, client, progress) {
  const encoder = new TextEncoder();
  const metadata = encoder.encode(JSON.stringify({ ...data, attachment, filename: file.name }));
  const prefix = new DataView(new ArrayBuffer(4));
  prefix.setUint32(0, metadata.length);
  const body = new Blob([prefix.buffer, metadata, file], { type: "application/vnd.online-desk.homework-file" });
  return upload("/api/boards/" + board + "/homework-with-file", body, { "X-Desk-Client": client }, progress);
}

function previewPdf(file, url) {
  const dialog = el("homework-pdf-dialog");
  if (dialog.open) return;
  const controller = new AbortController();
  const viewport = el("homework-pdf-viewport");
  const canvas = node("canvas");
  canvas.hidden = true;
  canvas.setAttribute("aria-label", "Страница PDF");
  viewport.replaceChildren(canvas);

  el("homework-pdf-title").textContent = file.name;
  el("homework-pdf-download").href = url;
  const message = el("homework-pdf-message");
  const counter = el("homework-pdf-page");
  message.textContent = "Открываем PDF…";
  counter.textContent = "";
  const previous = el("homework-pdf-previous");
  const next = el("homework-pdf-next");
  previous.disabled = next.disabled = true;
  dialog.onclose = () => {
    controller.abort();
    viewport.replaceChildren();
  };
  dialog.showModal();

  void renderPdf(url, { canvas, message, counter, previous, next, viewport, signal: controller.signal })
    .catch(error => {
      if (controller.signal.aborted) return;
      message.textContent = error.name === "PasswordException"
        ? "Этот PDF защищён паролем. Скачайте файл, чтобы открыть его."
        : "Не удалось открыть PDF. Попробуйте снова или скачайте файл.";
    });
}

function previewPhoto(photos, startIndex, basePath) {
  const dialog = el("homework-photo-dialog");
  if (dialog.open || !photos.length) return;
  const title = el("homework-photo-title");
  const download = el("homework-photo-download");
  const nav = el("homework-photo-nav");
  const previous = el("homework-photo-previous");
  const next = el("homework-photo-next");
  const counter = el("homework-photo-counter");
  const message = el("homework-photo-message");
  const image = el("homework-photo-full");
  let index = Math.max(0, Math.min(startIndex, photos.length - 1));

  function show(targetIndex) {
    index = targetIndex;
    const photo = photos[index];
    const url = basePath + "/" + photo.id;
    title.textContent = photo.name;
    download.href = url;
    download.setAttribute("aria-label", "Скачать " + photo.name);
    nav.hidden = photos.length <= 1;
    counter.textContent = photos.length > 1 ? `Фото ${index + 1} из ${photos.length}` : "";
    previous.disabled = index <= 0;
    next.disabled = index >= photos.length - 1;
    message.textContent = "Загрузка фото…";
    image.alt = photo.name;
    image.onload = () => { message.textContent = ""; };
    image.onerror = () => { message.textContent = "Не удалось загрузить фото. Попробуйте скачать файл."; };
    image.src = url;
  }

  previous.onclick = () => { if (index > 0) show(index - 1); };
  next.onclick = () => { if (index < photos.length - 1) show(index + 1); };
  const onKeyDown = (event) => {
    if (event.key === "ArrowLeft" && index > 0) {
      event.preventDefault();
      show(index - 1);
    } else if (event.key === "ArrowRight" && index < photos.length - 1) {
      event.preventDefault();
      show(index + 1);
    }
  };
  dialog.addEventListener("keydown", onKeyDown);
  dialog.onclose = () => {
    dialog.removeEventListener("keydown", onKeyDown);
    image.onload = image.onerror = null;
    image.removeAttribute("src");
    image.alt = "";
    message.textContent = "";
  };
  show(index);
  dialog.showModal();
}

export function setupHomeworkFiles(api) {
  const dialog = el("homework-files-dialog");
  const picker = el("homework-file-picker");
  const drop = el("homework-file-drop");
  const replacePicker = el("homework-replace-picker");
  const queueList = el("homework-upload-queue");
  const photoPicker = el("homework-photo-picker");
  const addPhoto = el("homework-add-photo");
  const status = el("homework-file-status");
  const error = el("homework-file-error");
  const close = el("homework-files-close");
  const title = el("homework-files-title");
  const cardBadges = el("homework-card-badges");
  const cardDue = el("homework-card-due");
  const statusToggle = el("homework-status-toggle");
  const statusPanel = el("homework-status-panel");
  const statusSelect = el("homework-status-select");
  const statusCommentWrap = el("homework-status-comment-wrap");
  const statusCommentLabel = el("homework-status-comment-label");
  const statusComment = el("homework-status-comment");
  const statusDueWrap = el("homework-status-due-wrap");
  const statusDue = el("homework-status-due");
  const statusError = el("homework-status-error");
  const statusCancel = el("homework-status-cancel");
  const comment = el("homework-answer");
  const send = el("homework-send");
  const review = el("homework-review");
  const reviewText = el("homework-review-text");
  const revisedDue = el("homework-revised-due");
  const accept = el("homework-accept");
  const revise = el("homework-return");
  let state;
  let path;
  let student;
  let draft;
  let busy;
  let updateParent;
  let changed;
  let limits = DEFAULT_HOMEWORK_LIMITS;
  let replaceTarget = null;
  const queue = createUploadQueue({
    list: queueList,
    onRetry: item => processQueue([item], { isReplace: Boolean(item.replaceId) }),
    onRemove: item => queue.remove(item.id),
  });

  close.onclick = () => dialog.close();
  dialog.oncancel = event => { if (busy) event.preventDefault(); };
  dialog.onclose = () => {
    if (!changed) return;
    changed = false;
    Promise.resolve(updateParent?.({ rethrow: false })).catch(() => {});
  };

  function lock(locked) {
    busy = locked;
    for (const control of dialog.querySelectorAll("input, textarea, button, select")) control.disabled = locked;
    queue.render(locked);
  }

  function setError(text) {
    error.hidden = !text;
    error.textContent = text;
  }

  function setStatusError(text) {
    statusError.hidden = !text;
    statusError.textContent = text;
  }

  async function syncParent() {
    changed = true;
    if (!updateParent) return;
    try {
      await updateParent({ rethrow: true });
      changed = false;
    } catch {
      changed = true;
    }
  }

  function latestNonDraftAttempt() {
    const nonDraft = (state?.attempts || []).filter(item => item.status !== "draft");
    return nonDraft[nonDraft.length - 1] || null;
  }

  function renderHeaderBadges(statusKey, dueSeconds) {
    const badges = [statusBadge(statusKey)];
    if (Number.isFinite(dueSeconds) && dueSeconds * 1000 <= Date.now() && statusKey !== "accepted") {
      badges.push(overdueBadge());
    }
    cardBadges.replaceChildren(...badges);
    if (Number.isFinite(dueSeconds)) {
      cardDue.textContent = "Срок сдачи: " + dueDateFormat.format(dueSeconds * 1000);
      cardDue.hidden = false;
    } else {
      cardDue.textContent = "";
      cardDue.hidden = true;
    }
  }

  function syncStatusFields() {
    const target = statusSelect.value;
    const hasAttempt = Boolean(latestNonDraftAttempt());
    statusCommentWrap.hidden = !hasAttempt;
    statusCommentLabel.textContent = target === "returned"
      ? "Комментарий для доработки (обязательно)"
      : "Комментарий преподавателя (по желанию)";
    statusDueWrap.hidden = target !== "returned";
  }

  function renderStatusControls() {
    const transitions = !student && state?.editable && Array.isArray(state.transitions) ? state.transitions : [];
    statusToggle.hidden = !transitions.length;
    if (!transitions.length) {
      statusPanel.hidden = true;
      statusToggle.setAttribute("aria-expanded", "false");
      statusSelect.replaceChildren();
      return;
    }
    const previousValue = statusSelect.value;
    statusSelect.replaceChildren(...transitions.map(value => {
      const option = node("option", HOMEWORK_STATUSES[value] || value);
      option.value = value;
      return option;
    }));
    if (transitions.includes(previousValue)) statusSelect.value = previousValue;
    syncStatusFields();
  }

  function fileRows(files, container, editable) {
    const rows = files.map(file => {
      const row = node("li");
      const url = path + "/" + file.id;
      const download = node("a", "Скачать");
      download.href = url;
      download.setAttribute("aria-label", "Скачать " + file.name);
      row.append(node("span", file.name), node("small", Math.ceil(file.size / 1024) + " КБ"));
      if (file.mime === "application/pdf") {
        const open = button("Открыть PDF", () => previewPdf(file, url));
        open.setAttribute("aria-label", "Открыть PDF " + file.name);
        row.append(open);
      }
      row.append(download);
      if (editable) {
        const replace = button("Заменить", () => {
          if (busy) return;
          replaceTarget = file;
          replacePicker.value = "";
          replacePicker.click();
        });
        replace.setAttribute("aria-label", "Заменить " + file.name);
        const remove = button("Убрать", () => run(async () => {
          await api(path + "/" + file.id + "?remove", {});
          changed = true;
          await load();
        }));
        remove.setAttribute("aria-label", "Убрать " + file.name);
        row.append(replace, remove);
      }
      return row;
    });
    if (!rows.length) rows.push(node("li", "Файлов пока нет."));
    container.replaceChildren(...rows);
  }

  function photoPdfButton(attempt) {
    if (!attempt?.files.some(isPhoto)) return null;
    return button("Скачать фото одним PDF", () => run(async () => {
      status.textContent = "Собираем PDF…";
      try {
        const response = await fetch(path + "/" + attempt.id + "?photos-pdf", {
          cache: "no-store", signal: AbortSignal.timeout(45_000),
        }).catch(() => { throw new Error("Не удалось получить PDF. Повторите скачивание."); });
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          throw new Error(data.error || "Не удалось собрать PDF.");
        }
        const url = URL.createObjectURL(await response.blob());
        const link = node("a");
        link.href = url;
        link.download = "Решение-" + attempt.id.slice(0, 8) + ".pdf";
        dialog.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 30_000);
      } finally {
        status.textContent = "";
      }
    }));
  }

  function render() {
    limits = normalizeLimits(state.limits);
    const active = state.attempts.find(attempt => attempt.status === "submitted");
    const savedDraft = state.attempts.find(attempt => attempt.status === "draft");
    if (savedDraft) draft = savedDraft.id;
    renderHeaderBadges(homeworkStatus(state), state.due);
    renderStatusControls();
    const canAnswer = student && state.editable && !state.completed && !active;
    const canUpload = student ? canAnswer : state.editable;
    const files = student ? savedDraft?.files || [] : state.files;
    fileRows(state.files, el("homework-materials"), !student && canUpload);
    fileRows(files, el("homework-response-files"), canAnswer);
    const draftPdf = photoPdfButton(savedDraft);
    el("homework-response-export").replaceChildren(...(draftPdf ? [draftPdf] : []));
    el("homework-student-draft").hidden = send.hidden = !canAnswer;
    drop.hidden = !canUpload || (!student && files.length >= limits.maxDocuments);
    addPhoto.hidden = !canAnswer;
    el("homework-upload-label").textContent = student ? "Прикрепить файлы к ответу" : "Прикрепить материалы";
    el("homework-upload-help").textContent = formatLimitsHint(limits, { student });
    const history = state.attempts.filter(item => item.status !== "draft");
    el("homework-attempt-history").hidden = !history.length;
    el("homework-attempts").replaceChildren(...history.map(item => {
      const article = node("article");
      article.className = "homework-attempt";
      const header = node("div");
      header.className = "homework-attempt-header";
      if (Number.isInteger(item.version) && item.version > 0) {
        const version = node("span", `Попытка ${item.version}`);
        version.className = "homework-attempt-version";
        header.append(version);
      }
      const stamp = node("time", attemptDateFormat.format(item.submitted * 1000));
      stamp.dateTime = new Date(item.submitted * 1000).toISOString();
      header.append(statusBadge(item.status), stamp);
      article.append(header);
      if (item.comment) article.append(node("p", item.comment));

      const photos = item.files.filter(isPhoto);
      const documents = item.files.filter(file => !isPhoto(file));
      if (photos.length) {
        const photoSection = node("div");
        photoSection.className = "homework-photo-section";
        const bar = node("div");
        bar.className = "homework-photo-bar";
        const count = node("span", `Фото (${photos.length})`);
        count.className = "homework-photo-count";
        bar.append(count);
        const pdf = photoPdfButton(item);
        if (pdf) {
          pdf.classList.add("small");
          bar.append(pdf);
        }
        const gallery = node("div");
        gallery.className = "homework-photo-gallery";
        photos.forEach((photo, index) => {
          const url = path + "/" + photo.id;
          const card = node("figure");
          card.className = "homework-photo-card";
          const thumb = button("", () => previewPhoto(photos, index, path));
          thumb.className = "homework-photo-thumb";
          thumb.setAttribute("aria-label", "Открыть фото " + photo.name);
          const img = node("img");
          img.loading = "lazy";
          img.decoding = "async";
          img.alt = photo.name;
          img.src = url;
          thumb.append(img);

          const caption = node("figcaption");
          caption.className = "homework-photo-meta";
          const name = node("span", photo.name);
          name.className = "homework-photo-name";
          const actions = node("div");
          actions.className = "homework-photo-actions";
          const size = node("small", Math.ceil(photo.size / 1024) + " КБ");
          const download = node("a", "Скачать");
          download.href = url;
          download.setAttribute("aria-label", "Скачать " + photo.name);
          actions.append(size, download);
          caption.append(name, actions);

          card.append(thumb, caption);
          gallery.append(card);
        });
        photoSection.append(bar, gallery);
        article.append(photoSection);
      }
      if (documents.length) {
        const list = node("ul");
        list.className = "homework-files homework-attempt-docs";
        fileRows(documents, list, false);
        article.append(list);
      }
      if (item.review) article.append(node("p", "Комментарий преподавателя — " + item.review));
      return article;
    }));
    review.hidden = student || !state.editable || !active;
    accept.onclick = () => check(active, "accepted");
    revise.onclick = () => check(active, "returned");
    if (busy) lock(true);
  }

  function currentFiles() {
    return student ? state?.attempts.find(item => item.status === "draft")?.files || [] : state?.files || [];
  }

  async function load() {
    state = await api(path);
    const reconciled = queue.reconcile(currentFiles());
    if (reconciled.size) {
      changed = true;
      queue.clearDone();
    }
    render();
    return reconciled;
  }

  async function run(action) {
    if (busy) return;
    setError("");
    lock(true);
    try {
      await action();
    } catch (e) {
      setError(e.message);
    } finally {
      lock(false);
    }
  }

  function processQueue(itemsToRun, { isReplace = false } = {}) {
    if (!itemsToRun.length || busy) return;
    void run(async () => {
      let succeeded = 0;
      let failed = 0;
      if (itemsToRun.some(item => item.status === "error")) {
        try {
          const preReconciled = await load();
          for (const item of itemsToRun) {
            if (preReconciled.has(item.id)) succeeded += 1;
          }
        } catch {
          // Keep current state if refresh fails transiently.
        }
      }
      const existing = currentFiles();
      const localReconciled = queue.reconcile(existing);
      if (localReconciled.size) {
        changed = true;
        queue.clearDone();
        for (const item of itemsToRun) {
          if (localReconciled.has(item.id)) succeeded += 1;
        }
      }
      const countsAsDoc = file => (student ? !isPhoto(file) : true);
      let docCount = existing.filter(countsAsDoc).length;
      try {
        for (const item of itemsToRun) {
          if (item.status === "done") continue;
          const validationError = validateUploadFile(item.file, limits);
          if (validationError) {
            item.status = "error";
            item.error = validationError;
            failed += 1;
            queue.render(true);
            continue;
          }
          const newCounts = countsAsDoc(item.file);
          let oldCounts = false;
          if (item.replaceId) {
            const target = existing.find(entry => entry.id === item.replaceId);
            oldCounts = target ? countsAsDoc(target) : !student;
          }
          const delta = (newCounts ? 1 : 0) - (oldCounts ? 1 : 0);
          if (newCounts && docCount + delta > limits.maxDocuments) {
            item.status = "error";
            item.error = documentLimitError(student, limits.maxDocuments);
            failed += 1;
            queue.render(true);
            continue;
          }
          item.status = "uploading";
          item.progress = 0;
          item.error = "";
          queue.render(true);
          try {
            await uploadHomeworkFile(path, item, { attempt: student ? draft : null }, percent => {
              item.progress = percent;
              status.textContent = item.name + " · " + percent + "%";
              queue.render(true);
            });
            item.status = "done";
            item.progress = 100;
            docCount += delta;
            succeeded += 1;
            changed = true;
            queue.render(true);
          } catch (uploadError) {
            item.status = "error";
            item.error = uploadError.status ? uploadError.message : (uploadError.message || "Не удалось загрузить файл.");
            failed += 1;
            queue.render(true);
          }
        }
      } finally {
        const reconciled = await load();
        for (const item of itemsToRun) {
          if (reconciled.has(item.id)) {
            failed = Math.max(0, failed - 1);
            succeeded += 1;
          }
        }
        queue.clearDone();
      }
      if (!failed && succeeded) {
        status.textContent = isReplace ? "Файл заменён." : "Файлы сохранены.";
      } else if (failed && succeeded) {
        status.textContent = "Часть файлов не загружена.";
      } else {
        status.textContent = "";
      }
    });
  }

  function addFiles(items) {
    const selected = [...items];
    if (!selected.length || busy || drop.hidden) return;
    const queued = queue.enqueue(selected);
    processQueue(queued);
  }

  picker.onchange = () => {
    addFiles(picker.files);
    picker.value = "";
  };
  replacePicker.onchange = () => {
    const target = replaceTarget;
    const file = replacePicker.files[0];
    replaceTarget = null;
    replacePicker.value = "";
    if (!target || !file || busy) return;
    const queued = queue.enqueue([file], { replaceId: target.id, replaceName: target.name });
    processQueue(queued, { isReplace: true });
  };
  addPhoto.onclick = () => photoPicker.click();
  photoPicker.onchange = () => {
    addFiles(photoPicker.files);
    photoPicker.value = "";
  };
  bindDropzone(drop, addFiles, () => !busy && !drop.hidden);
  send.onclick = () => run(async () => {
    await api(path + "?submit", { attempt: draft, comment: comment.value });
    comment.value = "";
    queue.clear();
    await load();
    status.textContent = "Работа отправлена на проверку.";
    await syncParent();
  });

  function check(attempt, decision) {
    void run(async () => {
      let due = null;
      if (decision === "returned" && revisedDue.value) {
        const parsed = Date.parse(revisedDue.value);
        if (!Number.isFinite(parsed)) throw new Error("Укажите корректный срок доработки.");
        due = Math.floor(parsed / 1000);
      }
      const confirmed = await api(path + "?review", {
        attempt: attempt.id, status: decision, comment: reviewText.value, due, revision: state.revision,
      });
      reviewText.value = revisedDue.value = "";
      statusPanel.hidden = true;
      statusToggle.setAttribute("aria-expanded", "false");
      state = confirmed;
      render();
      status.textContent = decision === "accepted" ? "Работа принята." : "Работа возвращена на доработку.";
      await syncParent();
    });
  }

  statusToggle.onclick = () => {
    if (busy || statusToggle.hidden) return;
    const open = statusPanel.hidden;
    setStatusError("");
    if (open) {
      statusComment.value = "";
      statusDue.value = "";
      renderStatusControls();
    }
    statusPanel.hidden = !open;
    statusToggle.setAttribute("aria-expanded", String(open));
    if (open) statusSelect.focus();
  };

  statusCancel.onclick = () => {
    setStatusError("");
    statusPanel.hidden = true;
    statusToggle.setAttribute("aria-expanded", "false");
  };

  statusSelect.onchange = () => {
    setStatusError("");
    syncStatusFields();
  };

  statusComment.oninput = () => setStatusError("");
  statusDue.oninput = () => setStatusError("");

  statusPanel.onsubmit = async (event) => {
    event.preventDefault();
    if (busy || !state) return;
    setError("");
    setStatusError("");
    const target = statusSelect.value;
    const latest = latestNonDraftAttempt();
    const commentText = statusComment.value.trim();
    if (target === "returned" && !commentText) {
      setStatusError("Укажите комментарий для доработки.");
      statusComment.focus();
      return;
    }
    let due = null;
    if (target === "returned" && statusDue.value) {
      const parsed = Date.parse(statusDue.value);
      if (!Number.isFinite(parsed)) {
        setStatusError("Укажите корректный срок доработки.");
        statusDue.focus();
        return;
      }
      due = Math.floor(parsed / 1000);
    }
    lock(true);
    status.textContent = "Сохраняем статус…";
    try {
      const confirmed = await api(path + "?status", {
        attempt: latest ? latest.id : null,
        expectedStatus: homeworkStatus(state),
        revision: state.revision,
        status: target,
        comment: latest ? commentText : "",
        due,
      });
      state = confirmed;
      statusComment.value = "";
      statusDue.value = "";
      statusPanel.hidden = true;
      statusToggle.setAttribute("aria-expanded", "false");
      render();
      status.textContent = "Статус обновлён: " + HOMEWORK_STATUSES[homeworkStatus(state)] + ".";
      await syncParent();
    } catch (e) {
      renderHeaderBadges(homeworkStatus(state), state.due);
      setStatusError(e.status ? e.message : "Нет связи с сервером.");
      status.textContent = "";
    } finally {
      lock(false);
    }
  };

  return async (task, forStudent, refresh) => {
    if (dialog.open) return;
    student = forStudent;
    path = "/api/" + (student ? "student" : "students") + "/homework/" + task.id + "/files";
    draft = uid();
    updateParent = refresh;
    changed = false;
    state = null;
    limits = DEFAULT_HOMEWORK_LIMITS;
    replaceTarget = null;
    queue.clear();
    title.textContent = task.title || "Домашнее задание";
    renderHeaderBadges(homeworkStatus(task), task.due);
    statusToggle.hidden = true;
    statusToggle.setAttribute("aria-expanded", "false");
    statusPanel.hidden = true;
    statusComment.value = statusDue.value = "";
    setStatusError("");
    el("homework-file-instructions").textContent = task.text || "";
    el("homework-file-instructions").hidden = !task.text;
    comment.value = reviewText.value = revisedDue.value = "";
    status.textContent = "Загрузка…";
    setError("");
    for (const id of ["homework-file-drop", "homework-student-draft", "homework-review", "homework-attempt-history"]) {
      el(id).hidden = true;
    }
    send.hidden = true;
    el("homework-materials").replaceChildren();
    dialog.showModal();
    await run(async () => { await load(); status.textContent = ""; });
  };
}
