import json
import shutil
import pytest
from decimal import Decimal
from pathlib import Path
from app.models.user import User
from evaluation import metrics as m
from evaluation.dataset import DatasetError, assign_splits, fingerprint, load_dataset, locate, mark_exceptions, prepare_labels
from evaluation.generate_dataset import DATASET_DIR, load_labels
from evaluation.label import DRAFT_NAME, draft_labels, find_invoice_files, main as label_main
from evaluation.metrics import InvoiceResult, ResultLine
from evaluation.report import build_report, notes, render_markdown
from evaluation.run import main as run_main
from evaluation.runner import simulated_llm

BUNDLED = DATASET_DIR / 'invoices'
VENDORS = ('CloudHost Solutions Inc.', 'TaskForge Software')

# Helpers
def label(file='a.pdf', vendor='Acme', number='N1', day='2026-01-10', lines=None, **extra):
    lines = lines or [{'description': 'Paper', 'amount': '100.00', 'account': '7100'}]
    try:
        sub = sum(Decimal(l['amount']) for l in lines)
    except Exception:
        sub = Decimal('0')
    return {'file': file, 'vendor': vendor, 'invoice_number': number, 'invoice_date': day,
            'subtotal': str(sub), 'tax': '0.00', 'total': str(sub), 'lines': lines, **extra}

def folder(tmp_path, names=('a.pdf',)) -> Path:
    for n in names:
        (tmp_path / n).write_bytes(b'%PDF-1.4 fake ' + n.encode())
    return tmp_path

def prepare(tmp_path, raw, names=None, **kw):
    names = names if names is not None else [l['file'] for l in raw if isinstance(l, dict) and 'file' in l]
    return prepare_labels(raw, folder(tmp_path, names), **kw)

def problems_of(tmp_path, raw, **kw) -> str:
    with pytest.raises(DatasetError) as exc:
        prepare(tmp_path, raw, **kw)
    return "\n".join(exc.value.problems)

@pytest.fixture
def custom_folder(tmp_path):
    bundled = [l for l in load_labels() if l['vendor'] in VENDORS]
    raw = []
    for i, l in enumerate(sorted(bundled, key=lambda l: (l['vendor'], l['invoice_date'])), 1):
        name = f'scan_{i:02d}.pdf'
        shutil.copy(BUNDLED / l['file'], tmp_path / name)
        raw.append({
            'file': name, 'vendor': l['vendor'], 'invoice_number': l['invoice_number'],
            'invoice_date': l['invoice_date'], 'subtotal': l['subtotal'], 'tax': l['tax'], 'total': l['total'],
            'lines': [{'description': x['description'], 'amount': x['amount'], 'account': x['account']}
                      for x in l['lines']],
        })
    (tmp_path / 'labels.json').write_text(json.dumps(raw, indent=2))
    return tmp_path, raw

def eval_users(db):
    return db.query(User).filter(User.email.like('eval-%@eval.invalid')).all()

# Validation
class TestValidLabels:
    def test_minimal_label_is_accepted_and_filled_in(self, tmp_path):
        labels, warnings = prepare(tmp_path, [label()])
        [l] = labels
        assert l['split'] == 'eval'
        assert l['lines'][0]['quantity'] == 1 and l['lines'][0]['unit_price'] == '100.00'
        assert l['subtotal'] == '100.00' and l['invoice_date'] == '2026-01-10'
        assert any('assigned automatically' in w for w in warnings)

    def test_numbers_may_be_json_numbers(self, tmp_path):
        raw = label()
        raw['total'] = raw['subtotal'] = 100
        raw['tax'] = 0
        raw['lines'][0]['amount'] = 100.0
        raw['invoice_number'] = 1042
        [l], _ = prepare(tmp_path, [raw])
        assert l['total'] == '100' and l['invoice_number'] == '1042'

    def test_negative_line_amounts_are_allowed_for_discounts(self, tmp_path):
        lines = [{'description': 'Work', 'amount': '100.00', 'account': '7100'},
                 {'description': 'Discount', 'amount': '-10.00', 'account': '7100'}]
        labels, warnings = prepare(tmp_path, [label(lines=lines)])
        assert labels[0]['lines'][1]['amount'] == '-10.00'
        assert not any('add up' in w for w in warnings)

    def test_bundled_dataset_passes_the_same_checks_unchanged(self):
        bundled = load_labels()
        labels, _ = prepare_labels(bundled, BUNDLED)
        by_file = {l['file']: l for l in labels}
        for b in bundled:
            assert by_file[b['file']]['split'] == b['split']
            assert [x['exception'] for x in by_file[b['file']]['lines']] == [x['exception'] for x in b['lines']]


