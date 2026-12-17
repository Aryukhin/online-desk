import { uid } from "./canvas.js";
import { upload } from "./homework-files.js";
import { renderRoute } from "./plan.js";

const el = id => document.getElementById(id);
const SELF_STUDY_FILE_TYPE = "application/vnd.online-desk.self-study-file";
const MAX_SIZE = 10 * 1024 * 1024;
const STATUS_LABELS = { done: "Пройдено", current: "Изучаю", next: "Впереди" };
const dateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium" });
const STORAGE_KEY = "desk-self-study-track";
let activeGeneration = 0;

export function clearSelfStudy() {
  activeGeneration += 1;
  sessionStorage.removeItem(STORAGE_KEY);
  for (const id of ["self-study-track-dialog", "self-study-topic-dialog"]) {
    const dialog = el(id);
    if (dialog?.open) dialog.close();
  }
  for (const id of [
    "self-study-track-form", "self-study-topic-form",
    "self-study-lib-link-form", "self-study-lib-file-form",
    "self-study-topic-link-form", "self-study-topic-file-form",
  ]) {
    const form = el(id);
    if (!form) continue;
    form.reset();
    for (const control of form.elements) control.disabled = false;
  }
  for (const id of [
    "self-study-track-title", "self-study-track-goal",
    "self-study-topic-title", "self-study-topic-description",
    "self-study-topic-notes", "self-study-topic-next-step", "self-study-topic-due",
  ]) {
    const field = el(id);
    if (field) field.value = "";
  }
  for (const id of [
    "self-study-tracks", "self-study-active-actions", "self-study-route",
    "self-study-materials-list", "self-study-topic-materials",
    "self-study-lib-link-topic", "self-study-lib-file-topic", "self-study-topic-position",
  ]) {
    const container = el(id);
    if (container) container.replaceChildren();
  }
  for (const id of [
    "self-study-active-goal", "self-study-topic-heading", "self-study-topic-delete-note",
    "self-study-topic-hint", "self-study-lib-file-status", "self-study-topic-file-status",
  ]) {
    const node = el(id);
    if (node) node.textContent = "";
  }
  for (const id of [
    "self-study-error", "self-study-materials-error", "self-study-track-error",
    "self-study-topic-error", "self-study-topic-materials-error",
  ]) {
    const banner = el(id);
    if (banner) {
      banner.textContent = "";
      banner.hidden = true;
    }
  }
  for (const id of [
    "self-study-active", "self-study-topic-materials-section",
    "self-study-lib-link-form", "self-study-lib-file-form",
    "self-study-topic-link-form", "self-study-topic-file-form",
  ]) {
    const section = el(id);
    if (section) section.hidden = true;
  }
}

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function action(label, onClick, className = "") {
  const button = node("button", label, className);
  button.type = "button";
  button.onclick = onClick;
  return button;
}

function errorText(error, fallback = "Нет связи с сервером.") {
  return error?.status ? error.message : fallback;
}

