import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { toast } from 'sonner';
import {
  AlertTriangle, ArrowLeft, Barcode, CheckCircle2, ChevronDown, ChevronUp, FileText, ImagePlus,
  Loader2, Plus, Trash2,
} from 'lucide-react';
import api from '../api/client';
import { compressImageFile } from '../lib/imageCompress';
import { apiError } from './DraftInventoryPage';
import BarcodeLabelDialog from '../components/BarcodeLabelDialog';
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '../components/ui/alert-dialog';
import {
  FRACTIONAL_UNITS, buildReview, clearReview, getFiles, getQueue, getReview, hasUnsaved, newItem, setReview, shiftQueue, subscribe,
  toPayloadItem, updateReview, validateHeader, validateItem,
} from '../lib/purchaseReviewStore';
import { analyzeInvoice } from '../lib/purchaseAnalyze';

/**
 * Upload -> Analyze -> REVIEW & EDIT -> PREVIEW -> the user picks a save action.
 *
 * Nothing on this page is saved until the user presses "Save as Draft" or
 * "Save & Generate Barcode". Saving creates UNVERIFIED drafts; it never activates a product,
 * adds stock, or makes anything sellable. Generating a barcode is a separate step that also does
 * not verify. Verification happens only on the Draft Inventory page.
 */

const NO_ITEMS = [];
const FIELD = 'w-full px-3 py-2 border rounded-lg text-xs bg-white';
const LABEL = 'block text-[11px] font-bold uppercase tracking-wider text-slate-500 mb-1';
const money = (v) => (v === '' || v === null || v === undefined ? '—' : `₹${Number(v).toLocaleString('en-IN')}`);
const FIELD_NAMES = {
  name: 'Name', sku: 'SKU', barcode: 'Barcode', unit: 'Unit', quantity: 'Quantity', purchase_price: 'Purchase price',
  discount_percent: 'Discount %', discount_amount: 'Discount amount', gst_rate: 'GST %', mfg_date: 'Mfg date', exp_date: 'Expiry date',
};
const HEADER_NAMES = {
  supplier_name: 'Supplier', supplier_gstin: 'Supplier GSTIN', supplier_contact: 'Supplier contact', invoice_number: 'Invoice no.',
  purchase_date: 'Invoice date', subtotal: 'Subtotal', discount_total: 'Invoice discount', gst_total: 'GST total',
  other_charges: 'Other charges', invoice_total: 'Grand total',
};
const leanItem = (i) => ({ ...toPayloadItem(i), image: null });   // checks never need the (large) product image
const SEVERITY = { error: 'bg-red-100 text-red-800', warning: 'bg-amber-100 text-amber-800' };

function useReview() {
  const [state, setState] = useState(getReview());
  useEffect(() => subscribe(setState), []);
  return state;
}

const patchItem = (ref, patch) => updateReview((r) => ({ ...r, items: r.items.map((i) => (i.ref === ref ? { ...i, ...patch } : i)) }));

function NeedsReview({ onConfirm }) {
  return (
    <span className="inline-flex items-center gap-1 mt-1 text-[11px] text-amber-800 bg-amber-50 border border-amber-300 rounded px-1.5 py-0.5">
      <AlertTriangle size={11} /> Needs review: compare with the invoice
      <button type="button" onClick={onConfirm} className="ml-1 underline font-semibold">Looks right</button>
    </span>
  );
}

function Field({ label, item, name, type = 'text', error, step, className = '', disabled }) {
  const flagged = (item.review_fields || []).includes(name);
  const conf = item.confidence && item.confidence[name];
  const onChange = (e) => patchItem(item.ref, {
    [name]: e.target.value, review_fields: (item.review_fields || []).filter((f) => f !== name),
  });
  return (
    <div className={className}>
      <label className={LABEL} htmlFor={`${item.ref}-${name}`}>{label}</label>
      <input
        id={`${item.ref}-${name}`} type={type} step={step} disabled={disabled} value={item[name] ?? ''}
        onChange={onChange} aria-invalid={!!error} data-testid={`field-${name}`}
        className={`${FIELD} ${error ? 'border-red-500' : flagged ? 'border-amber-400 ring-1 ring-amber-300' : 'border-slate-300'}`}
      />
      {error && <p className="text-[11px] text-red-600 mt-1">{error}</p>}
      {flagged && !error && <NeedsReview onConfirm={() => patchItem(item.ref, { review_fields: item.review_fields.filter((f) => f !== name) })} />}
      {!flagged && conf === 'low' && !error && <p className="text-[11px] text-slate-400 mt-1">Read with low confidence</p>}
    </div>
  );
}

function WarningList({ warnings }) {
  if (!warnings || !warnings.length) return null;
  return (
    <ul className="mt-2 space-y-1" data-testid="line-warnings">
      {warnings.map((w) => (
        <li key={w.code} className={`text-[11px] rounded px-2 py-1 ${SEVERITY[w.severity] || SEVERITY.warning}`}>
          <strong>{w.message}</strong> {w.action}
        </li>
      ))}
    </ul>
  );
}

