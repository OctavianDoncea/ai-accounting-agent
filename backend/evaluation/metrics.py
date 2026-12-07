"""Scoring: compare what the pipeline produced against ground-truth labels."""
import re
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

AMOUNT_TOLERANCE = Decimal('0.005')
CALIBRATION_EDGES = [0.0, 0.5, 0.7, 0.9, 1.0001]

# Data carried from the runner into scoring
@dataclass
class ResultLine:
    description: str
    amount: Decimal
    account: str | None = None
    raw_account: str | None = None
    raw_confidence: float | None = None


@dataclass
class InvoiceResult:
    file: str
    status: str
    vendor_name: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    lines: list[ResultLine] = field(default_factory=list)
    memory_overrides: int = 0
    error: str | None = None


@dataclass
class LineOutcome:
    file: str
    description: str
    amount: str
    expected: str
    predicted: str | None
    raw_predicted: str | None
    raw_confidence: float | None
    matched: bool
    correct: bool
    ambiguous: bool
    exception: bool


@dataclass
class InvoiceScore:
    file: str
    split: str
    vendor: str
    status: str
    extraction: dict[str, bool]
    extraction_ok: bool
    lines: list[LineOutcome]
    classification_ok: bool
    fully_correct: bool
    memory_overrides: int

    @property
    def posted(self) -> bool:
        return self.status == 'POSTED'


# Statistics helpers
def wilson_interval(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)

    p = k / n
    denom = 1 + z ** 2 / n
    centre = (p + z ** 2 / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z ** 2 / (4 * n ** 2)) / denom

    return (max(0.0, centre - half), min(1.0, centre + half))

def rate(k: int, n: int) -> dict:
    lo, hi = wilson_interval(k, n)
    return {'k': k, 'n': n, 'rate': (k / n) if n else None, 'lo': lo, 'hi': hi}