class TestInvalidLabels:
    def test_every_problem_is_reported_at_once(self, tmp_path):
        text = problems_of(tmp_path, [{'file': 'a.pdf'}, {'vendor': 'x'}], names=['a.pdf'])
        for field in ('vendor', 'invoice_number', 'invoice_date', 'subtotal', 'tax', 'total', 'lines'):
            assert f"missing required field '{field}'" in text
        assert 'entry #2' in text and "'file' must be a non-empty string" in text

    def test_not_a_list_or_empty(self, tmp_path):
        for raw in ({}, [], 'x'):
            with pytest.raises(DatasetError):
                prepare_labels(raw, tmp_path)

    def test_missing_file(self, tmp_path):
        assert 'file not found' in problems_of(tmp_path, [label('ghost.pdf')], names=[])

    def test_file_must_be_a_plain_name(self, tmp_path):
        assert 'plain file name' in problems_of(tmp_path, [label('sub/a.pdf')], names=[])

    def test_unsupported_extension(self, tmp_path):
        assert 'unsupported file type' in problems_of(tmp_path, [label('a.docx')], names=['a.docx'])

    def test_duplicate_file(self, tmp_path):
        assert 'listed more than once' in problems_of(tmp_path, [label(), label(number='N2')], names=['a.pdf'])

    @pytest.mark.parametrize('bad', ['14/03/2026', '2026-13-01', '', 'yesterday'])
    def test_bad_dates(self, tmp_path, bad):
        assert 'YYYY-MM-DD' in problems_of(tmp_path, [label(day=bad)])

    @pytest.mark.parametrize('field,value,fragment', [
        ('total', 'twelve', 'not a number'), ('total', 'NaN', 'not a finite number'),
        ('tax', '-5', 'negative'), ('subtotal', '', 'missing or empty'), ('subtotal', None, 'missing or empty'),
    ])
    def test_bad_amounts(self, tmp_path, field, value, fragment):
        raw = label()
        raw[field] = value
        assert fragment in problems_of(tmp_path, [raw])

    def test_empty_vendor_and_number(self, tmp_path):
        text = problems_of(tmp_path, [label(vendor='  ', number='')])
        assert "'vendor' is empty" in text and "'invoice_number' is empty" in text

    def test_line_problems(self, tmp_path):
        lines = [{'description': '', 'amount': 'x', 'account': ''}, 'nope',
                 {'description': 'ok', 'amount': '5', 'account': '7100', 'ambiguous': 'yes'}]
        text = problems_of(tmp_path, [label(lines=lines)])
        assert "line 1: 'description'" in text and "line 1 amount" in text and "line 1: 'account'" in text
        assert "line 2: expected an object" in text and "'ambiguous' must be true or false" in text

    def test_lines_must_be_a_non_empty_list(self, tmp_path):
        raw = label()
        raw['lines'] = []
        assert "'lines' must be a non-empty list" in problems_of(tmp_path, [raw])

    def test_account_must_exist_in_the_chart_when_checked(self, tmp_path):
        raw = [label(lines=[{'description': 'x', 'amount': '1.00', 'account': '9999'}])]
        assert 'not a classifiable account' in problems_of(tmp_path, raw, valid_accounts={'7100'})
        labels, _ = prepare(tmp_path, raw)          # not checked without a chart
        assert labels[0]['lines'][0]['account'] == '9999'

    def test_unreviewed_drafts_are_refused(self, tmp_path):
        text = problems_of(tmp_path, [label(needs_review=True), label('b.pdf', number='N2', needs_review=True)])
        assert '2 invoice(s) are still marked "needs_review"' in text and 'a.pdf' in text
        assert 'agrees with itself' in text

    def test_needs_review_false_is_fine(self, tmp_path):
        prepare(tmp_path, [label(needs_review=False)])

    def test_split_is_all_or_nothing(self, tmp_path):
        raw = [label(split='history'), label('b.pdf', number='N2')]
        assert 'on every invoice or on none' in problems_of(tmp_path, raw)

    def test_split_values(self, tmp_path):
        assert "'split' must be" in problems_of(tmp_path, [label(split='test')])

    def test_needs_an_eval_invoice(self, tmp_path):
        raw = [label(split='history'), label('b.pdf', number='N2', split='history')]
        assert 'nothing to score' in problems_of(tmp_path, raw)


