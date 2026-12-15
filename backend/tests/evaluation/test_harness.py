import json
import pytest
from unittest.mock import patch
from app.config import settings
from app.models.invoice import Invoice
from app.models.user import User
from app.models.vendor_memory import VendorAccountMemory
from evaluation import metrics as m
from evaluation.generate_dataset import DATASET_DIR, load_labels
from evaluation.report import build_report, render_markdown
from evaluation.run import main
from evaluation.runner import run_arm, simulated_llm

PDFS = DATASET_DIR / 'invoices'
VENDORS = ('CloudHost Solutions Inc.', 'TaskForge Software')

@pytest.fixture(scope='module')
def labels():
    return [l for l in load_labels() if l['vendor'] in VENDORS]

def _eval_users(db):
    return db.query(User).filter(User.email.like('eval-%@eval.invalid')).all()

class TestBaselineArm:
    def test_runs_real_pipeline_and_cleans_up_after_itself(self, db, labels):
        with simulated_llm(labels, seed=1):
            res = run_arm('baseline', labels, PDFS)
        assert set(res) == {l['file'] for l in labels}
        assert all(r.status in {'POSTED', 'NEEDS_REVIEW', 'DUPLICATE', 'FAILED'} for r in res.values())
        # the pipeline genuinely ran: fields extracted from the PDF, accounts assigned
        assert all(r.invoice_number and r.lines for r in res.values())
        assert any(r.status == 'POSTED' for r in res.values()) or any(r.status == 'NEEDS_REVIEW' for r in res.values())
        db.expire_all()
        assert _eval_users(db) == [] and db.query(Invoice).count() == 0
        assert db.query(VendorAccountMemory).count() == 0

    def test_baseline_never_touches_vendor_memory(self, db, labels):
        with simulated_llm(labels, seed=1):
            res = run_arm('baseline', labels, PDFS, keep_data=True)
        db.expire_all()
        assert db.query(VendorAccountMemory).count() == 0
        assert sum(r.memory_overrides for r in res.values()) == 0

    def test_no_duplicate_false_positives(self, db, labels):
        with simulated_llm(labels, seed=1):
            res = run_arm('baseline', labels, PDFS)
        assert not [f for f, r in res.items() if r.status == 'DUPLICATE']


class TestMemoryArms:
    def test_online_arm_learns_from_its_own_posts(self, db, labels):
        with simulated_llm(labels, seed=1):
            run_arm('memory-online', labels, PDFS, keep_data=True)
        db.expire_all()
        assert db.query(VendorAccountMemory).count() > 0

    def test_seeded_arm_runs_only_eval_invoices(self, db, labels):
        with simulated_llm(labels, seed=1):
            res = run_arm('memory-seeded', labels, PDFS, keep_data=True)
        assert set(res) == {l['file'] for l in labels if l['split'] == 'eval'}

    def test_seeding_matches_history_labels(self, db, labels):
        from evaluation.runner import _create_eval_user, _delete_eval_user, _seed_memory
        uid = _create_eval_user('seedtest')
        try:
            _seed_memory(uid, [l for l in labels if l['split'] == 'history'])
            db.expire_all()
            got = {(r.vendor_display, r.account_code): r.times_seen
                   for r in db.query(VendorAccountMemory).filter_by(user_id=uid).all()}
        finally:
            _delete_eval_user(uid)
        
        assert got == {('CloudHost Solutions Inc.', '6210'): 2, ('TaskForge Software', '6200'): 2}

    def test_memory_keeps_learning_during_the_eval_like_production(self, db, labels):
        with simulated_llm(labels, seed=1):
            run_arm('memory-seeded', labels, PDFS, keep_data=True)
        db.expire_all()
        total = sum(r.times_seen for r in db.query(VendorAccountMemory).all())
        assert total > 4

    def test_eval_users_are_isolated_per_arm(self, db, labels):
        with simulated_llm(labels, seed=1):
            run_arm('memory-seeded', labels, PDFS, keep_data=True)
            run_arm('baseline', labels, PDFS, keep_data=True)
        db.expire_all()
        assert len(_eval_users(db)) == 2
        owners = {r.user_id for r in db.query(VendorAccountMemory).all()}
        assert len(owners) == 1