function safeHttpUrl(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed || !/^https?:\/\//i.test(trimmed)) return null;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

function formatDue(due) {
  if (!due) return "";
  const parsed = new Date(due + "T12:00:00");
  return Number.isFinite(parsed.getTime()) ? dateFormat.format(parsed) : due;
}

function nearestDue(topics) {
  let earliest = null;
  for (const topic of topics) {
    if (topic.status !== "done" && topic.due && (earliest === null || topic.due < earliest)) {
      earliest = topic.due;
    }
  }
  return earliest;
}

function uploadSelfStudyFile(metadata, file, progress) {
  const encoder = new TextEncoder();
  const encoded = encoder.encode(JSON.stringify({ ...metadata, filename: file.name }));
  const prefix = new DataView(new ArrayBuffer(4));
  prefix.setUint32(0, encoded.length);
  const body = new Blob([prefix.buffer, encoded, file], { type: SELF_STUDY_FILE_TYPE });
  return upload("/api/teacher/self-study/files", body, {}, progress);
}

export function showSelfStudy(initialData, api) {
  const gen = ++activeGeneration;
  const isActive = () => gen === activeGeneration;
  let state = {
    tracks: initialData.tracks || [],
    materials: initialData.materials || [],
  };
  let selectedTrackId = sessionStorage.getItem(STORAGE_KEY) || null;
  let libraryFilter = "all";
  let openTopicContext = null;

  const pageError = el("self-study-error");
  const tracksContainer = el("self-study-tracks");
  const activeSection = el("self-study-active");
  const activeGoal = el("self-study-active-goal");
  const activeActions = el("self-study-active-actions");
  const routePanel = el("self-study-route");
  const materialsList = el("self-study-materials-list");
  const materialsError = el("self-study-materials-error");

  const trackDialog = el("self-study-track-dialog");
  const trackForm = el("self-study-track-form");
  const trackHeading = el("self-study-track-heading");
  const trackTitle = el("self-study-track-title");
  const trackGoal = el("self-study-track-goal");
  const trackError = el("self-study-track-error");
  const trackCancel = el("self-study-track-cancel");

  const topicDialog = el("self-study-topic-dialog");
  const topicForm = el("self-study-topic-form");
  const topicHeading = el("self-study-topic-heading");
  const topicFields = el("self-study-topic-fields");
  const topicDeleteNote = el("self-study-topic-delete-note");
  const topicTitle = el("self-study-topic-title");
  const topicStatus = el("self-study-topic-status");
  const topicPosition = el("self-study-topic-position");
  const topicDue = el("self-study-topic-due");
  const topicDescription = el("self-study-topic-description");
  const topicNotes = el("self-study-topic-notes");
  const topicNextStep = el("self-study-topic-next-step");
  const topicHint = el("self-study-topic-hint");
  const topicError = el("self-study-topic-error");
  const topicRemove = el("self-study-topic-remove");
  const topicClose = el("self-study-topic-close");
  const topicSave = el("self-study-topic-save");
  const topicMaterialsSection = el("self-study-topic-materials-section");
  const topicMaterialsList = el("self-study-topic-materials");
  const topicMaterialsError = el("self-study-topic-materials-error");
  const topicLinkToggle = el("self-study-topic-add-link");
  const topicFileToggle = el("self-study-topic-add-file");
  const topicLinkForm = el("self-study-topic-link-form");
  const topicFileForm = el("self-study-topic-file-form");

  const libLinkToggle = el("self-study-lib-add-link");
  const libFileToggle = el("self-study-lib-add-file");
  const libLinkForm = el("self-study-lib-link-form");
  const libFileForm = el("self-study-lib-file-form");

  function setFeedback(target, text) {
    target.textContent = text;
    target.hidden = !text;
  }

  function findTrack(id) {
    return state.tracks.find(track => track.id === id) || null;
  }

  function ensureSelection() {
    if (selectedTrackId && findTrack(selectedTrackId)) return findTrack(selectedTrackId);
    selectedTrackId = state.tracks[0]?.id || null;
    if (selectedTrackId) sessionStorage.setItem(STORAGE_KEY, selectedTrackId);
    else sessionStorage.removeItem(STORAGE_KEY);
    return findTrack(selectedTrackId);
  }

  function selectTrack(id) {
    selectedTrackId = id;
    if (id) sessionStorage.setItem(STORAGE_KEY, id);
    else sessionStorage.removeItem(STORAGE_KEY);
    render();
  }

  function topicLookup() {
    const map = new Map();
    for (const track of state.tracks) {
      for (const topic of track.topics) {
        map.set(topic.id, { track, topic });
      }
    }
    return map;
  }

  function populateTopicSelect(select, preferredTopicId = "") {
    const currentValue = preferredTopicId !== undefined ? preferredTopicId : select.value;
    select.replaceChildren(new Option("Общая библиотека", ""));
    for (const track of state.tracks) {
      if (!track.topics.length) continue;
      const group = document.createElement("optgroup");
      group.label = track.title;
      for (const topic of track.topics) {
        group.append(new Option(topic.title, topic.id));
      }
      select.append(group);
    }
    select.value = currentValue && [...select.options].some(o => o.value === currentValue) ? currentValue : "";
  }

  function materialRow(material, scopeText, errorTarget) {
    const article = node("article", null, "school-entry self-study-material");
    const info = node("div", null, "self-study-material-body");
    const header = node("div", null, "self-study-material-head");
    header.append(node("strong", material.title));
    if (scopeText) header.append(node("span", scopeText, "self-study-badge"));
    info.append(header);
    if (material.description) info.append(node("p", material.description));
    if (material.kind === "link") {
      info.append(node("small", material.url));
    } else {
      const sizeKb = Math.max(1, Math.ceil((material.size || 0) / 1024));
      info.append(node("small", material.filename + " · " + sizeKb + " КБ"));
    }

    const controls = node("div", null, "school-task-actions");
    const safeHref = material.kind === "link" ? safeHttpUrl(material.url) : null;
    if (safeHref) {
      const link = node("a", "Открыть ↗", "cabinet-link small");
      link.href = safeHref;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.setAttribute("aria-label", "Открыть ссылку " + material.title);
      controls.append(link);
    } else if (material.kind === "file") {
      const link = node("a", "Скачать", "cabinet-link small");
      link.href = "/api/teacher/self-study/files/" + material.id;
      link.setAttribute("aria-label", "Скачать " + material.filename);
      controls.append(link);
    }
    const remove = action("Удалить", async () => {
      remove.disabled = true;
      setFeedback(errorTarget, "");
      try {
        const updated = await api("/api/teacher/self-study/materials/" + material.id + "/delete", {});
        if (!isActive()) return;
        state = { tracks: updated.tracks, materials: updated.materials };
        renderMaterialsOnly();
      } catch (error) {
        if (!isActive()) return;
        setFeedback(errorTarget, errorText(error, "Не удалось удалить материал."));
        remove.disabled = false;
      }
    }, "small");
    remove.setAttribute("aria-label", "Удалить материал " + material.title);
    controls.append(remove);
    article.append(info, controls);
    return article;
  }

  function renderTopicMaterials() {
    if (!openTopicContext || !openTopicContext.topicId) {
      topicMaterialsSection.hidden = true;
      return;
    }
    topicMaterialsSection.hidden = false;
    const attached = state.materials.filter(m => m.topicId === openTopicContext.topicId);
    if (!attached.length) {
      topicMaterialsList.replaceChildren(node("p", "К этой теме пока не прикреплены материалы."));
    } else {
      topicMaterialsList.replaceChildren(
        ...attached.map(item => materialRow(item, "", topicMaterialsError)),
      );
    }
  }

  function renderMaterialsLibrary() {
    const lookup = topicLookup();
    const selectedTrack = ensureSelection();
    const selectedTopicIds = new Set((selectedTrack?.topics || []).map(t => t.id));
    for (const btn of document.querySelectorAll("[data-self-study-filter]")) {
      const value = btn.dataset.selfStudyFilter;
      btn.setAttribute("aria-pressed", String(value === libraryFilter));
      if (value === "track") btn.hidden = !selectedTrack;
    }
    if (libraryFilter === "track" && !selectedTrack) libraryFilter = "all";

    const filtered = state.materials.filter(item => {
      if (libraryFilter === "general") return item.topicId === null;
      if (libraryFilter === "track") return item.topicId !== null && selectedTopicIds.has(item.topicId);
      return true;
    });

    if (!filtered.length) {
      const empty = libraryFilter === "general"
        ? "В общей библиотеке пока нет материалов."
        : libraryFilter === "track"
          ? "К темам этого направления пока не прикреплены материалы."
          : "Добавьте полезные ссылки или загрузите файлы — они доступны только вам.";
      materialsList.replaceChildren(node("p", empty));
    } else {
      materialsList.replaceChildren(...filtered.map(item => {
        const owner = item.topicId ? lookup.get(item.topicId) : null;
        const scope = owner ? owner.track.title + " · " + owner.topic.title : "Общая библиотека";
        return materialRow(item, scope, materialsError);
      }));
    }

    populateTopicSelect(el("self-study-lib-link-topic"), el("self-study-lib-link-topic").value);
    populateTopicSelect(el("self-study-lib-file-topic"), el("self-study-lib-file-topic").value);
  }

  function renderMaterialsOnly() {
    renderMaterialsLibrary();
    renderTopicMaterials();
    const track = ensureSelection();
    if (track) renderActiveRoute(track, null);
  }

  function renderActiveRoute(track, finishedId) {
    activeSection.hidden = !track;
    if (!track) return;
    activeGoal.textContent = track.goal || "";
    activeGoal.hidden = !track.goal;

    const currentIndex = track.topics.findIndex(item => item.status === "current");
    const buttons = [];
    if (currentIndex !== -1) {
      buttons.push(action("Продолжить", () => openTopicDialog(track.id, currentIndex), "primary small"));
    }
    buttons.push(
      action("Изменить направление", () => openTrackDialog(track), "small"),
      action("Удалить направление", () => confirmDeleteTrack(track), "small"),
    );
    activeActions.replaceChildren(...buttons);

    const counts = new Map();
    for (const item of state.materials) {
      if (item.topicId) counts.set(item.topicId, (counts.get(item.topicId) || 0) + 1);
    }

    renderRoute(routePanel, {
      topics: track.topics,
      heading: track.title,
      statusLabels: STATUS_LABELS,
      emptyText: "Добавьте первую тему этого направления, чтобы начать маршрут.",
      addLabel: track.topics.length ? "Добавить тему" : "Добавить первую тему",
      canAdd: true,
      finishedId,
      onOpen: index => openTopicDialog(track.id, index),
      onAdd: () => openTopicDialog(track.id, track.topics.length),
      topicMeta: topic => {
        const parts = [];
        if (topic.due) parts.push("до " + formatDue(topic.due));
        const matCount = counts.get(topic.id) || 0;
        if (matCount) parts.push("материалов: " + matCount);
        const summary = topic.nextStep
          ? "Следующий шаг: " + topic.nextStep
          : topic.description;
        return { badge: parts.join(" · "), summary };
      },
    });
  }

  function renderTracksOverview() {
    const selected = ensureSelection();
    if (!state.tracks.length) {
      const empty = node("div", null, "empty");
      empty.append(
        node("h2", "Пока нет направлений"),
        node("p", "Создайте первое направление самообразования — например, «Английский» или «Методика преподавания»."),
        action("Создать направление", () => openTrackDialog(null), "primary"),
      );
      tracksContainer.replaceChildren(empty);
      return;
    }

    tracksContainer.replaceChildren(...state.tracks.map(track => {
      const isSelected = selected?.id === track.id;
      const done = track.topics.filter(t => t.status === "done").length;
      const total = track.topics.length;
      const currentIndex = track.topics.findIndex(t => t.status === "current");
      const current = currentIndex !== -1 ? track.topics[currentIndex] : null;
      const due = nearestDue(track.topics);

      const card = node("article", null, "school-panel self-study-track" + (isSelected ? " selected" : ""));
      card.dataset.track = track.id;
      const top = node("div", null, "self-study-track-top");
      top.append(node("h3", track.title));
      const countText = !total
        ? "Тем пока нет"
        : done === total
          ? "Все темы пройдены (" + done + " из " + total + ")"
          : "Пройдено " + done + " из " + total;
      top.append(node("span", countText, "self-study-badge"));
      card.append(top);
      if (track.goal) card.append(node("p", "Цель: " + track.goal, "self-study-goal"));

      const meta = node("div", null, "self-study-track-meta");
      if (current) {
        meta.append(node("p", "Изучаю: " + current.title, "self-study-current"));
      } else if (!total) {
        meta.append(node("p", "Добавьте первую тему, чтобы построить маршрут."));
      } else {
        meta.append(node("p", "Все запланированные темы пройдены."));
      }
      if (due) {
        meta.append(node("small", "Ближайший срок: " + formatDue(due)));
      }
      card.append(meta);

      const controls = node("div", null, "self-study-track-actions");
      if (current) {
        const resume = action("Продолжить", () => {
          selectTrack(track.id);
          openTopicDialog(track.id, currentIndex);
        }, isSelected ? "primary small" : "small");
        resume.setAttribute("aria-label", "Продолжить направление " + track.title);
        controls.append(resume);
      } else if (!total) {
        const addFirst = action("Добавить первую тему", () => {
          selectTrack(track.id);
          openTopicDialog(track.id, 0);
        }, isSelected ? "primary small" : "small");
        controls.append(addFirst);
      }
      const openRoute = action(isSelected ? "Выбрано" : "Открыть маршрут", () => {
        selectTrack(track.id);
        activeSection.scrollIntoView({ block: "nearest" });
      }, "small");
      openRoute.setAttribute("aria-pressed", String(isSelected));
      controls.append(openRoute);
      controls.append(
        action("Изменить", () => openTrackDialog(track), "small quiet"),
        action("Удалить", () => confirmDeleteTrack(track), "small quiet"),
      );
      card.append(controls);
      return card;
    }));
  }

  function render(finishedId = null) {
    renderTracksOverview();
    const track = ensureSelection();
    renderActiveRoute(track, finishedId);
    renderMaterialsLibrary();
    if (topicDialog.open) renderTopicMaterials();
  }

  async function confirmDeleteTrack(track) {
    if (!window.confirm(`Удалить направление «${track.title}»? Прикреплённые материалы останутся в библиотеке.`)) return;
    setFeedback(pageError, "");
    try {
      const updated = await api("/api/teacher/self-study/tracks/" + track.id + "/delete", {});
      if (!isActive()) return;
      state = { tracks: updated.tracks, materials: updated.materials };
      if (selectedTrackId === track.id) selectedTrackId = null;
      render();
    } catch (error) {
      if (!isActive()) return;
      setFeedback(pageError, errorText(error, "Не удалось удалить направление."));
    }
  }

  let editingTrackId = null;
  function openTrackDialog(track) {
    editingTrackId = track?.id || null;
    trackHeading.textContent = track ? "Изменить направление" : "Новое направление";
    trackTitle.value = track?.title || "";
    trackGoal.value = track?.goal || "";
    setFeedback(trackError, "");
    trackDialog.showModal();
    trackTitle.focus();
  }

  trackCancel.onclick = () => trackDialog.close();
  trackForm.noValidate = true;
  trackForm.onsubmit = async event => {
    event.preventDefault();
    const title = trackTitle.value.trim();
    if (!title) {
      setFeedback(trackError, "Введите название направления.");
      trackTitle.focus();
      return;
    }
    const currentTrack = editingTrackId ? findTrack(editingTrackId) : null;
    if (editingTrackId && !currentTrack) {
      setFeedback(trackError, "Направление изменилось или было удалено. Обновите страницу.");
      return;
    }
    const payload = currentTrack
      ? { id: currentTrack.id, revision: currentTrack.revision, title, goal: trackGoal.value.trim() }
      : { id: uid(), revision: 0, title, goal: trackGoal.value.trim(), topics: [] };
    const controls = [...trackForm.elements];
    controls.forEach(c => { c.disabled = true; });
    setFeedback(trackError, "");
    try {
      const updated = await api("/api/teacher/self-study/tracks", payload);
      if (!isActive()) return;
      state = { tracks: updated.tracks, materials: updated.materials };
      selectedTrackId = updated.track.id;
      sessionStorage.setItem(STORAGE_KEY, selectedTrackId);
      trackDialog.close();
      render();
    } catch (error) {
      if (!isActive()) return;
      setFeedback(trackError, errorText(error, "Не удалось сохранить направление."));
    } finally {
      if (isActive()) controls.forEach(c => { c.disabled = false; });
    }
  };

  function openTopicDialog(trackId, index) {
    const track = findTrack(trackId);
    if (!track) return;
    const topic = track.topics[index] || null;
    const dialogToken = Symbol("topic-dialog");
    openTopicContext = { trackId, topicId: topic?.id || null, index, token: dialogToken };
    let deleting = false;
    let busy = false;

    const heading = topic ? topic.title : "Новая тема";
    topicHeading.textContent = heading;
    topicFields.hidden = false;
    topicDeleteNote.hidden = true;
    topicRemove.hidden = !topic;
    topicSave.className = "primary";
    topicSave.textContent = "Сохранить";
    topicClose.textContent = "Отмена";
    setFeedback(topicError, "");
    setFeedback(topicMaterialsError, "");
    topicLinkForm.hidden = true;
    topicFileForm.hidden = true;
    topicLinkForm.reset();
    topicFileForm.reset();
    for (const control of topicLinkForm.elements) control.disabled = false;
    for (const control of topicFileForm.elements) control.disabled = false;
    el("self-study-topic-file-status").textContent = "";

    topicTitle.value = topic?.title || "";
    topicDescription.value = topic?.description || "";
    topicNotes.value = topic?.notes || "";
    topicNextStep.value = topic?.nextStep || "";
    topicDue.value = topic?.due || "";

    const otherCurrent = track.topics.find(item => item !== topic && item.status === "current");
    const anotherNext = track.topics.some(item => item !== topic && item.status === "next");
    topicStatus.value = topic?.status || (otherCurrent ? "next" : "current");
    topicStatus.options[0].disabled = !otherCurrent && !anotherNext;

    topicPosition.replaceChildren();
    for (let i = 0; i < track.topics.length + (topic ? 0 : 1); i++) {
      topicPosition.add(new Option(String(i + 1)));
    }
    topicPosition.selectedIndex = Math.min(index, topicPosition.options.length - 1);

    topicStatus.onchange = () => {
      topicHint.textContent = topicStatus.value === "current" && otherCurrent
        ? "Предыдущая текущая тема перейдёт в статус «Впереди»."
        : topicStatus.value !== "current" && !otherCurrent && anotherNext
          ? "Текущей станет первая тема со статусом «Впереди»."
          : "Все записи и материалы видны только преподавателю.";
    };
    topicStatus.onchange();

    renderTopicMaterials();

    topicClose.onclick = () => {
      if (deleting) {
        deleting = false;
        topicHeading.textContent = heading;
        topicFields.hidden = false;
        topicDeleteNote.hidden = true;
        topicRemove.hidden = false;
        topicSave.className = "primary";
        topicSave.textContent = "Сохранить";
        topicMaterialsSection.hidden = false;
        setFeedback(topicError, "");
        topicTitle.focus();
        return;
      }
      topicDialog.close();
    };
    topicDialog.oncancel = event => { if (busy) event.preventDefault(); };
    topicDialog.onclose = () => { openTopicContext = null; };

    topicRemove.onclick = () => {
      deleting = true;
      topicHeading.textContent = "Удалить тему?";
      topicFields.hidden = true;
      topicMaterialsSection.hidden = true;
      topicDeleteNote.textContent = `Тема «${topic.title}» будет удалена. Прикреплённые к ней материалы останутся в библиотеке.`;
      topicDeleteNote.hidden = false;
      topicRemove.hidden = true;
      topicSave.textContent = "Удалить тему";
      topicSave.className = "danger";
      setFeedback(topicError, "");
      topicClose.focus();
    };

    topicForm.noValidate = true;
    topicForm.onsubmit = async event => {
      event.preventDefault();
      if (busy) return;
      if (!deleting && !topicTitle.value.trim()) {
        setFeedback(topicError, "Введите название темы.");
        topicTitle.focus();
        return;
      }
      const currentTrack = findTrack(trackId);
      if (!currentTrack) return;
      const id = topic?.id || uid();
      busy = true;
      setFeedback(topicError, "");
      const controls = [...topicForm.elements];
      controls.forEach(c => { c.disabled = true; });
      try {
        const updated = deleting
          ? await api(`/api/teacher/self-study/tracks/${currentTrack.id}/topics/${topic.id}/delete`, {
              revision: currentTrack.revision,
            })
          : await api(`/api/teacher/self-study/tracks/${currentTrack.id}/topics`, {
              revision: currentTrack.revision,
              id,
              title: topicTitle.value.trim(),
              description: topicDescription.value.trim(),
              notes: topicNotes.value.trim(),
              nextStep: topicNextStep.value.trim(),
              status: topicStatus.value,
              due: topicDue.value || null,
              position: topicPosition.selectedIndex,
            });
        if (!isActive()) return;
        state = { tracks: updated.tracks, materials: updated.materials };
        topicDialog.close();
        render(topic?.status !== "done" && !deleting ? id : null);
        const target = deleting
          ? updated.track.topics[Math.min(index, updated.track.topics.length - 1)]?.id
          : id;
        routePanel.querySelector(target ? '[data-topic="' + target + '"]' : ".plan-add")?.focus();
      } catch (error) {
        if (!isActive()) return;
        setFeedback(topicError, errorText(error, "Не удалось сохранить тему."));
      } finally {
        busy = false;
        if (isActive()) controls.forEach(c => { c.disabled = false; });
      }
    };

    topicDialog.showModal();
    topicDialog.scrollTop = 0;
    topicTitle.focus();
  }

  function wireLinkForm(form, { titleId, urlId, descId, topicIdGetter, contextTokenGetter = null, errorTarget, onSaved }) {
    form.noValidate = true;
    form.onsubmit = async event => {
      event.preventDefault();
      const titleInput = el(titleId);
      const urlInput = el(urlId);
      const descInput = el(descId);
      const title = titleInput.value.trim();
      const url = urlInput.value.trim();
      if (!title) {
        setFeedback(errorTarget, "Введите название ссылки.");
        titleInput.focus();
        return;
      }
      if (!url || !safeHttpUrl(url)) {
        setFeedback(errorTarget, "Разрешены только корректные ссылки с адресом http:// или https://.");
        urlInput.focus();
        return;
      }
      const initiatorToken = contextTokenGetter ? contextTokenGetter() : null;
      const sameForm = () => isActive() && (!contextTokenGetter || contextTokenGetter() === initiatorToken);
      const controls = [...form.elements];
      controls.forEach(c => { c.disabled = true; });
      setFeedback(errorTarget, "");
      try {
        const updated = await api("/api/teacher/self-study/links", {
          id: uid(),
          topicId: topicIdGetter() || null,
          title,
          description: descInput.value.trim(),
          url,
        });
        if (!isActive()) return;
        state = { tracks: updated.tracks, materials: updated.materials };
        if (sameForm()) {
          form.reset();
          form.hidden = true;
        }
        onSaved();
      } catch (error) {
        if (sameForm()) {
          setFeedback(errorTarget, errorText(error, "Не удалось сохранить ссылку."));
        } else if (isActive()) {
          setFeedback(materialsError, errorText(error, "Не удалось сохранить ссылку."));
        }
      } finally {
        if (sameForm()) controls.forEach(c => { c.disabled = false; });
      }
    };
  }

  function wireFileForm(form, { fileId, titleId, descId, statusId, topicIdGetter, contextTokenGetter = null, errorTarget, onSaved }) {
    const fileInput = el(fileId);
    const titleInput = el(titleId);
    const descInput = el(descId);
    const statusNode = el(statusId);
    fileInput.onchange = () => {
      const file = fileInput.files[0];
      if (file && !titleInput.value.trim()) {
        titleInput.value = file.name.replace(/\.[^.]+$/, "") || file.name;
      }
    };
    form.noValidate = true;
    form.onsubmit = async event => {
      event.preventDefault();
      const file = fileInput.files[0];
      if (!file) {
        setFeedback(errorTarget, "Выберите файл PDF, DOCX, PNG или JPEG.");
        fileInput.focus();
        return;
      }
      if (!file.size || file.size > MAX_SIZE) {
        setFeedback(errorTarget, "Размер файла должен быть от 1 байта до 10 МиБ.");
        return;
      }
      const title = titleInput.value.trim() || file.name;
      const initiatorToken = contextTokenGetter ? contextTokenGetter() : null;
      const sameForm = () => isActive() && (!contextTokenGetter || contextTokenGetter() === initiatorToken);
      const controls = [...form.elements];
      controls.forEach(c => { c.disabled = true; });
      setFeedback(errorTarget, "");
      statusNode.textContent = "Загрузка…";
      try {
        const updated = await uploadSelfStudyFile(
          {
            id: uid(),
            topicId: topicIdGetter() || null,
            title,
            description: descInput.value.trim(),
          },
          file,
          percent => { if (sameForm()) statusNode.textContent = "Загрузка · " + percent + "%"; },
        );
        if (!isActive()) return;
        state = { tracks: updated.tracks, materials: updated.materials };
        if (sameForm()) {
          form.reset();
          form.hidden = true;
        }
        onSaved();
      } catch (error) {
        if (sameForm()) {
          setFeedback(errorTarget, errorText(error, "Не удалось загрузить файл."));
        } else if (isActive()) {
          setFeedback(materialsError, errorText(error, "Не удалось загрузить файл."));
        }
      } finally {
        if (sameForm()) {
          statusNode.textContent = "";
          controls.forEach(c => { c.disabled = false; });
        }
      }
    };
  }

  el("self-study-new-track").onclick = () => openTrackDialog(null);

  libLinkToggle.onclick = () => {
    const next = libLinkForm.hidden;
    libLinkForm.hidden = !next;
    libFileForm.hidden = true;
    setFeedback(materialsError, "");
    if (next) {
      populateTopicSelect(el("self-study-lib-link-topic"), "");
      el("self-study-lib-link-title").focus();
    }
  };
  el("self-study-lib-link-cancel").onclick = () => { libLinkForm.hidden = true; };

  libFileToggle.onclick = () => {
    const next = libFileForm.hidden;
    libFileForm.hidden = !next;
    libLinkForm.hidden = true;
    setFeedback(materialsError, "");
    if (next) {
      populateTopicSelect(el("self-study-lib-file-topic"), "");
      el("self-study-lib-file-input").focus();
    }
  };
  el("self-study-lib-file-cancel").onclick = () => { libFileForm.hidden = true; };

  topicLinkToggle.onclick = () => {
    const next = topicLinkForm.hidden;
    topicLinkForm.hidden = !next;
    topicFileForm.hidden = true;
    setFeedback(topicMaterialsError, "");
    if (next) el("self-study-topic-link-title").focus();
  };
  el("self-study-topic-link-cancel").onclick = () => { topicLinkForm.hidden = true; };

  topicFileToggle.onclick = () => {
    const next = topicFileForm.hidden;
    topicFileForm.hidden = !next;
    topicLinkForm.hidden = true;
    setFeedback(topicMaterialsError, "");
    if (next) el("self-study-topic-file-input").focus();
  };
  el("self-study-topic-file-cancel").onclick = () => { topicFileForm.hidden = true; };

  for (const btn of document.querySelectorAll("[data-self-study-filter]")) {
    btn.onclick = () => {
      libraryFilter = btn.dataset.selfStudyFilter;
      renderMaterialsLibrary();
    };
  }

  wireLinkForm(libLinkForm, {
    titleId: "self-study-lib-link-title",
    urlId: "self-study-lib-link-url",
    descId: "self-study-lib-link-desc",
    topicIdGetter: () => el("self-study-lib-link-topic").value || null,
    errorTarget: materialsError,
    onSaved: renderMaterialsOnly,
  });

  wireFileForm(libFileForm, {
    fileId: "self-study-lib-file-input",
    titleId: "self-study-lib-file-title",
    descId: "self-study-lib-file-desc",
    statusId: "self-study-lib-file-status",
    topicIdGetter: () => el("self-study-lib-file-topic").value || null,
    errorTarget: materialsError,
    onSaved: renderMaterialsOnly,
  });

  wireLinkForm(topicLinkForm, {
    titleId: "self-study-topic-link-title",
    urlId: "self-study-topic-link-url",
    descId: "self-study-topic-link-desc",
    topicIdGetter: () => openTopicContext?.topicId || null,
    contextTokenGetter: () => openTopicContext?.token || null,
    errorTarget: topicMaterialsError,
    onSaved: renderMaterialsOnly,
  });

  wireFileForm(topicFileForm, {
    fileId: "self-study-topic-file-input",
    titleId: "self-study-topic-file-title",
    descId: "self-study-topic-file-desc",
    statusId: "self-study-topic-file-status",
    topicIdGetter: () => openTopicContext?.topicId || null,
    contextTokenGetter: () => openTopicContext?.token || null,
    errorTarget: topicMaterialsError,
    onSaved: renderMaterialsOnly,
  });

  setFeedback(pageError, "");
  setFeedback(materialsError, "");
  libLinkForm.hidden = true;
  libFileForm.hidden = true;
  render();
}
