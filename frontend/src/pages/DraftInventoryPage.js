import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { toast } from 'sonner';
import { AlertTriangle, Barcode, CheckCircle2, ClipboardCheck, Edit3, FileText, ImagePlus, Plus, Search, X, XCircle } from 'lucide-react';
import api from '../api/client';
import { compressImageFile } from '../lib/imageCompress';
import BarcodeLabelDialog from '../components/BarcodeLabelDialog';
import { FRACTIONAL_UNITS } from '../lib/purchaseReviewStore';
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '../components/ui/alert-dialog';

const MISSING_LABELS = {
  name: 'Name', quantity: 'Quantity', quantity_whole_number: 'Whole-number quantity', quantity_decimals: 'Max 3 decimals',
  purchase_price: 'Purchase price', selling_price: 'Selling price (required)',
  sku_or_barcode: 'SKU / barcode', image: 'Image', needs_review: 'Needs review',
};
const REVIEW_NAMES = {
  name: 'Name', sku: 'SKU', barcode: 'Barcode', unit: 'Unit', quantity: 'Quantity', purchase_price: 'Purchase price',
  discount_percent: 'Discount %', discount_amount: 'Discount amount', gst_rate: 'GST %', mfg_date: 'Mfg date', exp_date: 'Expiry date',
};

export const apiError = (err, fallback) => {
  const d = err?.response?.data?.detail;
  if (!d) return fallback;
  if (typeof d === 'string') return d;
  if (Array.isArray(d)) {                       // FastAPI request-validation errors: show which field was rejected
    const m = d.map((x) => (x && x.msg ? `${(x.loc || []).slice(1).join('.') || 'request'}: ${x.msg}` : '')).filter(Boolean).join('; ');
    return m || fallback;
  }
  return d.message || fallback;
};

const money = (v) => (v === null || v === undefined || v === '' ? '—' : `₹${Number(v).toLocaleString('en-IN')}`);

const FIELD = 'w-full px-3 py-2 border border-slate-300 rounded-lg text-xs';
const LABEL = 'block text-[11px] font-bold uppercase tracking-wider text-slate-500 mb-1';

