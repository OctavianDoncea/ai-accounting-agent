"""Runs the real pipeline (OCR, extraction, classification) on each invoice file in the folder and writes `labels.draft.json` next to them. The draft is the model's own answer, not the ground truth."""

import argparse
import json
import sys
from pathlib import Path
from app.services.ollama_client import OllamaClient
from evaluation.dataset import ALLOWED_EXTENSIONS
from evaluation.runner import _create_eval_user, _delete_eval_user, _memory_settings, _process_one

DRAFT_NAME = 'labels.draft.json'

def find_invoice_files(folder: Path) -> tuple[Path, list[str]]:
    folder = Path(folder)

    if not folder.is_dir():
        raise SystemExit(f"'{folder}' is not a directory.")

    files_dir = folder / 'invoices' if (folder / 'invoices').is_dir() else folder
    names = sorted(p.name for p in files_dir.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS)

    return files_dir, names

def _s(value) -> str:
    return '' if value is None else str(value)

def draft_labels(files_dir: Path, names: list[str], progress=None) -> list[dict]:
    """Run the real pipeline over each file and turn what it produced into draft labels."""

    user_id = _create_eval_user('label')
    drafts: list[dict] = []

    try:
        with _memory_settings(False):
            for i, name in enumerate(names, 1):
                r = _process_one({'file': name}, user_id, files_dir)

                if progress:
                    progress(i, len(names), name, r.status)
                
                drafts.append({
                    'file': name,
                    'vendor': _s(r.vendor_name),
                    'invoice_number': _s(r.invoice_number),
                    'invoice_date': _s(r.invoice_date),
                    'subtotal': _s(r.subtotal),
                    'tax': _s(r.tax),
                    'total': _s(r.total),
                    'lines': [
                        {'description': ln.description, 'amount': _s(ln.amount), 'account': _s(ln.account or ln.raw_account)} for ln in r.lines
                    ],
                    'needs_review': True,
                    '_pipeline_status': r.status,
                    **({'_error': r.error} if r.error else {})
                })
    finally:
        _delete_eval_user(user_id)

    return drafts

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Draft labels for your own invoices from the pipeline's answers.")
    ap.add_argument('folder', type=Path, help='folder holding your invoice files (PDF or image)')
    ap.add_argument('--out', type=Path, default=None, help=f'where to write the draft (default: <folder>{DRAFT_NAME})')
    ap.add_argument('--force', action='store_true', help='overwrite existing draft')
    args = ap.parse_args(argv)

    files_dir, names = find_invoice_files(args.folder)

    if not names:
        print(f"No invoice files ({', '.join(sorted(ALLOWED_EXTENSIONS))}) found in '{files_dir}'.", file=sys.stderr)
        return 1
    
    out = args.out or (args.folder / DRAFT_NAME)

    if out.exists() and not args.force:
        print(f"'{out}' already exists. Use --force to overwrite it (your corrections would be lost).", file=sys.stderr)
        return 1

    client = OllamaClient()

    if not client.is_available():
        print(f"Cannot reach Ollama at {client.base_url}. Start it first.", file=sys.stderr)
        return 1

    def progress(i, n, name, status):
        print(f"  {i:>3}/{n} {name:<30} {status}", file=sys.stderr, flush=True)

    drafts = draft_labels(files_dir, names, progress)
    out.write_text(json.dumps(drafts, indent=2, ensure_ascii=False))
    print(f"\nWrote {len(drafts)} draft label(s) to {out}\n\n"
        "These are the pipeline's own answers, NOT ground truth. For each invoice:\n"
        "  1. Open the invoice and compare every field and every line's account\n"
        "  2. Correct anything wrong; fill in anything left empty\n"
        "  3. Delete the \"needs_review\" key (and the _pipeline_status / _error hints)\n"
        "Then save the file as labels.json and run:\n"
        f"  python -m evaluation.run --dataset {args.folder}\n", file=sys.stderr)

    return 0

if __name__ == '__main__':
    sys.exit(main())