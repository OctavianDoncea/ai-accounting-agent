"""Generate the labeled evaluation set. A labeled set needs ground truth for every field and line's GL account."""

import argparse
import hashlib
import json
import random
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

DATASET_DIR = Path(__file__).parent / "dataset"
SEED = 20260101

VENDORS = [
    ('CloudHost Solutions Inc.', 'CH', '6210', 'iso', 'usd', '0.08',
     [('Compute instances (730 hrs)', (180, 420)), ('Object storage 2 TB', (40, 120))],
     ['Monthly platform fee', 'Platform charges'], None),
    ('Brightline Marketing Co.', 'BM', '6500', 'long', 'usd', '0.00',
     [('Google Ads campaign management', (600, 1500)), ('Social media content retainer', (400, 900))],
     ['Monthly services', 'Services rendered'],
     ('Staff workshop facilitation', '7100')),
    ('Pinecrest Office Supply', 'PO', '6300', 'short', 'plain', '0.08',
     [('Copy paper, 10 cartons', (45, 90)), ('Toner cartridges (set of 4)', (120, 260))],
     ['Stationery order', 'Supplies order'], None),
    ('Hartwell & Boyd LLP', 'HB', '6600', 'long', 'usd', '0.00',
     [('Contract review', (800, 2200)), ('Legal consultation, 3 hrs', (450, 900))],
     ['Professional services', 'Matter fee'], None),
    ('Voltedge Utilities', 'VU', '6010', 'iso', 'plain', '0.00',
     [('Electricity usage, 1,240 kWh', (160, 340)), ('Grid service charge', (25, 60))],
     ['Monthly statement', 'Account charges'], None),
    ('NordLink Telecom', 'NL', '6020', 'short', 'usd', '0.08',
     [('Business fiber 500 Mbps', (90, 190)), ('VoIP lines x5', (45, 110))],
     ['Monthly plan', 'Plan charges'],
     ('Router hardware purchase', '1500')),
    ('TaskForge Software', 'TF', '6200', 'long', 'usd', '0.00',
     [('Team plan, 12 seats', (150, 380)), ('Premium support add-on', (60, 140))],
     ['Subscription renewal', 'Renewal charge'],
     ('Onboarding training session', '7100')),
    ('SkyRoute Travel', 'SR', '6400', 'iso', 'plain', '0.00',
     [('Flight BUH-LON return', (240, 620)), ('Hotel, 3 nights', (310, 720))],
     ['Booking fee', 'Itinerary charges'], None),
    ('Greenleaf Catering', 'GC', '6410', 'short', 'usd', '0.08',
     [('Team lunch, 14 people', (190, 380)), ('Client dinner, 6 people', (260, 540))],
     ['Catering service', 'Event service'],
     ('Event banner printing', '6500')),
    ('SafeHarbor Insurance', 'SH', '6700', 'long', 'plain', '0.00',
     [('General liability premium', (320, 760)), ('Cyber policy premium', (210, 480))],
     ['Policy installment', 'Installment due'],
     ('Safety equipment inspection', '7000')),
]

MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December']

def _fmt_date(d: date, style: str) -> str:
    if style == 'iso':
        return d.isoformat()
    if style == 'long':
        return f'{MONTHS[d.month - 1]} {d.day}, {d.year}'

    return f'{d.day} {MONTHS[d.month - 1][:3]} {d.year}'

def _fmt_money(x: Decimal, style: str) -> str:
    if style == 'usd':
        return f'${x:,.2f}'

    return f'{x:,.2f} USD'

def _q(x: float | Decimal) -> Decimal:
    return Decimal(str(x)).quantize(Decimal('0.01'))

