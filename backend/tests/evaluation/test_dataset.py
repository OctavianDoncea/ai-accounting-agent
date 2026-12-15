import json
import pytest
from datetime import date
from decimal import Decimal
from app.models.chart_of_accounts import ChartOfAccount
from app.services.ocr import extract_text
from evaluation.generate_dataset import build_labels, dataset_hash, generate, load_labels

@pytest.fixture(scope='module')
def generated(tmp_path_factory):
    out = tmp_path_factory.mktemp('dataset')
    labels = generate(out)
    return out, labels

class TestLabels:
    def test_shape(self, generated):
        _, labels = generated
        assert len(labels) == 40
        assert sum(l['split'] == 'history' for l in labels) == 20
        assert sum(l['split'] == 'eval' for l in labels) == 20

    def test_deterministic(self):
        assert dataset_hash(build_labels()) == dataset_hash(build_labels())

    def test_different_seed_changes_data(self):
        assert dataset_hash(build_labels(1)) != dataset_hash(build_labels(2))

    def test_arithmetic_is_consistent(self, generated):
        _, labels = generated
        for l in labels:
            sub = sum(Decimal(x['amount']) for x in l['lines'])
            assert Decimal(l['subtotal']) == sub
            assert Decimal(l['tax']) == (sub * Decimal(l['tax_rate'])).quantize(Decimal('0.01'))
            assert Decimal(l['total']) == sub + Decimal(l['tax'])
            for x in l['lines']:
                assert Decimal(x['amount']) == Decimal(x['quantity']) * Decimal(x['unit_price'])

    def test_invoice_numbers_unique(self, generated):
        _, labels = generated
        assert len({l['invoice_number'] for l in labels}) == 40

    def test_amounts_unique_within_invoice(self, generated):
        _, labels = generated
        for l in labels:
            amounts = [x['amount'] for x in l['lines']]
            assert len(amounts) == len(set(amounts))

    def test_every_invoice_has_an_ambiguous_line(self, generated):
        _, labels = generated
        assert all(any(x['ambiguous'] for x in l['lines']) for l in labels)

    def test_exceptions_only_in_eval_split(self, generated):
        _, labels = generated
        for l in labels:
            if any(x['exception'] for x in l['lines']):
                assert l['split'] == 'eval'
        assert sum(x['exception'] for l in labels for x in l['lines']) == 10

    def test_each_vendor_has_two_history_and_two_eval(self, generated):
        _, labels = generated
        by_vendor: dict = {}
        for l in labels:
            by_vendor.setdefault(l['vendor'], []).append(l['split'])
        assert len(by_vendor) == 10
        for splits in by_vendor.values():
            assert sorted(splits) == ['eval', 'eval', 'history', 'history']

    def test_same_vendor_invoices_far_apart_so_duplicate_detection_stays_quiet(self, generated):
        _, labels = generated
        by_vendor: dict = {}
        for l in labels:
            by_vendor.setdefault(l['vendor'], []).append(date.fromisoformat(l['invoice_date']))
        for dates in by_vendor.values():
            dates.sort()
            assert all((b - a).days >= 30 for a, b in zip(dates, dates[1:]))

    def test_accounts_exist_in_the_chart_of_accounts(self, generated, db):
        _, labels = generated
        valid = {a.account_code for a in db.query(ChartOfAccount).all()}
        used = {x['account'] for l in labels for x in l['lines']}
        assert used <= valid, used - valid


class TestFiles:
    def test_pdfs_and_labels_written(self, generated):
        out, labels = generated
        assert len(list((out / 'invoices').glob('*.pdf'))) == 40
        assert json.loads((out / 'labels.json').read_text()) == labels

    def test_real_ocr_reads_every_invoice(self, generated):
        out, labels = generated
        for l in labels:
            text, _method = extract_text(str(out / 'invoices' / l['file']))
            assert l['invoice_number'] in text, l['file']
            assert l['vendor'] in text, l['file']
            assert f'{Decimal(l['total']):,.2f}' in text, l['file']

    def test_load_labels_generates_when_missing(self, tmp_path):
        labels = load_labels(tmp_path / 'fresh')
        assert len(labels) == 40 and (tmp_path / 'fresh' / 'labels.json').exists()