class TestWarnings:
    def test_arithmetic_typos_warn_but_do_not_fail(self, tmp_path):
        raw = label()
        raw['subtotal'] = '120.00'
        raw['total'] = '130.00'
        _, warnings = prepare(tmp_path, [raw])
        assert any('lines add up to 100.00 but subtotal is 120.00' in w for w in warnings)
        assert any('subtotal + tax is 120.00 but total is 130.00' in w for w in warnings)

    def test_unknown_keys_warn_but_underscore_keys_are_silent(self, tmp_path):
        raw = label(vendor_name='typo', _pipeline_status='POSTED')
        raw['lines'][0]['acount'] = 'typo'
        _, warnings = prepare(tmp_path, [raw])
        assert any("unknown field 'vendor_name'" in w for w in warnings)
        assert any("unknown field 'acount'" in w for w in warnings)
        assert not any('_pipeline_status' in w for w in warnings)

    def test_unlabelled_files_are_noted(self, tmp_path):
        _, warnings = prepare(tmp_path, [label()], names=['a.pdf', 'b.pdf', 'notes.txt'])
        assert any('1 invoice file(s)' in w and 'b.pdf' in w for w in warnings)

    def test_no_history_is_noted(self, tmp_path):
        _, warnings = prepare(tmp_path, [label()])
        assert any('No history invoices' in w for w in warnings)


# Splitting and exception detection
class TestAssignSplits:
    @pytest.mark.parametrize("n,history", [(1, 0), (2, 1), (3, 1), (4, 2), (5, 2)])
    def test_earlier_half_is_history(self, n, history):
        ls = [label(f'{i}.pdf', number=f'N{i}', day=f'2026-01-{10 + i:02d}') for i in range(n)]
        out = assign_splits(ls)
        assert sum(l['split'] == 'history' for l in out) == history
        assert [l['split'] for l in out][:history] == ['history'] * history

    def test_order_is_by_date_not_by_position_in_the_file(self):
        ls = [label('late.pdf', day='2026-03-01'), label('early.pdf', number='N2', day='2026-01-01')]
        split = {l['file']: l['split'] for l in assign_splits(ls)}
        assert split == {'early.pdf': 'history', 'late.pdf': 'eval'}

    def test_vendors_are_independent_and_names_are_normalised(self):
        ls = [label('a1.pdf', vendor='Acme', day='2026-01-01'), label('a2.pdf', vendor=' ACME ', number='N2', day='2026-02-01'),
              label('b1.pdf', vendor='Beta', number='N3', day='2026-01-05')]
        split = {l['file']: l['split'] for l in assign_splits(ls)}
        assert split == {'a1.pdf': 'history', 'a2.pdf': 'eval', 'b1.pdf': 'eval'}

    def test_does_not_mutate_input(self):
        ls = [label()]
        assign_splits(ls)
        assert 'split' not in ls[0]


