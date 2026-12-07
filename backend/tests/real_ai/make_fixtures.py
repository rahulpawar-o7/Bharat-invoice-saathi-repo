#!/usr/bin/env python3
"""
Generate PRINTED purchase-invoice images with known ground truth, plus degraded variants, for the real-AI evaluation.
  python3 make_fixtures.py [out_dir]

What this can and cannot test:
  * printed invoices, low resolution, blur, noise, skew, dark/shadowed photos, struck-through values, 2-page invoices  -> yes
  * HANDWRITING  -> NO. Handwriting cannot be synthesised honestly; put real handwritten/mixed invoice photos in the
    same folder with an <name>.expected.json (see README) and tag them "handwritten" / "mixed".
"""
import json, pathlib, random, sys
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageEnhance

OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else pathlib.Path(__file__).parent / "fixtures")
def _first(paths):
    import os
    for q in paths:
        if os.path.exists(q):
            return q
    raise SystemExit("No usable TrueType font found; edit FONT / BOLD in make_fixtures.py")


# Linux, Windows and macOS font locations (the original file only listed the Linux path)
FONT = _first(["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf", "/Library/Fonts/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf"])
BOLD = _first(["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf", "/Library/Fonts/Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"])
ITEMS = [
    {"name": "Parle-G Biscuits 800g", "quantity": 24, "purchase_price": 62.0, "unit": "pc", "gst_rate": 5},
    {"name": "Tata Salt 1kg", "quantity": 40, "purchase_price": 22.5, "unit": "pc", "gst_rate": 0},
    {"name": "Fortune Sunflower Oil 1L", "quantity": 12, "purchase_price": 118.0, "unit": "pc", "gst_rate": 5},
    {"name": "Basmati Rice", "quantity": 25.5, "purchase_price": 82.0, "unit": "kg", "gst_rate": 0},
    {"name": "Surf Excel Easy Wash 1kg", "quantity": 6, "purchase_price": 210.0, "unit": "pc", "gst_rate": 18},
    {"name": "Haldi Powder 100g", "quantity": 30, "purchase_price": 28.0, "unit": "pc", "gst_rate": 5},
]
HEADER = {"supplier_name": "Gupta Traders", "invoice_number": "GT/26-27/0418", "purchase_date": "2026-10-20"}


def render(items, page_title="TAX INVOICE", strike=None):
    img = Image.new("RGB", (1240, 1000), "white"); d = ImageDraw.Draw(img)
    f, fb, fs = ImageFont.truetype(FONT, 26), ImageFont.truetype(BOLD, 34), ImageFont.truetype(FONT, 22)
    d.text((60, 40), "GUPTA TRADERS", font=fb, fill="black"); d.text((60, 85), "Wholesale FMCG, Bhopal   GSTIN 23AAAAA0000A1Z5", font=fs, fill="black")
    d.text((900, 40), page_title, font=fb, fill="black")
    d.text((60, 140), f"Invoice No: {HEADER['invoice_number']}     Date: 20/10/2026", font=f, fill="black")
    y = 210; d.line((50, y, 1190, y), fill="black", width=2)
    for x, t in ((60, "S.No"), (150, "Description"), (700, "Qty"), (820, "Unit"), (920, "Rate"), (1060, "GST%")):
        d.text((x, y + 10), t, font=fb if False else f, fill="black")
    y += 55; d.line((50, y, 1190, y), fill="black", width=1)
    for i, it in enumerate(items, 1):
        y += 20
        d.text((60, y), str(i), font=f, fill="black"); d.text((150, y), it["name"], font=f, fill="black")
        q = f"{it['quantity']:g}"; d.text((700, y), q, font=f, fill="black"); d.text((820, y), it["unit"], font=f, fill="black")
        d.text((920, y), f"{it['purchase_price']:.2f}", font=f, fill="black"); d.text((1060, y), str(it["gst_rate"]), font=f, fill="black")
        if strike == i:                                       # simulated overwrite: strike through the quantity and write a new one above
            d.line((690, y + 14, 770, y + 14), fill="black", width=3); d.text((695, y - 14), str(int(it["quantity"]) + 2), font=ImageFont.truetype(FONT, 20), fill=(20, 20, 120))
        y += 45
    d.line((50, y, 1190, y), fill="black", width=1)
    return img


def degrade(img, kind):
    rnd = random.Random(7)
    if kind == "lowres":
        w, h = img.size; return img.resize((int(w * .3), int(h * .3)), Image.BILINEAR).resize((w, h), Image.BILINEAR)
    if kind == "blur": return img.filter(ImageFilter.GaussianBlur(2.2))
    if kind == "noise":
        px = img.load()
        for _ in range(60000):
            x, y = rnd.randrange(img.width), rnd.randrange(img.height); v = rnd.randrange(60, 200); px[x, y] = (v, v, v)
        return img
    if kind == "skew": return img.rotate(4, expand=True, fillcolor="white", resample=Image.BICUBIC)
    if kind == "dark_photo":
        img = ImageEnhance.Brightness(img).enhance(.45); img = ImageEnhance.Contrast(img).enhance(.7)
        shade = Image.new("L", img.size, 0); sd = ImageDraw.Draw(shade); sd.ellipse((-300, -300, img.width + 300, img.height + 300), fill=255)
        return Image.composite(img, Image.new("RGB", img.size, (10, 10, 10)), shade.filter(ImageFilter.GaussianBlur(160)))
    return img


def write(name, imgs, tags, items, extra=None):
    OUT.mkdir(parents=True, exist_ok=True)
    for i, im in enumerate(imgs):
        im.save(OUT / (f"{name}.png" if len(imgs) == 1 else f"{name}_p{i + 1}.png"))
    truth = {"tags": tags, "header": HEADER, "items": items, **(extra or {})}
    (OUT / f"{name}.expected.json").write_text(json.dumps(truth, indent=2))


write("printed_clean", [render(ITEMS)], ["printed"], ITEMS)
for kind in ("lowres", "blur", "noise", "skew", "dark_photo"):
    write(f"printed_{kind}", [degrade(render(ITEMS), kind)], ["printed", "low_quality", kind], ITEMS)
# overwritten quantity on line 2: the FINAL value is not reliably readable -> expected null or flagged
write("printed_overwritten", [render(ITEMS, strike=2)], ["printed", "overwritten"], ITEMS, {"unreadable": [{"item": 1, "field": "quantity"}]})
# two pages of ONE invoice
write("printed_multipage", [render(ITEMS[:3], "TAX INVOICE 1/2"), render(ITEMS[3:], "TAX INVOICE 2/2")], ["printed", "multipage"], ITEMS, {"pages": 2})
print("fixtures written to", OUT)
