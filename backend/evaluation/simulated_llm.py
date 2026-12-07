"""A deterministic stand-in for the LLM, with known and tunable error rates."""

import hashlib
import re
from decimal import Decimal
from app.services.ollama_client import OllamaClient, OllamaError

LINE_RE = re.compile(r'\[(\d+)\] (.*?) \(amount: ([\d.]+)\)')
DECOYS = ['7900', '6600', '6300', '6200', '6500', '6010']

class SimulatedLLM:
    def __init__(
        self,
        labels: list[dict],
        seed: int = 0,
        extracted_error_rate: float = 0.10,
        clear_accuracy: float = 0.95,
        ambiguous_accuracy: float = 0.50,
        exception_accuracy: float = 0.85
    ):
        self.labels = labels
        self.seed = seed
        self.extracted_error_rate = extracted_error_rate
        self.clear_accuracy = clear_accuracy
        self.ambiguous_accuracy = ambiguous_accuracy
        self.exception_accuracy = exception_accuracy
        self.calls = 0

    # Deterministic randomness
    def _u(self, *key) -> float:
        raw = '|'.join(str(k) for k in (self.seed, *key)).encode()
        return int.from_bytes(hashlib.sha256(raw).digest()[:8], 'big') / 2 ** 64

    def _between(self, lo: float, hi: float, *key) -> float:
        return round(lo + (hi - lo) * self._u(*key), 2)

    # The client interface
    def chat_json(self, system_prompt: str, user_prompt: str, temperature: float = 0.0) -> dict:
        self.calls += 1
        if 'data-extraction agent' in system_prompt:
            return self._extract(user_prompt)
        if 'classification agent' in system_prompt:
            return self._classify(user_prompt)

        raise OllamaError('SimulatedLLM: unrecognised prompt')

    # Extraction
    def _extract(self, text: str) -> dict:
        label = next((l for l in self.labels if l['invoice_number'] in text), None)

        if label is None:
            raise OllamaError('SimulatedLLM: could not identify invoice in text')
        
        key = label['invoice_number']
        vendor = label['vendor']
        total = Decimal(label['total'])
        date = label['invoice_date']
        lines = [dict(description=l['description'], quantity=l['quantity'], unit_price=float(l['unit_price']), amount=float(l['amount'])) for l in label['lines']]

        if self._u('extract-fails', key) < self.extracted_error_rate:
            kind = ['total', 'vendor', 'drop_lines', 'date'][int(self._u('extract-kind', key) * 4)]

            if kind == 'total':
                total += Decimal('10.00')
            elif kind == 'vendor':
                vendor = vendor[:-2]
            elif kind == 'drop_lines' and len(lines) > 1:
                lines.pop()
            elif kind == 'date':
                day = int(date[-2:])
                date = date[:-2] + f'{(day % 28) + 1:02d}'

        return {
            'vendor_name': vendor, 'invoice_number': label['invoice_number'], 'invoice_date': date, 'due_date': None, 'currency': 'USD',
            'subtotal': float(label['subtotal']), 'tax': float(label['tax']), 'total': float(total), 'line_items': lines, 'confidence': 0.93, 'reasoning': 'simulated extraction',
        }

    # Classification
    def _find_expected(self, vendor: str, description: str, amount: Decimal) -> tuple[dict, dict] | None:
        for label in self.labels:
            if label['vendor'].lower().startswith(vendor.lower()[:10]):
                for ln in label["lines"]:
                    if abs(Decimal(ln['amount']) - amount) <= Decimal('0.005') and ln['description'] == description:
                        return label, ln
        return None

    def _classify(self, prompt: str) -> dict:
        vendor = re.search(r"Vendor: (.*)", prompt).group(1).strip()
        out = []
        for idx, desc, amt in LINE_RE.findall(prompt):
            found = self._find_expected(vendor, desc.strip(), Decimal(amt))
            if found is None:
                out.append({'line_index': int(idx), 'account_code': '7900', 'confidence': 0.30,
                            'reasoning': 'unrecognised line'})
                continue
            label, ln = found
            key = (label['invoice_number'], idx)
            if ln.get('exception'):
                ok = self._u('cls', *key) < self.exception_accuracy
                code = ln['account'] if ok else label['lines'][0]['account']
                conf = self._between(0.55, 0.95, 'conf', *key) if ok else self._between(0.75, 0.90, 'conf', *key)
            elif ln.get('ambiguous'):
                ok = self._u('cls', *key) < self.ambiguous_accuracy
                if ok:
                    code, conf = ln['account'], self._between(0.55, 0.85, 'conf', *key)
                else:
                    code = '7900' if self._u('decoy', *key) < 0.6 else DECOYS[int(self._u('decoy2', *key) * len(DECOYS))]
                    if code == ln['account']:
                        code = '7900'
                    conf = (self._between(0.75, 0.90, 'conf', *key) if self._u('sure', *key) < 0.25
                            else self._between(0.35, 0.65, 'conf', *key))
            else:
                ok = self._u('cls', *key) < self.clear_accuracy
                if ok:
                    code, conf = ln['account'], self._between(0.88, 0.98, 'conf', *key)
                else:
                    code = DECOYS[int(self._u('decoy', *key) * len(DECOYS))]
                    if code == ln['account']:
                        code = '7900'
                    conf = self._between(0.50, 0.85, 'conf', *key)
            out.append({'line_index': int(idx), 'account_code': code, 'confidence': conf,
                        'reasoning': 'simulated classification'})
        return {'classifications': out, 'tax_account_code': '6920', 'overall_reasoning': 'simulated'}