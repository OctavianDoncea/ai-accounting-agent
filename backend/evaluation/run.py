import argparse
import sys
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from app.config import settings
from app.database import SessionLocal
from app.services.invoice_processor import CLASSIFICATION_POST_THRESHOLD, _classifiable_accounts
from app.services.ollama_client import OllamaClient
from evaluation.dataset import DatasetError, load_dataset
from evaluation.report import build_report, render_markdown
from evaluation.runner import ARMS, run_arm, simulated_llm

REPORTS_DIR = Path(__file__).parent / 'reports'

def _progress(arm: str, i: int, n: int, file: str, status: str) -> None:
    print(f"  [{arm}] {i:>2}/{n}  {file:<10} {status}", file=sys.stderr, flush=True)

def _classifiable_codes() -> set[str]:
    with SessionLocal() as db:
        return {a.account_code for a in _classifiable_accounts(db)}

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Evaluate the invoice pipeline against labeled data.')
    ap.add_argument('--dataset', type=Path, default=None,
                    help='folder with your invoice files and a labels.json (default: the bundled synthetic set)')
    ap.add_argument('--simulate', action='store_true', help='use the deterministic simulator instead of the real LLM')
    ap.add_argument('--arms', default=','.join(ARMS), help=f'comma-separated subset of {ARMS}')
    ap.add_argument('--limit-vendors', type=int, default=None, help='only use the first N vendors')
    ap.add_argument('--seed', type=int, default=0, help='simulator seed (ignored for real runs)')
    ap.add_argument('--out-dir', type=Path, default=REPORTS_DIR)
    ap.add_argument('--keep-data', action='store_true', help="don't delete the throwaway eval users afterwards")
    args = ap.parse_args(argv)

    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    bad = [a for a in arms if a not in ARMS]
    if bad:
        ap.error(f'unknown arm(s) {bad}; choose from {ARMS}')

    try:
        dataset = load_dataset(args.dataset, valid_accounts=_classifiable_codes() if args.dataset else None)
    except DatasetError as exc:
        print(exc, file=sys.stderr)
        return 2
    labels = dataset.labels
    for w in dataset.warnings:
        print(f'warning: {w}', file=sys.stderr)
    if args.limit_vendors:
        keep = list(dict.fromkeys(l['vendor'] for l in labels))[: args.limit_vendors]
        labels = [l for l in labels if l['vendor'] in keep]

    if not args.simulate:
        client = OllamaClient()
        if not client.is_available():
            print(f'Cannot reach Ollama at {client.base_url}. Start it, or use --simulate.', file=sys.stderr)
            return 1

    if args.simulate and dataset.custom:
        print('note: --simulate replaces the model with a simulator that answers from your labels, so the '
              'scores are not a measurement of any model. Drop --simulate to evaluate your real model.',
              file=sys.stderr)
    print(f"Evaluating {len(labels)} invoices from {dataset.name}, arms: {', '.join(arms)}"
          f" ({'SIMULATED' if args.simulate else 'REAL: ' + settings.ollama_model})", file=sys.stderr)

    started = time.time()
    arm_results = {}
    ctx = simulated_llm(labels, seed=args.seed) if args.simulate else nullcontext()
    with ctx:
        for arm in arms:
            arm_results[arm] = run_arm(arm, labels, dataset.files_dir,
                                       progress=_progress, keep_data=args.keep_data)

    meta = {
        'mode': 'SIMULATED' if args.simulate else 'REAL',
        'model': f'simulator (seed {args.seed})' if args.simulate else settings.ollama_model,
        'post_threshold': CLASSIFICATION_POST_THRESHOLD,
        'seed': args.seed if args.simulate else None,
        'dataset_name': dataset.name,
        'dataset_hash': dataset.fingerprint,
        'dataset_warnings': dataset.warnings,
        'duration_seconds': round(time.time() - started, 1),
    }
    report = build_report(labels, arm_results, meta)
    md = render_markdown(report)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    import json
    (args.out_dir / f'{stamp}.json').write_text(json.dumps(report, indent=2))
    (args.out_dir / f'{stamp}.md').write_text(md)
    print(md)
    print(f'\nSaved {args.out_dir / (stamp + '.md')} and .json', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())