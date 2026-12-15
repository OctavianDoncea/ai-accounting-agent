import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from app.models.vendor_memory import normalize_vendor
from evaluation.generate_dataset import DATASET_DIR, dataset_hash, load_labels

ALLOWED_EXTENSIONS = {'.pdf', '.png', '.jpg', '.jpeg', '.tiff', '.tif', '.bmp', '.webp', '.heic', '.heif'}
SPLITS = ('history', 'eval')
ARITHMETIC_TOLERANCE = Decimal('0.02')
REQUIRED = ('file', 'vendor', 'invoice_number', 'invoice_date', 'subtotal', 'tax', 'total', 'lines')
KNOWN_KEYS = set(REQUIRED) | {'split', 'needs_review'}
KNOWN_LINE_KEYS = {'description', 'amount', 'account', 'ambiguous', 'exception', 'quantity', 'unit_price'}

class DatasetError(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__('Dataset problems:\n' + '\n'.join(f'  - {p}' for p in problems))


@dataclass
class Dataset:
    labels: list[dict]
    files_dir: Path
    name: str
    custom: bool
    fingerprint: str
    warnings: list[str] = field(default_factory=list)


# Locating and loading
def locate(path: Path) -> tuple[Path, Path]:
    path = Path(path)
    
    if not path.is_dir():
        raise DatasetError([f"'{path}' is not a directory."])

    labels_path = path / 'labels.json'

    if not labels_path.exists():
        raise DatasetError([
            f"No labels.json in '{path}'. Draft one from the pipeline's own answers with `python -m evaluation.label {path}`, correct it, then save it as labels.json"
        ])
    
    return labels_path, (path / 'invoices' if (path / 'invoices').is_dir() else path)

def load_dataset(path: Path | None = None, valid_accounts: set[str] | None = None) -> Dataset:
    if path is None:
        labels = load_labels()
        return Dataset(labels=labels, files_dir=DATASET_DIR / 'invoices', name='bundled synthetic set', custom=False, fingerprint=dataset_hash(labels))

    labels_path, files_dir = locate(path)
    try:
        raw = json.loads(labels_path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as exc:
        raise DatasetError([f"{labels_path.name} is not valid JSON: {exc}"])

    labels, warnings = prepare_labels(raw, files_dir, valid_accounts=valid_accounts)
    
    return Dataset(labels=labels, files_dir=files_dir, name=Path(path).resolve().name, custom=True, fingerprint=fingerprint(labels, files_dir), warnings=warnings)

def fingerprint(labels: list[dict], files_dir: Path) -> str:
    """Short hash of the ground truth and invoice files."""
    h = hashlib.sha256(json.dumps(labels, sort_keys=True).encode())

    for label in sorted(labels, key=lambda l: l['file']):
        h.update((files_dir / label['file']).read_bytes())

    return h.hexdigest()[:12]

# Validation and normalization
def _text(value) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None

def _money(value, where: str, problems: list[str], *, allow_negative: bool = False) -> Decimal | None:
    if isinstance(value, bool) or value is None or (isinstance(value, str) and not value.strip()):
        problems.append(f'{where}: missing or empty.')
        return None

    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        problems.append(f"{where}: '{value}' is not a number.")
        return None
    
    if not d.is_finite():
        problems.append(f"{where}: '{value}' is not a finite number.")
        return None
    
    if d < 0 and not allow_negative:
        problems.append(f"{where}: {d} is negative.")
        return None

    return d

def prepare_labels(raw, files_dir: Path, valid_accounts: set[str] | None = None) -> tuple[list[dict], list[str]]:
    """Validate raw labels and return (normalised labels, warnings). Raises DatasetError."""

    problems: list[str] = []
    warnings: list[str] = []

    if not isinstance(raw, list) or not raw:
        raise DatasetError(['labels.json must be a non-empty JSON list of invoices.'])

    labels: list[dict] = []
    seen_files: set[str] = set()
    unreviewed: list[str] = []

    for idx, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            problems.append(f"entry #{idx}: expected an object, got {type(item).__name__}.")
            continue

        file = _text(item.get('file'))
        tag = f"'{file}'" if file else f"entry #{idx}"
        before = len(problems)

        for key in sorted(k for k in item if k not in KNOWN_KEYS and not k.startswith('_')):
            warnings.append(f"{tag}: unknown field '{key}' is ignored.")
        for key in REQUIRED:
            if key not in item:
                problems.append(f"{tag}: missing required field '{key}'.")

        if file is None:
            problems.append(f"{tag}: 'file' must be a non-empty string.")
        else:
            if Path(file).name != file:
                problems.append(f"{tag}: 'file' must be a plain file name, not a path.")
            elif Path(file).suffix.lower() not in ALLOWED_EXTENSIONS:
                problems.append(f"{tag}: unsupported file type '{Path(file).suffix}'.")
            elif not (files_dir / file).is_file():
                problems.append(f"{tag}: file not found in '{files_dir}'.")
            if file in seen_files:
                problems.append(f"{tag}: listed more than once.")
            
            seen_files.add(file)

        vendor = _text(item.get('vendor'))
        number = _text(item.get('invoice_number')) if not isinstance(item.get('invoice_number'), (int, float)) \
            else str(item['invoice_number'])

        if 'vendor' in item and vendor is None:
            problems.append(f"{tag}: 'vendor' is empty.")
        if 'invoice_number' in item and number is None:
            problems.append(f"{tag}: 'invoice_number' is empty (use whatever is printed on the invoice).")

        invoice_date = None

        if 'invoice_date' in item:
            try:
                invoice_date = date.fromisoformat(str(item['invoice_date']).strip()).isoformat()
            except ValueError:
                problems.append(f"{tag}: 'invoice_date' must be YYYY-MM-DD, got '{item['invoice_date']}'.")

        subtotal = _money(item.get('subtotal'), f"{tag} subtotal", problems)
        tax = _money(item.get('tax'), f"{tag} tax", problems) if 'tax' in item else None
        total = _money(item.get('total'), f"{tag} total", problems) if 'total' in item else None

        lines_out: list[dict] = []
        raw_lines = item.get('lines')

        if 'lines' in item and (not isinstance(raw_lines, list) or not raw_lines):
            problems.append(f"{tag}: 'lines' must be a non-empty list.")
        else:
            for n, ln in enumerate(raw_lines or [], 1):
                where = f'{tag} line {n}'

                if not isinstance(ln, dict):
                    problems.append(f'{where}: expected an object.')
                    continue
                for key in sorted(k for k in ln if k not in KNOWN_LINE_KEYS and not k.startswith('_')):
                    warnings.append(f"{where}: unknown field '{key}' is ignored.")
                
                desc = _text(ln.get('description'))

                if desc is None:
                    problems.append(f"{where}: 'description' is missing or empty.")
                
                amount = _money(ln.get('amount'), f"{where} amount", problems, allow_negative=True)
                account = _text(ln.get('account')) if not isinstance(ln.get('account'), int) else str(ln['account'])

                if account is None:
                    problems.append(f"{where}: 'account' is missing or empty.")
                elif valid_accounts is not None and account not in valid_accounts:
                    problems.append(f"{where}: account '{account}' is not a classifiable account in your chart of accounts.")
                
                for flag in ('ambiguous', 'exception'):
                    if flag in ln and not isinstance(ln[flag], bool):
                        problems.append(f"{where}: '{flag}' must be true or false.")
                
                if desc is None or amount is None or account is None:
                    continue

                qty = ln.get('quantity', 1)
                out = {
                    'description': desc,
                    'amount': format(amount, 'f'),
                    'account': account,
                    'quantity': qty,
                    'unit_price': str(ln.get('unit_price', format(amount, 'f')))
                }

                for flag in ('ambiguous', 'exception'):
                    if isinstance(ln.get(flag), bool):
                        out[flag] = ln[flag]

                lines_out.append(out)

        if item.get('needs_review'):
            unreviewed.append(file or f'entry #{idx}')

        if len(problems) == before and subtotal is not None and tax is not None and total is not None:
            line_sum = sum((Decimal(l['amount']) for l in lines_out), Decimal('0'))

            if abs(line_sum - subtotal) > ARITHMETIC_TOLERANCE:
                warnings.append(f"{tag}: lines add up to {line_sum} but subtotal is {subtotal}. Typo in the labels?")
            if abs(subtotal + tax - total) > ARITHMETIC_TOLERANCE:
                warnings.append(f"{tag}: subtotal + tax is {subtotal + tax} but total is {total}. Typo in the labels?")

        if len(problems) == before:
            labels.append({
                'file': file, 'vendor': vendor, 'invoice_number': number, 'invoice_date': invoice_date, 'subtotal': format(subtotal, 'f'),
                'tax': format(tax, 'f'), 'total': format(total, 'f'), 'lines': lines_out, **({'split': item['split']} if 'split' in item else {})
            })

            if 'split' in item and item['split'] not in SPLITS:
                problems.append(f"{tag}: 'split' must be 'history' or 'eval', got '{item['split']}'.")
    if unreviewed:
        shown = ', '.join(unreviewed[:5]) + (f" and {len(unreviewed) - 5} more" if len(unreviewed) > 5 else '')
        problems.append(
            f'{len(unreviewed)} invoice(s) are still marked \"needs_review\": {shown}. These labels were drafted '
            "from the pipeline's own answers. Check each one against the invoice itself, fix anything wrong, "
            'then delete the \"needs_review\" key. Scoring unchecked drafts only measures whether the model '
            'agrees with itself.'
        )

    given = [l for l in labels if 'split' in l]

    if labels and given and len(given) != len(labels):
        problems.append("Set 'split' on every invoice or on none (leave it out and it is assigned for you).")

    if problems:
        raise DatasetError(problems)

    if not given:
        labels = assign_splits(labels)
        n_hist = sum(l['split'] == 'history' for l in labels)
        warnings.append(f"Splits were assigned automatically: {n_hist} history, {len(labels) - n_hist} eval (per vendor, the earlier half of the invoices by date is history).")
    if not any(l['split'] == 'eval' for l in labels):
        raise DatasetError(["No invoice is in the 'eval' split, so there is nothing to score."])
    if not any(l['split'] == 'history' for l in labels):
        warnings.append('No history invoices: the vendor-memory comparison has nothing to learn from and will show no effect.')

    labels = mark_exceptions(labels)
    unlabelled = sorted(p.name for p in files_dir.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_EXTENSIONS and p.name not in seen_files)

    if unlabelled:
        shown = ', '.join(unlabelled[:5]) + (f' and {len(unlabelled) - 5} more' if len(unlabelled) > 5 else '')
        warnings.append(f'{len(unlabelled)} invoice file(s) in the folder have no label and are not scored: {shown}.')

    return labels, warnings

def assign_splits(labels: list[dict]) -> list[dict]:
    by_vendor: dict[str, list[dict]] = {}

    for l in labels:
        by_vendor.setdefault(normalize_vendor(l['vendor']), []).append(l)

    split_of: dict[str, int] = {}

    for group in by_vendor.values():
        group.sort(key=lambda l: (l['invoice_date'], l['file']))

        for i, l in enumerate(group):
            split_of[l['file']] = 'history' if i < len(group) // 2 else 'eval'
    
    return [{**l, 'split': split_of[l['file']]} for l in labels]

def mark_exceptions(labels: list[dict]) -> list[dict]:
    usual: dict[str, str] = {}
    counts: dict[str, dict[str, int]] = {}

    for l in labels:
        if l['split'] != 'history':
            continue

        per_vendor = counts.setdefault(normalize_vendor(l['vendor']), {})

        for acct in {ln['account'] for ln in l['lines']}:
            per_vendor[acct] = per_vendor.get(acct, 0) + 1

    for vendor, per_account in counts.items():
        usual[vendor] = sorted(per_account.items(), key = lambda kv: (-kv[1], kv[0]))[0][0]

    out = []

    for l in labels:
        common = usual.get(normalize_vendor(l['vendor']))
        lines = [ln if 'exception' in ln or common is None else {**ln, 'exception': ln['account'] != common} for ln in l['lines']]
        out.append({**l, 'lines': lines})

    return out