function ItemEditor({ item, errors, open, onToggle, onRemove, disabled, check }) {
  const pickImage = async (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    try {
      patchItem(item.ref, { image: await compressImageFile(f, { maxWidth: 600, maxHeight: 600, maxBytes: 150 * 1024 }) });
    } catch (err) { toast.error(err.message || 'Could not use this image'); }
  };
  const flaggedCount = (item.review_fields || []).length;
  const errCount = Object.keys(errors).length;
  return (
    <div className={`border rounded-xl bg-white ${item.lineId ? 'opacity-70 border-emerald-300' : errCount ? 'border-red-300' : 'border-slate-200'}`} data-testid={`item-${item.ref}`}>
      <div className="flex items-center gap-3 px-3 py-2.5">
        <input type="checkbox" checked={item.selected} disabled={!!item.lineId || disabled} aria-label={`Include ${item.name || 'product'}`}
          onChange={(e) => patchItem(item.ref, { selected: e.target.checked })} />
        <button type="button" onClick={onToggle} className="flex-1 min-w-0 text-left" aria-expanded={open}>
          <div className="text-sm font-semibold text-slate-900 truncate">{item.name || <span className="text-red-600">Name missing</span>}</div>
          <div className="text-[11px] text-slate-500 flex flex-wrap gap-x-3">
            <span>Qty {item.quantity === '' ? '—' : item.quantity} {item.unit}</span><span>Cost {money(item.purchase_price)}</span>
            {item.handwritten && <span className="text-indigo-600">Handwritten</span>}
            {item.lineId && <span className="text-emerald-700 font-semibold">Saved as Draft</span>}
          </div>
        </button>
        {flaggedCount > 0 && !item.lineId && <span className="text-[11px] px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 font-semibold">{flaggedCount} to review</span>}
        {errCount > 0 && !item.lineId && <span className="text-[11px] px-1.5 py-0.5 rounded bg-red-100 text-red-700 font-semibold">{errCount} to fix</span>}
        <button type="button" onClick={onToggle} aria-label="Expand" className="p-1 text-slate-500">{open ? <ChevronUp size={16} /> : <ChevronDown size={16} />}</button>
      </div>
      {open && !item.lineId && (
        <div className="px-3 pb-3 pt-1 border-t border-slate-100">
          {item.note && <p className="text-[11px] text-slate-500 mb-2">Reader note: {item.note}</p>}
          <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
            <Field label="Product name *" item={item} name="name" error={errors.name} className="col-span-2 md:col-span-4" />
            {item.suggestions && item.suggestions.name && (
              <div className="col-span-2 md:col-span-4 text-[11px] bg-blue-50 border border-blue-200 text-blue-900 rounded px-2 py-1.5" data-testid="name-suggestion">
                You corrected this name before for this supplier ({item.suggestions.name.times}×): use “{item.suggestions.name.value}”?
                <button type="button" className="ml-2 underline font-semibold" onClick={() => patchItem(item.ref, { name: item.suggestions.name.value, suggestions: null, review_fields: (item.review_fields || []).filter((f) => f !== 'name') })}>Use it</button>
                <button type="button" className="ml-2 underline" onClick={() => patchItem(item.ref, { suggestions: null })}>Ignore</button>
              </div>
            )}
            <Field label="SKU / product code" item={item} name="sku" error={errors.sku} />
            <Field label="Barcode" item={item} name="barcode" error={errors.barcode} />
            <Field label="Category" item={item} name="category" error={errors.category} />
            <Field label="Unit" item={item} name="unit" error={errors.unit} />
            <Field label="Quantity *" item={item} name="quantity" type="number" step={FRACTIONAL_UNITS.has(String(item.unit || '').trim().toLowerCase()) ? '0.001' : '1'} error={errors.quantity} />
            <Field label="Purchase price *" item={item} name="purchase_price" type="number" step="0.01" error={errors.purchase_price} />
            <Field label="Selling price" item={item} name="selling_price" type="number" step="0.01" error={errors.selling_price} />
            <Field label="GST % (on purchase)" item={item} name="gst_rate" type="number" step="0.01" error={errors.gst_rate} />
            <Field label="Discount %" item={item} name="discount_percent" type="number" step="0.01" error={errors.discount_percent} />
            <Field label="Discount amount" item={item} name="discount_amount" type="number" step="0.01" error={errors.discount_amount} />
            <Field label="Manufacturing date" item={item} name="mfg_date" type="date" error={errors.mfg_date} />
            <Field label="Expiry date" item={item} name="exp_date" type="date" error={errors.exp_date} />
            <Field label="Minimum stock level" item={item} name="min_stock_level" type="number" step="1" error={errors.min_stock_level} />
            {check && check.matched_product && (
              <div className="col-span-2 md:col-span-4 text-[11px] border border-slate-200 rounded px-2 py-1.5 bg-slate-50">
                Matches existing product <strong>{check.matched_product.name}</strong> (stock {check.matched_product.stock_quantity}, selling ₹{check.matched_product.unit_price}).
                Verifying adds stock to it and does not create a duplicate. Its selling price is kept unless you tick below.
                <label className="flex items-center gap-2 mt-1"><input type="checkbox" checked={!!item.update_selling_price} onChange={(e) => patchItem(item.ref, { update_selling_price: e.target.checked })} /> Update its selling price to ₹{item.selling_price === '' ? '—' : item.selling_price}</label>
              </div>
            )}
            <div className="col-span-2 md:col-span-4 flex items-center gap-3">
              {item.image ? <img src={item.image} alt="" className="w-14 h-14 object-cover rounded border" /> : <div className="w-14 h-14 rounded border border-dashed grid place-items-center text-slate-400"><ImagePlus size={18} /></div>}
              <label className="text-xs text-blue-700 font-semibold cursor-pointer">
                {item.image ? 'Change image' : 'Add product image'}
                <input type="file" accept="image/*" className="hidden" onChange={pickImage} />
              </label>
              {item.image && <button type="button" className="text-xs text-slate-500 underline" onClick={() => patchItem(item.ref, { image: null })}>Remove</button>}
              {check && <WarningList warnings={check.warnings} />}
              <button type="button" onClick={onRemove} className="ml-auto text-xs text-red-600 inline-flex items-center gap-1"><Trash2 size={13} /> Remove row</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function SourceViewer({ files, review }) {
  const [url, setUrl] = useState(null);
  const [zoom, setZoom] = useState(false);
  const [page, setPage] = useState(0);
  const file = files[Math.min(page, files.length - 1)] || null;
  useEffect(() => {
    if (!file) { setUrl(null); return undefined; }
    const u = URL.createObjectURL(file);
    setUrl(u);
    return () => URL.revokeObjectURL(u);
  }, [file]);
  const isPdf = (file?.type || review.fileMime) === 'application/pdf';
  if (!file) {
    return (
      <div className="p-4 text-xs text-slate-600">
        <p className="mb-2">The original invoice image is not available after a page reload. Attach it again to compare, or continue without it (the original is stored only if you attach it before saving).</p>
        <input type="file" accept="image/jpeg,image/png,image/webp,application/pdf" onChange={(e) => { const f = e.target.files?.[0]; if (f) setReview(getReview(), [f]); }} />
      </div>
    );
  }
  return (
    <div>
      <div className="flex items-center justify-between px-3 py-2 border-b text-xs">
        <span className="font-semibold text-slate-700 flex items-center gap-1.5 truncate"><FileText size={14} /> {file.name}</span>
        {!isPdf && <button type="button" className="text-blue-700 underline" onClick={() => setZoom((z) => !z)}>{zoom ? 'Fit' : 'Zoom'}</button>}
      </div>
      {files.length > 1 && (
        <div className="flex gap-1 px-3 py-1.5 border-b overflow-x-auto" role="tablist" aria-label="Invoice pages">
          {files.map((f, i) => (
            <button key={`${f.name}-${i}`} type="button" role="tab" aria-selected={i === page} onClick={() => setPage(i)}
              className={`px-2 py-1 rounded text-[11px] font-semibold ${i === page ? 'bg-blue-600 text-white' : 'bg-slate-100 text-slate-700'}`}>Page {i + 1}</button>
          ))}
        </div>
      )}
      <div className="overflow-auto max-h-[70vh] bg-slate-100">
        {isPdf
          ? <object data={url} type="application/pdf" className="w-full h-[70vh]" aria-label="Original invoice"><a href={url} target="_blank" rel="noreferrer">Open the PDF</a></object>
          : <img src={url} alt="Original invoice" className={zoom ? 'max-w-none w-[200%]' : 'w-full'} />}
      </div>
    </div>
  );
}

function PreviewCard({ item, errors, onEdit, check }) {
  const flagged = item.review_fields || [];
  const row = (k, v) => (<div><dt className="text-[10px] uppercase tracking-wider text-slate-400">{k}</dt><dd className="text-xs text-slate-800 break-words">{v === '' || v === null || v === undefined ? '—' : v}</dd></div>);
  return (
    <div className={`border rounded-xl bg-white p-3 ${Object.keys(errors).length ? 'border-red-300' : 'border-slate-200'}`} data-testid={`preview-${item.ref}`}>
      <div className="flex gap-3">
        {item.image ? <img src={item.image} alt="" className="w-16 h-16 object-cover rounded border shrink-0" /> : <div className="w-16 h-16 rounded border border-dashed shrink-0 grid place-items-center text-slate-300"><ImagePlus size={18} /></div>}
        <div className="min-w-0 flex-1">
          <div className="flex items-start justify-between gap-2">
            <h4 className="text-sm font-bold text-slate-900">{item.name || <span className="text-red-600">Name missing</span>}</h4>
            {!item.lineId && <button type="button" onClick={onEdit} className="text-xs text-blue-700 font-semibold shrink-0">Edit</button>}
          </div>
          <dl className="grid grid-cols-2 sm:grid-cols-4 gap-x-3 gap-y-1.5 mt-1.5">
            {row('SKU', item.sku)}
            {row('Barcode', item.barcode || (item.lineId ? '' : 'Generated on request'))}
            {row('Purchase price', money(item.purchase_price))}
            {row('Selling price', money(item.selling_price))}
            {row('Quantity', item.quantity === '' ? '' : `${item.quantity} ${item.unit}`)}
            {row('GST on purchase', item.gst_rate === '' ? '' : `${item.gst_rate}%`)}
            {row('Mfg date', item.mfg_date)}
            {row('Expiry date', item.exp_date)}
            {row('Category', item.category)}
            {row('Discount', item.discount_percent !== '' ? `${item.discount_percent}%` : item.discount_amount !== '' ? money(item.discount_amount) : '')}
          </dl>
          {check && check.price_change && (
            <p className="text-[11px] mt-1.5 text-slate-700" data-testid="price-change">
              Previous purchase price ₹{check.price_change.previous} → now ₹{check.price_change.current}
              ({check.price_change.difference >= 0 ? '+' : ''}{check.price_change.difference}, {check.price_change.percent >= 0 ? '+' : ''}{check.price_change.percent}%)
            </p>
          )}
          {check && check.margin && (
            <p className="text-[11px] text-slate-600" data-testid="margin">Estimated gross margin ₹{check.margin.amount} ({check.margin.percent}%). Before GST, discounts and other costs; not net profit.</p>
          )}
          {check && <WarningList warnings={check.warnings} />}
          <div className="flex flex-wrap gap-1.5 mt-2">
            {Object.values(errors).map((m) => <span key={m} className="text-[11px] px-1.5 py-0.5 rounded bg-red-100 text-red-700">{m}</span>)}
            {flagged.map((f) => <span key={f} className="text-[11px] px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">Needs review: {FIELD_NAMES[f] || f}</span>)}
            {item.lineId && <span className="text-[11px] px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-800 font-semibold">Saved as Draft (not for sale)</span>}
          </div>
        </div>
      </div>
    </div>
  );
}

export default function PurchasePreviewPage() {
  const navigate = useNavigate();
  const review = useReview();
  const files = getFiles();
  const [checks, setChecks] = useState(null);
  const [openRef, setOpenRef] = useState(null);
  const [saving, setSaving] = useState(false);
  const savingRef = useRef(false);                 // blocks double clicks before React re-renders
  const [labels, setLabels] = useState(null);
  const [serverProblems, setServerProblems] = useState([]);
  const [duplicate, setDuplicate] = useState(null);
  const [lastMode, setLastMode] = useState('draft');
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const [showSource, setShowSource] = useState(true);
  const [nextBusy, setNextBusy] = useState(false);
  const [retryBusy, setRetryBusy] = useState(false);

  useEffect(() => { if (!review) navigate('/purchases', { replace: true }); }, [review, navigate]);
  useEffect(() => {
    const warn = (e) => { if (hasUnsaved()) { e.preventDefault(); e.returnValue = ''; } };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, []);

  const items = review ? review.items : NO_ITEMS;
  const selected = items.filter((i) => i.selected && !i.lineId);
  const validation = useMemo(() => Object.fromEntries(items.map((i) => [i.ref, validateItem(i)])), [items]);
  const invalid = selected.filter((i) => Object.keys(validation[i.ref].errors).length);
  const unreviewed = selected.reduce((n, i) => n + (i.review_fields || []).length, 0);
  const savedCount = items.filter((i) => i.lineId).length;
  const headerErrors = review ? validateHeader(review.header) : {};
  const splitBlocked = !!review && review.multipleDetected && !review.confirmedSingle;
  const headerInvalid = Object.keys(headerErrors).length > 0 || splitBlocked;
  const checkKey = review ? JSON.stringify([review.header, items.filter((i) => !i.lineId).map(leanItem)]) : '';
  // Read-only server checks (totals vs lines, duplicates, expiry, previous price, margin). Saves nothing.
  useEffect(() => {
    if (!review || !checkKey) return undefined;
    const t = setTimeout(async () => {
      try {
        const r = getReview();
        const res = await api.post('/purchases/check', { header: r.header, items: r.items.filter((i) => !i.lineId).map(leanItem) });
        setChecks(res.data);
      } catch (e) { setChecks(null); }      // fall back to the warnings produced at analysis time
    }, 700);
    return () => clearTimeout(t);
  }, [checkKey]);                         // eslint-disable-line react-hooks/exhaustive-deps
  if (!review) return null;
  const invoiceWarnings = checks ? checks.invoice_warnings : review.invoiceWarnings;
  const setStep = (step) => updateReview((r) => ({ ...r, step }));
  const setHeader = (k, v) => updateReview((r) => ({ ...r, header: { ...r.header, [k]: v }, headerReview: r.headerReview.filter((f) => f !== k) }));

  const addRow = () => {
    const it = newItem({});
    updateReview((r) => ({ ...r, items: [...r.items, it] }));
    setOpenRef(it.ref);
    setStep('edit');
  };

  const doSave = async (mode) => {
    if (savingRef.current) return;
    const r = getReview();
    const toSave = r.items.filter((i) => i.selected && !i.lineId);
    if (!toSave.length) { toast.error('Select at least one product to save.'); return; }
    if (r.multipleDetected && !r.confirmedSingle) { toast.error('These files look like different invoices. Upload them separately, or confirm they are one invoice.'); return; }
    if (Object.keys(validateHeader(r.header)).length) { toast.error('Fix the invoice details (highlighted) before saving.'); setStep('edit'); return; }
    const bad = toSave.filter((i) => Object.keys(validateItem(i).errors).length);
    if (bad.length) { toast.error(`${bad.length} selected product(s) need attention. Nothing was saved.`); setStep('edit'); setOpenRef(bad[0].ref); return; }

    savingRef.current = true; setSaving(true); setServerProblems([]); setLastMode(mode);
    try {
      const body = {
        header: r.header, items: toSave.map(toPayloadItem), purchase_id: r.purchaseId || null,
        extraction_status: r.extractionStatus, extraction_note: r.note,
        analysis: { document_type: r.documentType, warnings: r.warnings, multiple_invoices_detected: !!r.multipleDetected, confirmed_single_invoice: !!r.confirmedSingle },
      };
      const fd = new FormData();
      fd.append('payload', new Blob([JSON.stringify(body)], { type: 'application/json' }), 'payload.json');
      if (!r.purchaseId) getFiles().forEach((f) => fd.append('file', f, f.name));
      const res = await api.post('/purchases/save', fd, { headers: { 'Content-Type': 'multipart/form-data' }, timeout: 120000 });
      const data = res.data;

      // map returned line ids back to the products (order is preserved; skipped refs were already saved)
      const skipped = new Set(data.skipped_refs || []);
      const ids = [...(data.saved_line_ids || [])];
      const idByRef = {};
      toSave.forEach((i) => { idByRef[i.ref] = skipped.has(i.ref) ? 'saved-earlier' : ids.shift(); });
      updateReview((cur) => ({
        ...cur, purchaseId: data.purchase_id,
        items: cur.items.map((i) => (idByRef[i.ref] ? { ...i, lineId: idByRef[i.ref] } : i)),
      }));
      toast.success(`${toSave.length} product${toSave.length === 1 ? '' : 's'} saved as Draft. They are not verified and not available for sale.`);

      if (mode === 'barcode') {
        const newIds = toSave.map((i) => idByRef[i.ref]).filter((x) => x && x !== 'saved-earlier');
        try {
          const b = await api.post('/draft-inventory/barcodes', { line_ids: newIds });
          const okRows = (b.data.results || []).filter((x) => x.ok);
          const byLine = Object.fromEntries(okRows.map((x) => [x.line_id, x]));
          updateReview((cur) => ({ ...cur, items: cur.items.map((i) => (byLine[i.lineId] ? { ...i, barcode: byLine[i.lineId].barcode } : i)) }));
          setLabels(toSave.filter((i) => byLine[idByRef[i.ref]]).map((i) => ({
            id: idByRef[i.ref], barcode: byLine[idByRef[i.ref]].barcode, name: i.name, sku: i.sku, price: i.selling_price,
          })));
          if (b.data.failed) toast.error(`${b.data.failed} barcode(s) could not be created. The products are saved; retry from Draft Inventory.`);
        } catch (err) {
          toast.error(`Saved as Draft, but barcode generation failed: ${apiError(err, 'try again from Draft Inventory')}`);
        }
      }
    } catch (err) {
      const d = err?.response?.data?.detail;
      if (err?.response?.status === 409 && d && d.details && d.details.purchase_id) setDuplicate(d.details.purchase_id);
      else if (err?.response?.status === 422 && d && Array.isArray(d.details)) { setServerProblems(d.details); toast.error(d.message || 'Some products need attention. Nothing was saved.'); }
      else if (!err?.response) toast.error('Could not confirm the save (network problem). Check Draft Inventory; retrying is safe and will not create duplicates.');
      else toast.error(apiError(err, 'Saving failed. Nothing was added to your inventory.'));
    } finally {
      savingRef.current = false; setSaving(false);
    }
  };

  const useExisting = () => {
    const id = duplicate;
    setDuplicate(null);
    updateReview((r) => ({ ...r, purchaseId: id }));
    doSave(lastMode);
  };

  const finish = () => { clearReview(); navigate('/inventory/drafts'); };

  // The AI was busy / failed: read the SAME invoice again without uploading it again. Only offered while nothing
  // has been entered or saved, and whatever the user already typed in the invoice details is kept.
  const retryReading = async () => {
    if (retryBusy) return;
    const files = getFiles();
    if (!files.length) { toast.error('The original file is no longer here. Go back and upload it again.'); return; }
    setRetryBusy(true);
    try {
      const a = await analyzeInvoice(files, { force: true });
      const fresh = buildReview(a, files, { index: review.invoiceIndex, total: review.invoiceTotal });
      Object.entries(getReview().header).forEach(([k, v]) => { if (String(v || '').trim()) fresh.header[k] = v; });
      setReview(fresh, files);
      setChecks(null); setOpenRef(null); setServerProblems([]);
      if (fresh.extractionStatus === 'EXTRACTED') toast.success(`${fresh.items.length} product line(s) found.`);
      else if (a.note) toast.message(a.note);
    } catch (err) {
      toast.error(apiError(err, 'Could not read the invoice again. Please try once more in a minute.'));
    } finally { setRetryBusy(false); }
  };

  // Batch: analyse the NEXT separate invoice. Each invoice is analysed, reviewed, duplicate-checked and saved on its
  // own; nothing from one invoice is ever carried into another.
  const goNextInvoice = async () => {
    if (nextBusy) return;
    setNextBusy(true);
    try {
      let position = review.invoiceIndex;
      for (;;) {
        const nextFiles = shiftQueue();
        if (!nextFiles) { toast.message('No more invoices in the queue.'); break; }
        position += 1;
        const a = await analyzeInvoice(nextFiles);
        if (a.extraction_status === 'DUPLICATE') { toast.message(`Invoice ${position} was already saved and was skipped.`); continue; }
        setReview(buildReview(a, nextFiles, { index: position, total: review.invoiceTotal }), nextFiles);
        setChecks(null); setOpenRef(null); setServerProblems([]); setLabels(null);
        break;
      }
    } catch (err) {
      toast.error(apiError(err, 'Could not analyse the next invoice. It stays in the queue.'));
    } finally { setNextBusy(false); }
  };
  const preview = review.step === 'preview';
  const allDone = items.length > 0 && items.every((i) => i.lineId || !i.selected) && savedCount > 0;
  const typeLabel = { printed: 'Printed', handwritten: 'Handwritten', mixed: 'Printed + handwritten', unknown: 'Unknown' }[review.documentType];

  return (
    <div className="max-w-7xl mx-auto p-4 md:p-6" data-testid="purchase-preview-page">
      <Link to="/purchases" className="text-xs text-slate-500 inline-flex items-center gap-1 mb-2"><ArrowLeft size={13} /> Purchases</Link>
      <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">{preview ? 'Preview' : 'Review & edit'} products</h1>
          <p className="text-xs text-slate-500">Step {preview ? '3' : '2'} of 3 · {preview ? 'Choose how to save' : 'Correct anything the reader got wrong'}</p>
        </div>
        <button type="button" onClick={() => (hasUnsaved() ? setConfirmDiscard(true) : finish())} className="text-xs text-slate-500 underline">
          {hasUnsaved() ? 'Discard unsaved work' : 'Done'}
        </button>
      </div>

      <div className="rounded-lg bg-slate-900 text-white text-xs px-3 py-2 mb-4" role="status">
        {hasUnsaved() ? 'Nothing is saved yet. Products are only saved when you choose a save action.' : 'Selected products are saved as Drafts. Verify them in Draft Inventory before they can be sold.'}
      </div>

      {review.invoiceTotal > 1 && (
        <div className="rounded-lg bg-blue-50 border border-blue-200 text-blue-900 text-xs px-3 py-2 mb-4" data-testid="invoice-position">
          Invoice <strong>{review.invoiceIndex}</strong> of <strong>{review.invoiceTotal}</strong>. Each invoice is reviewed and saved separately. {getQueue().length} still waiting.
        </div>
      )}
      {review.multipleDetected && (
        <div className="rounded-lg bg-red-50 border border-red-300 text-red-900 text-xs p-3 mb-4" role="alert" data-testid="multiple-invoices-warning">
          <p className="font-semibold">These files look like different invoices.</p>
          <p>Go back and upload each invoice separately so their products and totals are never mixed into one purchase.</p>
          <label className="flex items-center gap-2 mt-2"><input type="checkbox" checked={!!review.confirmedSingle}
            onChange={(e) => updateReview((r) => ({ ...r, confirmedSingle: e.target.checked }))} /> I checked: these files are pages of ONE invoice</label>
        </div>
      )}
      {(review.note || review.warnings.length > 0 || review.skipped.length > 0 || review.legibility) && (
        <div className="rounded-lg border border-amber-300 bg-amber-50 text-amber-900 text-xs p-3 mb-4 space-y-1">
          <div className="font-semibold flex flex-wrap gap-x-3">
            <span>Analysis: {typeLabel}{review.legibility ? ` · legibility ${review.legibility}` : ''}</span>
            {review.extractionStatus === 'EXTRACTED' && <span>{items.length} product line(s) found</span>}
          </div>
          {review.note && <p>{review.note}</p>}
          {review.extractionStatus === 'FAILED' && !items.some((i) => i.lineId) && (
            <button type="button" onClick={retryReading} disabled={retryBusy} data-testid="retry-reading"
              className="mt-1 inline-flex items-center rounded-md bg-amber-600 hover:bg-amber-700 disabled:opacity-60 text-white font-semibold px-3 py-1.5">
              {retryBusy ? 'Reading the invoice… (up to 1-2 minutes)' : 'Try reading again'}
            </button>
          )}
          {review.warnings.map((w) => <p key={w}>• {w}</p>)}
          {review.skipped.map((s) => <p key={s.name}>• Ignored “{s.name}”: {s.reason}.</p>)}
          <p className="text-amber-800">Extracted values can be wrong. Highlighted fields need your check; unreadable values are left empty for you to fill in.</p>
        </div>
      )}

      <div className="grid lg:grid-cols-5 gap-4">
        <aside className="lg:col-span-2 lg:sticky lg:top-4 self-start border border-slate-200 rounded-xl bg-white overflow-hidden">
          <button type="button" className="lg:hidden w-full text-left px-3 py-2 text-xs font-semibold border-b" onClick={() => setShowSource((s) => !s)}>{showSource ? 'Hide' : 'Show'} original invoice</button>
          <div className={showSource ? '' : 'hidden lg:block'}><SourceViewer files={files} review={review} /></div>
        </aside>

        <main className="lg:col-span-3 space-y-4">
          {!preview && (
            <section className="border border-slate-200 rounded-xl bg-white p-3">
              <h2 className="text-sm font-bold text-slate-800 mb-2">Invoice details</h2>
              <div className="grid grid-cols-2 md:grid-cols-3 gap-3">
                {Object.keys(HEADER_NAMES).map((k) => (
                  <div key={k}>
                    <label className={LABEL} htmlFor={`h-${k}`}>{HEADER_NAMES[k]}</label>
                    <input id={`h-${k}`} className={`${FIELD} ${headerErrors[k] ? 'border-red-500' : review.headerReview.includes(k) ? 'border-amber-400 ring-1 ring-amber-300' : 'border-slate-300'}`}
                      type={k === 'purchase_date' ? 'date' : ['subtotal', 'discount_total', 'gst_total', 'other_charges', 'invoice_total'].includes(k) ? 'number' : 'text'}
                      step={k === 'purchase_date' || ['supplier_name', 'supplier_gstin', 'supplier_contact', 'invoice_number'].includes(k) ? undefined : '0.01'}
                      value={review.header[k] ?? ''} onChange={(e) => setHeader(k, e.target.value)} aria-invalid={!!headerErrors[k]} />
                    {headerErrors[k] && <p className="text-[11px] text-red-600 mt-1">{headerErrors[k]}</p>}
                    {review.headerReview.includes(k) && !headerErrors[k] && <NeedsReview onConfirm={() => updateReview((r) => ({ ...r, headerReview: r.headerReview.filter((f) => f !== k) }))} />}
                  </div>
                ))}
              </div>
            </section>
          )}

          {invoiceWarnings && invoiceWarnings.length > 0 && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 text-amber-900 text-xs p-3 space-y-1" data-testid="invoice-warnings">
              <p className="font-semibold">Check these against the original invoice:</p>
              {invoiceWarnings.map((w) => <p key={w.code}>• {w.message} <span className="text-amber-700">{w.action}</span></p>)}
            </div>
          )}
          {((checks && checks.duplicate_groups) || review.duplicateGroups || []).length > 0 && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 text-amber-900 text-xs p-3" data-testid="duplicate-products">
              Some products look like duplicates on this invoice: {((checks && checks.duplicate_groups) || review.duplicateGroups).map((g) => g.map((i) => items[i]?.name || `row ${i + 1}`).join(' / ')).join('; ')}. Merge or remove the extra row.
            </div>
          )}

          {serverProblems.length > 0 && (
            <div className="rounded-lg border border-red-300 bg-red-50 text-red-800 text-xs p-3" role="alert">
              <p className="font-semibold mb-1">The server rejected these products. Nothing was saved:</p>
              <ul className="list-disc ml-4">{serverProblems.map((p) => <li key={p.index}><strong>{p.name || `Row ${p.index + 1}`}</strong>: {p.errors.join('; ')}</li>)}</ul>
            </div>
          )}

          <section className="space-y-2">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-bold text-slate-800">Products ({items.length}) · {selected.length} selected to save</h2>
              {!preview && <button type="button" onClick={addRow} className="text-xs text-blue-700 font-semibold inline-flex items-center gap-1"><Plus size={13} /> Add a missing product</button>}
            </div>
            {items.length === 0 && <p className="text-xs text-slate-500 border border-dashed rounded-lg p-4">No products were read from this invoice. Add them manually using the original as a guide.</p>}
            {items.map((i) => (preview
              ? <PreviewCard key={i.ref} item={i} check={checks && checks.items[i.ref]} errors={validation[i.ref].errors} onEdit={() => { setStep('edit'); setOpenRef(i.ref); }} />
              : <ItemEditor key={i.ref} item={i} check={checks && checks.items[i.ref]} errors={validation[i.ref].errors} open={openRef === i.ref} disabled={saving}
                  onToggle={() => setOpenRef(openRef === i.ref ? null : i.ref)}
                  onRemove={() => updateReview((r) => ({ ...r, items: r.items.filter((x) => x.ref !== i.ref) }))} />))}
          </section>

          {preview && invalid.length > 0 && <div className="text-xs text-red-700 bg-red-50 border border-red-200 rounded-lg p-3" role="alert">{invalid.length} selected product(s) have missing or invalid required information. Use “Edit Details” to fix them; saving is disabled until then.</div>}
          {preview && unreviewed > 0 && invalid.length === 0 && <div className="text-xs text-amber-800 bg-amber-50 border border-amber-200 rounded-lg p-3">{unreviewed} value(s) are still marked “needs review”. You can save now, but those products cannot be verified until you confirm them in Draft Inventory.</div>}

          <div className="flex flex-wrap gap-2 sticky bottom-2 bg-white/95 border border-slate-200 rounded-xl p-3 shadow-sm">
            {!preview ? (
              <button type="button" onClick={() => setStep('preview')} data-testid="continue-preview-btn" className="px-4 py-2.5 rounded-lg text-xs font-bold uppercase tracking-wider bg-blue-600 hover:bg-blue-700 text-white">Continue to preview</button>
            ) : (
              <>
                <button type="button" onClick={() => setStep('edit')} disabled={saving} data-testid="edit-details-btn" className="px-4 py-2.5 rounded-lg text-xs font-bold uppercase tracking-wider border border-slate-300 bg-white">Edit details</button>
                <button type="button" onClick={() => doSave('draft')} disabled={saving || !selected.length || invalid.length > 0 || headerInvalid} data-testid="save-draft-btn"
                  className="px-4 py-2.5 rounded-lg text-xs font-bold uppercase tracking-wider bg-slate-800 text-white disabled:opacity-40 inline-flex items-center gap-1.5">
                  {saving && <Loader2 size={13} className="animate-spin" />} Save as draft
                </button>
                <button type="button" onClick={() => doSave('barcode')} disabled={saving || !selected.length || invalid.length > 0 || headerInvalid} data-testid="save-barcode-btn"
                  className="px-4 py-2.5 rounded-lg text-xs font-bold uppercase tracking-wider bg-emerald-600 text-white disabled:opacity-40 inline-flex items-center gap-1.5">
                  {saving ? <Loader2 size={13} className="animate-spin" /> : <Barcode size={14} />} Save &amp; generate barcode
                </button>
              </>
            )}
            {savedCount > 0 && <button type="button" onClick={() => setLabels(items.filter((i) => i.lineId && i.barcode).map((i) => ({ id: i.lineId, barcode: i.barcode, name: i.name, sku: i.sku, price: i.selling_price })))} className="px-3 py-2.5 rounded-lg text-xs font-semibold border border-slate-300 bg-white">Print labels</button>}
            {getQueue().length > 0 && (allDone || !hasUnsaved()) && <button type="button" onClick={goNextInvoice} disabled={nextBusy} data-testid="next-invoice-btn" className="px-4 py-2.5 rounded-lg text-xs font-bold bg-blue-600 text-white">{nextBusy ? 'Reading…' : `Next invoice (${getQueue().length} left)`}</button>}
            {allDone && <button type="button" onClick={finish} className="ml-auto px-4 py-2.5 rounded-lg text-xs font-bold text-emerald-700 inline-flex items-center gap-1.5"><CheckCircle2 size={14} /> Go to Draft Inventory</button>}
          </div>
        </main>
      </div>

      <BarcodeLabelDialog open={!!labels} items={labels || []} onClose={() => setLabels(null)} title="Barcode labels" />

      <AlertDialog open={!!duplicate} onOpenChange={(o) => { if (!o) setDuplicate(null); }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>This invoice was already saved</AlertDialogTitle>
            <AlertDialogDescription>Add the selected products to the existing purchase instead? Products that were already saved from it are skipped, so nothing is duplicated.</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={useExisting}>Add to existing purchase</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <AlertDialog open={confirmDiscard} onOpenChange={setConfirmDiscard}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Discard unsaved work?</AlertDialogTitle>
            <AlertDialogDescription>{items.filter((i) => !i.lineId).length} product(s) have not been saved and will be lost. Products already saved as Drafts are kept.</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>Keep editing</AlertDialogCancel>
            <AlertDialogAction onClick={() => { clearReview(); navigate('/purchases'); }}>Discard</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
