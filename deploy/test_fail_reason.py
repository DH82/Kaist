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


# ---- 3D 복원 준비 → 3D 복원 → MANO → 검사 → 저장에서 날 수 있는 상황(코드의 오류 문구 + 실제 로그) ----
# 경로: D 세부 로그 · S 단계 중간 검사(단계 기록에 실제 오류 + '중단: Command …') · M 단계 스크립트의 '중단:' · R 상위 실행기(Traceback만)
CPE = ("Traceback (most recent call last):\n  File \"/w/runner.py\", line 1, in <module>\n    raise CalledProcessError(retcode, process.args,\n"
       "subprocess.CalledProcessError: Command '['/usr/bin/python3', 'x']' returned non-zero exit status 1.\n")
TB = 'Traceback (most recent call last):\n  File "a.py", line 1, in <module>\n    f()\n'
H = 'hands/'
CASES = [
    ('gpu_memory', 'retry', 'D', '11_shape_prior', 'torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 448.00 MiB'),
    ('gpu_memory', 'retry', 'D', '16_align', 'RuntimeError: CUDA error: out of memory'),
    ('gpu_memory', 'retry', 'D', '11_shape_prior', 'RuntimeError: Cuda error: 2[cudaMalloc(&m_gpuPtr, bytes);]'),
    ('gpu_memory', 'retry', 'D', '11_shape_prior', 'RuntimeError: TensorStorage /tmp/x/tensor.h:172\ncuda failed with error 2 out of memory. use CUDA_LAUNCH_BLOCKING=1'),
    ('gpu_error', 'retry', 'D', '11_shape_prior', 'RuntimeError: cusolver error: CUSOLVER_STATUS_INTERNAL_ERROR, when calling `cusolverDnCreate(handle)`'),
    ('gpu_missing', 'check', 'S', '', 'ValueError: CUDA GPU unavailable'),
    ('network', 'retry', 'D', '11_shape_prior', 'urllib.error.HTTPError: HTTP Error 504: Gateway Time-out'),
    ('model', 'check', 'D', '11_shape_prior', 'huggingface_hub.errors.LocalEntryNotFoundError: cannot find the requested files'),
    ('mask', 'check', 'D', '10_make_shape_rgba', 'RuntimeError: no non-empty object mask in /x'),
    ('mask', 'check', 'D', '10_make_shape_rgba', 'RuntimeError: frame 0 has no usable object mask in /x'),
    ('shape', 'check', 'D', '11_shape_prior', 'AssertionError'),
    ('shape', 'check', 'S', '', 'ValueError: Invalid mesh'),
    ('depth', 'check', 'S', '', 'ValueError: Nonfinite depth points'),
    ('points', 'check', 'S', '', 'ValueError: No visible 3D points: object'),
    ('points', 'check', 'D', '14_data_process_track', 'AssertionError'),
    ('file_broken', 'check', 'D', '13_data_process_mask', 'zipfile.BadZipFile: File is not a zip file'),
    ('file_broken', 'check', 'D', '17_data_process_sample', 'EOFError: Ran out of input'),
    ('align_mesh', 'delete', 'D', '16_align', 'RuntimeError: [Open3D Error] Failed to build solver (factorize)'),
    ('align_points', 'delete', 'D', '16_align', 'cv2.error: npoints >= 4 solvePnP'),
    ('align_other', 'check', 'D', '16_align', 'ValueError: zero-size array to reduction operation'),
    ('crash', 'retry', 'D', '16_align', ''),
    ('contract', 'check', 'M', '', '3D 입력/승인/코드 변경: --new-attempt로 기존 결과를 보관하고 실행하세요.'),
    ('file_missing', 'check', 'M', '', '3D 입력 누락: depth'),
    ('env', 'check', 'M', '', 'xvfb-run 필요'),
    ('busy', 'retry', 'M', '', '추론 또는 다른 작업이 실행 중입니다. 완료 후 검수하세요.'),
    ('disk', 'check', 'D', '12_data_process_pcd', 'OSError: [Errno 28] No space left on device'),
    ('ram', 'retry', 'D', '13_data_process_mask', 'numpy._core._exceptions._ArrayMemoryError: Unable to allocate 2 GiB'),
    ('crash', 'retry', 'D', '13_data_process_mask', ''),
    ('crash', 'retry', 'D', '16_align', 'NATIVE Segmentation fault (core dumped)'),
    ('contract', 'check', 'M', '', '추적 입력/코드/모델 계약이 변경되었습니다. 07_track.py --new-attempt로'),
    ('contract', 'check', 'M', '', '자동 QC가 오래되었거나 변경됨: 07_track.py를 다시 실행하세요.'),
    ('contract', 'check', 'M', '', '기존 3D 결과는 다른 승인본입니다. 기존 작업을 보관한 뒤 새로 준비하세요.'),
    ('review', 'check', 'M', '', '추적 검수 승인이 필요합니다. 09_review_tracking.py를 실행하세요.'),
    ('contract', 'check', 'M', '', '승인 이후 추적/입력이 변경되었습니다. 다시 검수·승인하세요.'),
    ('review', 'check', 'M', '', '자동 QC 구조 오류: qc/report.json 확인 후 재추적하세요.'),
    ('file_missing', 'check', 'M', '', 'Reference target missing: /x'),
    ('contract', 'check', 'R', '', 'RuntimeError: Code/config changed during run; restore it or start a new run'),
    ('file_missing', 'check', 'R', '', 'FileNotFoundError: /w/config/gpu.json'),
    ('hand_frames', 'delete', 'D', '19_mano', 'RuntimeError: Too few geometrically consistent calibration frames'),
    ('hand_fit', 'check', 'D', '19_mano', 'RuntimeError: Shared shape exceeds 10% bone-length change guard'),
    ('hand_fit', 'check', 'D', '19_mano', 'RuntimeError: Non-finite shared shape'),
    ('hand_fit', 'check', 'D', '19_mano', 'ValueError: Initial MANO hand is behind a participating camera'),
    ('mask', 'check', 'D', '19_mano', 'ValueError: Missing/unreadable SAM3 hand mask: /x'),
    ('hand_fit', 'check', 'D', '19_mano', 'ValueError: Non-finite HaMBA camera initialization targets'),
    ('contract', 'check', 'D', '19_mano', 'RuntimeError: Checkpoint arguments differ; use a separate log directory.'),
    ('profile', 'check', 'D', '19_mano', 'RuntimeError: Shape profile changed: /x sha256 a != expected b'),
    ('profile', 'check', 'R', '', 'FileNotFoundError: 지정한 손 형상 프로필이 없습니다: /x'),
    ('crash', 'retry', 'D', '18_hamba', ''),
    ('hand_detect', 'check', 'S', '', 'ValueError: No frame-0 prediction for selected hand right. Confirm hand side / capture; fitting stopped.'),
    ('hand_detect', 'check', 'S', '', 'ValueError: Incomplete HaMBA camera 1 frame 5'),
    ('hand_fit', 'check', 'S', '', 'ValueError: Invalid MANO vertices'),
    ('hand_detect', 'check', 'S', '', 'ValueError: HandQuery: no frame with the hand mask in two or more cameras. Check the hand masks; fitting stopped.'),
    ('hand_fit', 'check', 'D', '19_mano', 'ValueError: Invalid MANO conversion: HandQuery mesh differs from production-format mesh by 0.01 m'),
    ('hand_fit', 'check', 'D', '18_handquery', 'ValueError: HandQuery: non-finite network output lm'),
    ('preview', 'retry', 'S', '', 'ValueError: Preview video encode failed'),
    ('model', 'check', 'S', '', 'ValueError: Model missing: /x'),
    ('mask', 'check', 'M', '', 'SAM3 hand mask folder missing: /x'),
    ('order', 'check', 'M', '', '3D 복원이 완료되지 않았습니다.'),
    ('file_broken', 'check', 'M', '', "<method 'resize' of 'ImagingCore' objects> returned NULL without setting an exception"),
    ('hand_fit', 'check', 'D', '19_mano', 'numpy.linalg.LinAlgError: Singular matrix'),
    ('contract', 'check', 'R', '', 'ValueError: 손 복원 결과 변경: 19'),
    ('nas', 'retry', 'R', '', 'RuntimeError: NAS is not mounted: /mnt/kaist-data'),
    ('permission', 'check', 'R', '', "PermissionError: [Errno 13] Permission denied: '/mnt/kaist-data/results/pc1/x'"),
    ('nas', 'retry', 'R', '', "OSError: [Errno 5] Input/output error: '/mnt/kaist-data/x'"),
    ('nas', 'retry', 'R', '', 'OSError: [Errno 116] Stale file handle'),
    ('nas_exists', 'check', 'R', '', 'RuntimeError: Existing NAS result differs; choose a new run'),
    ('nas_source', 'retry', 'R', '', 'RuntimeError: Source changed during upload: hands/hand_v1/hand_reg.pkl'),
    ('file_missing', 'check', 'R', '', 'FileNotFoundError: /x/hands/hand_v1/hand_reg.pkl'),
]