class TestMarkExceptions:
    @staticmethod
    def _inv(file, day, accounts, split, **kw):
        lines = [{'description': f'l{i}', 'amount': f'{10 + i}.00', 'account': a} for i, a in enumerate(accounts)]
        return label(file, number=file, day=day, lines=lines, split=split, **kw)

    def test_line_differing_from_the_vendors_usual_account_is_an_exception(self):
        ls = [self._inv('h1', '2026-01-01', ['6210', '6210'], 'history'),
              self._inv('h2', '2026-02-01', ['6210'], 'history'),
              self._inv('e1', '2026-03-01', ['6210', '6310'], 'eval')]
        out = {l['file']: [x['exception'] for x in l['lines']] for l in mark_exceptions(ls)}
        assert out['e1'] == [False, True] and out['h1'] == [False, False]

    def test_explicit_value_wins(self):
        ls = [self._inv('h1', '2026-01-01', ['6210'], 'history'), self._inv('e1', '2026-03-01', ['6310'], 'eval')]
        ls[1]['lines'][0]['exception'] = False
        assert mark_exceptions(ls)[1]['lines'][0]['exception'] is False

    def test_vendor_without_history_is_left_alone(self):
        out = mark_exceptions([self._inv('e1', '2026-03-01', ['6310'], 'eval')])
        assert 'exception' not in out[0]['lines'][0]

    def test_tie_goes_to_the_lower_account_code(self):
        ls = [self._inv('h1', '2026-01-01', ['6310'], 'history'), self._inv('h2', '2026-02-01', ['6210'], 'history'),
              self._inv('e1', '2026-03-01', ['6210', '6310'], 'eval')]
        # usual = 6210 (tie, lower code) -> the 6310 line is the exception
        assert [x['exception'] for x in mark_exceptions(ls)[2]['lines']] == [False, True]


# Locating, loading, fingerprint
class TestLoading:
    def test_not_a_directory(self, tmp_path):
        with pytest.raises(DatasetError, match='not a directory'):
            locate(tmp_path / 'nope')

    def test_missing_labels_points_at_the_helper(self, tmp_path):
        with pytest.raises(DatasetError, match='python -m evaluation.label'):
            locate(tmp_path)

    def test_invoices_subfolder_is_found(self, tmp_path):
        (tmp_path / 'labels.json').write_text('[]')
        (tmp_path / 'invoices').mkdir()
        assert locate(tmp_path)[1] == tmp_path / 'invoices'
        assert locate(tmp_path)[1] != tmp_path

    def test_invalid_json(self, tmp_path):
        (tmp_path / 'labels.json').write_text('[{ nope')
        with pytest.raises(DatasetError, match='not valid JSON'):
            load_dataset(tmp_path)

    def test_loads_a_folder(self, tmp_path):
        folder(tmp_path)
        (tmp_path / 'labels.json').write_text(json.dumps([label()]))
        ds = load_dataset(tmp_path)
        assert ds.custom and ds.name == tmp_path.name and ds.files_dir == tmp_path and len(ds.labels) == 1

    def test_bundled_is_the_default(self):
        ds = load_dataset()
        assert not ds.custom and len(ds.labels) == 40 and ds.fingerprint == 'e42f9f92071c'

    def test_fingerprint_follows_labels_and_file_bytes(self, tmp_path):
        folder(tmp_path)
        labels, _ = prepare_labels([label()], tmp_path)
        before = fingerprint(labels, tmp_path)
        assert before == fingerprint(labels, tmp_path)
        (tmp_path / 'a.pdf').write_bytes(b'a different scan')
        assert fingerprint(labels, tmp_path) != before
        changed = [{**labels[0], 'vendor': 'Other'}]
        assert fingerprint(changed, tmp_path) != fingerprint(labels, tmp_path)


# Metrics on real-world shapes
def _result(lines, file='a.pdf'):
    return InvoiceResult(file=file, status='POSTED', vendor_name='Acme', invoice_number='N1',
                         invoice_date='2026-01-10', subtotal=Decimal('100'), tax=Decimal('0'), total=Decimal('100'),
                         lines=[ResultLine(description=d, amount=Decimal(a), account=acct) for d, a, acct in lines])


