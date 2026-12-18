const PAGE_W_PT = 595.28;
const PAGE_H_PT = 841.89;
const MARGIN_PT = 28;
const CONTENT_W_PT = PAGE_W_PT - MARGIN_PT * 2;
const CONTENT_H_PT = PAGE_H_PT - MARGIN_PT * 2;
const NOMINAL_TILE_WORLD_W = 1000;
const TILE_PX_W = 1400;
const JPEG_QUALITY = 0.86;
const MAX_PAGES = 60;
const EPS = 1e-6;

function buildJpegPdf(pages) {
  const encoder = new TextEncoder();
  const chunks = [];
  let offset = 0;
  const pushBytes = (bytes) => {
    chunks.push(bytes);
    offset += bytes.byteLength;
  };
  const pushText = (text) => pushBytes(encoder.encode(text));

  // PDF 1.4 header + binary comment bytes
  pushBytes(new Uint8Array([
    0x25, 0x50, 0x44, 0x46, 0x2d, 0x31, 0x2e, 0x34, 0x0a,
    0x25, 0xe2, 0xe3, 0xcf, 0xd3, 0x0a,
  ]));

  const totalObjects = 2 + pages.length * 3;
  const offsets = new Array(totalObjects + 1).fill(0);

  offsets[1] = offset;
  pushText("1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n");

  const kids = pages.map((_, index) => `${3 + index * 3} 0 R`).join(" ");
  offsets[2] = offset;
  pushText(`2 0 obj\n<< /Type /Pages /Kids [${kids}] /Count ${pages.length} >>\nendobj\n`);

  for (let index = 0; index < pages.length; index++) {
    const pageObj = 3 + index * 3;
    const imgObj = pageObj + 1;
    const contentObj = pageObj + 2;
    const { bytes, pxW, pxH, xPt, yPt, drawW, drawH } = pages[index];

    offsets[pageObj] = offset;
    pushText(
      `${pageObj} 0 obj\n`
      + `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${PAGE_W_PT.toFixed(2)} ${PAGE_H_PT.toFixed(2)}] `
      + `/Resources << /XObject << /Im0 ${imgObj} 0 R >> >> /Contents ${contentObj} 0 R >>\n`
      + "endobj\n",
    );

    offsets[imgObj] = offset;
    pushText(
      `${imgObj} 0 obj\n`
      + `<< /Type /XObject /Subtype /Image /Width ${pxW} /Height ${pxH} `
      + `/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${bytes.byteLength} >>\n`
      + "stream\n",
    );
    pushBytes(bytes);
    pushText("\nendstream\nendobj\n");

    const stream = `q\n${drawW.toFixed(2)} 0 0 ${drawH.toFixed(2)} ${xPt.toFixed(2)} ${yPt.toFixed(2)} cm\n/Im0 Do\nQ\n`;
    const streamBytes = encoder.encode(stream);
    offsets[contentObj] = offset;
    pushText(`${contentObj} 0 obj\n<< /Length ${streamBytes.byteLength} >>\nstream\n`);
    pushBytes(streamBytes);
    pushText("endstream\nendobj\n");
  }

  const xrefOffset = offset;
  let xref = `xref\n0 ${totalObjects + 1}\n0000000000 65535 f\r\n`;
  for (let id = 1; id <= totalObjects; id++) {
    xref += `${String(offsets[id]).padStart(10, "0")} 00000 n\r\n`;
  }
  pushText(xref);
  pushText(`trailer\n<< /Size ${totalObjects + 1} /Root 1 0 R >>\nstartxref\n${xrefOffset}\n%%EOF\n`);
  return new Blob(chunks, { type: "application/pdf" });
}

export async function exportNotesPdf(boardCanvas, { scope = "all", onProgress = null } = {}) {
  const snap = boardCanvas.snapshot(scope);
  if (!snap) return null;

  const [left, top, right, bottom] = snap.rect;
  const totalW = Math.max(1, right - left);
  const totalH = Math.max(1, bottom - top);
  const aspect = CONTENT_H_PT / CONTENT_W_PT;

  let tileW = NOMINAL_TILE_WORLD_W;
  let tileH = tileW * aspect;
  let cols = Math.max(1, Math.ceil((totalW - EPS) / tileW));
  let rows = Math.max(1, Math.ceil((totalH - EPS) / tileH));
  while (cols * rows > MAX_PAGES) {
    tileW *= 1.15;
    tileH = tileW * aspect;
    cols = Math.max(1, Math.ceil((totalW - EPS) / tileW));
    rows = Math.max(1, Math.ceil((totalH - EPS) / tileH));
  }

  const pxScale = TILE_PX_W / tileW;
  const ptsPerWorld = CONTENT_W_PT / tileW;
  const totalPages = cols * rows;
  const pages = [];
  const canvas = document.createElement("canvas");
  let pageIndex = 0;

  try {
    for (let row = 0; row < rows; row++) {
      const y0 = top + row * tileH;
      const y1 = Math.min(bottom, y0 + tileH);
      for (let col = 0; col < cols; col++) {
        const x0 = left + col * tileW;
        const x1 = Math.min(right, x0 + tileW);
        pageIndex += 1;
        onProgress?.(pageIndex, totalPages);

        await boardCanvas.renderRegion(snap, [x0, y0, x1, y1], pxScale, { canvas });
        const jpegBlob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", JPEG_QUALITY));
        if (!jpegBlob) throw new Error("Не удалось подготовить страницу PDF.");
        const bytes = new Uint8Array(await jpegBlob.arrayBuffer());
        const drawW = Math.min(CONTENT_W_PT, (x1 - x0) * ptsPerWorld);
        const drawH = Math.min(CONTENT_H_PT, (y1 - y0) * ptsPerWorld);
        const xPt = cols === 1 ? MARGIN_PT + (CONTENT_W_PT - drawW) / 2 : MARGIN_PT;
        const yPt = PAGE_H_PT - MARGIN_PT - drawH;
        pages.push({ bytes, pxW: canvas.width, pxH: canvas.height, xPt, yPt, drawW, drawH });
      }
    }
  } finally {
    canvas.width = canvas.height = 0;
  }

  return { blob: buildJpegPdf(pages), pageCount: pages.length };
}
