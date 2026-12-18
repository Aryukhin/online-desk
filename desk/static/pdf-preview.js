const PDF_ROOT = "/pdfjs-6.5.438/";

export async function loadPdfJs() {
  const pdfjs = await import(PDF_ROOT + "pdf.min.mjs");
  pdfjs.GlobalWorkerOptions.workerSrc = PDF_ROOT + "pdf.worker.min.mjs";
  return pdfjs;
}

export function openPdfDocument(pdfjs, source) {
  return pdfjs.getDocument({
    ...source,
    useWasm: false,
    wasmUrl: PDF_ROOT + "decoders/",
    cMapUrl: PDF_ROOT + "cmaps/",
    standardFontDataUrl: PDF_ROOT + "standard_fonts/",
    isEvalSupported: false,
    enableXfa: false,
    maxImageSize: 40_000_000,
  });
}

export async function renderPdfPage(pdfjs, page, canvas, { maxSide = 2400, scale = null, signal = null } = {}) {
  if (signal?.aborted) {
    page.cleanup();
    signal.throwIfAborted();
  }
  const base = page.getViewport({ scale: 1 });
  const maxDim = Math.max(1, base.width, base.height);
  const chosenScale = scale ?? Math.min(3, maxSide / maxDim);
  const view = page.getViewport({ scale: chosenScale });
  canvas.width = Math.max(1, Math.min(maxSide, Math.ceil(view.width)));
  canvas.height = Math.max(1, Math.min(maxSide, Math.ceil(view.height)));
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  const renderTask = page.render({
    canvas,
    viewport: view,
    annotationMode: pdfjs.AnnotationMode.DISABLE,
    background: "#ffffff",
  });
  const onAbort = () => renderTask.cancel();
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    await renderTask.promise;
  } finally {
    signal?.removeEventListener("abort", onAbort);
    page.cleanup();
  }
}

export async function renderPdf(url, viewer) {
  const { canvas, message, counter, previous, next, viewport, signal } = viewer;
  const pdfjs = await loadPdfJs();
  if (signal.aborted) return;

  const task = openPdfDocument(pdfjs, { url });
  const stop = () => { void task.destroy().catch(() => {}); };
  signal.addEventListener("abort", stop, { once: true });

  try {
    const pdf = await task.promise;
    if (signal.aborted) return;
    let pageNumber = 1;

    async function showPage(number) {
      previous.disabled = next.disabled = true;
      message.textContent = "Загрузка страницы…";
      canvas.hidden = true;
      const page = await pdf.getPage(number);
      if (signal.aborted) {
        page.cleanup();
        return;
      }
      const base = page.getViewport({ scale: 1 });
      const displayWidth = Math.max(1, viewport.clientWidth);
      const scale = Math.min(
        displayWidth * Math.min(window.devicePixelRatio || 1, 2) / base.width,
        2400 / Math.max(base.width, base.height),
      );
      await renderPdfPage(pdfjs, page, canvas, { maxSide: 2400, scale, signal });
      if (signal.aborted) return;
      pageNumber = number;
      canvas.hidden = false;
      viewport.scrollTop = 0;
      counter.textContent = "Страница " + number + " из " + pdf.numPages;
      message.textContent = "";
      previous.disabled = number === 1;
      next.disabled = number === pdf.numPages;
    }

    const turn = offset => {
      void showPage(pageNumber + offset).catch(() => {
        if (signal.aborted) return;
        message.textContent = "Не удалось открыть эту страницу.";
        previous.disabled = pageNumber === 1;
        next.disabled = pageNumber === pdf.numPages;
      });
    };
    previous.onclick = () => turn(-1);
    next.onclick = () => turn(1);
    await showPage(1);
  } catch (error) {
    signal.removeEventListener("abort", stop);
    stop();
    throw error;
  }
}