def normalize_name(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", '', (s or '').lower())

def _close(a: Decimal | None, b: Decimal) -> bool:
    return a is not None and abs(a - b) <= AMOUNT_TOLERANCE

# Per-invoice scoring
def align_lines(label: dict, result: InvoiceResult) -> list[tuple[dict, ResultLine | None]]:
    """Pair each expected line with the extracted line that has the same amount. Matching on amount (not position or description) keeps classification 
    scoring fair when extraction reorders or rewords lines. Each extracted line is used atmost once. An expected line with no counterpart is 'unmatched'."""
    available = list(result.lines)
    pairs: list[tuple[dict, ResultLine | None]] = []

    for exp in label['lines']:
        target = Decimal(exp['amount'])
        candidates = [r for r in available if abs(r.amount - target) <= AMOUNT_TOLERANCE]
        hit = next((r for r in candidates if normalize_name(r.description) == normalize_name(exp['description'])), candidates[0] if candidates else None)

        if hit is not None:
            available.remove(hit)

        pairs.append((exp, hit))

    return pairs

def score_extraction(label: dict, result: InvoiceResult) -> dict[str, bool]:
    pairs = align_lines(label, result)
    return {
        'vendor': normalize_name(result.vendor_name) == normalize_name(label['vendor']),
        'invoice_number': (result.invoice_number or '').strip().upper() == label['invoice_number'].upper(),
        'invoice_date': result.invoice_date == label['invoice_date'],
        'subtotal': _close(result.subtotal, Decimal(label['subtotal'])),
        'tax': _close(result.tax, Decimal(label['tax'])),
        'total': _close(result.total, Decimal(label['total'])),
        'lines_items': all(m is not None for _, m in pairs) and len(result.lines) == len(label['lines'])
    }

def score_invoice(label: dict, result: InvoiceResult) -> InvoiceScore:
    extraction = score_extraction(label, result)
    outcomes: list[LineOutcome] = []

    for exp, match in align_lines(label, result):
        predicted = match.account if match else None
        outcomes.append(LineOutcome(
            file=label['file'], description=exp['description'], amount=exp['amount'], expected=exp['account'], predicted=predicted,
            raw_predicted=match.raw_account if match else None, raw_confidence=match.raw_confidence if match else None,
            matched=match is not None, correct=(predicted == exp['account']), ambiguous=exp.get('ambiguous', False), exception=exp.get('exception', False)
        ))
    
    extraction_ok = all(extraction.values())
    classification_ok = all(o.correct for o in outcomes)

    return InvoiceScore(file=label['file'], split=label['split'], vendor=label['vendor'], status=result.status, extraction=extraction,
        extraction_ok=extraction_ok, lines=outcomes, classification_ok=classification_ok, fully_correct=extraction_ok and classification_ok,
        memory_overrides=result.memory_overrides
    )

def score_all(labels: list[dict], results: dict[str, InvoiceResult]) -> list[InvoiceScore]:
    return [score_invoice(l, results[l['file']]) for l in labels if l['file'] in results]

# Aggregation
def decision_analysis(scores: list[InvoiceScore]) -> dict:
    n = len(scores)
    posted = [s for s in scores if s.posted]
    held = [s for s in scores if not s.posted]
    reviewed = [s for s in scores if s.status == 'NEEDS_REVIEW']
    wrong = [s for s in scores if not s.fully_correct]
    posted_wrong = [s for s in posted if not s.fully_correct]

    return {
        'counts': {
            'posted_correct': len(posted) - len(posted_wrong),
            'posted_wrong': len(posted_wrong),
            'held_correct': sum(1 for s in held if s.fully_correct),
            'held_wrong': sum(1 for s in held if not s.fully_correct),
        },
        'straight_through_rate': rate(len(posted), n),
        'silent_error_rate': rate(len(posted_wrong), len(posted)),
        'error_catch_rate': rate(sum(1 for s in wrong if not s.posted), len(wrong)),
        'review_precision': rate(sum(1 for s in reviewed if not s.fully_correct), len(reviewed)),
        'statuses': dict(Counter(s.status for s in scores))
    }

def per_account(scores: list[InvoiceScore]) -> dict:
    tp: Counter = Counter()
    fn: Counter = Counter()
    fp: Counter = Counter()

    for s in scores:
        for o in s.lines:
            if o.correct:
                tp[o.correct] += 1
            else:
                fn[o.expected] += 1
                if o.predicted is not None:
                    fp[o.predicted] += 1

    out = {}

    for acct in sorted(set(tp) | set(fn) | set(fp)):
        p = tp[acct] / (tp[acct] + fp[acct]) if (tp[acct] + fp[acct]) else None
        r = tp[acct] / (tp[acct] + fn[acct]) if (tp[acct] + fn[acct]) else None
        f1 = (2 * p * r / (p + r)) if p and r else (0.0 if p is not None and r is not None else None)
        out[acct] = {'tp': tp[acct], 'fp': fp[acct], 'fn': fn[acct], 'precision': p, 'recall': r, 'f1': f1}

    return out

def top_confusions(scores: list[InvoiceScore], limit: int = 10) -> list[dict]:
    c: Counter = Counter()
    for s in scores:
        for o in s.lines:
            if not o.correct:
                c[(o.expected, o.predicted or '(line not extracted)')] += 1
    
    return [{'expected': e, 'predicted': p, 'count': n} for (e, p), n in c.most_common(limit)]

def calibration(scores: list[InvoiceScore], edges: list[float] = CALIBRATION_EDGES) -> dict:
    rows = [o for s in scores for o in s.lines if o.matched and o.raw_confidence is not None]
    buckets = []
    gap_total = 0.0
    for lo, hi in zip(edges, edges[1:]):
        inb = [o for o in rows if lo <= o.raw_confidence < hi]

        if not inb:
            buckets.append({'range': [lo, min(hi, 1.0)], 'n': 0, 'mean_confidence': None, 'accuracy': None})
            continue

        acc = sum(1 for o in inb if o.raw_confidence == o.expected) / len(inb)
        conf = sum(o.raw_confidence for o in inb) / len(inb)
        gap_total += len(inb) * abs(acc - conf)
        buckets.append({'range': [lo, min(hi, 1.0)], 'n': len(inb), 'mean_confidence': conf, 'accuracy': acc})

    return {'buckets': buckets, 'ece': (gap_total / len(rows)) if rows else None, 'n': len(rows)}

def summarize(scores: list[InvoiceScore]) -> dict:
    n = len(scores)
    fields = ['vendor', 'invoice_number', 'invoice_date', 'subtotal', 'tax', 'total', 'line_items']
    all_lines = [o for s in scores for o in s.lines]

    def line_rate(pred) -> dict:
        sel = [o for o in all_lines if pred(o)]
        return rate(sum(1 for o in sel if o.correct), len(sel))

    return {
        'n_invoices': n,
        'extraction': {
            'per_field': {f: rate(sum(1 for s in scores if s.extraction[f]), n) for f in fields},
            'invoice_correct': rate(sum(1 for s in scores if s.extraction_ok), n)
        },
        'classification': {
            'line_accuracy': line_rate(lambda o: True),
            'ambiguous_lines': line_rate(lambda o: o.ambiguous),
            'clear_lines': line_rate(lambda o: not o.ambiguous and not o.exception),
            'exception_lines': line_rate(lambda o: o.exception),
            'invoice_correct': rate(sum(1 for s in scores if s.classification_ok), n),
            'lines_not_extracted': sum(1 for o in all_lines if not o.matched)
        },
        'end_to_end': {'invoice_correct': rate(sum(1 for s in scores if s.fully_correct), n)},
        'decisions': decision_analysis(scores),
        'calibration': calibration(scores),
        'per_account': per_account(scores),
        'top_confusions': top_confusions(scores),
        'memory_overrides': sum(s.memory_overrides for s in scores)
    }

def _keyed(scores: list[InvoiceScore]) -> dict[str, InvoiceScore]:
    seen: Counter = Counter()
    out = {}

    for s in scores:
        for o in s.lines:
            k = (o.file, o.amount)
            out[k + (seen[k],)] = o
            seen[k] += 1

    return out

def compare(baseline: list[InvoiceScore], other: list[InvoiceScore]) -> dict:
    """Line-by-line paired comparison of two runs over the same invoices."""

    base = _keyed(baseline)
    other = _keyed(other)
    keys = sorted(set(base) & set(other))
    fixed, regressed = [], []
    both_right = both_wrong = 0

    for k in keys:
        b, o = base[k], other[k]
        if not b.correct and o.correct:
            fixed.append(_transition(b, o))
        elif b.correct and not o.correct:
            regressed.append(_transition(b, o))
        elif b.correct:
            both_right += 1
        else:
            both_wrong += 1

    return {
        'lines_compared': len(keys),
        'fixed': len(fixed),
        'regressed': len(regressed),
        'both_right': both_right,
        'both_wrong': both_wrong,
        'net': len(fixed) - len(regressed),
        'fixed_examples': fixed,
        'regressed_examples': regressed
    }

def _transition(before: LineOutcome, after: LineOutcome) -> dict:
    return {'file': before.file, 'description': before.description, 'expected': before.expected, 'before': before.predicted, 'after': after.predicted}

def restrict(scores: list[InvoiceScore], split: str | None) -> list[InvoiceScore]:
    return scores if split is None else [s for s in scores if s.split == split]