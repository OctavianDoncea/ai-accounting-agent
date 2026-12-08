"""Run the real pipeline over the labeled invoices and collect what it produced."""

import uuid
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from sqlalchemy import delete
from app.config  import settings
from app.database import SessionLocal
from app.models.agent_log import AgentLog
from app.models.chart_of_accounts import ChartOfAccount
from app.models.invoice import Invoice, InvoiceStatus
from app.models.journal_entry import JournalEntry, JournalEntryType
from app.models.user import User
from app.models.vendor_memory import VendorAccountMemory, normalize_vendor
from app.services.invoice_processor import process_invoice
from evaluation.metrics import InvoiceResult, ResultLine
from evaluation.simulated_llm import SimulatedLLM

ARMS = ('baseline', 'memory-online', 'memory-seeded')

@contextmanager
def simulated_llm(labels: list[dict], seed: int = 0, **sim_kwargs):
    sim = SimulatedLLM(labels, seed=seed, **sim_kwargs)
    factory = lambda *a, **k: sim
    with patch('app.agents.extraction_agent.OllamaClient', new=factory), \
         patch('app.agents.classification_agent.OllamaClient', new=factory):
        yield sim

@contextmanager
def _memory_settings(enabled: bool):
    previous = settings.vendor_memory_enabled
    settings.vendor_memory_enabled = enabled
    try:
        yield
    finally:
        settings.vendor_memory_enabled = previous

def _create_eval_user(arm: str) -> uuid.UUID:
    with SessionLocal() as db:
        user = User(email=f'eval-{arm}-{uuid.uuid4().hex[:8]}@eval.invalid', password_hash='!')
        db.add(user)
        db.commit()

        return user.id

def _delete_eval_user(user_id: uuid.UUID) -> None:
    with SessionLocal() as db:
        db.execute(delete(User).where(User.id == user_id))
        db.commit()

def _seed_memory(user_id: uuid.UUID, history_labels: list[dict]) -> None:
    seen: dict[tuple[str, str], list] = {}

    for label in history_labels:
        key = normalize_vendor(label['vendor'])

        for acct in {ln['account'] for ln in label['lines']}:
            entry = seen.setdefault((key, acct), [label['vendor'], 0])
            entry[1] += 1
    
    with SessionLocal() as db:
        for (key, acct), (display, times) in seen.items():
            db.add(VendorAccountMemory(user_id=user_id, vendor_key=key, vendor_display=display, account_code=acct, times_seen=times))
        db.commit()

def _dec(x) -> Decimal | None:
    return None if x is None else Decimal(str(x))

def _read_result(file: str, invoice_id: uuid.UUID) -> InvoiceResult:
    with SessionLocal() as db:
        inv = db.get(Invoice, invoice_id)
        lines = [ResultLine(description=li.description, amount=_dec(li.amount)) for li in inv.line_items]
        entry = db.query(JournalEntry).filter(JournalEntry.invoice_id==invoice_id, JournalEntry.entry_type==JournalEntryType.BILL).order_by(JournalEntry.created_at.desc()).first()

        if entry is not None:
            codes = {a.id: a.account_code for a in db.query(ChartOfAccount).all()}
            debits = [l for l in entry.lines if l.debit_amount and l.debit_amount > 0]

            for idx, rl in enumerate(lines):
                if idx < len(debits):
                    rl.account = codes.get(debits[idx].account_id)

        # The LLM's own pick + confidence, as logged before vendor memory touched it.
        cls_log = db.query(AgentLog).filter(AgentLog.invoice_id==invoice_id, AgentLog.agent_name=='classification_agent', AgentLog.step_name=='classify_line_items').order_by(AgentLog.created_at.desc()).first()
        if cls_log and cls_log.output_data:
            for c in cls_log.output_data.get('classifications', []):
                i = c.get('line_index')
                if isinstance(i, int) and 0 <= i < len(lines):
                    lines[i].raw_account = c.get('account_code')
                    lines[i].raw_confidence = c.get('confidence')

        overrides = 0
        for lg in db.query(AgentLog).filter(AgentLog.invoice_id == invoice_id, AgentLog.agent_name == 'vendor_memory').all():
            overrides += int((lg.output_data or {}).get('lines_overridden', 0))

        return InvoiceResult(
            file=file, status=inv.status.value, vendor_name=inv.vendor_name, invoice_number=inv.invoice_number, invoice_date=inv.invoice_date.isoformat() if isinstance(inv.invoice_date, date) else None,
            subtotal=_dec(inv.subtotal), tax=_dec(inv.tax), total=_dec(inv.total), lines=lines, memory_overrides=overrides, error=inv.error_message
        )

def _process_one(label: dict, user_id: uuid.UUID, pdf_dir: Path, arm: str) -> InvoiceResult:
    with SessionLocal() as db:
        inv = Invoice(id=uuid.uuid4(), filename=label['file'], file_path=str(pdf_dir / label['file']), status=InvoiceStatus.PENDING, user_id=user_id)
        db.add(inv)
        db.commit()
        invoice_id = inv.id
    process_invoice(invoice_id)

    return _read_result(label['file'], invoice_id)

def run_arm(arm: str, labels: list[dict], pdf_dir: Path, progress=None, keep_data: bool = False) -> dict[str, InvoiceResult]:
    if arm not in ARMS:
        raise ValueError(f"Unknown arm '{arm}'. Choose from {ARMS}.")

    ordered = sorted(labels, key=lambda l: (l['split'] != 'history', l['invoice_date']))
    history = [l for l in ordered if l['split'] == 'history']
    to_run = [l for l in ordered if arm != 'memory-seeded' or l['split'] == 'eval']
    user_id = _create_eval_user(arm)
    results: dict[str, InvoiceResult] = {}

    try:
        with _memory_settings(arm != 'baseline'):
            if arm == 'memory-seeded':
                _seed_memory(user_id, history)
            
            for i, label in enumerate(to_run, 1):
                results[label['file']] = _process_one(label, user_id, pdf_dir)

                if progress:
                    progress(arm, i, len(to_run), label['file'], results[label['file']].status)
    finally:
        if not keep_data:
            _delete_eval_user(user_id)

    return results