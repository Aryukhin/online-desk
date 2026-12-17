import { uid } from "./canvas.js";
import { renderPdf } from "./pdf-preview.js";

const el = id => document.getElementById(id);
const MAX_SIZE = 10 * 1024 * 1024;
const MAX_DOCUMENTS = 5;
const PHOTO_MIMES = new Set(["image/jpeg", "image/png"]);
const isPhoto = file => file.mime ? PHOTO_MIMES.has(file.mime) : /\.(?:jpe?g|png)$/i.test(file.name.trim());
const statuses = { submitted: "На проверке", returned: "На доработке", accepted: "Принято" };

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

export function setupHomeworkFiles(api) {
  const dialog = el("homework-files-dialog");
  const picker = el("homework-file-picker");
  const drop = el("homework-file-drop");
  const photoPicker = el("homework-photo-picker");
  const addPhoto = el("homework-add-photo");
  const status = el("homework-file-status");
  const error = el("homework-file-error");
  const close = el("homework-files-close");
  const title = el("homework-files-title");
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
  let failedUploads;

  close.onclick = () => dialog.close();
  dialog.oncancel = event => { if (busy) event.preventDefault(); };
  dialog.onclose = () => { if (changed) void updateParent?.(); };

  function lock(locked) {
    busy = locked;
    for (const control of dialog.querySelectorAll("input, textarea, button")) control.disabled = locked;
  }

  function setError(text) {
    error.hidden = !text;
    error.textContent = text;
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
        const remove = button("Убрать", () => run(async () => {
          await api(path + "/" + file.id + "?remove", {});
          await load();
        }));
        remove.setAttribute("aria-label", "Убрать " + file.name);
        row.append(remove);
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
    const active = state.attempts.find(attempt => attempt.status === "submitted");
    const savedDraft = state.attempts.find(attempt => attempt.status === "draft");
    if (savedDraft) draft = savedDraft.id;
    const canAnswer = student && state.editable && !state.completed && !active;
    const canUpload = student ? canAnswer : state.editable;
    const files = student ? savedDraft?.files || [] : state.files;
    fileRows(state.files, el("homework-materials"), !student && canUpload);
    fileRows(files, el("homework-response-files"), canAnswer);
    const draftPdf = photoPdfButton(savedDraft);
    el("homework-response-export").replaceChildren(...(draftPdf ? [draftPdf] : []));
    el("homework-student-draft").hidden = send.hidden = !canAnswer;
    drop.hidden = !canUpload || (!student && files.length >= MAX_DOCUMENTS);
    addPhoto.hidden = !canAnswer;
    el("homework-upload-label").textContent = student ? "Прикрепить файлы к ответу" : "Прикрепить материалы";
    el("homework-upload-help").textContent = student
      ? "Фото JPG и PNG без ограничения по количеству. До 5 документов PDF или DOCX. Каждый файл до 10 МиБ."
      : "До 5 файлов, каждый до 10 МиБ. PDF, DOCX, JPG или PNG.";
    const history = state.attempts.filter(item => item.status !== "draft");
    el("homework-attempt-history").hidden = !history.length;
    el("homework-attempts").replaceChildren(...history.map(item => {
      const article = node("article");
      const date = new Intl.DateTimeFormat("ru", { dateStyle: "short", timeStyle: "short" });
      const heading = node("strong", statuses[item.status] + " · " + date.format(item.submitted * 1000));
      const list = node("ul");
      fileRows(item.files, list, false);
      article.append(heading);
      if (item.comment) article.append(node("p", item.comment));
      if (item.files.length) article.append(list);
      const pdf = photoPdfButton(item);
      if (pdf) article.append(pdf);
      if (item.review) article.append(node("p", "Комментарий преподавателя — " + item.review));
      return article;
    }));
    review.hidden = student || !state.editable || !active;
    accept.onclick = () => check(active, "accepted");
    revise.onclick = () => check(active, "returned");
  }

  async function load() {
    state = await api(path);
    render();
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

  function addFiles(items) {
    const selected = [...items];
    if (!selected.length || busy || drop.hidden) return;
    void run(async () => {
      const existing = student ? state.attempts.find(item => item.id === draft)?.files || [] : state.files;
      const count = files => student ? files.filter(file => !isPhoto(file)).length : files.length;
      if (count(existing) + count(selected) > MAX_DOCUMENTS) {
        throw new Error(student ? "Можно прикрепить до пяти документов." : "Можно прикрепить до пяти файлов.");
      }
      if (selected.some(file => !file.size || file.size > MAX_SIZE)) throw new Error("Размер файла должен быть от 1 байта до 10 МиБ.");
      try {
        for (const file of selected) {
          const key = [file.name, file.lastModified, file.size].join("\n");
          const id = failedUploads.get(key) || uid();
          failedUploads.set(key, id);
          const headers = { "X-Desk-File-Name": encodeURIComponent(file.name) };
          if (student) headers["X-Desk-Attempt"] = draft;
          await upload(path + "/" + id + "?upload", file, headers,
            percent => { status.textContent = file.name + " · " + percent + "%"; });
          failedUploads.delete(key);
          changed = true;
        }
        status.textContent = "Файлы сохранены.";
      } finally {
        await load();
      }
    });
  }

  picker.onchange = () => {
    addFiles(picker.files);
    picker.value = "";
  };
  addPhoto.onclick = () => photoPicker.click();
  photoPicker.onchange = () => {
    addFiles(photoPicker.files);
    photoPicker.value = "";
  };
  drop.ondragover = event => event.preventDefault();
  drop.ondrop = event => { event.preventDefault(); addFiles(event.dataTransfer.files); };
  send.onclick = () => run(async () => {
    await api(path + "?submit", { attempt: draft, comment: comment.value });
    comment.value = "";
    changed = true;
    await load();
    status.textContent = "Работа отправлена на проверку.";
  });

  function check(attempt, decision) {
    void run(async () => {
      await api(path + "?review", {
        attempt: attempt.id, status: decision, comment: reviewText.value,
        due: decision === "returned" && revisedDue.value ? Math.floor(Date.parse(revisedDue.value) / 1000) : null,
      });
      reviewText.value = revisedDue.value = "";
      changed = true;
      await load();
      status.textContent = decision === "accepted" ? "Работа принята." : "Работа возвращена на доработку.";
    });
  }

  return async (task, forStudent, refresh) => {
    if (dialog.open) return;
    student = forStudent;
    path = "/api/" + (student ? "student" : "students") + "/homework/" + task.id + "/files";
    draft = uid();
    updateParent = refresh;
    changed = false;
    failedUploads = new Map();
    title.textContent = task.title || "Домашнее задание";
    el("homework-file-instructions").textContent = task.text;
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