function EditModal({ line, onClose, onSaved, isNew, purchaseId }) {
  const [form, setForm] = useState({ unit: 'pc', category: 'General', ...line });
  const [products, setProducts] = useState([]);
  const [suggestions, setSuggestions] = useState([]);
  const [saving, setSaving] = useState(false);
  const [confirmed, setConfirmed] = useState(() => new Set());   // review flags the user ticked "looks right"
  const set = (k, v) => setForm((f) => ({ ...f, [k]: v }));

  useEffect(() => {
    api.get('/products').then((r) => setProducts(r.data || [])).catch(() => {});
    if (!isNew) api.get(`/draft-inventory/${line.id}/matches`).then((r) => setSuggestions(r.data || [])).catch(() => {});
  }, [isNew, line.id]);

  const pickImage = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      set('image', await compressImageFile(file, { maxWidth: 600, maxHeight: 600, maxBytes: 150 * 1024 }));
    } catch (err) {
      toast.error(err.message || 'Could not use this image');
    }
  };

  const save = async () => {
    setSaving(true);
    try {
      const body = {
        name: form.name, sku: form.sku, barcode: form.barcode, category: form.category, unit: form.unit,
        quantity: form.quantity, purchase_price: form.purchase_price, gst_rate: form.gst_rate,
        selling_price: form.selling_price, mfg_date: form.mfg_date, exp_date: form.exp_date,
        image: form.image, matched_product_id: form.matched_product_id || '',
        min_stock_level: form.min_stock_level ?? '', update_selling_price: !!form.update_selling_price,
      };
      if (!isNew) body.confirm_fields = [...confirmed];
      const res = isNew
        ? await api.post(`/purchases/${purchaseId}/lines`, body)
        : await api.put(`/draft-inventory/${line.id}`, body);
      toast.success('Saved. This product is still in Draft — nothing was added to stock.');
      onSaved(res.data);
    } catch (err) {
      toast.error(apiError(err, 'Could not save this draft'));
    } finally {
      setSaving(false);
    }
  };

  const input = (key, label, props = {}) => (
    <div>
      <label className={LABEL}>{label}</label>
      <input className={FIELD} value={form[key] ?? ''} onChange={(e) => set(key, e.target.value)}
        data-testid={`draft-field-${key}`} {...props} />
    </div>
  );

  return (
    <div className="fixed inset-0 z-50 bg-slate-900/50 flex items-center justify-center p-4" role="dialog">
      <div className="bg-white rounded-2xl shadow-xl w-full max-w-2xl max-h-[92vh] overflow-y-auto">
        <div className="flex items-center justify-between p-5 border-b border-slate-200">
          <h2 className="text-lg font-extrabold text-slate-900">{isNew ? 'Add draft product' : 'Edit draft product'}</h2>
          <button type="button" onClick={onClose} aria-label="Close"><X size={18} /></button>
        </div>
        <div className="p-5 grid grid-cols-1 sm:grid-cols-2 gap-4">
          {!isNew && (line.review_fields || []).length > 0 && (
            <div className="sm:col-span-2 rounded-lg border border-amber-300 bg-amber-50 p-3 text-xs text-amber-900" data-testid="review-flags">
              <p className="font-semibold mb-1">These values were read from the invoice and need your check before this product can be verified:</p>
              {(line.review_fields || []).map((f) => (
                <label key={f} className="flex items-center gap-2 py-0.5">
                  <input type="checkbox" checked={confirmed.has(f)} onChange={(e) => setConfirmed((c) => { const n = new Set(c); if (e.target.checked) n.add(f); else n.delete(f); return n; })} />
                  <span><strong>{REVIEW_NAMES[f] || f}</strong>: {String(line[f] ?? '') || 'empty'} — I checked this against the invoice</span>
                </label>
              ))}
              <p className="mt-1 text-amber-800">Changing a value also counts as reviewing it. Saving keeps the product in Draft.</p>
            </div>
          )}
          <div className="sm:col-span-2">{input('name', 'Product name *')}</div>
          {input('sku', 'SKU')}
          {input('barcode', 'Barcode')}
          {input('category', 'Category')}
          {input('unit', 'Unit (pc, kg, box…)')}
          {input('quantity', 'Purchase quantity *', { type: 'number', min: 0, step: FRACTIONAL_UNITS.has(String(form.unit || '').trim().toLowerCase()) ? 0.001 : 1 })}
          {input('purchase_price', 'Purchase price (per unit) *', { type: 'number', min: 0, step: '0.01' })}
          {input('gst_rate', 'GST % (if applicable)', { type: 'number', min: 0, step: '0.01' })}
          {input('selling_price', 'Selling price', { type: 'number', min: 0, step: '0.01', placeholder: 'Set separately — not copied from purchase price' })}
          {input('mfg_date', 'MFG date (optional)', { type: 'date' })}
          {input('exp_date', 'EXP date (optional)', { type: 'date' })}
          {input('min_stock_level', 'Minimum stock level', { type: 'number' })}
          <div className="sm:col-span-2">
            <label className={LABEL}>Product image (optional)</label>
            <div className="flex items-center gap-3">
              {form.image ? <img src={form.image} alt="" className="w-14 h-14 rounded-lg object-cover border" /> :
                <div className="w-14 h-14 rounded-lg bg-slate-100 flex items-center justify-center text-slate-400"><ImagePlus size={18} /></div>}
              <input type="file" accept="image/*" onChange={pickImage} data-testid="draft-image-input" className="text-xs" />
              {form.image && <button type="button" className="text-xs text-red-600" onClick={() => set('image', null)}>Remove</button>}
            </div>
          </div>
          <div className="sm:col-span-2">
            <label className={LABEL}>Match with an existing product (optional)</label>
            <select className={FIELD} value={form.matched_product_id || ''} data-testid="draft-field-match"
              onChange={(e) => set('matched_product_id', e.target.value)}>
              <option value="">Create as a new product</option>
              {products.map((p) => <option key={p.id} value={p.id}>{p.name} — stock {p.stock_quantity}</option>)}
            </select>
            {suggestions.length > 0 && !form.matched_product_id && (
              <p className="text-[11px] text-amber-700 mt-1">
                Possible match: {suggestions.map((s) => (
                  <button key={s.id} type="button" className="underline mr-2" onClick={() => set('matched_product_id', s.id)}>
                    {s.name} ({s.reason})
                  </button>))}
              </p>
            )}
            <p className="text-[11px] text-slate-500 mt-1">Linking does not add stock. Stock is added only when you verify this line.</p>
          </div>
        </div>
        <div className="p-5 border-t border-slate-200 flex justify-end gap-2">
          <button type="button" onClick={onClose} className="px-4 py-2 text-xs font-bold text-slate-600">Cancel</button>
          <button type="button" onClick={save} disabled={saving} data-testid="draft-save-btn"
            className="px-4 py-2 bg-blue-600 text-white rounded-lg text-xs font-bold uppercase tracking-wider disabled:opacity-50">
            {saving ? 'Saving…' : 'Save draft'}
          </button>
        </div>
      </div>
    </div>
  );
}

