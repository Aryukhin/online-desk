import { uid } from "./canvas.js";

const HEARTBEAT = 4000;
const TIMEOUT = 12000;
const HEARTBEAT_TIMEOUT = 32000;
const MAX_FRAME = 1_600_000;
const BUFFER_LIMIT = 256 * 1024;

class SocketError extends Error {
  constructor(status, message, code = null) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export class BoardSocket {
  constructor(path, hello, handlers) {
    this.url = new URL(path, location.href);
    this.url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    this.hello = hello;
    this.handlers = handlers;
    this.pending = new Map();
    this.delay = 350;
    this.running = false;
  }

  start() {
    this.running = true;
    if (navigator.onLine) this.open();
    else this.handlers.offline();
  }

  resume() {
    if (!this.running || this.ws) return;
    clearTimeout(this.retry);
    this.delay = 350;
    this.open();
  }

  suspend() {
    this.running = false;
    clearTimeout(this.retry);
    if (this.ws) this.drop(this.ws, false);
  }

  offline() {
    clearTimeout(this.retry);
    if (this.ws) this.drop(this.ws);
  }

  open() {
    if (!this.running || this.ws || !navigator.onLine) return;
    const socket = new WebSocket(this.url);
    this.ws = socket;
    this.ready = false;
    const previews = new Map();
    let messages = Promise.resolve();
    let lastMessage = performance.now();
    let lastTick = lastMessage;
    this.timer = setInterval(() => {
      const now = performance.now();
      // A suspended tab gets a chance to probe the socket when its timers resume.
      if (now - lastTick >= HEARTBEAT_TIMEOUT) lastMessage = now;
      lastTick = now;
      if (now - lastMessage >= HEARTBEAT_TIMEOUT) this.drop(socket);
      else if (socket.readyState === WebSocket.OPEN) socket.send('{"type":"ping"}');
    }, HEARTBEAT);
    socket.onopen = () => {
      if (this.ws === socket) {
        const hello = typeof this.hello === "function" ? this.hello() : this.hello;
        socket.send(JSON.stringify(hello));
      }
    };
    socket.onmessage = (event) => {
      if (this.ws !== socket) return;
      lastMessage = performance.now();
      messages = messages.then(() => {
        if (this.ws !== socket) return;
        return this.receive(JSON.parse(event.data), socket, previews);
      }).catch(() => this.drop(socket));
    };
    socket.onerror = socket.onclose = () => this.drop(socket);
  }

  async receive(frame, socket, previews) {
    if (frame.type === "pong") return;
    if (frame.type === "error") {
      const error = new SocketError(frame.status, frame.message, frame.code || null);
      if (this.handlers.error(error)) this.suspend();
      else this.drop(socket);
      return;
    }
    if (frame.type === "ack") {
      const pending = this.pending.get(frame.reply);
      if (!pending) return;
      clearTimeout(pending.timer);
      this.pending.delete(frame.reply);
      if (frame.status) pending.reject(new SocketError(frame.status, frame.message, frame.code || null));
      else pending.resolve(frame.result);
      return;
    }
    if (frame.type === "preview_reset") {
      this.handlers.resetPreview(frame.id);
      return;
    }
    if (frame.type !== "state") throw new Error("Unexpected WebSocket message");
    const { state, preview } = frame;
    for (const id of preview.remove) previews.delete(id);
    for (const item of preview.replace) previews.set(item.id, item);
    for (const item of preview.append) {
      const previous = previews.get(item.id);
      if (!previous || previous.value.points?.length !== item.offset) {
        throw new Error("WebSocket preview out of sync");
      }
      previews.set(item.id, { id: item.id, value: {
        ...previous.value, points: previous.value.points.concat(item.points),
      } });
    }
    this.ready = true;
    this.delay = 350;
    await this.handlers.state({ ...state, previews: [...previews.values()] }, () => this.ws === socket);
  }

  drop(socket, notify = true) {
    if (this.ws !== socket) return;
    this.ws = null;
    this.ready = false;
    clearInterval(this.timer);
    if (socket.readyState < WebSocket.CLOSING) socket.close();
    for (const { reject, timer } of this.pending.values()) {
      clearTimeout(timer);
      reject(new Error("WebSocket closed"));
    }
    this.pending.clear();
    if (notify) this.handlers.offline();
    if (this.running && navigator.onLine) {
      this.retry = setTimeout(() => this.open(), this.delay);
      this.delay = Math.min(this.delay * 2, 5000);
    }
  }

  send(type, data) {
    const socket = this.ws;
    if (!this.ready || socket?.readyState !== WebSocket.OPEN || socket.bufferedAmount > BUFFER_LIMIT) return false;
    socket.send(JSON.stringify({ type, data }));
    return true;
  }

  request(type, data, client) {
    const socket = this.ws;
    if (!this.ready || socket?.readyState !== WebSocket.OPEN) return Promise.reject(new Error("WebSocket closed"));
    const reply = uid();
    const frame = JSON.stringify({ type, data, client, reply });
    if (new Blob([frame]).size > MAX_FRAME) {
      return Promise.reject(new SocketError(413, "Слишком большое сообщение."));
    }
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => this.drop(socket), TIMEOUT);
      this.pending.set(reply, { resolve, reject, timer });
      try {
        socket.send(frame);
      } catch {
        this.drop(socket);
      }
    });
  }
}