class TestRepeatedAmounts:
    LABEL = label(lines=[{'description': 'Hosting', 'amount': '50.00', 'account': '6210'},
                         {'description': 'Support', 'amount': '50.00', 'account': '7100'}])

    def test_description_breaks_the_tie_when_extraction_reorders_lines(self):
        res = _result([('Support', '50.00', '7100'), ('Hosting', '50.00', '6210')])
        pairs = m.align_lines(self.LABEL, res)
        assert [(e['description'], r.description) for e, r in pairs] == [('Hosting', 'Hosting'), ('Support', 'Support')]
        assert m.score_invoice({**self.LABEL, 'split': 'eval'}, res).classification_ok

    def test_falls_back_to_order_when_descriptions_differ(self):
        res = _result([('Cloud', '50.00', '6210'), ('Help desk', '50.00', '7100')])
        assert all(r is not None for _, r in m.align_lines(self.LABEL, res))

    def test_each_extracted_line_is_used_once(self):
        res = _result([('Hosting', '50.00', '6210')])
        pairs = m.align_lines(self.LABEL, res)
        assert [r is not None for _, r in pairs] == [True, False]

    def test_paired_comparison_keeps_both_lines_with_the_same_amount(self):
        lab = {**self.LABEL, 'split': 'eval'}
        base = [m.score_invoice(lab, _result([('Hosting', '50.00', '7900'), ('Support', '50.00', '7100')]))]
        mem = [m.score_invoice(lab, _result([('Hosting', '50.00', '6210'), ('Support', '50.00', '7900')]))]
        c = m.compare(base, mem)
        assert c['lines_compared'] == 2 and c['fixed'] == 1 and c['regressed'] == 1


# Report
class TestReport:
    @pytest.fixture
    def report(self, db, tmp_path, custom_folder):
        folder_, _ = custom_folder
        ds = load_dataset(folder_)
        from evaluation.runner import run_arm
        with simulated_llm(ds.labels, seed=3):
            arms = {a: run_arm(a, ds.labels, ds.files_dir) for a in ('baseline', 'memory-seeded')}
        meta = {'mode': 'SIMULATED', 'model': 'x', 'dataset_name': ds.name, 'dataset_hash': ds.fingerprint, 'dataset_warnings': ds.warnings}
        return ds, build_report(ds.labels, arms, meta)

    def test_meta_describes_the_custom_dataset(self, report):
        ds, rep = report
        assert rep['meta']['dataset_name'] == ds.name and rep['meta']['dataset_hash'] == ds.fingerprint
        assert rep['meta']['n_invoices'] == 8 and rep['meta']['n_eval_invoices'] == 4
        assert rep['meta']['n_eval_with_history'] == 4

    def test_markdown_shows_name_notes_and_the_memory_section(self, report):
        ds, rep = report
        md = render_markdown(rep)
        assert f'{ds.name}: 8 invoices (4 in eval split)' in md
        assert '**Notes on this dataset**' in md and 'assigned automatically' in md
        assert 'Small dataset' in md                      # 8 invoices
        assert '## 5. Vendor memory ablation' in md

    def test_memory_section_is_left_out_when_no_eval_invoice_has_history(self, db, tmp_path):
        bundled = [l for l in load_labels() if l['vendor'] in VENDORS and l['split'] == 'eval']
        only_eval = [{**l, 'split': 'eval'} for l in bundled]
        from evaluation.runner import run_arm
        with simulated_llm(only_eval, seed=1):
            arms = {a: run_arm(a, only_eval, BUNDLED) for a in ('baseline', 'memory-seeded')}
        rep = build_report(only_eval, arms, {'mode': 'SIMULATED', 'model': 'x'})
        assert rep['meta']['n_eval_with_history'] == 0
        md = render_markdown(rep)
        assert '## 5. Vendor memory ablation' not in md and 'memory comparison is left out' in md

    def test_small_datasets_are_called_out(self, db):
        labels = [l for l in load_labels() if l['vendor'] in VENDORS]
        from evaluation.runner import run_arm
        with simulated_llm(labels, seed=1):
            arms = {'baseline': run_arm('baseline', labels, BUNDLED)}
        rep = build_report(labels, arms, {'mode': 'SIMULATED', 'model': 'x'})
        [only] = notes(rep)
        assert only.startswith('Small dataset (8 invoices, 26 lines)')

    def test_the_full_bundled_report_has_no_notes(self, db, tmp_path, capsys):
        assert run_main(['--simulate', '--arms', 'baseline', '--out-dir', str(tmp_path)]) == 0
        out = capsys.readouterr().out
        assert 'bundled synthetic set: 40 invoices (20 in eval split), hash `e42f9f92071c`' in out
        assert 'Notes on this dataset' not in out


