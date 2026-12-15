import pytest
from decimal import Decimal
from evaluation import metrics as m
from evaluation.metrics import InvoiceResult, ResultLine

def label(file='a.pdf', split='eval', vendor='Acme Co', lines=None, **over):
    lines = lines or [
        {'description': 'Hosting', 'amount': '100.00', 'account': '6210', 'ambiguous': False, 'exception': False},
        {'description': 'Monthly fee', 'amount': '50.00', 'account': '6210', 'ambiguous': True, 'exception': False}
    ]
    sub = sum(Decimal(l['amount']) for l in lines)
    base = {'file': file, 'split': split, 'vendor': vendor, 'invoice_number': 'INV-1', 'invoice_date': '2025-03-01', 'subtotal': str(sub), 'tax': '0.00',
        'total': str(sub), 'lines': lines}
    base.update(over)

    return base

def result(file='a.pdf', status='POSTED', accounts=('6210', '6210'), amounts=('100.00', '50.00'), raw=None, conf=None, **over):
    lines = []

    for i, (amt, acct) in enumerate(zip(amounts, accounts)):
        lines.append(ResultLine(description=f'line{i}', amount=Decimal(amt), account=acct, raw_account=(raw[i] if raw else acct), raw_confidence=(conf[i] if conf else None)))
    
    base = dict(file=file, status=status, vendor_name='Acme Co', invoice_number='INV-1', invoice_date='2025-03-01', subtotal=Decimal('150.00'),
        tax=Decimal('0.00'), total=Decimal('150.00'), lines=lines)
    base.update(over)

    return InvoiceResult(**base)

class TestWilson:
    def test_empty_sample(self):
        assert m.wilson_interval(0, 0) == (0.0, 0.0)

    def test_known_value(self):
        lo, hi = m.wilson_interval(8, 10)
        assert lo == pytest.approx(0.490, abs=0.002)
        assert hi == pytest.approx(0.943, abs=0.002)

    def test_zero_successes_has_zero_lower_bound_but_nonzero_upper(self):
        lo, hi = m.wilson_interval(0, 10)
        assert lo == 0.0 and 0.2 < hi < 0.35

    def test_all_successes_has_upper_bound_one(self):
        lo, hi = m.wilson_interval(10, 10)
        assert hi == pytest.approx(1.0) and 0.65 < lo < 0.75

    def test_more_data_narrows_the_interval(self):
        lo1, hi1 = m.wilson_interval(8, 10)
        lo2, hi2 = m.wilson_interval(80, 100)
        assert (hi2 - lo2) < (hi1 - lo1)

    def test_rate_with_no_samples_is_none(self):
        assert m.rate(0, 0)["rate"] is None


class TestNormalizeName:
    def test_ignores_case_punctuation_and_spacing(self):
        assert m.normalize_name('CloudHost Solutions, Inc.') == m.normalize_name('cloudhost solutions inc')

    def test_none_is_empty(self):
        assert m.normalize_name(None) == ''


class TestAlignLines:
    def test_matches_by_amount_regardless_of_order(self):
        lab = label()
        res = result(accounts=('A', 'B'), amounts=('50.00', '100.00'))
        pairs = m.align_lines(lab, res)
        assert pairs[0][1].amount == Decimal('100.00')
        assert pairs[1][1].amount == Decimal('50.00')

    def test_unmatched_expected_line_is_none(self):
        pairs = m.align_lines(label(), result(accounts=('6210',), amounts=('100.00',)))
        assert pairs[1][1] is None

    def test_each_extracted_line_used_once(self):
        lines = [{'description': 'x', 'amount': '10.00', 'account': 'A'},
                 {'description': 'y', 'amount': '10.00', 'account': 'A'}]
        res = result(accounts=('A',), amounts=('10.00',))
        pairs = m.align_lines(label(lines=lines), res)
        assert pairs[0][1] is not None and pairs[1][1] is None