def build_labels(seed: int = SEED) -> list[dict]:
    rng = random.Random(seed)
    labels: list[dict] = []
    base = date(2025, 1, 10)

    for v_idx, (vendor, prefix, account, dstyle, mstyle, tax_rate, clear, ambiguous, exception) in enumerate(VENDORS):
        for n in range(4):
            split = 'history' if n < 2 else 'eval'
            inv_date = base + timedelta(days=45 * (n * len(VENDORS) + v_idx) // 3 + v_idx)
            lines = []
            used_amounts: set[Decimal] = set()

            def add_line(desc, lo_hi, acct, ambiguous_flag=False, exception_flag=False):
                lo, hi = lo_hi

                while True:
                    qty = rng.choice([1, 1, 1, 2, 3])
                    unit = _q(rng.uniform(lo, hi))
                    amount = _q(qty * unit)

                    if amount not in used_amounts:
                        used_amounts.add(amount)
                        break

                lines.append({
                    'description': desc, 'quantity': qty, 'unit_price': str(unit), 'amount': str(amount), 'account': acct,
                    'ambiguous': ambiguous_flag, 'exception': exception_flag
                })

            for desc, rng_ in clear:
                add_line(desc, rng_, account)
            
            add_line(ambiguous[n % len(ambiguous)], (150, 700), account, ambiguous_flag=True)
            
            if exception and n >= 2:
                add_line(exception[0], (200, 600), exception[1], exception_flag=True)

            subtotal = sum((Decimal(l['amount']) for l in lines), Decimal('0'))
            tax = _q(subtotal * Decimal(tax_rate))
            total = subtotal + tax
            labels.append({
                'file': f'{prefix.lower()}_{n + 1}.pdf',
                'split': split,
                'vendor': vendor,
                'invoice_number': f'{prefix}-{inv_date.year}-{1000 + v_idx * 10 + n}',
                'invoice_date': inv_date.isoformat(),
                'date_style': dstyle,
                'money_style': mstyle,
                'tax_rate': tax_rate,
                'subtotal': str(subtotal),
                'tax': str(tax),
                'total': str(total),
                'lines': lines
            })

    return labels

def _render_pdf(label: dict, path: Path) -> None:
    c = canvas.Canvas(str(path), pagesize=letter)
    d = date.fromisoformat(label['invoice_date'])
    ds, ms = label['date_style'], label['money_style']
    y = 740

    def line(text, size=11, x=60, gap=18):
        nonlocal y
        c.setFont('Helvetica', size)
        c.drawString(x, y, text)
        y -= gap

    line(label['vendor'], 16, gap=24)
    line('123 Example Street, Springfield', 9, gap=26)
    line('INVOICE', 14, gap=24)
    line(f"Invoice Number: {label['invoice_number']}")
    line(f'Invoice Date: {_fmt_date(d, ds)}')
    line(f'Due Date: {_fmt_date(d + timedelta(days=30), ds)}', gap=26)
    line('Bill To: Acme Test Corp, 500 Market Street', gap=30)
    line('Description                         Qty    Unit Price       Amount', 10, gap=20)

    for l in label['lines']:
        row = (f"{l['description']:<36}{l['quantity']:<7}"
               f"{_fmt_money(Decimal(l['unit_price']), ms):<16}{_fmt_money(Decimal(l['amount']), ms)}")
        line(row, 10)

    y -= 12
    line(f"Subtotal: {_fmt_money(Decimal(label['subtotal']), ms)}", x=330)
    pct = int(Decimal(label['tax_rate']) * 100)
    line(f"Tax ({pct}%): {_fmt_money(Decimal(label['tax']), ms)}", x=330)
    line(f"Total: {_fmt_money(Decimal(label['total']), ms)}", 12, x=330, gap=30)
    line('Payment terms: Net 30. Thank you for your business.', 9)
    c.showPage()
    c.save()

def generate(out_dir: Path = DATASET_DIR, seed: int = SEED) -> list[dict]:
    inv_dir = out_dir / 'invoices'
    inv_dir.mkdir(parents=True, exist_ok=True)
    labels = build_labels(seed)

    for label in labels:
        _render_pdf(label, inv_dir / label['file'])

    payload = json.dumps(labels, indent=2, sort_keys=True)
    (out_dir / 'labels.json').write_text(payload)
    return labels

def dataset_hash(labels: list[dict]) -> str:
    return hashlib.sha256(json.dumps(labels, sort_keys=True).encode()).hexdigest()[:12]

def load_labels(out_dir: Path = DATASET_DIR) -> list[dict]:
    path = out_dir / 'labels.json'

    if not path.exists():
        generate(out_dir)

    return json.loads(path.read_text())

if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='Generate the labeled invoice evaluation set.')
    ap.add_argument('--out', type=Path, default=DATASET_DIR)
    args = ap.parse_args()
    ls = generate(args.out)
    print(f'Wrote {len(ls)} invoices + labels.json to {args.out} (hash {dataset_hash(ls)})')