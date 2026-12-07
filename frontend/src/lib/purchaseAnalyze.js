import api from '../api/client';

/**
 * Analyse ONE invoice (one or more files that are pages/photos of the same invoice).
 * Saves nothing on the server. Several separate invoices are analysed by calling this once per invoice, so
 * every invoice gets its own supplier, number, date, products, duplicate check and processing status.
 */
export async function analyzeInvoice(files, { force = false, onProgress } = {}) {
  const body = new FormData();
  files.forEach((f) => body.append('file', f));
  body.append('force', force ? 'true' : 'false');
  const res = await api.post('/purchases/analyze', body, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 130000,
    onUploadProgress: (ev) => { if (onProgress && ev.total) onProgress(Math.min(100, Math.round((ev.loaded / ev.total) * 100))); },
  });
  return res.data;
}
