/**
 * Temporary holder for an invoice that has been ANALYSED but not yet SAVED.
 *
 * Nothing in here is saved data: it is the user's work in progress. It lives in memory (so
 * the original invoice File can be shown next to the extracted values) and is mirrored to
 * sessionStorage (without the file) so an accidental refresh or navigation does not lose
 * the edits. Closing the tab discards it, which is intended: the UI never presents it as saved.
 */

const KEY = 'vyastha.purchaseReview.v1';

let memory = null;
let currentFiles = [];
let queue = [];          // further invoices (each an array of Files) waiting to be analysed after this one
const listeners = new Set();

const NUMERIC = ['quantity', 'purchase_price', 'selling_price', 'discount_percent', 'discount_amount', 'gst_rate', 'min_stock_level'];
export const HEADER_FIELDS = ['supplier_name', 'supplier_gstin', 'supplier_contact', 'invoice_number', 'purchase_date', 'subtotal', 'discount_total', 'gst_total', 'other_charges', 'invoice_total'];
export const FRACTIONAL_UNITS = new Set(["cm", "feet", "ft", "g", "gm", "gram", "grams", "kg", "l", "liter", "litre", "ltr", "m", "meter", "metre", "mg", "ml", "mtr", "sqft", "sqm"]);
const GSTIN_RE = /^\d{2}[A-Z]{5}\d{4}[A-Z][A-Z\d]Z[A-Z\d]$/;
export const ITEM_FIELDS = [
  'name', 'sku', 'barcode', 'category', 'unit', 'quantity', 'purchase_price', 'selling_price',
  'discount_percent', 'discount_amount', 'gst_rate', 'mfg_date', 'exp_date', 'image',
];

function persist() {
  try {
    if (!memory) { sessionStorage.removeItem(KEY); return; }
    try {
      sessionStorage.setItem(KEY, JSON.stringify(memory));
    } catch (e) {
      // quota: keep the edits, drop the (large) images from the temporary copy
      const lean = { ...memory, items: memory.items.map((i) => ({ ...i, image: null })) };
      sessionStorage.setItem(KEY, JSON.stringify(lean));
    }
  } catch (e) { /* storage unavailable: memory copy still works */ }
}

function emit() { listeners.forEach((fn) => fn(memory)); }

export function subscribe(fn) { listeners.add(fn); return () => listeners.delete(fn); }

export function getQueue() { return queue; }
export function setQueue(groups) { queue = groups; emit(); }
export function shiftQueue() { const next = queue[0] || null; queue = queue.slice(1); emit(); return next; }
export function getFiles() { return currentFiles; }
export function getFile() { return currentFiles[0] || null; }   // first page (kept for older callers)

export function getReview() {
  if (memory) return memory;
  try {
    const raw = sessionStorage.getItem(KEY);
    if (raw) { memory = JSON.parse(raw); return memory; }
  } catch (e) { /* ignore */ }
  return null;
}

export function hasUnsaved() {
  const r = getReview();
  return !!r && r.items.some((i) => !i.lineId);
}

export function setReview(next, files) {
  memory = next;
  if (files !== undefined) currentFiles = Array.isArray(files) ? files : (files ? [files] : []);
  persist();
  emit();
}

export function updateReview(fn) {
  const base = getReview();
  if (!base) return;
  memory = fn(base);
  persist();
  emit();
}

export function clearReview() {
  memory = null;
  currentFiles = [];
  queue = [];
  persist();
  emit();
}

const blank = (v) => v === null || v === undefined || v === '';

/** Build the review state from the /purchases/analyze response. Nothing is selected for saving automatically
 *  beyond "all rows ticked"; the user still has to press a save button. */
export function buildReview(analysis, files, position = {}) {
  const list = Array.isArray(files) ? files : (files ? [files] : []);
  const file = list[0];
  const header = analysis.header || {};
  return {
    version: 1,
    startedAt: Date.now(),
    fileName: analysis.file_name || (file && file.name) || 'invoice',
    fileMime: analysis.file_mime || (file && file.type) || '',
    fileSha: analysis.file_sha256 || '',
    pageCount: analysis.page_count || list.length || 1,
    invoiceIndex: position.index || 1, invoiceTotal: position.total || 1,
    multipleDetected: !!analysis.multiple_invoices_detected, confirmedSingle: false,
    invoiceWarnings: analysis.invoice_warnings || [],
    duplicateGroups: analysis.duplicate_groups || [],
    suggestionCount: analysis.suggestion_count || 0,
    extractionStatus: analysis.extraction_status === 'EXTRACTED' ? 'EXTRACTED'
      : analysis.extraction_status === 'FAILED' ? 'FAILED' : 'MANUAL',
    note: analysis.note || '',
    documentType: analysis.document_type || 'unknown',
    legibility: analysis.legibility || '',
    warnings: analysis.warnings || [],
    skipped: analysis.skipped || [],
    headerReview: analysis.header_review || [],
    duplicateOf: analysis.duplicate_of || null,
    header: Object.fromEntries(HEADER_FIELDS.map((k) => [k, blank(header[k]) ? '' : header[k]])),
    items: (analysis.items || []).map((it, index) => newItem(it, it.ref || `${analysis.file_sha256 || 'x'}:${index}`)),
    step: 'edit',
    purchaseId: null,
    saveToken: (crypto.randomUUID && crypto.randomUUID()) || String(Date.now()),
  };
}