# End to end: the CLI on a custom folder
class TestRunOnCustomFolder:
    def test_simulated_run_on_renamed_pdfs(self, db, tmp_path, capsys, custom_folder):
        folder_, _ = custom_folder
        out = tmp_path / 'reports'
        assert run_main(['--simulate', '--dataset', str(folder_), '--out-dir', str(out)]) == 0
        printed = capsys.readouterr()
        assert f'{folder_.name}: 8 invoices (4 in eval split)' in printed.out
        assert 'scores are not a measurement of any model' in printed.err
        rep = json.loads(next(out.glob('*.json')).read_text())
        assert rep['meta']['dataset_name'] == folder_.name and rep['meta']['n_invoices'] == 8
        assert set(rep['arms']) == {'baseline', 'memory-online', 'memory-seeded'}
        db.expire_all()
        assert eval_users(db) == []

    def test_limit_vendors_still_works(self, db, tmp_path, custom_folder):
        folder_, _ = custom_folder
        assert run_main(['--simulate', '--dataset', str(folder_), '--limit-vendors', '1', '--arms', 'baseline', '--out-dir', str(tmp_path / 'r')]) == 0
        rep = json.loads(next((tmp_path / 'r').glob('*.json')).read_text())
        assert rep['meta']['n_invoices'] == 4 and rep['arms']['baseline']['all']['n_invoices'] == 4

    def test_images_work_too(self, db, tmp_path):
        from pdf2image import convert_from_path
        src = next(l for l in load_labels() if l['vendor'] == VENDORS[0])
        convert_from_path(str(BUNDLED / src['file']), dpi=300)[0].save(tmp_path / 'photo_1.png')
        raw = [{'file': 'photo_1.png', 'vendor': src['vendor'], 'invoice_number': src['invoice_number'], 'invoice_date': src['invoice_date'], 'subtotal': src['subtotal'], 'tax': src['tax'],
                'total': src['total'], 'lines': [{'description': x['description'], 'amount': x['amount'], 'account': x['account']} for x in src['lines']]}]
        (tmp_path / 'labels.json').write_text(json.dumps(raw))
        ds = load_dataset(tmp_path)
        from evaluation.runner import run_arm
        with simulated_llm(ds.labels, seed=1):
            res = run_arm('baseline', ds.labels, ds.files_dir)
        r = res['photo_1.png']
        assert r.status in {'POSTED', 'NEEDS_REVIEW'} and r.invoice_number == src['invoice_number']

    def test_bad_labels_exit_2_with_every_problem(self, db, tmp_path, capsys, custom_folder):
        folder_, raw = custom_folder
        raw[0]['invoice_date'] = '14/03/2026'
        raw[1]['lines'][0]['account'] = '9999'
        (folder_ / 'labels.json').write_text(json.dumps(raw))
        assert run_main(['--simulate', '--dataset', str(folder_), '--out-dir', str(tmp_path / 'r')]) == 2
        err = capsys.readouterr().err
        assert 'YYYY-MM-DD' in err and '9999' in err and 'not a classifiable account' in err
        assert not (tmp_path / 'r').exists()

    def test_missing_folder_and_missing_labels(self, db, tmp_path, capsys):
        assert run_main(['--simulate', '--dataset', str(tmp_path / 'nope')]) == 2
        assert run_main(['--simulate', '--dataset', str(tmp_path)]) == 2
        assert 'python -m evaluation.label' in capsys.readouterr().err

    def test_unreviewed_draft_labels_are_refused(self, db, tmp_path, capsys, custom_folder):
        folder_, raw = custom_folder
        raw[0]['needs_review'] = True
        (folder_ / 'labels.json').write_text(json.dumps(raw))
        assert run_main(['--simulate', '--dataset', str(folder_)]) == 2
        assert 'needs_review' in capsys.readouterr().err