class TestPairedDesign:
    def test_llm_behaviour_identical_across_arms(self, db, labels):
        with simulated_llm(labels, seed=5):
            base = run_arm('baseline', labels, PDFS)
            seeded = run_arm('memory-seeded', labels, PDFS)
        for f, s in seeded.items():
            b = base[f]
            assert [(l.amount, l.raw_account, l.raw_confidence) for l in s.lines] == [(l.amount, l.raw_account, l.raw_confidence) for l in b.lines], f

    def test_memory_overrides_are_the_only_difference_in_final_accounts(self, db, labels):
        with simulated_llm(labels, seed=5):
            base = run_arm('baseline', labels, PDFS)
            seeded = run_arm('memory-seeded', labels, PDFS)
        for f, s in seeded.items():
            changed = sum(1 for a, b in zip(s.lines, base[f].lines) if a.account != b.account)
            assert changed <= s.memory_overrides, f


class TestSafety:
    def test_unknown_arm_rejected(self, labels):
        with pytest.raises(ValueError):
            run_arm('nope', labels, PDFS)

    def test_memory_setting_restored_after_baseline(self, db, labels):
        assert settings.vendor_memory_enabled is True
        with simulated_llm(labels, seed=1):
            run_arm('baseline', labels, PDFS)
        assert settings.vendor_memory_enabled is True

    def test_setting_and_data_restored_even_when_a_run_crashes(self, db, labels):
        with simulated_llm(labels, seed=1), \
             patch('evaluation.runner._process_one', side_effect=RuntimeError('boom')):
            with pytest.raises(RuntimeError):
                run_arm('baseline', labels, PDFS)
        db.expire_all()
        assert settings.vendor_memory_enabled is True
        assert _eval_users(db) == []


class TestReport:
    @pytest.fixture
    def report(self, db, labels):
        with simulated_llm(labels, seed=5):
            arms = {a: run_arm(a, labels, PDFS) for a in ('baseline', 'memory-online', 'memory-seeded')}
        meta = {'mode': 'SIMULATED', 'model': 'simulator (seed 5)', 'post_threshold': 0.7}
        return build_report(labels, arms, meta)

    def test_json_serialisable(self, report):
        assert json.loads(json.dumps(report))['meta']['mode'] == 'SIMULATED'

    def test_structure(self, report):
        assert set(report['arms']) == {'baseline', 'memory-online', 'memory-seeded'}
        assert set(report['comparisons']) == {'memory-online', 'memory-seeded'}
        assert report['meta']['n_invoices'] == 8 and report['meta']['n_eval_invoices'] == 4

    def test_eval_comparison_covers_only_eval_lines(self, report, labels):
        eval_lines = sum(len(l['lines']) for l in labels if l['split'] == 'eval')
        assert report['comparisons']['memory-seeded']['lines_compared'] <= eval_lines

    def test_markdown_has_every_section_and_simulated_banner(self, report):
        md = render_markdown(report)
        assert 'SIMULATED RUN' in md
        for h in ('## 1. Extraction', '## 2. Classification', '## 3. Decisions',
                  '## 4. Confidence calibration', '## 5. Vendor memory ablation', '## 6. Error analysis'):
            assert h in md

    def test_real_run_has_no_simulated_banner(self, report):
        report['meta']['mode'] = 'REAL'
        assert 'SIMULATED RUN' not in render_markdown(report)

    def test_baseline_only_report_skips_ablation_section(self, db, labels):
        with simulated_llm(labels, seed=5):
            arms = {'baseline': run_arm('baseline', labels, PDFS)}
        md = render_markdown(build_report(labels, arms, {'mode': 'SIMULATED', 'model': 'x'}))
        assert '## 5.' not in md and '## 3. Decisions' in md

    def test_scores_match_independent_recount(self, db, labels):
        with simulated_llm(labels, seed=5):
            res = run_arm('baseline', labels, PDFS)
        correct = total = 0
        for l in labels:
            r = res[l['file']]
            for exp in l['lines']:
                total += 1
                hit = next((x for x in r.lines if x.amount == __import__('decimal').Decimal(exp['amount'])), None)
                correct += bool(hit and hit.account == exp['account'])
        s = m.summarize(m.score_all(labels, res))
        assert (s['classification']['line_accuracy']['k'], s['classification']['line_accuracy']['n']) == (correct, total)


