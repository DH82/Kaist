"""실패 이유 분류(code/platform/fail_reason.py)와 대기 목록 표시. 가짜 Worker·임시 폴더만 사용합니다."""
import os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'code/platform'))
import fail_reason as fr

EP = 'ep_20261126_074203'
JOB = 'WORKER stage=reconstruct episode={ep} run=r gpu_slot=0\n중단: {what} · {log}\nTraceback (most recent call last):\nsubprocess.CalledProcessError: Command \'[...]\' returned non-zero exit status 1.\n'
ALIGN = '\n=== 16 · align ===\nmatched point number 54\nReprojection Error: 10.759337425231934\nRescale: 0.40\n'
FACTOR = ALIGN + 'RuntimeError: \x1b[1;31m[Open3D Error] (std::shared_ptr) TriangleMeshDeformation.cpp:82: Failed to build solver (factorize)\n\x1b[0;m\n'
OOM = '\n=== 16 · align ===\ntotal poses 192\ntorch.OutOfMemoryError: CUDA out of memory. Tried to allocate 448.00 MiB. GPU 0 has\n'
PNP = '\n=== 16 · align ===\nmatched point number 9\ncv2.error: OpenCV(4.11) solvepnp.cpp:840: error: (-215:Assertion failed) ( (npoints >= 4) ) in function \'solvePnPGeneric\'\n'
GIT = '\n=== 11 · shape_prior ===\nurllib.error.HTTPError: HTTP Error 504: Gateway Time-out\n'


class ReasonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)

    def run_case(self, text, name='16_align', what='16 · align 실패', rel=None, job=None):
        log = self.work / (rel or f'06_reconstruction/{EP}/logs/{name}.log')
        log.parent.mkdir(parents=True, exist_ok=True); log.write_text(text)
        return fr.explain(job or JOB.format(ep=EP, what=what, log=log), self.work, EP)

    def test_align_fragment(self):
        r = self.run_case(FACTOR)
        self.assertEqual((r['kind'], r['advice'], r['step'], r['tries']), ('align_mesh', 'delete', '16_align', 1))
        self.assertIn('54', r['detail']); self.assertIn('10.8', r['detail'])
        self.assertTrue(any('factorize' in l for l in r['log']))
        self.assertFalse(any('\x1b' in l for l in r['log']))

    def test_align_points(self):
        r = self.run_case(PNP); self.assertEqual((r['kind'], r['advice']), ('align_points', 'delete'))

    def test_unknown_align_error_is_align(self):
        r = self.run_case(ALIGN + 'AssertionError: solvePnP failed\n')
        self.assertEqual((r['kind'], r['advice']), ('align_points', 'delete'))
        r = self.run_case(ALIGN + 'KeyError: 3\n'); self.assertEqual((r['kind'], r['advice']), ('align_other', 'check'))

    def test_transient_is_not_deletable(self):
        for text, kind, name, what in ((OOM, 'gpu_memory', '16_align', '16 · align 실패'), (GIT, 'network', '11_shape_prior', '11 · shape_prior 실패')):
            r = self.run_case(text, name=name, what=what); self.assertEqual((r['kind'], r['advice']), (kind, 'retry'))

    def test_only_last_attempt_counts(self):
        """예전 시도의 메모리 부족이 로그에 남아 있어도 마지막 시도의 이유를 보여 줍니다(반대도)."""
        r = self.run_case(OOM + FACTOR); self.assertEqual((r['kind'], r['tries']), ('align_mesh', 2))
        r = self.run_case(FACTOR + OOM); self.assertEqual((r['kind'], r['tries']), ('gpu_memory', 2))

    def test_last_job_attempt_counts(self):
        good = self.work / f'06_reconstruction/{EP}/logs/16_align.log'; good.parent.mkdir(parents=True); good.write_text(FACTOR)
        job = JOB.format(ep=EP, what='16 · align 실패', log=good) + 'WORKER stage=reconstruct episode=x\n중단: 3D 입력/승인/코드 변경: --new-attempt로 기존 결과를 보관하고 실행하세요.\n'
        r = fr.explain(job, self.work, EP)
        self.assertEqual((r['kind'], r['advice']), ('contract', 'check'))

    def test_no_error_text_is_crash(self):
        r = self.run_case('\n=== 18 · hamba ===\nloading\n', name='18_hamba', what='18 · hamba 실패', rel=f'06_reconstruction/{EP}/hands/logs/18_hamba.log')
        self.assertEqual((r['kind'], r['advice']), ('crash', 'retry'))

    def test_handled_earlier_error_is_ignored(self):
        r = self.run_case('\n=== 16 · align ===\nurllib.error.HTTPError: HTTP Error 504\n(다시 시도 성공)\n' + 'line\n' * 3 + 'KeyError: 1\nIndexError: 2\nTypeError: 3\n')
        self.assertEqual(r['kind'], 'align_other')

    def test_hand_calibration(self):
        r = self.run_case('ValueError: Too few geometrically consistent calibration frames: 2\n', name='19_mano', what='19 · mano 실패')
        self.assertEqual(r['kind'], 'hand_frames')

    def test_log_outside_episode_is_not_read(self):
        secret = self.work / 'secret.log'; secret.write_text('RuntimeError: secret factorize')
        for log in (secret, f'{self.work}/06_reconstruction/{EP}/../../secret.log'):
            r = fr.explain(JOB.format(ep=EP, what='16 · align 실패', log=log), self.work, EP)
            self.assertNotIn('factorize', str(r)); self.assertEqual(r['advice'], 'check')

    def test_missing_log_and_empty_job(self):
        r = fr.explain(JOB.format(ep=EP, what='16 · align 실패', log=self.work / f'06_reconstruction/{EP}/logs/16_align.log'), self.work, EP)
        self.assertEqual((r['kind'], r['advice']), ('align_other', 'check'))
        self.assertEqual(fr.explain('', self.work, EP)['advice'], 'check')
        self.assertEqual(fr.explain('x', '', EP)['advice'], 'check')


