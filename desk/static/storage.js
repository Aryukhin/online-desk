let database;
let resolvedDb;

function openStorage() {
  if (!database) {
    database = new Promise((resolve, reject) => {
      const request = indexedDB.open("online-desk", 2);
      request.onupgradeneeded = ({ oldVersion }) => {
        if (oldVersion < 1) {
          request.result.createObjectStore("boards");
          const queue = request.result.createObjectStore("queue", { keyPath: "index", autoIncrement: true });
          queue.createIndex("board", "board");
        }
        request.result.createObjectStore("assets");
      };
      request.onsuccess = () => {
        resolvedDb = request.result;
        resolve(resolvedDb);
      };
      request.onerror = () => reject(request.error);
    });
  }
  return database;
}

function transaction(store, mode, action) {
  const run = (db) => new Promise((resolve, reject) => {
    const tx = db.transaction(store, mode);
    const request = action(tx.objectStore(store));
    tx.oncomplete = () => resolve(request.result);
    tx.onabort = tx.onerror = () => reject(tx.error || new Error("IndexedDB transaction aborted"));
  });
  return resolvedDb ? run(resolvedDb) : openStorage().then(run);
}

export const snapshot = (board) => transaction("boards", "readonly", (store) => store.get(board));
export async function saveSnapshot(board, state, confirmed) {
  if (!confirmed.length) return transaction("boards", "readwrite", (store) => store.put(state, board));
  const db = await openStorage();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(["boards", "queue"], "readwrite");
    tx.objectStore("boards").put(state, board);
    for (const index of confirmed) tx.objectStore("queue").delete(index);
    tx.oncomplete = resolve;
    tx.onabort = tx.onerror = () => reject(tx.error || new Error("IndexedDB transaction aborted"));
  });
}
export const forgetSnapshot = (board) => transaction("boards", "readwrite", (store) => store.delete(board));
export const pending = (board) => transaction("queue", "readonly", (store) => store.index("board").getAll(board));
export const enqueue = (item) => transaction("queue", "readwrite", (store) => store.add(item));
export const asset = (key) => transaction("assets", "readonly", (store) => store.get(key));
export const saveAsset = (key, blob) => transaction("assets", "readwrite", (store) => store.put(blob, key));