# The label-drafting helper
class TestLabelHelper:
    @pytest.fixture
    def pdf_folder(self, custom_folder):
        folder_, raw = custom_folder
        (folder_ / 'labels.json').unlink()
        return folder_, raw

    def test_finds_invoice_files_only(self, tmp_path):
        folder(tmp_path, ['b.pdf', 'a.jpg', 'notes.txt', 'labels.json'])
        assert find_invoice_files(tmp_path) == (tmp_path, ['a.jpg', 'b.pdf'])

    def test_uses_invoices_subfolder_when_present(self, tmp_path):
        (tmp_path / 'invoices').mkdir()
        folder(tmp_path / 'invoices', ['x.pdf'])
        assert find_invoice_files(tmp_path) == (tmp_path / 'invoices', ['x.pdf'])

    def test_drafts_come_from_the_real_pipeline_and_are_flagged(self, db, pdf_folder):
        folder_, raw = pdf_folder
        ds_labels, _ = prepare_labels(raw, folder_)
        files_dir, names = find_invoice_files(folder_)
        with simulated_llm(ds_labels, seed=1):
            drafts = draft_labels(files_dir, names[:3])
        assert [d['file'] for d in drafts] == names[:3]
        for d, want in zip(drafts, raw):
            assert d['needs_review'] is True
            assert d['vendor'] == want['vendor'] and d['invoice_number'] == want['invoice_number']
            assert d['lines'] and all(set(x) == {'description', 'amount', 'account'} for x in d['lines'])
            assert d['_pipeline_status'] in {'POSTED', 'NEEDS_REVIEW'}
        db.expire_all()
        assert eval_users(db) == []

    def test_unreadable_fields_are_left_empty_not_invented(self, db, tmp_path):
        (tmp_path / 'blank.pdf').write_bytes(b'%PDF-1.4 not really a pdf')
        draft = draft_labels(tmp_path, ['blank.pdf'])[0]
        assert draft['vendor'] == '' and draft['total'] == '' and draft['lines'] == []
        assert draft['_pipeline_status'] == 'FAILED' and draft['_error']

    def test_draft_is_refused_until_reviewed_then_runs(self, db, tmp_path, pdf_folder, capsys):
        folder_, raw = pdf_folder
        labels, _ = prepare_labels(raw, folder_)
        from unittest.mock import patch
        with simulated_llm(labels, seed=1), patch('evaluation.label.OllamaClient') as client:
            client.return_value.is_available.return_value = True
            assert label_main([str(folder_)]) == 0
        draft_path = folder_ / DRAFT_NAME
        drafts = json.loads(draft_path.read_text())
        assert len(drafts) == 8 and all(d['needs_review'] for d in drafts)
        assert 'NOT ground truth' in capsys.readouterr().err

        draft_path.rename(folder_ / 'labels.json')
        with pytest.raises(DatasetError, match='needs_review'):
            load_dataset(folder_)

        for d in drafts:
            d.pop('needs_review'), d.pop('_pipeline_status')
        (folder_ / 'labels.json').write_text(json.dumps(drafts))
        assert len(load_dataset(folder_).labels) == 8

    def test_will_not_overwrite_a_draft_without_force(self, db, pdf_folder, capsys):
        folder_, _ = pdf_folder
        (folder_ / DRAFT_NAME).write_text('[]')
        assert label_main([str(folder_)]) == 1
        assert '--force' in capsys.readouterr().err
        assert (folder_ / DRAFT_NAME).read_text() == '[]'

    def test_no_files(self, tmp_path, capsys):
        assert label_main([str(tmp_path)]) == 1
        assert 'No invoice files' in capsys.readouterr().err

    def test_ollama_down(self, tmp_path, capsys):
        folder(tmp_path)
        from unittest.mock import patch
        with patch('evaluation.label.OllamaClient') as client:
            client.return_value.is_available.return_value = False
            client.return_value.base_url = 'http://nowhere:11434'
            assert label_main([str(tmp_path)]) == 1
        assert 'Cannot reach Ollama' in capsys.readouterr().err
        assert not (tmp_path / DRAFT_NAME).exists()