const DEFAULT_FONT_SIZE = 23;
const GRID = 28;
const MIN_SCALE = 0.1;
const MAX_SCALE = 5;
const PALM_COOLDOWN_MS = 700;
const MINIMAP_VISIBLE_MS = 1800;
const SHAPES = new Set(["line", "arrow", "rect", "ellipse"]);

export function uid() {
  if (globalThis.crypto?.randomUUID) return crypto.randomUUID();
  const bytes = new Uint8Array(16);
  if (globalThis.crypto?.getRandomValues) crypto.getRandomValues(bytes);
  else for (let i = 0; i < 16; i++) bytes[i] = Math.floor(Math.random() * 256);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function round(n) {
  return Math.round(n * 10) / 10;
}

function distance(a, b) {
  return Math.hypot(a[0] - b[0], a[1] - b[1]);
}

function midpoint(a, b) {
  return [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
}

function segmentDistance([x, y], [ax, ay], [bx, by]) {
  const dx = bx - ax;
  const dy = by - ay;
  const length = dx * dx + dy * dy;
  const fraction = length === 0 ? 0 : Math.max(0, Math.min(1, ((x - ax) * dx + (y - ay) * dy) / length));
  return Math.hypot(x - ax - fraction * dx, y - ay - fraction * dy);
}

function boxesIntersect(a, b) {
  return a[0] <= b[2] && a[2] >= b[0] && a[1] <= b[3] && a[3] >= b[1];
}

function textFont(size = DEFAULT_FONT_SIZE) {
  return `${size}px system-ui, -apple-system, sans-serif`;
}

function lineHeight(size = DEFAULT_FONT_SIZE) {
  return Math.round(size * 1.35);
}

function isPinnedImage(value) {
  return value?.type === "image" && value.pinned === true;
}

export class BoardCanvas {
  constructor(canvas, callbacks) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.overlay = document.getElementById("canvas-overlay");
    this.overlayCtx = this.overlay.getContext("2d");
    this.callbacks = callbacks;
    this.camera = { x: 0, y: 0, scale: 1 };
    this.tool = "pen";
    this.color = "#17253d";
    this.width = 4;
    this.fontSize = DEFAULT_FONT_SIZE;
    this.grid = "dots";
    this.activePenId = null;
    this.penDetected = false;
    this.lastPenUp = -Infinity;
    this.objects = new Map();
    this.sceneAdditions = [];
    this.previews = [];
    this.cursors = new Map();
    this.lasers = [];
    this.localLaser = null;
    this.imageCache = new Map();
    this.boundsCache = new WeakMap();
    this.minimap = document.getElementById("minimap");
    this.touchPointers = new Map();
    this.selection = new Set();
    this.space = false;
    this.readOnly = false;
    this.setNavigationGestures(false);
    this.setTool("pen");
    this.emitSelection();
    new ResizeObserver(() => this.resize()).observe(canvas);
    for (const [event, method] of Object.entries({
      pointerdown: "down", pointermove: "move", pointerup: "finish",
      pointercancel: "cancelPointer", lostpointercapture: "lostCapture", dblclick: "editText",
    })) canvas.addEventListener(event, (e) => this[method](e));
    for (const [type, method] of Object.entries({
      pointermove: "move", pointerup: "finish", pointercancel: "cancelPointer",
    })) {
      window.addEventListener(type, (event) => {
        if (event.target !== canvas && (this.drag?.pointer === event.pointerId ||
            this.activePenId === event.pointerId || this.touchPointers.has(event.pointerId))) {
          this[method](event);
        }
      });
    }
    for (const type of ["touchstart", "touchmove"]) {
      canvas.addEventListener(type, (event) => {
        if (event.cancelable) event.preventDefault();
      }, { passive: false });
    }
    window.addEventListener("scroll", () => { this.rect = null; }, { capture: true, passive: true });
    canvas.addEventListener("pointerleave", () => this.callbacks.cursor?.(null));
    canvas.addEventListener("wheel", (event) => {
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 18 : event.deltaMode === 2 ? this.height : 1;
      const delta = Math.max(-120, Math.min(120, event.deltaY * unit));
      if (delta) this.zoom(Math.exp(-delta * 0.008), this.screen(event, true));
    }, { passive: false });
    canvas.addEventListener("contextmenu", (event) => event.preventDefault());
  }

  resize() {
    this.rect = this.canvas.getBoundingClientRect();
    const { width, height } = this.rect;
    const ratio = Math.min(3, window.devicePixelRatio || 1);
    if (width === this.widthPx && height === this.height && ratio === this.ratio) return;
    this.widthPx = width;
    this.height = height;
    this.ratio = ratio;
    for (const layer of [this.canvas, this.overlay]) {
      layer.width = Math.round(width * ratio);
      layer.height = Math.round(height * ratio);
    }
    this.drawSoon(true);
  }

  content(objects, previews, cursors = [], lasers = []) {
    const changed = objects !== this.objects;
    this.objects = objects;
    this.previews = previews;
    this.updateCursors(cursors);
    this.lasers = lasers;
    if (changed) {
      if (this.drag?.kind === "resize" && isPinnedImage(objects.get(this.drag.id)?.value)) {
        this.abort();
      } else if (this.drag?.kind === "move") {
        const items = this.drag.items.filter((item) => !isPinnedImage(objects.get(item.id)?.value));
        if (!items.length) {
          this.abort();
        } else if (items.length !== this.drag.items.length) {
          this.drag.items = items;
          this.drag.ids = new Set(items.map((item) => item.id));
        }
      }
      const hadSelection = this.selection.size > 0;
      for (const id of this.selection) {
        if (!objects.has(id)) {
          this.selection.delete(id);
        }
      }
      if (this.selection.size > 1) {
        for (const id of this.selection) {
          if (isPinnedImage(objects.get(id)?.value)) {
            this.selection.delete(id);
          }
        }
      }
      if (hadSelection) this.emitSelection();
    }
    this.drawSoon(changed);
  }

  addStroke(item) {
    this.objects.set(item.id, item);
    this.sceneAdditions.push(item.value);
    this.drawSoon();
  }

  setGrid(mode) {
    this.grid = mode;
    this.drawSoon(true);
  }

  setReadOnly(enabled) {
    const next = Boolean(enabled);
    if (this.readOnly === next) return;
    this.readOnly = next;
    this.canvas.toggleAttribute("data-read-only", this.readOnly);
    if (this.readOnly) {
      this.abort();
      this.select([]);
      if (this.tool !== "hand" && this.tool !== "laser") this.setTool("hand");
    }
  }

  setNavigationGestures(enabled) {
    this.navigationGestures = enabled;
    this.canvas.toggleAttribute("data-navigation-gestures", enabled);
  }

  setTool(tool) {
    if (this.readOnly && tool !== "hand" && tool !== "laser") tool = "hand";
    this.abort();
    this.tool = tool;
    if (tool === "pen" || tool === "highlighter") this.inkTool = tool;
    this.canvas.dataset.tool = tool;
    if (tool !== "select") this.select([]);
  }

  select(ids) {
    const next = ids ? (Array.isArray(ids) || ids instanceof Set ? [...ids] : [ids]) : [];
    this.selection = new Set(next.filter((id) => id && this.objects.has(id)));
    this.emitSelection();
    this.drawSoon(true);
  }

  emitSelection() {
    const items = [...this.selection].map((id) => this.objects.get(id)).filter(Boolean);
    this.callbacks.selected?.(items);
  }

  screen(event, refresh = false) {
    if (refresh || !this.rect) this.rect = this.canvas.getBoundingClientRect();
    const rect = this.rect;
    return [event.clientX - rect.left, event.clientY - rect.top];
  }

  world([x, y]) {
    const camera = this.camera;
    return [round((x - camera.x) / camera.scale), round((y - camera.y) / camera.scale)];
  }

  worldToScreen([wx, wy]) {
    return [wx * this.camera.scale + this.camera.x, wy * this.camera.scale + this.camera.y];
  }

  center() {
    return [(this.widthPx || 800) / 2, (this.height || 600) / 2];
  }

  getViewBox() {
    const [left, top] = this.world([0, 0]);
    const [right, bottom] = this.world([this.widthPx || 800, this.height || 600]);
    return { left, top, right, bottom };
  }

  fitBox(box, pad = 24) {
    if (!this.widthPx || !this.height) return;
    const bw = Math.max(1, box.right - box.left);
    const bh = Math.max(1, box.bottom - box.top);
    const w = Math.max(1, this.widthPx - pad * 2);
    const h = Math.max(1, this.height - pad * 2);
    const scale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, w / bw, h / bh));
    this.camera = {
      x: this.widthPx / 2 - (box.left + box.right) / 2 * scale,
      y: this.height / 2 - (box.top + box.bottom) / 2 * scale,
      scale,
    };
    this.callbacks.zoomed?.(scale);
    this.drawSoon(true);
  }

  setCamera(cam) {
    if (!cam || !Number.isFinite(cam.x) || !Number.isFinite(cam.y) || !Number.isFinite(cam.scale)) return;
    this.camera = {
      x: cam.x,
      y: cam.y,
      scale: Math.max(MIN_SCALE, Math.min(MAX_SCALE, cam.scale)),
    };
    this.callbacks.zoomed?.(this.camera.scale);
    this.drawSoon(true);
  }

  zoom(factor, point = this.center()) {
    const anchor = this.world(point);
    const scale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, this.camera.scale * factor));
    this.camera = { x: point[0] - anchor[0] * scale, y: point[1] - anchor[1] * scale, scale };
    this.callbacks.zoomed?.(scale);
    this.cameraMoved();
    this.drawSoon(true);
  }

  fit() {
    const boxes = [...this.objects.values()].map(({ value }) => this.bounds(value));
    if (!boxes.length) {
      this.camera = { x: 0, y: 0, scale: 1 };
      this.callbacks.zoomed?.(1);
      this.cameraMoved();
      this.drawSoon(true);
      return;
    }
    const bounds = boxes.reduce((result, box) => [
      Math.min(result[0], box[0]), Math.min(result[1], box[1]),
      Math.max(result[2], box[2]), Math.max(result[3], box[3]),
    ]);
    const trayEl = this.canvas.parentElement?.querySelector(".tool-tray");
    const tray = trayEl ? trayEl.getBoundingClientRect() : { width: 0, height: 0 };
    const [left, top] = this.widthPx > 710 ? [tray.width + 30, 20] : [12, tray.height + 16];
    const width = Math.max(1, this.widthPx - left - 12);
    const height = Math.max(1, this.height - top - 48);
    const scale = Math.max(MIN_SCALE, Math.min(1, width / (bounds[2] - bounds[0] + 30), height / (bounds[3] - bounds[1] + 30)));
    this.camera = {
      x: left + width / 2 - (bounds[0] + bounds[2]) / 2 * scale,
      y: top + height / 2 - (bounds[1] + bounds[3]) / 2 * scale,
      scale,
    };
    this.callbacks.zoomed?.(scale);
    this.cameraMoved();
    this.drawSoon(true);
  }

  cameraMoved() {
    if (this.minimap) {
      this.minimap.hidden = false;
      clearTimeout(this.minimapTimer);
      this.minimapTimer = setTimeout(() => { this.minimap.hidden = true; }, MINIMAP_VISIBLE_MS);
    }
    this.callbacks.cameraMoved?.();
  }

  drawSoon(scene = false) {
    this.sceneDirty ||= scene;
    if (this.frame) return;
    this.frame = requestAnimationFrame(() => {
      this.frame = 0;
      this.draw();
    });
  }

  drawBackground(ctx, widthPx, height, camera, mode = this.grid) {
    const { x, y, scale } = camera;
    if (mode === "blank") return;
    ctx.save();
    const step = GRID * scale;
    const major = GRID * 5 * scale;

    if (mode === "dots") {
      const r = Math.max(0.8, Math.min(3.2, 1.25 * scale));
      if (step >= 6) {
        const alpha = Math.min(1, (step - 6) / 8);
        ctx.fillStyle = `rgba(165, 184, 214, ${alpha.toFixed(3)})`;
        ctx.beginPath();
        const c0 = Math.floor(-x / step);
        const c1 = Math.ceil((widthPx - x) / step);
        const r0 = Math.floor(-y / step);
        const r1 = Math.ceil((height - y) / step);
        for (let i = c0; i <= c1; i++) {
          const px = x + i * step;
          for (let j = r0; j <= r1; j++) {
            const py = y + j * step;
            ctx.moveTo(px + r, py);
            ctx.arc(px, py, r, 0, Math.PI * 2);
          }
        }
        ctx.fill();
      } else if (major >= 8) {
        const mr = Math.max(1, Math.min(3.2, 1.5 * scale));
        ctx.fillStyle = "rgba(155, 176, 210, 0.85)";
        ctx.beginPath();
        const c0 = Math.floor(-x / major);
        const c1 = Math.ceil((widthPx - x) / major);
        const r0 = Math.floor(-y / major);
        const r1 = Math.ceil((height - y) / major);
        for (let i = c0; i <= c1; i++) {
          const px = x + i * major;
          for (let j = r0; j <= r1; j++) {
            const py = y + j * major;
            ctx.moveTo(px + mr, py);
            ctx.arc(px, py, mr, 0, Math.PI * 2);
          }
        }
        ctx.fill();
      }
    } else if (mode === "grid") {
      if (step >= 5) {
        const alpha = Math.min(1, (step - 5) / 9);
        ctx.strokeStyle = `rgba(176, 196, 226, ${(0.78 * alpha).toFixed(3)})`;
        ctx.lineWidth = Math.max(1, Math.min(2, scale * 0.6));
        ctx.beginPath();
        const c0 = Math.floor(-x / step);
        const c1 = Math.ceil((widthPx - x) / step);
        const r0 = Math.floor(-y / step);
        const r1 = Math.ceil((height - y) / step);
        for (let i = c0; i <= c1; i++) {
          if (i % 5 === 0) continue;
          const px = Math.round(x + i * step) + 0.5;
          ctx.moveTo(px, 0);
          ctx.lineTo(px, height);
        }
        for (let j = r0; j <= r1; j++) {
          if (j % 5 === 0) continue;
          const py = Math.round(y + j * step) + 0.5;
          ctx.moveTo(0, py);
          ctx.lineTo(widthPx, py);
        }
        ctx.stroke();
      }
      if (major >= 8) {
        ctx.strokeStyle = "rgba(148, 174, 214, 0.85)";
        ctx.lineWidth = Math.max(1, Math.min(2.5, scale * 0.8));
        ctx.beginPath();
        const c0 = Math.floor(-x / major);
        const c1 = Math.ceil((widthPx - x) / major);
        const r0 = Math.floor(-y / major);
        const r1 = Math.ceil((height - y) / major);
        for (let i = c0; i <= c1; i++) {
          const px = Math.round(x + i * major) + 0.5;
          ctx.moveTo(px, 0);
          ctx.lineTo(px, height);
        }
        for (let j = r0; j <= r1; j++) {
          const py = Math.round(y + j * major) + 0.5;
          ctx.moveTo(0, py);
          ctx.lineTo(widthPx, py);
        }
        ctx.stroke();
      }
    } else if (mode === "lines") {
      const lstep = 32 * scale;
      const lmajor = lstep * 5;
      if (lstep >= 6) {
        const alpha = Math.min(1, (lstep - 6) / 8);
        ctx.strokeStyle = `rgba(176, 196, 226, ${(0.82 * alpha).toFixed(3)})`;
        ctx.lineWidth = Math.max(1, Math.min(2, scale * 0.65));
        ctx.beginPath();
        const r0 = Math.floor(-y / lstep);
        const r1 = Math.ceil((height - y) / lstep);
        for (let j = r0; j <= r1; j++) {
          const py = Math.round(y + j * lstep) + 0.5;
          ctx.moveTo(0, py);
          ctx.lineTo(widthPx, py);
        }
        ctx.stroke();
      } else if (lmajor >= 8) {
        ctx.strokeStyle = "rgba(156, 178, 214, 0.7)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        const r0 = Math.floor(-y / lmajor);
        const r1 = Math.ceil((height - y) / lmajor);
        for (let j = r0; j <= r1; j++) {
          const py = Math.round(y + j * lmajor) + 0.5;
          ctx.moveTo(0, py);
          ctx.lineTo(widthPx, py);
        }
        ctx.stroke();
      }
    }
    ctx.restore();
  }

  draw() {
    if (!this.widthPx || !this.height) return;
    const { x, y, scale } = this.camera;
    const { left, top, right, bottom } = this.getViewBox();
    const viewport = [left, top, right, bottom];
    const margin = 16 / scale;
    const padded = [left - margin, top - margin, right + margin, bottom + margin];
    const sceneDirty = this.sceneDirty;
    this.sceneDirty = false;
    if (sceneDirty) {
      const ctx = this.ctx;
      this.resetLayer(ctx);
      this.drawBackground(ctx, this.widthPx, this.height, this.camera);
      ctx.save();
      ctx.translate(x, y);
      ctx.scale(scale, scale);
      this.drawScene(ctx, padded);
      ctx.restore();
      this.pruneImages(viewport);
    } else if (this.sceneAdditions.length) {
      const ctx = this.ctx;
      ctx.save();
      ctx.setTransform(this.ratio, 0, 0, this.ratio, 0, 0);
      ctx.translate(x, y);
      ctx.scale(scale, scale);
      for (const value of this.sceneAdditions) {
        if (boxesIntersect(padded, this.bounds(value))) this.paint(ctx, value);
      }
      ctx.restore();
    }
    if (sceneDirty || this.sceneAdditions.length) {
      if (this.minimap && !this.minimap.hidden) this.drawMinimap(viewport);
    }
    this.sceneAdditions.length = 0;
    const ctx = this.overlayCtx;
    this.resetLayer(ctx);
    ctx.translate(x, y);
    ctx.scale(scale, scale);
    this.drawOverlay(ctx, padded);
  }

  resetLayer(ctx) {
    ctx.setTransform(this.ratio, 0, 0, this.ratio, 0, 0);
    ctx.clearRect(0, 0, this.widthPx, this.height);
  }

  sceneDrag(drag = this.drag) {
    return ["move", "resize", "endpoint", "eraser"].includes(drag?.kind);
  }

  drawScene(ctx, padded) {
    const movingIds = this.drag?.kind === "move" ? this.drag.ids : null;
    const erasedIds = this.drag?.kind === "eraser" ? this.drag.erased : null;
    const paintItem = (id, value) => {
      const isErased = erasedIds?.has(id);
      if (this.drag?.kind === "endpoint" && this.drag.id === id) {
        if (!boxesIntersect(padded, this.bounds(this.drag.value))) return;
        this.paint(ctx, this.drag.value);
        this.selectionBox(ctx, this.drag.value, true);
      } else if (movingIds?.has(id)) {
        const [dx, dy] = this.drag.delta;
        const [l, t, r, b] = this.bounds(value);
        if (!boxesIntersect(padded, [l + dx, t + dy, r + dx, b + dy])) return;
        ctx.save();
        ctx.translate(dx, dy);
        this.paint(ctx, value);
        this.selectionBox(ctx, value, this.selection.size === 1);
        ctx.restore();
      } else if (this.drag?.kind === "resize" && this.drag.id === id) {
        const previewVal = { ...value, w: this.drag.w, h: this.drag.h };
        if (!boxesIntersect(padded, this.bounds(previewVal))) return;
        this.paint(ctx, previewVal);
        this.selectionBox(ctx, previewVal, true);
      } else if (boxesIntersect(padded, this.bounds(value))) {
        if (isErased) {
          ctx.save();
          ctx.globalAlpha = 0.25;
          this.paint(ctx, value);
          ctx.restore();
        } else {
          this.paint(ctx, value);
          if (this.selection.has(id)) {
            this.selectionBox(ctx, value, this.selection.size === 1);
          }
        }
      }
    };
    for (const { id, value } of this.objects.values()) {
      if (isPinnedImage(value)) paintItem(id, value);
    }
    for (const { id, value } of this.objects.values()) {
      if (!isPinnedImage(value)) paintItem(id, value);
    }
  }

  drawOverlay(ctx, padded) {
    const { scale } = this.camera;
    for (const { id, value } of this.previews) {
      if (!this.objects.has(id) && boxesIntersect(padded, this.bounds(value))) this.paint(ctx, value);
    }
    if (this.drag?.kind === "stroke" || this.drag?.kind === "shape") {
      this.paint(ctx, this.drag.value);
    }
    if (this.drag?.kind === "marquee" && (
      Math.abs(this.drag.current[0] - this.drag.start[0]) * scale >= 4 ||
      Math.abs(this.drag.current[1] - this.drag.start[1]) * scale >= 4
    )) {
      this.paintMarquee(ctx, this.drag.start, this.drag.current);
    }
    if (this.drag?.kind === "eraser" && this.drag.current) {
      ctx.save();
      ctx.beginPath();
      ctx.arc(this.drag.current[0], this.drag.current[1], 12 / scale, 0, Math.PI * 2);
      ctx.strokeStyle = "#c53947";
      ctx.lineWidth = 1.5 / scale;
      ctx.fillStyle = "#c5394722";
      ctx.fill();
      ctx.stroke();
      ctx.restore();
    }
    for (const laser of this.lasers) this.paintLaser(ctx, laser.points, 1);
    if (this.localLaser) {
      const age = performance.now() - this.localLaser.at;
      const alpha = this.drag?.kind === "laser" ? 1 : Math.max(0, 1 - age / 1400);
      if (alpha > 0.02) {
        this.paintLaser(ctx, this.localLaser.points, alpha);
        if (this.drag?.kind !== "laser") this.drawSoon();
      } else {
        this.localLaser = null;
      }
    }
    for (const [id, cursor] of this.cursors) {
      if (cursor.hideAt && performance.now() >= cursor.hideAt) {
        this.cursors.delete(id);
        continue;
      }
      if (cursor.hideAt) this.drawSoon();
      if (distance(cursor.point, cursor.target) * scale > 0.3) {
        cursor.point = cursor.point.map((point, index) => point + (cursor.target[index] - point) * 0.4);
        this.drawSoon();
      }
      this.paintCursor(ctx, cursor);
    }
  }

  drawMinimap(viewport) {
    if (!this.minimap) return;
    const ctx = this.minimap.getContext("2d");
    const { width, height } = this.minimap;
    const extent = [...viewport];
    for (const { value } of this.objects.values()) {
      const box = this.bounds(value);
      extent[0] = Math.min(extent[0], box[0]);
      extent[1] = Math.min(extent[1], box[1]);
      extent[2] = Math.max(extent[2], box[2]);
      extent[3] = Math.max(extent[3], box[3]);
    }
    const scale = Math.min((width - 16) / (extent[2] - extent[0]), (height - 16) / (extent[3] - extent[1]));
    const x = (width - (extent[2] - extent[0]) * scale) / 2 - extent[0] * scale;
    const y = (height - (extent[3] - extent[1]) * scale) / 2 - extent[1] * scale;
    const rectangle = ([l, t, r, b]) => [x + l * scale, y + t * scale,
      Math.max(2, (r - l) * scale), Math.max(2, (b - t) * scale)];
    ctx.clearRect(0, 0, width, height);
    for (const { value } of this.objects.values()) {
      if (!isPinnedImage(value)) continue;
      ctx.fillStyle = "#8fafd9";
      ctx.fillRect(...rectangle(this.bounds(value)));
    }
    for (const { value } of this.objects.values()) {
      if (isPinnedImage(value)) continue;
      ctx.fillStyle = value.type === "image" ? "#8fafd9" : (value.color || "#345275");
      ctx.fillRect(...rectangle(this.bounds(value)));
    }
    ctx.strokeStyle = "#275fe5";
    ctx.lineWidth = 2;
    ctx.strokeRect(...rectangle(viewport));
  }

  updateCursors(cursors) {
    const seen = new Set();
    for (const [index, cursor] of cursors.entries()) {
      const key = cursor.id || cursor.role + index;
      seen.add(key);
      const prior = this.cursors.get(key);
      if (!prior || distance(prior.target, cursor.point) > 120 / this.camera.scale) {
        this.cursors.set(key, { ...cursor, target: cursor.point });
      } else {
        prior.hideAt = null;
        prior.target = cursor.point;
      }
    }
    for (const [key, cursor] of this.cursors) {
      if (!seen.has(key) && !cursor.hideAt) cursor.hideAt = performance.now() + 120;
    }
  }

  paint(ctx, value) {
    ctx.save();
    if (value.type === "image") {
      const img = this.getImage(value).image;
      if (img.complete && img.naturalWidth > 0) {
        ctx.drawImage(img, value.x, value.y, value.w, value.h);
      } else {
        ctx.fillStyle = "#eaf0ff";
        ctx.fillRect(value.x, value.y, value.w, value.h);
        ctx.strokeStyle = "#b8c7e4";
        ctx.lineWidth = 1;
        ctx.strokeRect(value.x, value.y, value.w, value.h);
      }
      ctx.restore();
      return;
    }
    if (value.type === "text") {
      const size = value.size || DEFAULT_FONT_SIZE;
      const lh = lineHeight(size);
      ctx.fillStyle = value.color;
      ctx.font = textFont(size);
      ctx.textBaseline = "top";
      value.text.split("\n").forEach((line, index) => ctx.fillText(line, value.x, value.y + index * lh));
      ctx.restore();
      return;
    }
    if (value.type === "shape") {
      this.paintShape(ctx, value);
      ctx.restore();
      return;
    }
    if (value.opacity && value.opacity < 1) ctx.globalAlpha = value.opacity;
    ctx.fillStyle = value.color;
    const points = value.points;
    ctx.beginPath();
    if (points.length === 1) {
      ctx.arc(points[0][0], points[0][1], value.width / 2, 0, Math.PI * 2);
      ctx.fill();
    } else {
      ctx.strokeStyle = value.color;
      ctx.lineWidth = value.width;
      ctx.lineJoin = ctx.lineCap = "round";
      ctx.moveTo(points[0][0], points[0][1]);
      if (points.length === 2) {
        ctx.lineTo(points[1][0], points[1][1]);
      } else {
        for (let i = 1; i < points.length - 1; i++) {
          const mid = midpoint(points[i], points[i + 1]);
          ctx.quadraticCurveTo(points[i][0], points[i][1], mid[0], mid[1]);
        }
        const last = points[points.length - 1];
        ctx.lineTo(last[0], last[1]);
      }
      ctx.stroke();
    }
    ctx.restore();
  }

  paintShape(ctx, value) {
    const { shape, x1, y1, x2, y2, color, width } = value;
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = width;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.beginPath();
    if (shape === "line" || shape === "arrow") {
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
      if (shape === "arrow") {
        const angle = Math.atan2(y2 - y1, x2 - x1);
        const head = Math.max(12, width * 3.2);
        ctx.beginPath();
        ctx.moveTo(x2, y2);
        ctx.lineTo(x2 - head * Math.cos(angle - Math.PI / 6), y2 - head * Math.sin(angle - Math.PI / 6));
        ctx.moveTo(x2, y2);
        ctx.lineTo(x2 - head * Math.cos(angle + Math.PI / 6), y2 - head * Math.sin(angle + Math.PI / 6));
        ctx.stroke();
      }
    } else if (shape === "rect") {
      ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
    } else if (shape === "ellipse") {
      const rx = Math.abs(x2 - x1) / 2;
      const ry = Math.abs(y2 - y1) / 2;
      const cx = (x1 + x2) / 2;
      const cy = (y1 + y2) / 2;
      ctx.ellipse(cx, cy, Math.max(0.5, rx), Math.max(0.5, ry), 0, 0, Math.PI * 2);
      ctx.stroke();
    }
  }

  paintLaser(ctx, points, alpha) {
    if (!points?.length) return;
    const inv = 1 / this.camera.scale;
    ctx.save();
    ctx.lineCap = ctx.lineJoin = "round";
    ctx.globalAlpha = 0.28 * alpha;
    ctx.strokeStyle = "#ff2b4a";
    ctx.lineWidth = 14 * inv;
    ctx.beginPath();
    ctx.moveTo(points[0][0], points[0][1]);
    for (let i = 1; i < points.length; i++) ctx.lineTo(points[i][0], points[i][1]);
    ctx.stroke();

    ctx.globalAlpha = 0.9 * alpha;
    ctx.strokeStyle = "#ff4057";
    ctx.lineWidth = 4 * inv;
    ctx.stroke();

    const tip = points[points.length - 1];
    ctx.fillStyle = "#fff";
    ctx.beginPath();
    ctx.arc(tip[0], tip[1], 3.5 * inv, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  paintCursor(ctx, { role, point }) {
    const [x, y] = point;
    const inv = 1 / this.camera.scale;
    const isTeacher = role === "teacher";
    const bg = isTeacher ? "#224ed0" : "#14795c";
    const label = isTeacher ? "Преподаватель" : "Ученик";
    ctx.save();
    ctx.translate(x, y);
    ctx.scale(inv, inv);
    ctx.beginPath();
    ctx.moveTo(0, 0);
    ctx.lineTo(0, 16);
    ctx.lineTo(4.5, 12.5);
    ctx.lineTo(8.5, 19);
    ctx.lineTo(11, 17.5);
    ctx.lineTo(7, 11);
    ctx.lineTo(12.5, 10.5);
    ctx.closePath();
    ctx.fillStyle = bg;
    ctx.fill();
    ctx.strokeStyle = "#fff";
    ctx.lineWidth = 1.5;
    ctx.stroke();

    ctx.font = "600 12px system-ui, -apple-system, sans-serif";
    const padX = 7;
    const w = ctx.measureText(label).width + padX * 2;
    ctx.fillStyle = bg;
    ctx.beginPath();
    ctx.roundRect(14, 14, w, 22, 6);
    ctx.fill();
    ctx.fillStyle = "#fff";
    ctx.textBaseline = "middle";
    ctx.fillText(label, 14 + padX, 25);
    ctx.restore();
  }

  paintMarquee(ctx, a, b) {
    const inv = 1 / this.camera.scale;
    ctx.save();
    ctx.fillStyle = "#275fe518";
    ctx.strokeStyle = "#275fe5";
    ctx.lineWidth = 1.25 * inv;
    ctx.setLineDash([5 * inv, 4 * inv]);
    const x = Math.min(a[0], b[0]);
    const y = Math.min(a[1], b[1]);
    const w = Math.abs(b[0] - a[0]);
    const h = Math.abs(b[1] - a[1]);
    ctx.fillRect(x, y, w, h);
    ctx.strokeRect(x, y, w, h);
    ctx.restore();
  }

  getImage(value) {
    const key = value.asset || value.src;
    let entry = this.imageCache.get(key);
    if (entry) return entry;
    const image = new Image();
    entry = { image };
    this.imageCache.set(key, entry);
    entry.ready = (async () => {
      let source = value.src;
      if (value.asset) {
        const blob = await this.callbacks.asset(value.asset);
        if (this.imageCache.get(key) !== entry) return;
        source = entry.url = URL.createObjectURL(blob);
      }
      image.src = source;
      await image.decode();
      if (this.imageCache.get(key) === entry) this.drawSoon(true);
    })().catch(() => { entry.failed = true; });
    return entry;
  }

  retryImages() {
    for (const [key, entry] of this.imageCache) if (entry.failed) this.releaseImage(key);
    this.drawSoon(true);
  }

  releaseImage(key) {
    const entry = this.imageCache.get(key);
    if (!entry) return;
    this.imageCache.delete(key);
    entry.image.removeAttribute("src");
    if (entry.url) URL.revokeObjectURL(entry.url);
  }

  pruneImages(viewport) {
    if (!this.imageCache.size || this.exporting) return;
    const [left, top, right, bottom] = viewport;
    const width = right - left;
    const height = bottom - top;
    const nearby = [left - width, top - height, right + width, bottom + height];
    const visible = new Set();
    for (const { id, value } of this.objects.values()) {
      if (value.type === "image" && (this.drag?.ids?.has(id) || this.drag?.id === id || boxesIntersect(nearby, this.bounds(value)))) {
        visible.add(value.asset || value.src);
      }
    }
    for (const key of this.imageCache.keys()) if (!visible.has(key)) this.releaseImage(key);
  }

  bounds(value) {
    let box = this.boundsCache.get(value);
    if (!box || value === this.drag?.value) {
      box = this.measureBounds(value);
      if (value !== this.drag?.value) this.boundsCache.set(value, box);
    }
    return box;
  }

  measureBounds(value) {
    if (value.type === "image") {
      return [value.x, value.y, value.x + value.w, value.y + value.h];
    }
    if (value.type === "text") {
      const size = value.size || DEFAULT_FONT_SIZE;
      this.ctx.font = textFont(size);
      const lines = value.text.split("\n");
      const width = Math.max(12, ...lines.map((line) => this.ctx.measureText(line).width));
      return [value.x, value.y, value.x + width, value.y + lines.length * lineHeight(size)];
    }
    if (value.type === "shape") {
      const pad = value.width / 2 + (value.shape === "arrow" ? 10 : 0);
      return [
        Math.min(value.x1, value.x2) - pad,
        Math.min(value.y1, value.y2) - pad,
        Math.max(value.x1, value.x2) + pad,
        Math.max(value.y1, value.y2) + pad,
      ];
    }
    const [first, ...rest] = value.points;
    let [left, top, right, bottom] = [...first, ...first];
    for (const [x, y] of rest) {
      left = Math.min(left, x);
      right = Math.max(right, x);
      top = Math.min(top, y);
      bottom = Math.max(bottom, y);
    }
    return [left - value.width / 2, top - value.width / 2, right + value.width / 2, bottom + value.width / 2];
  }

  selectionBox(ctx, value, showHandles = false) {
    const pad = 5 / this.camera.scale;
    const [left, top, right, bottom] = this.bounds(value);
    const pinned = isPinnedImage(value);
    ctx.save();
    ctx.lineWidth = 1.5 / this.camera.scale;
    ctx.strokeStyle = pinned ? "#526179" : "#275fe5";
    ctx.setLineDash([4 / this.camera.scale, 3 / this.camera.scale]);
    ctx.strokeRect(left - pad, top - pad, right - left + pad * 2, bottom - top + pad * 2);
    if (showHandles && value.type === "image" && !pinned) {
      ctx.setLineDash([]);
      const hs = 10 / this.camera.scale;
      ctx.fillStyle = "#fff";
      ctx.fillRect(right + pad - hs / 2, bottom + pad - hs / 2, hs, hs);
      ctx.strokeRect(right + pad - hs / 2, bottom + pad - hs / 2, hs, hs);
    }
    if (showHandles && value.type === "shape" && (value.shape === "line" || value.shape === "arrow")) {
      ctx.setLineDash([]);
      ctx.fillStyle = "#fff";
      for (const [x, y] of [[value.x1, value.y1], [value.x2, value.y2]]) {
        ctx.beginPath();
        ctx.arc(x, y, 5 / this.camera.scale, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      }
    }
    ctx.restore();
  }

  hitLineEndpoint(point) {
    if (this.selection.size !== 1) return null;
    const item = this.objects.get(this.selection.values().next().value);
    const value = item?.value;
    if (value?.type !== "shape" || (value.shape !== "line" && value.shape !== "arrow")) return null;
    const first = distance(point, [value.x1, value.y1]);
    const second = distance(point, [value.x2, value.y2]);
    if (Math.min(first, second) > 11 / this.camera.scale) return null;
    return { item, moving: first <= second ? 1 : 2 };
  }

  hitResizeHandle(point) {
    if (this.selection.size !== 1) return null;
    const [id] = this.selection;
    const item = this.objects.get(id);
    if (!item || item.value.type !== "image" || isPinnedImage(item.value)) return null;
    const pad = 5 / this.camera.scale;
    const [, , right, bottom] = this.bounds(item.value);
    if (distance(point, [right + pad, bottom + pad]) <= 14 / this.camera.scale) return item;
    return null;
  }

  hitObject(value, point, tolerance) {
    const [left, top, right, bottom] = this.bounds(value);
    const [x, y] = point;
    if (x < left - tolerance || x > right + tolerance || y < top - tolerance || y > bottom + tolerance) return false;
    if (value.type === "text" || value.type === "image") return true;
    if (value.type === "shape") {
      const { shape, x1, y1, x2, y2, width } = value;
      const tol = tolerance + width / 2;
      if (shape === "line" || shape === "arrow") return segmentDistance(point, [x1, y1], [x2, y2]) <= tol;
      if (shape === "rect") {
        const l = Math.min(x1, x2), r = Math.max(x1, x2), t = Math.min(y1, y2), b = Math.max(y1, y2);
        return (
          segmentDistance(point, [l, t], [r, t]) <= tol ||
          segmentDistance(point, [r, t], [r, b]) <= tol ||
          segmentDistance(point, [r, b], [l, b]) <= tol ||
          segmentDistance(point, [l, b], [l, t]) <= tol
        );
      }
      if (shape === "ellipse") {
        const rx = Math.max(1, Math.abs(x2 - x1) / 2);
        const ry = Math.max(1, Math.abs(y2 - y1) / 2);
        const cx = (x1 + x2) / 2;
        const cy = (y1 + y2) / 2;
        const nx = (x - cx) / rx;
        const ny = (y - cy) / ry;
        const d = Math.hypot(nx, ny);
        const rimDist = Math.abs(d - 1) * Math.min(rx, ry);
        return rimDist <= tol;
      }
    }
    return value.points.some((p, index) =>
      segmentDistance(point, value.points[index - 1] || p, p) <= tolerance + value.width / 2);
  }

  hit(point, extraTolerance = 7, excludeImages = false) {
    const tolerance = extraTolerance / this.camera.scale;
    const items = [...this.objects.values()].reverse();
    const hit = items.find(({ value }) =>
      (!excludeImages || value.type !== "image") && !isPinnedImage(value) && this.hitObject(value, point, tolerance));
    if (hit || excludeImages) return hit;
    return items.find(({ value }) =>
      isPinnedImage(value) && this.hitObject(value, point, tolerance));
  }

  constrainShape(shape, x1, y1, x2, y2, shift) {
    if (!shift) return [x2, y2];
    const dx = x2 - x1;
    const dy = y2 - y1;
    if (shape === "line" || shape === "arrow") {
      const len = Math.hypot(dx, dy);
      const step = Math.PI / 12;
      const angle = Math.round(Math.atan2(dy, dx) / step) * step;
      return [round(x1 + len * Math.cos(angle)), round(y1 + len * Math.sin(angle))];
    }
    const side = Math.max(Math.abs(dx), Math.abs(dy));
    return [round(x1 + Math.sign(dx || 1) * side), round(y1 + Math.sign(dy || 1) * side)];
  }

  effectiveTool(event) {
    if (this.readOnly) return this.tool === "laser" ? "laser" : "hand";
    if (event.pointerType === "pen") {
      if (event.button === 5 || (event.buttons & 32)) return "eraser";
      if (this.tool === "select" || this.tool === "hand") return this.inkTool;
    }
    return this.tool;
  }

  beginPan(pointer, input, start) {
    this.drag = { kind: "pan", input, pointer, start, camera: { ...this.camera } };
    this.canvas.dataset.dragging = "";
  }

  beginMove(pointer, input, start) {
    const items = [...this.selection]
      .map((id) => this.objects.get(id))
      .filter((item) => item && !isPinnedImage(item.value));
    if (!items.length) return;
    this.drag = {
      kind: "move", input, pointer, start, delta: [0, 0],
      ids: new Set(items.map((item) => item.id)),
      items,
    };
    this.canvas.dataset.dragging = "";
  }

  beginResize(item, pointer, input) {
    const { w, h } = item.value;
    this.drag = { kind: "resize", input, pointer, id: item.id, item, ratio: w / h, w, h };
  }

  beginNavigation(pointer, input, point, world) {
    const resizeItem = this.hitResizeHandle(world);
    if (resizeItem) {
      this.beginResize(resizeItem, pointer, input);
      return;
    }
    const items = [...this.objects.values()].reverse();
    const image = items.find(({ value }) =>
      value.type === "image" && !isPinnedImage(value) && this.hitObject(value, world, 0))
      || items.find(({ value }) => isPinnedImage(value) && this.hitObject(value, world, 0));
    if (image && isPinnedImage(image.value)) {
      this.beginPan(pointer, input, point);
      this.drag.image = image.id;
    } else if (input === "touch" && this.penDetected && !this.selection.has(image?.id)) {
      this.beginPan(pointer, input, point);
      this.drag.image = image?.id;
    } else {
      this.select(image ? [image.id] : []);
      if (image) this.beginMove(pointer, input, world);
      else this.beginPan(pointer, input, point);
    }
  }

  capture(pointer) {
    try {
      this.canvas.setPointerCapture(pointer);
      return true;
    } catch (error) {
      // Safari can dispatch pointerdown after the contact already ended.
      if (error.name !== "NotFoundError") throw error;
      return false;
    }
  }

  down(event) {
    if (event.button !== 0 && event.button !== 1 && event.button !== 5) return;
    const pType = event.pointerType || "mouse";
    if (this.activePenId !== null && pType !== "pen") return;
    if (pType !== "pen" && this.drag && this.drag.input !== pType) return;
    if (!this.readOnly && event.button === 0 && !this.drag
        && (pType !== "touch" || performance.now() - this.lastPenUp >= PALM_COOLDOWN_MS)
        && this.callbacks.place?.(this.world(this.screen(event, true)))) {
      event.preventDefault();
      return;
    }
    // A touch rejected at pointerdown stays rejected until it lifts.
    if (pType === "touch") {
      if (performance.now() - this.lastPenUp < PALM_COOLDOWN_MS) return;
      this.touchPointers.set(event.pointerId, this.screen(event, true));
      this.capture(event.pointerId);
      if (this.touchPointers.size >= 2) {
        this.abort();
        const [a, b] = this.touchPointers.values();
        const center = midpoint(a, b);
        this.drag = {
          kind: "pinch", input: "touch",
          anchor: this.world(center), gap: Math.max(1, distance(a, b)), scale: this.camera.scale,
        };
        return;
      }
    } else if (pType === "pen") {
      this.penDetected = true;
      if (this.drag?.kind === "stroke" && this.drag.input === "pen") {
        const previous = this.drag;
        this.drag = null;
        this.commitStroke(previous);
      } else if (this.drag) {
        this.abort();
      }
      this.touchPointers.clear();
      this.activePenId = event.pointerId;
      this.penCaptureLost = false;
      clearTimeout(this.penEndTimer);
      if (!this.capture(event.pointerId)) this.lostCapture(event);
    } else {
      this.capture(event.pointerId);
    }

    const point = this.screen(event, pType !== "touch");
    const world = this.world(point);
    const pointer = event.pointerId;
    const tool = this.effectiveTool(event);

    if (this.space || event.button === 1) {
      this.beginPan(pointer, pType, point);
    } else if (this.readOnly) {
      if (tool === "laser") {
        this.localLaser = { points: [world], at: performance.now() };
        this.drag = { kind: "laser", input: pType, pointer, points: this.localLaser.points };
        this.callbacks.laser?.(this.localLaser.points);
      } else {
        this.beginPan(pointer, pType, point);
      }
    } else if ((pType === "touch" && tool !== "select" && (this.penDetected || this.navigationGestures)) ||
        (pType === "mouse" && this.navigationGestures && (tool === "pen" || tool === "highlighter"))) {
      this.beginNavigation(pointer, pType, point, world);
    } else if (tool === "hand") {
      this.beginPan(pointer, pType, point);
    } else if (tool === "pen" || tool === "highlighter") {
      const id = uid();
      const isHi = tool === "highlighter";
      const val = {
        type: "stroke",
        color: this.color,
        width: isHi ? Math.min(40, Math.max(18, this.width * 3)) : this.width,
        points: [world],
      };
      if (isHi) val.opacity = 0.35;
      this.drag = { kind: "stroke", input: pType, pointer, id, value: val };
      this.callbacks.preview?.(id, val);
    } else if (SHAPES.has(tool)) {
      const id = uid();
      const val = {
        type: "shape", shape: tool,
        x1: world[0], y1: world[1], x2: world[0], y2: world[1],
        color: this.color, width: this.width,
      };
      this.drag = { kind: "shape", input: pType, pointer, id, value: val };
      this.callbacks.preview?.(id, val);
    } else if (tool === "eraser") {
      const erased = new Set();
      const hit = this.hit(world, 12, true);
      if (hit) erased.add(hit.id);
      this.drag = { kind: "eraser", input: pType, pointer, erased, current: world };
    } else if (tool === "laser") {
      this.localLaser = { points: [world], at: performance.now() };
      this.drag = { kind: "laser", input: pType, pointer, points: this.localLaser.points };
      this.callbacks.laser?.(this.localLaser.points);
    } else if (tool === "select") {
      const endpoint = this.hitLineEndpoint(world);
      const resizeItem = this.hitResizeHandle(world);
      if (endpoint) {
        this.drag = { kind: "endpoint", input: pType, pointer, id: endpoint.item.id,
          item: endpoint.item, moving: endpoint.moving, value: { ...endpoint.item.value } };
      } else if (resizeItem) {
        this.beginResize(resizeItem, pointer, pType);
      } else {
        const item = this.hit(world);
        if (item && isPinnedImage(item.value)) {
          this.drag = {
            kind: "marquee", input: pType, pointer, start: world, current: world,
            additive: event.shiftKey, pinnedHit: item,
          };
        } else if (item) {
          if (event.shiftKey) {
            const next = new Set([...this.selection].filter((id) => !isPinnedImage(this.objects.get(id)?.value)));
            if (next.has(item.id)) next.delete(item.id);
            else next.add(item.id);
            this.select(next);
          } else if (!this.selection.has(item.id)) {
            this.select([item.id]);
          }
          if (this.selection.size) this.beginMove(pointer, pType, world);
        } else {
          if (!event.shiftKey) this.select([]);
          this.drag = { kind: "marquee", input: pType, pointer, start: world, current: world, additive: event.shiftKey };
        }
      }
    } else if (tool === "text") {
      this.drag = { kind: "text", input: pType, pointer, point: world, screen: point };
    }
    this.drawSoon(this.sceneDrag());
  }

  move(event) {
    const pType = event.pointerType || "mouse";
    if (this.penCaptureLost && this.activePenId === event.pointerId) {
      if (!event.buttons && !event.pressure) {
        this.cancelPointer(event);
        return;
      }
      this.waitForPenEnd(event.pointerId);
    }
    const point = this.screen(event);
    if (pType === "touch") {
      if (!this.touchPointers.has(event.pointerId)) return;
      this.touchPointers.set(event.pointerId, point);
    } else if (!this.drag) {
      if (pType === "mouse" || pType === "pen") this.callbacks.cursor?.(this.world(point));
      return;
    }

    const drag = this.drag;
    if (!drag) return;
    if (drag.kind === "pinch" && this.touchPointers.size >= 2) {
      const [a, b] = this.touchPointers.values();
      const center = midpoint(a, b);
      const scale = Math.max(MIN_SCALE, Math.min(MAX_SCALE, drag.scale * distance(a, b) / drag.gap));
      this.camera = { x: center[0] - drag.anchor[0] * scale, y: center[1] - drag.anchor[1] * scale, scale };
      this.callbacks.zoomed?.(scale);
      this.cameraMoved();
    } else if (drag.pointer !== event.pointerId) {
      return;
    } else if (drag.kind === "pan") {
      if (drag.image && distance(point, drag.start) < 8) return;
      drag.image = null;
      const x = drag.camera.x + point[0] - drag.start[0];
      const y = drag.camera.y + point[1] - drag.start[1];
      if (x !== this.camera.x || y !== this.camera.y) {
        this.camera.x = x;
        this.camera.y = y;
        this.cameraMoved();
      }
    } else if (drag.kind === "move") {
      const w = this.world(point);
      drag.delta = [round(w[0] - drag.start[0]), round(w[1] - drag.start[1])];
    } else if (drag.kind === "endpoint") {
      const anchor = drag.moving === 1 ? 2 : 1;
      const [x, y] = this.constrainShape(drag.value.shape,
        drag.value["x" + anchor], drag.value["y" + anchor], ...this.world(point), event.shiftKey);
      drag.value["x" + drag.moving] = x;
      drag.value["y" + drag.moving] = y;
    } else if (drag.kind === "resize") {
      const w = this.world(point);
      const newW = Math.max(32, round(w[0] - drag.item.value.x));
      drag.w = newW;
      drag.h = Math.max(24, round(newW / drag.ratio));
    } else if (drag.kind === "marquee") {
      drag.current = this.world(point);
    } else if (drag.kind === "shape") {
      const w = this.world(point);
      const [x2, y2] = this.constrainShape(drag.value.shape, drag.value.x1, drag.value.y1, w[0], w[1], event.shiftKey);
      drag.value.x2 = x2;
      drag.value.y2 = y2;
      this.callbacks.preview?.(drag.id, drag.value);
    } else if (drag.kind === "stroke") {
      const events = event.getCoalescedEvents?.();
      if (events?.length) {
        for (const sample of events) this.append(drag, this.world(this.screen(sample)));
      }
      this.append(drag, this.world(this.screen(event)));
      this.callbacks.preview?.(drag.id, drag.value);
    } else if (drag.kind === "eraser") {
      const w = this.world(point);
      drag.current = w;
      const hit = this.hit(w, 12, true);
      if (hit) drag.erased.add(hit.id);
    } else if (drag.kind === "laser") {
      const w = this.world(point);
      const pts = drag.points;
      if (!pts.length || distance(pts[pts.length - 1], w) >= 2 / this.camera.scale) {
        pts.push(w);
        if (pts.length > 60) pts.shift();
        this.localLaser = { points: pts, at: performance.now() };
        this.callbacks.laser?.(pts);
      }
    }
    this.callbacks.cursor?.(this.world(point));
    this.drawSoon(this.sceneDrag(drag) || drag.kind === "pan" || drag.kind === "pinch");
  }

  append(drag, point) {
    let points = drag.value.points;
    if (distance(points[points.length - 1], point) < 0.65 / this.camera.scale) return;
    if (points.length >= 6000) {
      const last = points[points.length - 1];
      points = points.filter((_, index) => index % 2 === 0);
      points.push(last);
      drag.value.points = points;
    }
    points.push(point);
  }

  finish(event) {
    const pType = event.pointerType || "mouse";
    if (pType === "pen" && this.activePenId === event.pointerId) {
      this.endPen();
    }
    if (pType === "touch") {
      if (!this.touchPointers.has(event.pointerId)) return;
      this.move(event);
      this.touchPointers.delete(event.pointerId);
      if (this.drag?.kind === "pinch") {
        if (this.touchPointers.size < 2) this.abort();
        return;
      }
    } else if (this.drag?.pointer === event.pointerId) {
      this.move(event);
    }

    const drag = this.drag;
    if (!drag || drag.pointer !== event.pointerId) return;
    this.drag = null;
    delete this.canvas.dataset.dragging;

    if (drag.kind === "stroke") {
      this.commitStroke(drag);
    } else if (drag.kind === "pan" && drag.image) {
      this.select([drag.image]);
    } else if (drag.kind === "shape") {
      if (distance([drag.value.x1, drag.value.y1], [drag.value.x2, drag.value.y2]) * this.camera.scale >= 3) {
        this.callbacks.clearPreview?.(drag.id, false);
        this.callbacks.put?.(drag.id, null, drag.value);
      } else {
        this.callbacks.clearPreview?.(drag.id, true);
      }
    } else if (drag.kind === "eraser") {
      if (drag.erased.size) this.callbacks.eraseMany?.([...drag.erased]);
    } else if (drag.kind === "laser") {
      this.localLaser = { points: [...drag.points], at: performance.now() };
      this.callbacks.laser?.(null);
    } else if (drag.kind === "text" && distance(drag.screen, this.screen(event)) <= 10) {
      this.callbacks.text?.(drag.point, null);
    } else if (drag.kind === "marquee") {
      const box = [
        Math.min(drag.start[0], drag.current[0]),
        Math.min(drag.start[1], drag.current[1]),
        Math.max(drag.start[0], drag.current[0]),
        Math.max(drag.start[1], drag.current[1]),
      ];
      if ((box[2] - box[0]) * this.camera.scale >= 4 || (box[3] - box[1]) * this.camera.scale >= 4) {
        const picked = drag.additive
          ? new Set([...this.selection].filter((id) => !isPinnedImage(this.objects.get(id)?.value)))
          : new Set();
        for (const [id, { value }] of this.objects) {
          if (!isPinnedImage(value) && boxesIntersect(box, this.bounds(value))) picked.add(id);
        }
        this.select(picked);
      } else if (drag.pinnedHit) {
        const id = drag.pinnedHit.id;
        if (drag.additive) {
          if (this.selection.has(id)) {
            const next = new Set(this.selection);
            next.delete(id);
            this.select(next);
          } else if (!this.selection.size) {
            this.select([id]);
          }
        } else {
          this.select([id]);
        }
      }
    } else if (drag.kind === "move" && Math.hypot(...drag.delta) * this.camera.scale >= 3) {
      const [dx, dy] = drag.delta;
      const moved = drag.items
        .filter((item) => !isPinnedImage(this.objects.get(item.id)?.value))
        .map((item) => ({
          id: item.id,
          expected: item.revision,
          value: this.translateObject(item.value, dx, dy),
        }));
      if (moved.length === 1) this.callbacks.put?.(moved[0].id, moved[0].expected, moved[0].value);
      else if (moved.length > 1) this.callbacks.putMany?.(moved);
    } else if (drag.kind === "endpoint") {
      const original = drag.item.value;
      if (["x1", "y1", "x2", "y2"].some((key) => original[key] !== drag.value[key])) {
        this.callbacks.put?.(drag.id, drag.item.revision, drag.value);
      }
    } else if (drag.kind === "resize") {
      const orig = drag.item.value;
      if (Math.abs(drag.w - orig.w) >= 2 || Math.abs(drag.h - orig.h) >= 2) {
        this.callbacks.put?.(drag.item.id, drag.item.revision, { ...orig, w: drag.w, h: drag.h });
      }
    }
    this.drawSoon(this.sceneDrag(drag));
  }

  commitStroke(drag) {
    this.callbacks.clearPreview?.(drag.id, false);
    this.callbacks.put?.(drag.id, null, drag.value);
  }

  translateObject(original, dx, dy) {
    if (original.type === "stroke") {
      return { ...original, points: original.points.map(([x, y]) => [round(x + dx), round(y + dy)]) };
    }
    if (original.type === "shape") {
      return {
        ...original,
        x1: round(original.x1 + dx), y1: round(original.y1 + dy),
        x2: round(original.x2 + dx), y2: round(original.y2 + dy),
      };
    }
    return { ...original, x: round(original.x + dx), y: round(original.y + dy) };
  }

  editText(event) {
    if (this.readOnly || this.tool !== "select") return;
    const item = this.hit(this.world(this.screen(event, true)));
    if (item?.value.type === "text") this.callbacks.text?.([item.value.x, item.value.y], item);
  }

  lostCapture(event) {
    if (this.canvas.hasPointerCapture?.(event.pointerId)) return;
    if (this.activePenId === event.pointerId) {
      // Continue accepting pen moves and its actual pointerup after Safari drops capture.
      this.penCaptureLost = true;
      this.waitForPenEnd(event.pointerId);
    } else if (event.pointerType !== "pen") {
      this.cancelPointer(event);
    }
  }

  waitForPenEnd(pointerId) {
    clearTimeout(this.penEndTimer);
    this.penEndTimer = setTimeout(() => this.cancelPointer({ pointerId }), 1000);
  }

  endPen() {
    this.activePenId = null;
    this.lastPenUp = performance.now();
    this.penCaptureLost = false;
    clearTimeout(this.penEndTimer);
  }

  cancelPointer(event) {
    if (this.activePenId === event.pointerId) {
      this.endPen();
    }
    const wasTouch = this.touchPointers.delete(event.pointerId);
    if (this.drag?.pointer === event.pointerId) {
      const drag = this.drag;
      if (drag.input === "pen" && drag.kind === "stroke") {
        this.drag = null;
        delete this.canvas.dataset.dragging;
        this.commitStroke(drag);
        this.drawSoon();
      } else {
        this.abort();
      }
    } else if (wasTouch && this.drag?.kind === "pinch" && this.touchPointers.size < 2) {
      this.abort();
    }
  }

  abort() {
    const scene = this.sceneDrag();
    if (this.drag?.kind === "stroke" || this.drag?.kind === "shape") {
      this.callbacks.clearPreview?.(this.drag.id, true);
    }
    if (this.drag?.kind === "laser") this.callbacks.laser?.(null);
    this.drag = null;
    delete this.canvas.dataset.dragging;
    this.drawSoon(scene);
  }

  hasSelection() {
    for (const id of this.selection) {
      if (this.objects.has(id)) return true;
    }
    return false;
  }

  snapshot(scope = "all") {
    const items = scope === "selection"
      ? [...this.objects.values()].filter((item) => this.selection.has(item.id))
      : [...this.objects.values()];
    if (scope === "selection" && !items.length) return null;
    const ordered = [
      ...items.filter(({ value }) => isPinnedImage(value)),
      ...items.filter(({ value }) => !isPinnedImage(value)),
    ];
    const entries = ordered.map(({ value }) => ({ value, box: this.bounds(value) }));
    const pad = 48;
    const bounds = entries.length
      ? entries.reduce(
        (r, { box }) => [Math.min(r[0], box[0]), Math.min(r[1], box[1]), Math.max(r[2], box[2]), Math.max(r[3], box[3])],
        [Infinity, Infinity, -Infinity, -Infinity],
      )
      : [0, 0, 1200, 800];
    const minW = scope === "all" ? 400 : 1;
    const minH = scope === "all" ? 300 : 1;
    const rawW = bounds[2] - bounds[0] + pad * 2;
    const rawH = bounds[3] - bounds[1] + pad * 2;
    const extraX = Math.max(0, (minW - rawW) / 2);
    const extraY = Math.max(0, (minH - rawH) / 2);
    const rect = [
      bounds[0] - pad - extraX,
      bounds[1] - pad - extraY,
      bounds[2] + pad + extraX,
      bounds[3] + pad + extraY,
    ];
    return { scope, items: entries, bounds, rect, grid: this.grid };
  }

  async renderRegion(snapshot, rect, scale, { canvas = null } = {}) {
    const out = canvas || document.createElement("canvas");
    out.width = Math.max(1, Math.round((rect[2] - rect[0]) * scale));
    out.height = Math.max(1, Math.round((rect[3] - rect[1]) * scale));
    const ctx = out.getContext("2d");
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.fillStyle = "#fafbfe";
    ctx.fillRect(0, 0, out.width, out.height);
    const cam = { x: -rect[0] * scale, y: -rect[1] * scale, scale };
    this.drawBackground(ctx, out.width, out.height, cam, snapshot.grid);
    ctx.save();
    ctx.translate(cam.x, cam.y);
    ctx.scale(scale, scale);
    const cull = [rect[0] - 24, rect[1] - 24, rect[2] + 24, rect[3] + 24];
    this.exporting = true;
    try {
      for (const { value, box } of snapshot.items) {
        if (!boxesIntersect(cull, box)) continue;
        const key = value.asset || value.src;
        const temporary = value.type === "image" && !this.imageCache.has(key);
        if (value.type === "image") await this.getImage(value).ready;
        this.paint(ctx, value);
        if (temporary) this.releaseImage(key);
      }
    } finally {
      ctx.restore();
      this.exporting = false;
      this.drawSoon();
    }
    return out;
  }

  async exportPng({ scope = "all" } = {}) {
    const snap = this.snapshot(scope);
    if (!snap) return null;
    const w = snap.rect[2] - snap.rect[0];
    const h = snap.rect[3] - snap.rect[1];
    const scale = Math.min(2, 4096 / Math.max(w, h));
    const out = await this.renderRegion(snap, snap.rect, scale);
    try {
      return await new Promise((resolve) => out.toBlob(resolve, "image/png"));
    } finally {
      out.width = out.height = 0;
    }
  }
}