export function newItem(it = {}, ref) {
  return {
    ref: ref || ((crypto.randomUUID && crypto.randomUUID()) || `m:${Date.now()}:${Math.random()}`),
    name: it.name || '', sku: it.sku || '', barcode: it.barcode || '', category: it.category || 'General',
    unit: it.unit || 'pc',
    quantity: blank(it.quantity) ? '' : it.quantity, purchase_price: blank(it.purchase_price) ? '' : it.purchase_price,
    selling_price: blank(it.selling_price) ? '' : it.selling_price,
    discount_percent: blank(it.discount_percent) ? '' : it.discount_percent,
    discount_amount: blank(it.discount_amount) ? '' : it.discount_amount,
    gst_rate: blank(it.gst_rate) ? '' : it.gst_rate, mfg_date: it.mfg_date || '', exp_date: it.exp_date || '',
    image: it.image || null,
    handwritten: !!it.handwritten, confidence: it.confidence || {}, review_fields: it.review_fields || [],
    min_stock_level: blank(it.min_stock_level) ? '' : it.min_stock_level, update_selling_price: !!it.update_selling_price,
    extracted_name: it.extracted_name || '', suggestions: it.suggestions || null,
    note: it.note || '', selected: true, lineId: null,
  };
}

// --- validation (mirrors lib/purchase_inventory.validate_for_save; the server is the authority) ---

const num = (v) => (blank(v) ? null : Number(String(v).replace(/,/g, '')));
const validDate = (v) => /^\d{4}-\d{2}-\d{2}$/.test(v) && !Number.isNaN(Date.parse(v));

/** {errors: {field: message}, warnings: [..]} for one product. */
export function validateItem(item) {
  const errors = {};
  const warnings = [];
  if (!String(item.name || '').trim()) errors.name = 'Product name is required';
  const q = num(item.quantity);
  if (q === null) errors.quantity = 'Quantity is required';
  else if (Number.isNaN(q) || q <= 0) errors.quantity = 'Quantity must be greater than 0';
  else if (Math.abs(q * 1000 - Math.round(q * 1000)) > 1e-6) errors.quantity = 'At most 3 decimal places';
  else if (!Number.isInteger(q) && !FRACTIONAL_UNITS.has(String(item.unit || '').trim().toLowerCase())) errors.quantity = `Whole number for unit "${item.unit || 'pc'}". Use kg, g, l, ml or m for fractions`;
  const pp = num(item.purchase_price);
  if (pp === null) errors.purchase_price = 'Purchase price is required';
  else if (Number.isNaN(pp) || pp < 0) errors.purchase_price = 'Enter a valid price';
  const sp = num(item.selling_price);
  if (sp !== null) {
    if (Number.isNaN(sp) || sp < 0) errors.selling_price = 'Enter a valid price';
    else if (Math.abs(sp * 100 - Math.round(sp * 100)) > 1e-9) errors.selling_price = 'At most 2 decimal places';
  }
  for (const f of ['gst_rate', 'discount_amount']) {
    const v = num(item[f]);
    if (v !== null && (Number.isNaN(v) || v < 0)) errors[f] = 'Enter a valid number';
  }
  const dp = num(item.discount_percent);
  if (dp !== null && (Number.isNaN(dp) || dp < 0 || dp > 100)) errors.discount_percent = 'Between 0 and 100';
  for (const f of ['mfg_date', 'exp_date']) {
    if (!blank(item[f]) && !validDate(item[f])) errors[f] = 'Use a valid date';
  }
  if (!errors.mfg_date && !errors.exp_date && item.mfg_date && item.exp_date && item.exp_date < item.mfg_date) {
    errors.exp_date = 'Expiry is before manufacturing date';
  }
  const ms = num(item.min_stock_level);
  if (ms !== null && (Number.isNaN(ms) || ms < 0 || !Number.isInteger(ms))) errors.min_stock_level = 'Whole number, 0 or more';
  if (sp === null) warnings.push('No selling price yet. Add one before verifying.');
  if (item.review_fields && item.review_fields.length) {
    warnings.push(`${item.review_fields.length} value(s) still need your review.`);
  }
  return { errors, warnings };
}

/** Item -> JSON the server expects. Blank -> null; only fields the user can see/edit are sent. */
export function toPayloadItem(item) {
  const out = { ref: item.ref };
  ['name', 'sku', 'barcode', 'category', 'unit'].forEach((k) => { out[k] = String(item[k] || '').trim(); });
  NUMERIC.forEach((k) => { out[k] = blank(item[k]) ? null : num(item[k]); });
  out.mfg_date = item.mfg_date || null;
  out.exp_date = item.exp_date || null;
  out.image = item.image || null;
  out.update_selling_price = !!item.update_selling_price;
  out.extracted_name = item.extracted_name || '';
  out.review_fields = item.review_fields || [];
  out.confidence = item.confidence || {};
  out.handwritten = !!item.handwritten;
  out.note = item.note || '';
  return out;
}

/** Header (invoice-level) validation, mirroring the server: GSTIN format and non-negative amounts. */
export function validateHeader(header) {
  const errors = {};
  const g = String(header.supplier_gstin || '').trim().toUpperCase();
  if (g && !GSTIN_RE.test(g)) errors.supplier_gstin = 'GSTIN must be 15 valid characters';
  ['subtotal', 'discount_total', 'gst_total', 'other_charges', 'invoice_total'].forEach((k) => {
    const v = num(header[k]);
    if (v !== null && (Number.isNaN(v) || v < 0)) errors[k] = 'Enter a valid amount';
  });
  return errors;
}