export default function DraftInventoryPage() {
  const [params, setParams] = useSearchParams();
  const purchaseId = params.get('purchase') || '';
  const view = params.get('view') || 'all';
  const sort = params.get('sort') || 'created';
  const setView = (v) => setParams((p) => { const n = new URLSearchParams(p); n.set('view', v); return n; });
  const setSort = (v) => setParams((p) => { const n = new URLSearchParams(p); n.set('sort', v); return n; });
  const approvedView = view === 'verified' || view === 'active';
  const [items, setItems] = useState([]);
  const [counts, setCounts] = useState({ draft: 0 });
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState('');
  const [selected, setSelected] = useState(() => new Set());   // default: nothing selected
  const [editing, setEditing] = useState(null);
  const [adding, setAdding] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [zeroOk, setZeroOk] = useState(() => new Set());   // lines the owner explicitly chose to activate WITHOUT a selling price
  const [verifying, setVerifying] = useState(false);
  const [problems, setProblems] = useState(null);
  const [labelItems, setLabelItems] = useState(null);
  const [barcodeBusy, setBarcodeBusy] = useState(false);
  const inFlight = useRef(false);

  const load = useCallback(async () => {
    try {
      const res = await api.get('/draft-inventory', { params: { view, sort, ...(purchaseId ? { purchase_id: purchaseId } : {}) } });
      setItems(res.data.items || []);
      setCounts(res.data.counts || { draft: 0 });
      // Drop selections for rows that no longer exist; never add any automatically.
      setSelected((prev) => new Set([...prev].filter((id) => (res.data.items || []).some((i) => i.id === id))));
    } catch (err) {
      toast.error(apiError(err, 'Failed to load Draft Inventory'));
    } finally {
      setLoading(false);
    }
  }, [purchaseId, view, sort]);

  useEffect(() => { load(); }, [load]);

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    return items.filter((i) => i.status === (approvedView ? 'ACTIVE' : 'DRAFT') && (!q ||
      `${i.name} ${i.sku} ${i.barcode} ${i.invoice_number} ${i.supplier_name}`.toLowerCase().includes(q)));
  }, [items, search, approvedView]);

  const selectedItems = items.filter((i) => selected.has(i.id));
  // A missing selling price blocks verification unless the owner explicitly overrides THAT product.
  const needsPrice = selectedItems.filter((i) => i.missing.blocking.includes('selling_price'));
  const blocked = selectedItems.filter((i) => i.missing.blocking.some((b) => b !== 'selling_price' || !zeroOk.has(i.id)));
  const allVisibleSelected = visible.length > 0 && visible.every((i) => selected.has(i.id));
  const someVisibleSelected = visible.some((i) => selected.has(i.id));

  const toggle = (id) => setSelected((prev) => {
    const next = new Set(prev);
    next.has(id) ? next.delete(id) : next.add(id);
    return next;
  });
  const toggleAll = () => setSelected((prev) => {
    const next = new Set(prev);
    visible.forEach((i) => (allVisibleSelected ? next.delete(i.id) : next.add(i.id)));
    return next;
  });

  const reject = async (item) => {
    if (!window.confirm(`Remove "${item.name}" from the draft list? It will not be added to stock.`)) return;
    try {
      await api.delete(`/draft-inventory/${item.id}`);
      toast.success('Removed from drafts');
      load();
    } catch (err) {
      toast.error(apiError(err, 'Could not remove this draft'));
    }
  };

  const toLabel = (i) => ({ id: i.id, barcode: i.barcode, name: i.name, sku: i.sku, price: i.selling_price });

  // Barcode assignment is NOT verification: it never changes status, stock or POS availability.
  const assignBarcodes = async (ids, regenerate = false) => {
    if (barcodeBusy || !ids.length) return;
    setBarcodeBusy(true);
    try {
      const res = await api.post('/draft-inventory/barcodes', { line_ids: ids, regenerate });
      const ok = (res.data.results || []).filter((r) => r.ok);
      const failed = (res.data.results || []).filter((r) => !r.ok);
      if (ok.length) toast.success(`${ok.filter((r) => r.created).length} barcode(s) created. Products stay in Draft until you verify them.`);
      if (failed.length) toast.error(failed[0].error + (failed.length > 1 ? ` (+${failed.length - 1} more)` : ''));
      await load();
      const fresh = ok.filter((r) => r.barcode).map((r) => ({ id: r.line_id, barcode: r.barcode, name: r.line.name, sku: r.line.sku, price: r.line.selling_price }));
      if (fresh.length) setLabelItems(fresh);
    } catch (err) {
      toast.error(apiError(err, 'Could not create the barcode'));
    } finally {
      setBarcodeBusy(false);
    }
  };

  const confirmVerify = async (withBarcode = false) => {
    if (inFlight.current || selected.size === 0) return;   // ignore repeated clicks
    inFlight.current = true;
    setVerifying(true);
    setProblems(null);
    try {
      const res = await api.post('/draft-inventory/verify', { line_ids: [...selected], confirmed: true, generate_barcodes: withBarcode, price_override_line_ids: needsPrice.filter((i) => zeroOk.has(i.id)).map((i) => i.id) });
      const d = res.data;
      if (withBarcode) {
        const done = selectedItems.filter((i) => d.barcodes && d.barcodes[i.id]);
        if (done.length) setLabelItems(done.map((i) => ({ id: i.id, barcode: d.barcodes[i.id], name: i.name, sku: i.sku, price: i.selling_price })));
      }
      toast.success(`${d.activated} product${d.activated === 1 ? '' : 's'} added to active inventory. ${d.remaining_in_draft} remain in Draft.`);
      setSelected(new Set());
      setZeroOk(new Set());
      setConfirmOpen(false);
      await load();
    } catch (err) {
      const detail = err?.response?.data?.detail;
      if (detail && typeof detail === 'object' && Array.isArray(detail.details)) setProblems(detail.details);
      toast.error(apiError(err, 'Verification failed. Nothing was added to inventory.'));
      setConfirmOpen(false);
      await load();
    } finally {
      inFlight.current = false;
      setVerifying(false);
    }
  };

  return (
    <div className="space-y-5 font-sans">
      <div className="flex flex-col sm:flex-row justify-between items-start sm:items-center gap-3">
        <div>
          <h1 className="text-2xl sm:text-3xl font-extrabold text-slate-900 tracking-tight" data-testid="draft-inventory-title">Draft Inventory</h1>
          <p className="text-xs sm:text-sm text-slate-500">
            Products from purchase invoices wait here. Nothing becomes stock until you select it and confirm.
          </p>
        </div>
        <div className="flex gap-2">
          <Link to="/purchases" className="px-3 py-2 border border-slate-300 rounded-lg text-xs font-bold text-slate-700 flex items-center gap-1.5">
            <FileText size={14} /> Purchase invoices
          </Link>
          {purchaseId && (
            <button type="button" onClick={() => setAdding(true)} data-testid="add-draft-line-btn"
              className="px-3 py-2 bg-slate-900 text-white rounded-lg text-xs font-bold flex items-center gap-1.5">
              <Plus size={14} /> Add product
            </button>
          )}
        </div>
      </div>

      <div className="bg-white p-4 rounded-xl border border-slate-200 shadow-sm flex flex-col lg:flex-row lg:items-center justify-between gap-4">
        <div className="flex flex-wrap items-center gap-5">
          <label className="flex items-center gap-2 text-xs font-bold text-slate-700 cursor-pointer">
            <input type="checkbox" data-testid="select-all-drafts" checked={allVisibleSelected}
              ref={(el) => { if (el) el.indeterminate = !allVisibleSelected && someVisibleSelected; }}
              onChange={toggleAll} disabled={visible.length === 0} />
            Select all shown
          </label>
          <div className="text-xs text-slate-600" data-testid="draft-count">
            Draft Inventory: <strong>{counts.draft} product{counts.draft === 1 ? '' : 's'}</strong>
          </div>
          <div className="text-xs text-slate-600" data-testid="selected-count">
            Selected for verification: <strong>{selected.size} product{selected.size === 1 ? '' : 's'}</strong>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <div className="relative">
            <Search size={14} className="absolute left-3 top-2.5 text-slate-400" />
            <input className="pl-8 pr-3 py-2 border border-slate-300 rounded-lg text-xs w-56" placeholder="Search drafts…"
              value={search} onChange={(e) => setSearch(e.target.value)} />
          </div>
          <button type="button" data-testid="barcode-selected-btn" disabled={selected.size === 0 || barcodeBusy}
            onClick={() => assignBarcodes([...selected])}
            className="px-3 py-2 border border-slate-300 rounded-lg text-xs font-bold text-slate-700 flex items-center gap-1.5 disabled:opacity-40">
            <Barcode size={14} /> Barcodes for selected
          </button>
          <button type="button" data-testid="verify-selected-btn" disabled={selected.size === 0 || verifying}
            onClick={() => setConfirmOpen(true)}
            className="px-4 py-2 bg-emerald-600 hover:bg-emerald-700 text-white rounded-lg text-xs font-bold uppercase tracking-wider flex items-center gap-1.5 disabled:opacity-40 disabled:cursor-not-allowed">
            <ClipboardCheck size={14} /> Verify &amp; Add Selected Products
          </button>
        </div>
      </div>

      {problems && (
        <div className="bg-red-50 border border-red-200 rounded-xl p-4 text-xs text-red-800" data-testid="verify-problems">
          <div className="font-bold mb-1 flex items-center gap-1.5"><XCircle size={14} /> Nothing was added. Fix these first:</div>
          <ul className="list-disc ml-5 space-y-0.5">{problems.map((p) => <li key={p.line_id}><strong>{p.name}</strong>: {p.error}</li>)}</ul>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-2" data-testid="draft-views">
        {[['all', 'All drafts', counts.draft], ['pending_review', 'Pending review', counts.views?.pending_review],
          ['needs_correction', 'Needs correction', counts.views?.needs_correction], ['ready', 'Ready for verification', counts.views?.ready],
          ['verified', 'Verified', null], ['active', 'Active', null]].map(([k, label, n]) => (
          <button key={k} type="button" onClick={() => { setView(k); setSelected(new Set()); }} aria-pressed={view === k}
            className={`px-3 py-1.5 rounded-full text-xs font-semibold border ${view === k ? 'bg-blue-600 text-white border-blue-600' : 'bg-white text-slate-700 border-slate-300'}`}>
            {label}{n !== null && n !== undefined ? ` (${n})` : ''}
          </button>
        ))}
        <label className="ml-auto text-xs text-slate-500 flex items-center gap-1.5">Sort
          <select value={sort} onChange={(e) => setSort(e.target.value)} className="border border-slate-300 rounded-lg px-2 py-1.5 text-xs bg-white">
            <option value="created">Oldest first</option><option value="name">Name</option><option value="price">Purchase price (high)</option><option value="expiry">Expiry (soonest)</option>
          </select>
        </label>
      </div>
      {approvedView && <p className="text-xs text-slate-600">These products were verified and are in inventory. Verification and activation are one explicit action, so Verified and Active show the same approved products. Open Inventory to change them.</p>}

      <div className="bg-white rounded-xl border border-slate-200 shadow-sm overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="bg-slate-50 text-slate-500 uppercase tracking-wider text-[10px]">
            <tr>
              <th className="p-3 w-10"></th><th className="p-3 text-left">Product</th><th className="p-3 text-left">Invoice / Supplier</th>
              <th className="p-3 text-right">Qty</th><th className="p-3 text-right">Purchase ₹</th><th className="p-3 text-right">Selling ₹</th>
              <th className="p-3 text-left">Missing info</th><th className="p-3 text-left">Status</th><th className="p-3"></th>
            </tr>
          </thead>
          <tbody>
            {loading && <tr><td colSpan={9} className="p-8 text-center text-slate-400">Loading…</td></tr>}
            {!loading && visible.length === 0 && (
              <tr><td colSpan={9} className="p-10 text-center text-slate-500">
                No draft products. Upload a purchase invoice to create drafts.
              </td></tr>
            )}
            {visible.map((i) => (
              <tr key={i.id} className="border-t border-slate-100 hover:bg-slate-50" data-testid={`draft-row-${i.id}`}>
                <td className="p-3">
                  <input type="checkbox" aria-label={`Select ${i.name}`} checked={selected.has(i.id)} disabled={i.status !== 'DRAFT'} onChange={() => toggle(i.id)}
                    data-testid={`select-draft-${i.id}`} />
                </td>
                <td className="p-3">
                  <div className="flex items-center gap-3">
                    {i.image ? <img src={i.image} alt="" className="w-10 h-10 rounded-lg object-cover border" /> :
                      <div className="w-10 h-10 rounded-lg bg-slate-100" />}
                    <div>
                      <div className="font-bold text-slate-900">{i.name || <em className="text-red-600">Unnamed</em>}</div>
                      <div className="text-slate-500">{[i.sku, i.barcode].filter(Boolean).join(' · ') || 'No SKU / barcode'}{i.barcode_source === 'internal' ? ' (generated)' : ''}
                        {i.matched_product_id && <span className="ml-2 text-blue-700">→ existing product</span>}</div>
                    </div>
                  </div>
                </td>
                <td className="p-3"><div className="font-semibold">{i.invoice_number || '—'}</div><div className="text-slate-500">{i.supplier_name || '—'}</div></td>
                <td className="p-3 text-right font-mono">{i.quantity ?? '—'} {i.unit}</td>
                <td className="p-3 text-right font-mono">{money(i.purchase_price)}</td>
                <td className="p-3 text-right font-mono">{money(i.selling_price)}</td>
                <td className="p-3">
                  <div className="flex flex-wrap gap-1">
                    {i.missing.blocking.map((m) => <span key={m} className="px-1.5 py-0.5 rounded bg-red-100 text-red-700 font-bold">{MISSING_LABELS[m] || m}</span>)}
                    {i.missing.recommended.map((m) => <span key={m} className="px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">{MISSING_LABELS[m] || m}</span>)}
                  </div>
                  {i.price_change && <div className="mt-1 text-[11px] text-slate-600" data-testid={`price-change-${i.id}`}>Prev ₹{i.price_change.previous} → ₹{i.price_change.current} ({i.price_change.percent >= 0 ? '+' : ''}{i.price_change.percent}%)</div>}
                  {i.margin && <div className="text-[11px] text-slate-500" title="Estimated gross margin: selling price minus purchase price. Excludes GST, discounts and other costs.">Est. gross margin {i.margin.percent}%</div>}
                  {(i.warnings || []).map((w) => (
                    <div key={w.code} title={w.action} className={`mt-1 text-[11px] rounded px-1.5 py-0.5 ${w.severity === 'error' ? 'bg-red-100 text-red-800' : 'bg-amber-100 text-amber-800'}`}>{w.message}</div>
                  ))}
                </td>
                <td className="p-3">{i.status === 'ACTIVE'
                  ? <span className="px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-800 font-bold" title={i.verified_at ? `Verified ${new Date(i.verified_at).toLocaleString()}${i.verified_by ? ' by ' + i.verified_by : ''}` : ''}>{i.verification_status} · INVENTORY {i.inventory_status}</span>
                  : <span className="px-2 py-0.5 rounded-full bg-slate-100 text-slate-700 font-bold" title="Not verified and not in inventory">{i.verification_status || 'PENDING'} · {i.inventory_status || 'NOT_ADDED'}</span>}</td>
                <td className="p-3 whitespace-nowrap">
                  {i.status !== 'DRAFT' ? <Link to={`/purchases/${i.purchase_id}`} className="text-blue-600 font-semibold">Invoice</Link> : (<>
                  <button type="button" onClick={() => setEditing(i)} className="p-1.5 text-slate-500 hover:text-blue-600" aria-label="Edit" data-testid={`edit-draft-${i.id}`}><Edit3 size={14} /></button>
                  {i.barcode
                    ? <button type="button" onClick={() => setLabelItems([toLabel(i)])} className="p-1.5 text-slate-500 hover:text-emerald-600" aria-label="Print barcode label" title="Print barcode label" data-testid={`label-draft-${i.id}`}><Barcode size={14} /></button>
                    : <button type="button" disabled={barcodeBusy} onClick={() => assignBarcodes([i.id])} className="p-1.5 text-slate-500 hover:text-emerald-600 disabled:opacity-40" aria-label="Generate barcode" title="Generate barcode (does not verify)" data-testid={`gen-barcode-${i.id}`}><Barcode size={14} className="opacity-50" /></button>}
                  {i.barcode && i.barcode_source === 'internal' && (
                    <button type="button" disabled={barcodeBusy} onClick={() => { if (window.confirm('Replace this generated barcode with a new one? Any label already printed will no longer match.')) assignBarcodes([i.id], true); }} className="p-1 text-[10px] text-slate-400 hover:text-slate-700 underline" title="Generate a different barcode">new</button>
                  )}
                  <button type="button" onClick={() => reject(i)} className="p-1.5 text-slate-500 hover:text-red-600" aria-label="Remove"><X size={14} /></button>
                  </>)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-[11px] text-slate-500">Unselected products stay in Draft and are not counted as stock or shown in billing.</p>

      {(editing || adding) && (
        <EditModal line={editing || {}} isNew={adding} purchaseId={purchaseId}
          onClose={() => { setEditing(null); setAdding(false); }}
          onSaved={() => { setEditing(null); setAdding(false); load(); }} />
      )}

      <BarcodeLabelDialog open={!!labelItems} items={labelItems || []} onClose={() => setLabelItems(null)} title="Barcode labels" />

      <AlertDialog open={confirmOpen} onOpenChange={(o) => !verifying && setConfirmOpen(o)}>
        <AlertDialogContent data-testid="verify-confirm-dialog">
          <AlertDialogHeader>
            <AlertDialogTitle>Add {selected.size} product{selected.size === 1 ? '' : 's'} to active inventory?</AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-2 text-sm">
                <p><strong>Back</strong> keeps everything as it is and nothing is verified. <strong>Save in Inventory</strong> verifies the products, adds their purchase quantities to stock and makes them available for billing. <strong>Save &amp; Generate Barcode</strong> does the same and also gives products without a barcode a unique internal one. The other {Math.max(counts.draft - selected.size, 0)} draft product(s) stay in Draft.</p>
                {needsPrice.length > 0 && (
                  <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-amber-900" data-testid="price-override-panel">
                    <p className="flex gap-1.5 font-semibold"><AlertTriangle size={14} className="mt-0.5 shrink-0" />{needsPrice.length} selected product(s) have no selling price</p>
                    <p className="text-xs mt-1">A product needs a selling price before it can be activated for billing. Edit it, or the <strong>business owner</strong> can choose to activate it at ₹0 (it will bill at ₹0 until a price is set). This choice is recorded in the audit trail; other users will be refused.</p>
                    {needsPrice.map((i) => (
                      <label key={i.id} className="flex items-center gap-2 text-xs mt-1.5">
                        <input type="checkbox" checked={zeroOk.has(i.id)} data-testid={`price-override-${i.id}`}
                          onChange={(e) => setZeroOk((c) => { const n = new Set(c); if (e.target.checked) n.add(i.id); else n.delete(i.id); return n; })} />
                        <span>Activate <strong>{i.name}</strong> at ₹0 (owner override)</span>
                      </label>
                    ))}
                  </div>
                )}
                {blocked.length > 0 && (
                  <p className="text-red-700 flex gap-1.5"><XCircle size={14} className="mt-0.5 shrink-0" />{blocked.length} selected product(s) are missing required details ({blocked.slice(0, 3).map((b) => b.name || 'Unnamed').join(', ')}{blocked.length > 3 ? '…' : ''}). Edit or deselect them first.</p>
                )}
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter className="gap-2 sm:space-x-0">
            <AlertDialogCancel disabled={verifying} data-testid="verify-back-btn">Back</AlertDialogCancel>
            <AlertDialogAction data-testid="confirm-verify-btn" disabled={verifying || blocked.length > 0}
              onClick={(e) => { e.preventDefault(); confirmVerify(false); }}>
              <CheckCircle2 size={14} className="mr-1.5" />{verifying ? 'Saving…' : 'Save in Inventory'}
            </AlertDialogAction>
            <AlertDialogAction data-testid="confirm-verify-barcode-btn" disabled={verifying || blocked.length > 0}
              onClick={(e) => { e.preventDefault(); confirmVerify(true); }}>
              <Barcode size={14} className="mr-1.5" />{verifying ? 'Saving…' : 'Save & Generate Barcode'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