class ListTests(unittest.TestCase):
    def setUp(self):
        try:
            import platform_app as ui
        except ModuleNotFoundError as e:
            self.skipTest(str(e))
        import access, fleet
        from fastapi.testclient import TestClient
        self.ui = ui
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.tmp = Path(tmp.name)
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(self.tmp / 'c.sqlite'), KAIST_AIRFLOW_API_URL=''); env.start(); self.addCleanup(env.stop)
        log = self.tmp / f'06_reconstruction/{EP}/logs/16_align.log'; log.parent.mkdir(parents=True); log.write_text(FACTOR)
        self.run = {'dag_run_id': 'day_a', 'state': 'success', 'end_date': '2026-11-27T01:00:00Z', 'conf': {'episode_id': EP, 'raw_episode_id': EP, 'sam_prompt': 'cloth'}}
        self.state, self.calls = {'state': 'failed', 'finished': 100.0}, []
        def call(method, path, **k):
            self.calls.append(path)
            if path.endswith('/log'): return {'log': JOB.format(ep=EP, what='16 · align 실패', log=log)}
            stage = (k.get('json') or {}).get('stage')
            return dict(self.state) if stage == 'reconstruct' else {'state': 'success' if stage == 'prepare_reconstruction' and self.state['state'] == 'failed' else 'not_started'}
        for obj, name, value in [(ui, 'UI_PASSWORD_FILE', ''), (ui, 'ALLOWED_HOSTS', {'testserver'}), (ui, 'WORK_DIR', str(self.tmp)), (fleet, 'CONTROL', self.tmp / 'control'),
                                 (ui, 'mano_ready_runs', lambda: iter([self.run])), (ui, 'batch_history', lambda: {'day_a': 'success'}), (ui, 'call', call),
                                 (ui, 'local_api', lambda *a, **k: self.run), (ui, '_fail_cache', {}), (ui, '_fail_seen', {}), (ui, '_mano_progress_cache', {}), (ui, '_recon_seen', {}), (ui, 'RECON_DONE', set()), (ui, 'MANO_DONE', set()), (ui, 'BATCH_OF', {}), (ui, 'active_dags', lambda: [('gpu_4090_a', 'day', 'day_dag')]),
                                 (ui, 'finished_tasks', lambda *a: []), (ui, 'deferred_runs', lambda: {}), (ui, 'all_review_items', lambda *a: [])]:
            p = patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)
        ui.mano_excluded(fresh=True)
        with access.db() as c: c.execute('INSERT INTO episode_owners VALUES(?,?)', (EP, 'PC1'))
        self.client = TestClient(ui.app); self.addCleanup(self.client.close)
        self.access = access; self.login('PC1'); self.h = {'Origin': 'http://testserver', 'X-Platform-CSRF': ui.CSRF}

    def login(self, name): self.client.cookies.set('kaist_session', self.access.login(name, 'operator'))

    def test_failed_row_has_reason_and_is_cached(self):
        row = self.client.get('/api/pc1/mano', headers=self.h).json()[0]
        self.assertEqual((row['status'], row['reason']['kind'], row['reason']['advice']), ('3D 복원 · 실패', 'align_mesh', 'delete'))
        self.assertNotIn('log', row['reason'])
        logs = lambda: sum(p.endswith('/log') for p in self.calls)
        self.assertEqual(logs(), 1); calls = len(self.calls)
        self.client.get('/api/pc1/mano', headers=self.h)
        self.assertEqual(len(self.calls), calls)            # 진행 표시가 기억하는 동안은 Worker에 전혀 묻지 않음
        self.ui._mano_progress_cache.clear(); self.client.get('/api/pc1/mano', headers=self.h)
        self.assertEqual(logs(), 1)                         # 같은 실패면 로그를 다시 읽지 않음
        self.state['finished'] = 200.0; self.ui._mano_progress_cache.clear(); self.client.get('/api/pc1/mano', headers=self.h)
        self.assertEqual(logs(), 2)                         # 다시 실행해 또 실패하면 새로 읽음

    def test_recent_jobs_row(self):
        job = lambda: next(j for j in self.client.get('/api/jobs', params={'summary': '1'}, headers=self.h).json() if j['episode'] == EP)
        with patch.object(self.ui, 'local_api', lambda *a, **k: {'dag_runs': [self.run]}), patch.object(self.ui, 'DIRECT_DAGS', {}):
            j = job(); self.assertEqual((j['mano_progress'], j['fail']['kind'], j['fail_removable']), ('3D 복원 · 실패', 'align_mesh', True)); self.assertNotIn('log', j['fail'])
            self.ui._mano_progress_cache.clear()
            with patch.object(self.ui, 'batch_history', lambda: {'day_a': 'running'}): self.assertFalse(job()['fail_removable'])   # 일괄 실행 중
            self.state = {'state': 'success'}; self.ui._mano_progress_cache.clear(); self.assertNotIn('fail', job())

    def test_waiting_row_has_no_reason(self):
        self.state = {'state': 'not_started'}
        row = self.client.get('/api/pc1/mano', headers=self.h).json()[0]
        self.assertIsNone(row['reason'])

    def test_batch_log_line_has_reason(self):
        batch = {'dag_run_id': 'b1', 'state': 'running', 'start_date': '2026-11-30T01:00:00Z', 'conf': {'sources': [{'run_id': 'day_a', 'conf': self.run['conf']}]}}
        with patch.object(self.ui, 'airflow_runs', lambda dag: iter([batch])):
            r = self.client.get('/api/pc1/mano/status', headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        line = next(l for l in r.json()['selected']['summary'] if EP in l)
        self.assertIn('실패(건너뜀) — 정렬 실패', line); self.assertIn('확인 후 제거', line)

    def test_log_endpoint_and_permission(self):
        r = self.client.get('/api/pc1/mano/fail', params={'run_id': 'day_a'}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text); self.assertTrue(any('factorize' in l for l in r.json()['log']))
        self.login('PC2')
        self.assertEqual(self.client.get('/api/pc1/mano/fail', params={'run_id': 'day_a'}, headers=self.h).status_code, 403)


if __name__ == '__main__':
    unittest.main()