class TestExtractionScoring:
    def test_all_correct(self):
        assert all(m.score_extraction(label(), result()).values())

    def test_vendor_typo_fails_only_vendor(self):
        s = m.score_extraction(label(), result(vendor_name='Acme'))
        assert s['vendor'] is False and s['total'] is True

    def test_vendor_match_ignores_punctuation(self):
        assert m.score_extraction(label(), result(vendor_name='ACME, CO.'))['vendor'] is True

    def test_wrong_date(self):
        assert m.score_extraction(label(), result(invoice_date='2025-03-02'))['invoice_date'] is False

    def test_total_within_half_a_cent_is_correct(self):
        assert m.score_extraction(label(), result(total=Decimal('150.004')))['total'] is True

    def test_total_off_by_a_cent_is_wrong(self):
        assert m.score_extraction(label(), result(total=Decimal('150.01')))['total'] is False

    def test_missing_field_is_wrong_not_a_crash(self):
        s = m.score_extraction(label(), result(total=None, vendor_name=None, invoice_number=None))
        assert not s['total'] and not s['vendor'] and not s['invoice_number']

    def test_phantom_extra_line_fails_line_items(self):
        res = result(accounts=('6210', '6210', '6210'), amounts=('100.00', '50.00', '7.00'))
        assert m.score_extraction(label(), res)['line_items'] is False

    def test_dropped_line_fails_line_items(self):
        res = result(accounts=('6210',), amounts=('100.00',))
        assert m.score_extraction(label(), res)['line_items'] is False


class TestInvoiceScoring:
    def test_fully_correct(self):
        s = m.score_invoice(label(), result())
        assert s.fully_correct and s.classification_ok and s.extraction_ok

    def test_wrong_account_breaks_classification_not_extraction(self):
        s = m.score_invoice(label(), result(accounts=('6210', '7900')))
        assert s.extraction_ok and not s.classification_ok and not s.fully_correct

    def test_extraction_error_breaks_fully_correct_even_if_accounts_right(self):
        s = m.score_invoice(label(), result(vendor_name='Wrong Vendor'))
        assert s.classification_ok and not s.extraction_ok and not s.fully_correct

    def test_unextracted_line_scores_wrong_and_unmatched(self):
        s = m.score_invoice(label(), result(accounts=('6210',), amounts=('100.00',)))
        missing = [o for o in s.lines if not o.matched]
        assert len(missing) == 1 and missing[0].correct is False and missing[0].predicted is None

    def test_flags_carried_onto_line_outcomes(self):
        s = m.score_invoice(label(), result())
        assert [o.ambiguous for o in s.lines] == [False, True]


class TestDecisionAnalysis:
    def _scores(self):
        good = m.score_invoice(label('1.pdf'), result('1.pdf', 'POSTED'))
        silent = m.score_invoice(label('2.pdf'), result('2.pdf', 'POSTED', accounts=('6210', '7900')))
        caught = m.score_invoice(label('3.pdf'), result('3.pdf', 'NEEDS_REVIEW', accounts=('6210', '7900')))
        needless = m.score_invoice(label('4.pdf'), result('4.pdf', 'NEEDS_REVIEW'))
        return [good, silent, caught, needless]

    def test_two_by_two_counts(self):
        c = m.decision_analysis(self._scores())['counts']
        assert c == {'posted_correct': 1, 'posted_wrong': 1, 'held_correct': 1, 'held_wrong': 1}

    def test_rates(self):
        d = m.decision_analysis(self._scores())
        assert d['straight_through_rate']['rate'] == 0.5      # 2 of 4 posted
        assert d['silent_error_rate']['rate'] == 0.5          # 1 of 2 posted was wrong
        assert d['error_catch_rate']['rate'] == 0.5           # 2 wrong, 1 held
        assert d['review_precision']['rate'] == 0.5           # 2 reviewed, 1 needed it

    def test_nothing_posted_gives_undefined_silent_error_rate(self):
        s = [m.score_invoice(label(), result(status='NEEDS_REVIEW'))]
        assert m.decision_analysis(s)['silent_error_rate']['rate'] is None

    def test_failed_invoice_counts_as_held(self):
        s = [m.score_invoice(label(), result(status='FAILED', total=None))]
        d = m.decision_analysis(s)
        assert d['counts']['held_wrong'] == 1 and d['statuses'] == {'FAILED': 1}


