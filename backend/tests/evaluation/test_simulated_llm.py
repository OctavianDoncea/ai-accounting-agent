import pytest
from decimal import Decimal
from types import SimpleNamespace
from app.agents.classification_agent import ClassificationAgent
from app.agents.extraction_agent import ExtractionAgent
from app.services.ocr import extract_text
from app.services.ollama_client import OllamaError
from evaluation.generate_dataset import DATASET_DIR, load_labels
from evaluation.simulated_llm import SimulatedLLM


@pytest.fixture(scope='module')
def labels():
    return load_labels()

def _invoice_for(label):
    items = [SimpleNamespace(description=l['description'], amount=Decimal(l['amount'])) for l in label['lines']]
    return SimpleNamespace(vendor_name=label['vendor'], total=Decimal(label['total']), currency='USD',
                           tax=Decimal(label['tax']), line_items=items)

ACCOUNTS = [SimpleNamespace(account_code=c, account_name=c, account_type=SimpleNamespace(value='EXPENSE'))
            for c in ('6210', '6500', '7900')]

def _classify(sim, label):
    return ClassificationAgent(client=sim).classify(_invoice_for(label), ACCOUNTS)

def _accuracy(sim, labels, pick):
    ok = n = 0
    for label in labels:
        res = {c.line_index: c for c in _classify(sim, label).classifications}
        for i, ln in enumerate(label['lines']):
            if pick(ln):
                n += 1
                ok += res[i].account_code == ln['account']
    return ok / n

class TestDeterminism:
    def test_same_input_same_output(self, labels):
        a = _classify(SimulatedLLM(labels, seed=3), labels[5])
        b = _classify(SimulatedLLM(labels, seed=3), labels[5])
        assert a == b

    def test_independent_of_call_order(self, labels):
        s1, s2 = SimulatedLLM(labels, seed=3), SimulatedLLM(labels, seed=3)
        a_first = [_classify(s1, labels[i]) for i in (1, 2, 3)]
        b_first = [_classify(s2, labels[i]) for i in (3, 2, 1)][::-1]
        assert a_first == b_first

    def test_seed_changes_behaviour(self, labels):
        outs = {tuple(c.account_code for c in _classify(SimulatedLLM(labels, seed=s), labels[2]).classifications)
                for s in range(8)}
        assert len(outs) > 1


class TestClassificationRates:
    def test_perfect_when_configured_perfect(self, labels):
        sim = SimulatedLLM(labels, clear_accuracy=1, ambiguous_accuracy=1, exception_accuracy=1)
        assert _accuracy(sim, labels, lambda l: True) == 1.0

    def test_ambiguous_always_wrong_when_configured(self, labels):
        sim = SimulatedLLM(labels, clear_accuracy=1, ambiguous_accuracy=0, exception_accuracy=1)
        assert _accuracy(sim, labels, lambda l: l['ambiguous']) == 0.0
        assert _accuracy(sim, labels, lambda l: not l['ambiguous']) == 1.0

    def test_default_ambiguous_rate_is_near_fifty_percent(self, labels):
        acc = _accuracy(SimulatedLLM(labels, seed=11), labels, lambda l: l['ambiguous'])
        assert 0.30 <= acc <= 0.70   # 40 draws at p=0.5

    def test_confidence_in_range_and_wrong_answers_are_valid_codes(self, labels):
        for label in labels[:10]:
            for c in _classify(SimulatedLLM(labels, seed=2), label).classifications:
                assert 0.0 <= c.confidence <= 1.0 and c.account_code.isdigit()


class TestExtraction:
    def _extract(self, sim, label):
        text, _ = extract_text(str(DATASET_DIR / 'invoices' / label['file']))
        return ExtractionAgent(client=sim).extract(text)

    def test_error_free_extraction_matches_labels(self, labels):
        sim = SimulatedLLM(labels, extract_error_rate=0.0)
        for label in labels[:6]:
            e = self._extract(sim, label)
            assert e.vendor_name == label['vendor'] and e.invoice_number == label['invoice_number']
            assert e.total == Decimal(label['total']) and len(e.line_items) == len(label['lines'])

    def test_always_corrupts_when_error_rate_is_one(self, labels):
        sim = SimulatedLLM(labels, extract_error_rate=1.0)
        for label in labels[:8]:
            e = self._extract(sim, label)
            same = (e.vendor_name == label['vendor'] and e.total == Decimal(label['total'])
                    and e.invoice_date.isoformat() == label['invoice_date']
                    and len(e.line_items) == len(label['lines']))
            assert not same, label['file']


class TestUnrecognisedInput:
    def test_unknown_prompt_type(self, labels):
        with pytest.raises(OllamaError):
            SimulatedLLM(labels).chat_json('something else entirely', 'x')

    def test_unknown_invoice_text(self, labels):
        with pytest.raises(OllamaError):
            SimulatedLLM(labels).chat_json('You are an expert data-extraction agent', 'no known number here')