class TestCLI:
    def test_simulated_run_writes_reports(self, db, tmp_path, capsys):
        code = main(['--simulate', '--limit-vendors', '2', '--arms', 'baseline,memory-seeded',
                     '--out-dir', str(tmp_path)])
        assert code == 0
        assert len(list(tmp_path.glob('*.md'))) == 1 and len(list(tmp_path.glob('*.json'))) == 1
        assert '# Evaluation report' in capsys.readouterr().out
        db.expire_all()
        assert _eval_users(db) == []

    def test_unknown_arm_is_a_usage_error(self, tmp_path):
        with pytest.raises(SystemExit):
            main(['--simulate', '--arms', 'bogus', '--out-dir', str(tmp_path)])

    def test_real_mode_without_ollama_exits_with_helpful_error(self, tmp_path, capsys):
        with patch('evaluation.run.OllamaClient') as client:
            client.return_value.is_available.return_value = False
            client.return_value.base_url = 'http://nowhere:11434'
            code = main(['--out-dir', str(tmp_path)])
        assert code == 1
        assert '--simulate' in capsys.readouterr().err


class TestInstrumentValidity:
    def test_perfect_model_scores_perfect(self, db, labels):
        with simulated_llm(labels, seed=1, extract_error_rate=0.0, clear_accuracy=1.0, ambiguous_accuracy=1.0, exception_accuracy=1.0):
            res = run_arm('baseline', labels, PDFS)
        s = m.summarize(m.score_all(labels, res))
        assert s['extraction']['invoice_correct']['rate'] == 1.0
        assert s['classification']['line_accuracy']['rate'] == 1.0
        assert s['decisions']['counts']['posted_wrong'] == 0     # nothing wrong can be posted
        assert s['classification']['lines_not_extracted'] == 0

    def test_model_built_to_fail_ambiguous_lines_scores_zero_on_exactly_those(self, db, labels):
        with simulated_llm(labels, seed=1, extract_error_rate=0.0, clear_accuracy=1.0,
                           ambiguous_accuracy=0.0, exception_accuracy=1.0):
            res = run_arm('baseline', labels, PDFS)
        c = m.summarize(m.score_all(labels, res))['classification']
        assert c['ambiguous_lines']['rate'] == 0.0
        assert c['clear_lines']['rate'] == 1.0
        assert c['exception_lines']['rate'] == 1.0

    def test_extraction_failures_are_detected_and_attributed(self, db, labels):
        with simulated_llm(labels, seed=1, extract_error_rate=1.0, clear_accuracy=1.0, ambiguous_accuracy=1.0, exception_accuracy=1.0):
            res = run_arm('baseline', labels, PDFS)
        s = m.summarize(m.score_all(labels, res))
        assert s['extraction']['invoice_correct']['rate'] == 0.0

    def test_vendor_memory_rescues_a_model_that_always_fails_ambiguous_lines(self, db, labels):
        kw = dict(seed=1, extract_error_rate=0.0, clear_accuracy=1.0, ambiguous_accuracy=0.0, exception_accuracy=1.0)
        with simulated_llm(labels, **kw):
            base = run_arm('baseline', labels, PDFS)
            seeded = run_arm('memory-seeded', labels, PDFS)
        base_eval = m.restrict(m.score_all(labels, base), 'eval')
        seed_eval = m.restrict(m.score_all(labels, seeded), 'eval')
        cmp = m.compare(base_eval, seed_eval)
        assert cmp['fixed'] > 0
        exception_lines = {(l['file'], x['description']) for l in labels for x in l['lines'] if x['exception']}
        assert all((r['file'], r['description']) in exception_lines for r in cmp['regressed_examples'])


class TestReproducibility:
    def test_same_seed_gives_identical_scores_in_every_arm(self, db, labels):
        def run():
            with simulated_llm(labels, seed=9):
                arms = {a: run_arm(a, labels, PDFS) for a in ('baseline', 'memory-online', 'memory-seeded')}
            rep = build_report(labels, arms, {'mode': 'SIMULATED', 'model': 'x'})
            rep['meta'].pop('generated_at')
            return rep
        assert run() == run()