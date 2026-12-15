"""Turn raw per-invoice results into a report: a JSON document for machines and a Markdown document for people (and for pasting into a README)."""

from datetime import datetime, timezone
from app.models.vendor_memory import normalize_vendor
from evaluation import metrics as m
from evaluation.generate_dataset import dataset_hash
from evaluation.metrics import InvoiceResult

MEMORY_ARMS = ('memory-online', 'memory-seeded')

def build_report(labels: list[dict], arm_results: dict[str, dict[str, InvoiceResult]], meta: dict) -> dict:
    scores = {arm: m.score_all(labels, res) for arm, res in arm_results.items()}
    history_vendors = {normalize_vendor(l['vendor']) for l in labels if l['split'] == 'history'}
    report = {
        'meta': {
            'dataset_hash': dataset_hash(labels),
            **meta,
            'generated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'n_invoices': len(labels),
            'n_eval_invoices': sum(1 for l in labels if l['split'] == 'eval'),
            'n_eval_with_history': sum(1 for l in labels if l['split'] == 'eval' and normalize_vendor(l['vendor']) in history_vendors)
        },
        'arms': {},
        'comparisons': {}
    }

    for arm, sc in scores.items():
        report['arms'][arm] = {'all': m.summarize(sc), 'eval': m.summarize(m.restrict(sc, 'eval'))}

    if 'baseline' in scores:
        base_eval = m.restrict(scores['baseline'], 'eval')

        for arm in MEMORY_ARMS:
            if arm in scores:
                report['comparisons'][arm] = m.compare(base_eval, m.restrict(scores[arm], 'eval'))

    return report

# Markdown rendering
def pct(r: dict | None) -> str:
    if not r or r['rate'] is None:
        return 'n/a'

    return f"{r['rate'] * 100:.1f}% ({r['k']}/{r['n']}; CI {r['lo'] * 100:.0f}-{r['hi'] * 100:.0f}%)"

def _table(header: list[str], rows: list[list[str]]) -> str:
    out = ['| ' + ' | '.join(header) + ' |', '|', '|'.join('---' for _ in header) + '|']
    out += ['| ' + ' | '.join(str(c) for c in row) + ' |' for row in rows]

    return '\n'.join(out)

def notes(report: dict) -> list[str]:
    meta, arms = report['meta'], report['arms']
    out = list(meta.get('dataset_warnings', []))
    ref = arms['baseline' if 'baseline' in arms else next(iter(arms))]['all']
    n_lines = ref['classification']['line_accuracy']['n']

    if meta['n_invoices'] < 20 or n_lines < 40:
        out.append(f"Small dataset ({meta['n_invoices']} invoices, {n_lines} lines): the confidence intervals are wide. "
            "Treat anything but large differences as noise.")
    if any(a in arms for a in MEMORY_ARMS) and meta.get('n_eval_with_history', 0) == 0:
        out.append('No eval invoice comes from a vendor that has history, so vendor memory has nothing to act on and the memory comparison is left out.')

    return out