class SituationTests(unittest.TestCase):
    def job(self, work, route, step, msg):
        head = f'WORKER stage=x episode={EP}\n'
        if route == 'M':
            return head + f'중단: {msg}\n' + CPE
        if route == 'S':
            return head + TB + msg + "\n중단: Command '['/py', 'worker.py', 'validate']' returned non-zero exit status 1.\n" + CPE
        if route == 'R':
            return head + TB + msg + '\n'
        log = work / f"06_reconstruction/{EP}/{H if step[:2] in ('18', '19') else ''}logs/{step}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        body = msg[7:] + '\n' if msg.startswith('NATIVE ') else TB + msg + '\n' if msg else ''
        log.write_text(f"\n=== {step.replace('_', ' · ', 1)} ===\nstart\n" + body)
        return head + f"중단: {step.replace('_', ' · ', 1)} 실패 · {log}\n" + CPE

    def test_every_situation(self):
        for kind, advice, route, step, msg in CASES:
            with self.subTest(msg=msg or step, route=route), tempfile.TemporaryDirectory() as tmp:
                r = fr.explain(self.job(Path(tmp), route, step, msg), Path(tmp), EP)
                self.assertEqual((r['kind'], r['advice']), (kind, advice), r)
                first = msg.replace('NATIVE ', '').split('\n')[0]
                self.assertIn(first, '\n'.join(r['log']))                      # 실제 오류가 로그에 보임
                self.assertNotIn("Command '[", r['detail'])                     # 무의미한 문구를 이유로 쓰지 않음
                if advice == 'check':
                    self.assertIn(first[:60], r['detail'])                      # 사람이 확인할 것은 원문도 함께

    def test_unknown_error_shows_original_text(self):
        for route in 'DSR':
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmp:
                r = fr.explain(self.job(Path(tmp), route, '12_data_process_pcd', 'KeyError: 3'), Path(tmp), EP)
                self.assertEqual((r['kind'], r['advice']), ('unknown', 'check')); self.assertIn('KeyError: 3', r['detail'])
        with tempfile.TemporaryDirectory() as tmp:   # 이름이 Error로 끝나지 않는 예외, 여러 줄 메시지
            r = fr.explain(self.job(Path(tmp), 'D', '12_data_process_pcd', 'foo.bar.Oops: first\nsecond line'), Path(tmp), EP)
            self.assertEqual(r['kind'], 'unknown'); self.assertIn('foo.bar.Oops: first', r['detail'])

    def test_hidden_cause_behind_model_error(self):
        """TRELLIS는 앞선 오류를 삼키고 Hugging Face 오류로 끝납니다. 앞선 GPU 메모리 부족을 이유로 씁니다."""
        with tempfile.TemporaryDirectory() as tmp:
            msg = 'torch.OutOfMemoryError: CUDA out of memory.\n\nDuring handling of the above exception, another exception occurred:\n\n' + TB + 'huggingface_hub.errors.LocalEntryNotFoundError: cannot find'
            r = fr.explain(self.job(Path(tmp), 'D', '11_shape_prior', msg), Path(tmp), EP)
            self.assertEqual(r['kind'], 'gpu_memory')

    def test_shutdown_noise_does_not_hide_reason(self):
        noise = '\nException ignored in: <function X.__del__ at 0x1>\n' + TB + "AttributeError: 'NoneType' object has no attribute 'free'"
        with tempfile.TemporaryDirectory() as tmp:
            r = fr.explain(self.job(Path(tmp), 'D', '16_align', 'RuntimeError: [Open3D Error] Failed to build solver (factorize)' + noise), Path(tmp), EP)
            self.assertEqual(r['kind'], 'align_mesh')

    def test_killed_check_process(self):
        job = f"WORKER stage=x episode={EP}\n중단: Command '['/py', 'worker.py']' died with <Signals.SIGSEGV: 11>.\n" + CPE
        self.assertEqual(fr.explain(job, '', EP)['kind'], 'crash')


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
                                 (ui, 'mano_ready_runs', lambda: iter([self.run])), (ui, 'batch_history', lambda: {'day_a': 'success'}), (ui, 'call', call), (ui, '_worker_call', call),
                                 (ui, 'local_api', lambda *a, **k: self.run), (ui, '_fail_cache', {}), (ui, '_fail_seen', {}), (ui, '_mano_progress_cache', {}), (ui, '_recon_seen', {}), (ui, 'RECON_DONE', set()), (ui, 'MANO_DONE', set()), (ui, 'BATCH_OF', {}), (ui, 'active_dags', lambda: [('gpu_4090_a', 'day', 'day_dag')]),
                                 (ui, 'finished_tasks', lambda *a: []), (ui, 'deferred_runs', lambda: {}), (ui, 'all_review_items', lambda *a: [])]:
            p = patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)
        ui.mano_excluded(fresh=True); ui.forget_status_view()
        with access.db() as c: c.execute('INSERT INTO episode_owners VALUES(?,?)', (EP, 'PC1'))
        self.client = TestClient(ui.app); self.addCleanup(self.client.close)
        self.access = access; self.login('PC1'); self.h = {'Origin': 'http://testserver', 'X-Platform-CSRF': ui.CSRF}

    def forget(self): self.ui._mano_progress_cache.clear(); self.ui.forget_status_view()

    def login(self, name): self.client.cookies.set('kaist_session', self.access.login(name, 'operator'))

    def test_failed_row_has_reason_and_is_cached(self):
        row = self.client.get('/api/pc1/mano', headers=self.h).json()[0]
        self.assertEqual((row['status'], row['reason']['kind'], row['reason']['advice']), ('3D 복원 · 실패', 'align_mesh', 'delete'))
        self.assertNotIn('log', row['reason'])
        logs = lambda: sum(p.endswith('/log') for p in self.calls)
        self.assertEqual(logs(), 1); calls = len(self.calls)
        self.client.get('/api/pc1/mano', headers=self.h)
        self.assertEqual(len(self.calls), calls)            # 진행 표시가 기억하는 동안은 Worker에 전혀 묻지 않음
        self.forget(); self.client.get('/api/pc1/mano', headers=self.h)
        self.assertEqual(logs(), 1)                         # 같은 실패면 로그를 다시 읽지 않음
        self.state['finished'] = 200.0; self.forget(); self.client.get('/api/pc1/mano', headers=self.h)
        self.assertEqual(logs(), 2)                         # 다시 실행해 또 실패하면 새로 읽음

    def test_recent_jobs_row(self):
        job = lambda: next(j for j in self.client.get('/api/jobs', params={'summary': '1'}, headers=self.h).json() if j['episode'] == EP)
        with patch.object(self.ui, 'local_api', lambda *a, **k: {'dag_runs': [self.run]}), patch.object(self.ui, 'DIRECT_DAGS', {}):
            j = job(); self.assertEqual((j['mano_progress'], j['fail']['kind'], j['fail_removable']), ('3D 복원 · 실패', 'align_mesh', True)); self.assertNotIn('log', j['fail'])
            self.forget()
            with patch.object(self.ui, 'batch_history', lambda: {'day_a': 'running'}): self.assertFalse(job()['fail_removable'])   # 일괄 실행 중
            self.state = {'state': 'success'}; self.forget(); self.assertNotIn('fail', job())

    def test_waiting_row_has_no_reason(self):
        self.state = {'state': 'not_started'}
        row = self.client.get('/api/pc1/mano', headers=self.h).json()[0]
        self.assertIsNone(row['reason'])

    def test_batch_log_line_has_reason(self):
        batch = {'dag_run_id': 'b1', 'state': 'running', 'start_date': '2026-11-30T01:00:00Z', 'conf': {'sources': [{'run_id': 'day_a', 'conf': self.run['conf']}]}}
        with patch.object(self.ui, 'airflow_runs', lambda dag: iter([batch])):
            r = self.client.get('/api/pc1/mano/status', headers=self.h)
        self.assertEqual(r.status_code, 200, r.text)
        sel = r.json()['selected']; n = next(i for i, l in enumerate(sel['summary']) if EP in l)
        self.assertTrue(sel['summary'][n].endswith('실패(건너뜀)'))          # 이유는 가려 두고
        f = sel['fails'][str(n)]                                            # 그 줄의 이유는 따로(화면에서 펼침)
        self.assertEqual((f['run_id'], f['kind'], f['advice']), ('day_a', 'align_mesh', 'delete')); self.assertNotIn('log', f)

    def test_log_endpoint_and_permission(self):
        r = self.client.get('/api/pc1/mano/fail', params={'run_id': 'day_a'}, headers=self.h)
        self.assertEqual(r.status_code, 200, r.text); self.assertTrue(any('factorize' in l for l in r.json()['log']))
        self.login('PC2')
        self.assertEqual(self.client.get('/api/pc1/mano/fail', params={'run_id': 'day_a'}, headers=self.h).status_code, 403)


if __name__ == '__main__':
    unittest.main()
