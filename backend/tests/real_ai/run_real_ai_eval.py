#!/usr/bin/env python3
"""
REAL AI evaluation of invoice extraction (calls the actual Gemini API; costs money; needs network + a key).

    export GEMINI_API_KEY=...            # never commit it, never paste it into the frontend
    python3 tests/real_ai/make_fixtures.py          # printed + degraded fixtures with known ground truth
    python3 tests/real_ai/run_real_ai_eval.py [fixtures_dir] [--max-silent-rate 0.0]

Exit codes: 0 all documents PASS | 1 at least one FAIL | 3 NOT EXECUTED (no API key / no SDK / no fixtures).
When it cannot run it says so and exits 3: a skipped real-AI test must never be reported as passed.

Add REAL handwritten / mixed / photographed invoices to the fixtures folder as <name>.jpg (or .png/.pdf, or
<name>_p1.png, <name>_p2.png for several pages of one invoice) plus <name>.expected.json (see README.md).
"""
import asyncio, json, os, pathlib, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from lib import invoice_extraction as ext          # noqa: E402
from tests.real_ai import scoring                  # noqa: E402

MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".pdf": "application/pdf"}
REQUIRED_CATEGORIES = ["printed", "handwritten", "mixed", "low_quality", "overwritten", "multipage"]


def not_executed(reason):
    print(f"REAL AI TESTING: NOT EXECUTED ({reason})")
    print("No claim about real-world extraction accuracy can be made from this run.")
    sys.exit(3)


def load_cases(folder):
    cases = []
    for exp in sorted(folder.glob("*.expected.json")):
        stem = exp.name[: -len(".expected.json")]
        files = sorted(p for p in folder.iterdir() if p.suffix.lower() in MIME and (p.stem == stem or p.stem.startswith(stem + "_p")))
        if files:
            cases.append((stem, files, json.loads(exp.read_text())))
    return cases


async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    max_silent = float(sys.argv[sys.argv.index("--max-silent-rate") + 1]) if "--max-silent-rate" in sys.argv else 0.0
    folder = pathlib.Path(args[0]) if args else pathlib.Path(__file__).parent / "fixtures"
    if not ext.extraction_available():
        not_executed("GEMINI_API_KEY is not set")
    try:
        import google.genai  # noqa: F401
    except Exception:
        not_executed("the google-genai package is not installed")
    cases = load_cases(folder)
    if not cases:
        not_executed(f"no fixtures with *.expected.json in {folder}")

    rows, by_tag, report = [], {}, []
    for stem, files, truth in cases:
        pages = [(f.read_bytes(), MIME[f.suffix.lower()]) for f in files]
        try:
            result = await ext.extract_invoice_pages(pages)
        except Exception as exc:
            rows.append((stem, "ERROR", f"{type(exc).__name__}: {str(exc)[:60]}")); report.append({"case": stem, "error": str(exc)}); continue
        sc = scoring.score_document(result, truth)
        v = scoring.verdict(sc, max_silent)
        rows.append((stem, v, f"correct {sc['correct']}/{sc['total_fields']}  flagged {sc['flagged_wrong']}  SILENT {sc['silent_wrong']}  missed {sc['missed_items']}  invented {sc['invented_items']}"))
        report.append({"case": stem, "tags": truth.get("tags", []), **sc, "verdict": v, "document_type": result["document_type"], "legibility": result["legibility"]})
        for t in truth.get("tags", []):
            by_tag.setdefault(t, []).append(v)
        for p in sc["problems"][:6]:
            print(f"    {stem}: {p}")

    print()
    for stem, v, detail in rows:
        print(f"{v:6} {stem:26} {detail}")
    print("\nBy category:")
    for tag in REQUIRED_CATEGORIES:
        res = by_tag.get(tag)
        print(f"  {tag:12} " + (f"{res.count('PASS')}/{len(res)} PASS" if res else "UNTESTED (no fixture with this tag)"))
    (folder / "last_report.json").write_text(json.dumps(report, indent=2))
    failed = [r for r in rows if r[1] != "PASS"]
    print(f"\n{len(rows) - len(failed)}/{len(rows)} documents PASS (silent-wrong-rate <= {max_silent:.0%}, no invented products)")
    sys.exit(1 if failed else 0)


asyncio.run(main())