def render_markdown(report: dict) -> str:
    meta, arms = report['meta'], report['arms']
    L: list[str] = []
    simulated = meta.get('mode') == 'SIMULATED'

    L.append('# Evaluation report')
    L.append('')

    if simulated:
        L.append('> **SIMULATED RUN.** The LLM was replaced by a deterministic simulator with preset error rates. These numbers describe the simulator, '
            '**not** any real model. They exist to prove the harness measures correctly and to demo the report format.'
        )
        L.append('')

    L.append(_table(['', ''], [
        ['Mode', meta.get('mode', '?')],
        ['Model', meta.get('model', '?')],
        ['Dataset', f"{meta['dataset_name'] + ': ' if meta.get('dataset_name') else ''}"
            f"{meta['n_invoices']} invoices ({meta['n_eval_invoices']} in eval split), hash `{meta['dataset_hash']}`"],
        ['Auto-post confidence threshold', str(meta.get('post_threshold', '?'))],
        ['Arms run', ', '.join(arms)],
        ['Generated', meta['generated_at']]
    ]))
    L.append('')
    L.append("Rates show 'k/n' and a confidence interval (CI). With a dataset this small, treat differences that sit inside each other's intervals as noise.")
    L.append('')

    dataset_notes = notes(report)
    if dataset_notes:
        L.append('**Notes on this dataset**')
        L.append('')
        L += [f'- {n}' for n in dataset_notes]
        L.append('')

    ref_arms = 'baseline' if 'baseline' in arms else next(iter(arms))
    ref = arms[ref_arms]['all']
    
    L.append(f"## 1. Extraction (`{ref_arms}`, all {ref['n_invoices']} invoices)")
    L.append('')
    L.append(_table(['Field', 'Accuracy'], [[f, pct(r)] for f, r in ref['extraction']['per_field'].items()] + [['**every field correct**', pct(ref['extraction']['invoice_correct'])]]))
    L.append('')

    c = ref['classification']
    L.append(f'## 2. Classification (`{ref_arms}`, per line)')
    L.append('')
    L.append(_table(['Slice', 'Line accuracy'], [
        ['All lines', pct(c['line_accuracy'])],
        ['Clear lines (description reveals the account)', pct(c['clear_lines'])],
        ['Ambiguous lines ("Monthly services")', pct(c['ambiguous_lines'])],
        ['Exception lines (different account than the vendor usually uses)', pct(c['exception_lines'])]
    ]))
    L.append('')
    L.append(f"Lines the pipeline never extracted (scored wrong): **{c['lines_not_extracted']}**.")
    L.append('')

    d = ref['decisions']
    k = d['counts']
    L.append(f'## 3. Decisions  (`{ref_arms}`) - the numbers that matter')
    L.append('')
    L.append('A wrong invoice sent to review costs a minute. A wrong invoice **auto-posted** corrupts the books.')
    L.append('')
    L.append(_table(['', 'Correct', 'Wrong'], [
        ['**Auto-posted**', k['posted_correct'], f"**{k['posted_wrong']}**  <- silent errors"],
        ['**Held for review / failed**', k['held_correct'], f"{k['held_wrong']} <- caught"]
    ]))
    L.append('')
    L.append(_table(['Metric', 'Value', 'Better'], [
        ['Straight-through rate (posted with no human)', pct(d['straight_through_rate']), 'higher'],
        ['Silent error rate (of auto-posted, how many wrong)', pct(d['silent_error_rate']), 'lower'],
        ['Error catch rate (of wrong invoices, how many not auto-posted)', pct(d['error_catch_rate']), 'higher'],
        ['Review precision (of reviewed, how many truly needed it)', pct(d['review_precision']), 'higher'],
    ]))
    L.append('')

    cal = ref['calibration']
    L.append(f"## 4. Confidence calibration (`{ref_arms}`, LLM's own pick before vendor memory)")
    L.append('')
    L.append(_table(['stated confidence', 'Lines', 'Mean confidence', 'Actual accuracy'], [
        [f"{b['range'][0]:.1f}-{b['range'][1]:.1f}", b['n'],
        'n/a' if b['mean_confidence'] is None else f"{b['mean_confidence']:.2f}",
        'n/a' if b['accuracy'] is None else f"{b['accuracy'] * 100:.0f}%"]
        for b in cal['buckets']
    ]))
    ece = cal['ece']
    L.append('')
    L.append(f"Expected calibration error: **{'n/a' if ece is None else f'{ece:.3f}'}** (0 = confidence is perfectly trustworthy)."
        'If high confidence buckets are not much more accurate than the low ones, the auto-post threshold is not protecting you.'
    )
    L.append('')

    if 'baseline' in arms and any(a in arms for a in MEMORY_ARMS) and meta.get('n_eval_with_history', 0) > 0:
        L.append(f"## 5. Vendor memory ablation  (eval split, {meta['n_eval_invoices']} invoices)")
        L.append('')
        L.append('Same invoices, same model behaviour; the only variable is vendor memory.')
        L.append('')

        cols = ['baseline'] + [a for a in MEMORY_ARMS if a in arms]
        rows_spec = [
            ('Line accuracy (all)', lambda s: s['classification']['line_accuracy']),
            ('Line accuracy (ambiguous)', lambda s: s['classification']['ambiguous_lines']),
            ('Line accuracy (exception)', lambda s: s['classification']['exception_lines']),
            ('Invoice fully correct (end to end)', lambda s: s['end_to_end']['invoice_correct']),
            ('Straight through rate', lambda s: s['decisions']['straight_through_rate']),
            ('Silent error rate (lower is better)', lambda s: s['decisions']['silent_error_rate']),
            ('Error catch rate', lambda s: s['decisions']['error_catch_rate'])
        ]

        L.append(_table(['Metric'] + cols, [[name] + [pct(get(arms[a]['eval'])) for a in cols] for name, get in rows_spec]))
        L.append('')
        L.append(_table(['Paired line comparison vs baseline'] + [a for a in cols[1:]], [
            ['Lines compared'] + [report['comparisons'][a]['lines_compared'] for a in cols [1:]],
            ['Fixed (wrong -> right)'] + [report['comparisons'][a]['fixed'] for a in cols [1:]],
            ['Regressed (right -> wrong)'] + [report['comparisons'][a]['regressed'] for a in cols [1:]],
            ['**Net**'] + [f"**{report['comparisons'][a]['net']:+d}**" for a in cols [1:]],
            ['Lines rewritten by memory'] + [arms[a]['eval']['memory_overrides'] for a in cols [1:]],
        ]))
        L.append('')

        for a in cols[1:]:
            reg = report['comparisons'][a]['regressed_examples']

            if reg:
                L.append(f"**Regressions under `{a}`** (memory broke a line that was right):")
                L.append('')
                L.append(_table(['Invoice', 'Line', 'Expected', 'Baseline', 'With memory'],
                    [[r['file'], r['description'], r['expected'], r['before'], r['after']] for r in reg[:10]]
                ))
                L.append('')

    L.append(f'## 6. Error analysis (`{ref_arms}`)')
    L.append('')

    if ref['top_confusions']:
        L.append(_table(['Expected', 'Predicted', 'Count'], [[x['expected'], x['predicted'], x['count']] for x in ref['top_confusions']]))
    else:
        L.append('No misclassified lines.')

    L.append('')
    L.append(_table(['Account', 'Precision', 'Recall', "F1", 'Lines (tp/fn)'], [
        [acct,
        'n/a' if v['precision'] is None else f"{v['precision']:.2f}",
        'n/a' if v['recall'] is None else f"{v['recall']:.2f}",
        'n/a' if v['f1'] is None else f"{v['f1']:.2f}",
        f"{v['tp']}/{v['fn']}"]
        for acct, v in ref['per_account'].items()
    ]))
    L.append('')

    return '\n'.join(L)