class TestPerAccount:
    def test_precision_recall(self):
        s = [m.score_invoice(label(), result(accounts=('6210', '7900')))]
        pa = m.per_account(s)
        assert pa['6210']['tp'] == 1 and pa['6210']['fn'] == 1 and pa['6210']['fp'] == 0
        assert pa['6210']['recall'] == 0.5 and pa['6210']['precision'] == 1.0
        assert pa['7900']['fp'] == 1 and pa['7900']['precision'] == 0.0

    def test_top_confusions_ranked(self):
        s = [m.score_invoice(label('a.pdf'), result('a.pdf', accounts=('7900', '7900'))),
             m.score_invoice(label('b.pdf'), result('b.pdf', accounts=('6210', '7900')))]
        top = m.top_confusions(s)
        assert top[0] == {'expected': '6210', 'predicted': '7900', 'count': 3}


class TestCalibration:
    def test_expected_calibration_error_hand_computed(self):
        def inv(file, raws, confs):
            lines = [{'description': str(i), 'amount': f'{10 + i}.00', 'account': '6210'} for i in range(len(raws))]
            res = result(file, accounts=('6210',) * len(raws),
                         amounts=tuple(f'{10 + i}.00' for i in range(len(raws))), raw=raws, conf=confs)
            return m.score_invoice(label(file, lines=lines), res)

        scores = [inv('a', ['6210', '6210', '6210', '7900'], [0.95] * 4),
                  inv('b', ['6210', '7900'], [0.60, 0.60])]
        cal = m.calibration(scores)
        assert cal['n'] == 6
        assert cal['ece'] == pytest.approx(1.0 / 6, abs=1e-6)
        top = next(b for b in cal['buckets'] if b['range'][0] == 0.9)
        assert top['n'] == 4 and top['accuracy'] == 0.75

    def test_uses_raw_pick_not_post_memory_account(self):
        lines = [{'description': 'x', 'amount': '10.00', 'account': '6210'}]
        res = result(accounts=('6210',), amounts=('10.00',), raw=('7900',), conf=(0.9,))
        s = [m.score_invoice(label(lines=lines), res)]
        assert m.calibration(s)['buckets'][3]['accuracy'] == 0.0

    def test_no_confidences_gives_none(self):
        assert m.calibration([m.score_invoice(label(), result())])['ece'] is None


class TestCompare:
    def test_fixed_regressed_and_unchanged(self):
        lines = [{'description': f'l{i}', 'amount': f'{i + 1}0.00', 'account': 'A'} for i in range(4)]
        lab = label(lines=lines)
        amts = tuple(f'{i + 1}0.00' for i in range(4))
        base = m.score_invoice(lab, result(accounts=('A', 'A', 'X', 'X'), amounts=amts))
        other = m.score_invoice(lab, result(accounts=('A', 'X', 'A', 'X'), amounts=amts))
        c = m.compare([base], [other])
        assert (c['both_right'], c['regressed'], c['fixed'], c['both_wrong']) == (1, 1, 1, 1)
        assert c['net'] == 0 and c['lines_compared'] == 4
        assert c['regressed_examples'][0]['before'] == 'A' and c['regressed_examples'][0]['after'] == 'X'


class TestSummarizeAndRestrict:
    def test_restrict_by_split(self):
        s = [m.score_invoice(label('h.pdf', split='history'), result('h.pdf')),
             m.score_invoice(label('e.pdf', split='eval'), result('e.pdf'))]
        assert [x.file for x in m.restrict(s, 'eval')] == ['e.pdf']
        assert len(m.restrict(s, None)) == 2

    def test_summarize_shape_and_numbers(self):
        s = [m.score_invoice(label('a.pdf'), result('a.pdf')),
             m.score_invoice(label('b.pdf'), result('b.pdf', accounts=('6210', '7900')))]
        out = m.summarize(s)
        assert out['n_invoices'] == 2
        assert out['classification']['line_accuracy']['k'] == 3
        assert out['classification']['line_accuracy']['n'] == 4
        assert out['classification']['ambiguous_lines']['rate'] == 0.5
        assert out['end_to_end']['invoice_correct']['rate'] == 0.5

    def test_memory_overrides_summed(self):
        s = [m.score_invoice(label('a.pdf'), result('a.pdf', memory_overrides=2)),
             m.score_invoice(label('b.pdf'), result('b.pdf', memory_overrides=3))]
        assert m.summarize(s)['memory_overrides'] == 5