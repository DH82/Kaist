"""전체 점검(2026-12-15)에서 고친 문제들의 회귀 시험. 임시 DB·폴더와 가짜 Worker만 사용합니다."""
import json, os, re, sys, tempfile, threading, time, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for rel in ('code/platform', 'worker/app/review', 'worker/app/worker'):
    sys.path.insert(0, str(ROOT / rel))


class ShadowDefaultTests(unittest.TestCase):
    def test_same_default_in_ui_worker_and_tool(self):
        """UI는 기본값이면 sam_shadow_dark를 보내지 않으므로, 세 곳의 기본값이 같아야 화면에 보이는 값대로 돕니다."""
        values = {name: int(re.search(pat, (ROOT / name).read_text(), re.M).group(1)) for name, pat in (
            ('code/platform/platform_app.py', r'^SHADOW_DARK_DEFAULT,[^=]*=(\d+)'),
            ('worker/app/worker/runner.py', r'^SHADOW_DARK_DEFAULT=(\d+)'),
            ('worker/app/worker/shadow_cut.py', r'^DARK_DEFAULT = (\d+)'))}
        self.assertEqual(len(set(values.values())), 1, values)


class ReviewQueueTests(unittest.TestCase):
    def test_one_broken_episode_does_not_hide_the_rest(self):
        try:
            import review_backend as rb
        except ImportError as e:
            self.skipTest(str(e))
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            for ep, text in (('ep_a', '{"frame_num": 5}'), ('ep_b', '{broken'), ('ep_c', '{"frame_num": 7}')):
                d = project / '03_prepared' / ep; d.mkdir(parents=True); (d / 'metadata.json').write_text(text)
                r = project / 'review' / ep; r.mkdir(parents=True); (r / 'state.json').write_text('{"status": "mask_review_pending"}')
            review = SimpleNamespace(root=lambda p, ep: p / 'review' / ep, approval_summary=lambda p, ep: {'status': 'pending'})
            with patch.object(rb, 'sam3_busy_episodes', return_value=set()), \
                 patch.object(rb, 'tracking_context', lambda p, ep: (None, p / 'none')):
                out = rb.scan_queue(review, project)
        self.assertEqual([x['episode'] for x in out['reviews']], ['ep_a', 'ep_c'])


class UiTests(unittest.TestCase):
    def setUp(self):
        try:
            import platform_app as ui
            from fastapi.testclient import TestClient
        except ImportError as e:
            self.skipTest(str(e))
        import access, fleet
        self.ui, self.access, self.fleet = ui, access, fleet
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); self.tmp = Path(t.name)
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(self.tmp / 'c.sqlite'), KAIST_AIRFLOW_API_URL='', NAS_MOUNT=str(self.tmp / 'nas'))
        env.start(); self.addCleanup(env.stop)
        self.patch(ui, 'UI_PASSWORD_FILE', ''); self.patch(ui, 'ALLOWED_HOSTS', {'testserver'}); self.patch(fleet, 'CONTROL', self.tmp / 'control')
        self.client = TestClient(ui.app); self.addCleanup(self.client.close)
        self.client.cookies.set('kaist_session', access.login('PC1', 'admin'))
        self.h = {'Origin': 'http://testserver', 'X-Platform-CSRF': ui.CSRF}

    def patch(self, obj, name, value):
        p = patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)

    def until(self, fn, limit=5):
        end = time.time() + limit
        while time.time() < end:
            v = fn()
            if v: return v
            time.sleep(0.02)
        self.fail('시간 안에 끝나지 않음')

    QUEUED = {'queued': True, 'already': True, 'id': 3, 'position': 2, 'raw_episode': 'ep_q', 'kind': 'launch'}

    def test_batch_prep_continues_past_queued_episode(self):
        def launch(data, req):
            return self.QUEUED if data.episode_id == 'ep_q' else {'episode': data.episode_id, 'run_id': 'r_' + data.episode_id, 'dag_id': 'd'}
        self.patch(self.ui, 'launch', launch)
        r = self.client.post('/api/run/batch-prep', headers=self.h, json={'episodes': ['ep_a', 'ep_q', 'ep_z']})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([x['raw'] for x in r.json()['started']], ['ep_a', 'ep_z'])
        self.assertEqual([x['episode'] for x in r.json()['failed']], ['ep_q']); self.assertIn('대기열', r.json()['failed'][0]['error'])

    def test_remote_run_accepts_queued_result(self):
        seen = []
        self.patch(self.ui, 'launch', lambda *a: self.QUEUED)
        self.patch(self.fleet, 'raw_taken_elsewhere', lambda: {}); self.patch(self.ui, 'task_update', lambda i, **k: seen.append(k))
        self.ui.fleet_run_raw({'id': 't'}, {'episode': 'ep_q', 'sam_prompt': 'towel'})
        self.assertEqual(seen[0]['state'], 'done'); self.assertIn('대기열 2번째', seen[0]['message'])

    def test_force_stop_in_batch_includes_3d_stages(self):
        calls = []
        src = {'run_id': 'r1', 'conf': {'episode_id': 'ep_a'}}
        self.patch(self.ui, 'active_runs', lambda *a: []); self.patch(self.ui, 'active_batch_sources', lambda *a: [({'dag_run_id': 'b1'}, src)])
        self.patch(self.ui, 'worker_action', lambda name, body, wid: calls.append((name, body)) or {'stopped': ['reconstruct']})
        r = self.client.post('/api/episodes/stop', headers=self.h, json={'episode': 'ep_a'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue({'prepare_reconstruction', 'reconstruct', 'hands', 'publish'} <= set(calls[0][1]['stages']))

    def export(self, fail_at):
        """MANO 이관이 fail_at 단계에서 실패한 뒤 남은 이관 표시."""
        ui = self.ui; run = {'state': 'success', 'conf': {'episode_id': 'ep_a'}}
        def action(name, body, wid):
            if name == fail_at: raise RuntimeError('worker down')
            return {'state': 'success'}
        self.patch(ui, 'worker_action', action); self.patch(ui, 'local_api', lambda *a, **k: run); self.patch(ui, 'batch_history', lambda: {})
        self.patch(ui, 'mano_progress', lambda *a, **k: ('MANO 대기', True)); self.patch(ui, 'recon_done', lambda r: True)
        def send(*a):
            if fail_at == 'send': raise OSError('NAS down')
        self.patch(self.fleet, 'send', send); self.patch(ui, 'task_update', lambda *a, **k: None)
        p = {'run_id': 'r1', 'episode': 'ep_a', 'target_pc': 'pc2'}
        try:
            ui.fleet_mano_export({'id': 't1', 'step': ''}, p); ui.fleet_mano_export({'id': 't1', 'step': 'syncing'}, p)
        except (RuntimeError, OSError): pass
        else: self.assertIsNone(fail_at)
        return ui.mano_transfer_of('r1')

    def test_failed_transfer_is_released(self):
        for step in ('sync', 'sync-status', 'send'):
            with self.subTest(step): self.assertIsNone(self.export(step))

    def test_sent_transfer_is_kept_and_not_released_by_another_task(self):
        self.assertEqual(self.export(None)['state'], 'sent')
        with self.assertRaises(Exception): self.ui.fleet_mano_export({'id': 't2', 'step': ''}, {'run_id': 'r1', 'episode': 'ep_a', 'target_pc': 'pc3'})
        self.assertEqual(self.ui.mano_transfer_of('r1')['state'], 'sent')

    def test_uploads_answers_while_sizes_are_measured(self):
        ui = self.ui; jobs = self.tmp / 'jobs'; d = jobs / '_nas_sync/ep_a'; d.mkdir(parents=True)
        (d / 'status.json').write_text(json.dumps({'state': 'running', 'episode': 'ep_a', 'started': time.time()}))
        (d / 'sync.log').write_text('NAS 업로드 시작: x\n업로드 차례: 2026-12-15 10:00:00\n')
        gate = threading.Event(); self.addCleanup(gate.set)
        def size(root, ep): gate.wait(10); return 50 if 'nas' in str(root) else 200
        self.patch(ui, 'worker_jobs_dir', lambda: jobs); self.patch(ui, 'WORK_DIR', str(self.tmp / 'work')); self.patch(ui, '_episode_bytes', size)
        self.patch(ui, '_upload_local', {}); self.patch(ui, '_upload_nas', {}); self.patch(ui, '_upload_scanning', set())
        get = lambda: self.client.get('/api/uploads', headers=self.h).json()['items'][0]
        t = time.monotonic(); item = get()
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual((item['state'], item['total'], item['done']), ('uploading', None, None))
        gate.set()
        item = self.until(lambda: (lambda i: i if i['total'] and i['done'] is not None else None)(get()))
        self.assertEqual((item['total'], item['done']), (200, 50))

    def test_wand_requests_wait_longer_than_the_worker(self):
        ui = self.ui; seen = {}
        class Client:
            def build_request(self, method, url, **k): seen[url] = k.get('timeout'); raise RuntimeError('stop here')
        self.patch(ui, 'worker_async_client', lambda remote: Client()); self.patch(ui, 'token', lambda wid: 't')
        for tail in ('wand', 'edit'):
            try: self.client.post('/kaist-review/dags/x/episodes/ep_a/' + tail, headers=self.h, json={})
            except RuntimeError: pass
        by = {u.rsplit('/', 1)[1]: t for u, t in seen.items()}
        self.assertEqual(set(by), {'wand', 'edit'})
        self.assertGreater(by['wand'].read, 240); self.assertIsNone(by['edit'])


class HandMarksTests(unittest.TestCase):
    def setUp(self):
        try:
            import hand_shape as hs
        except ImportError as e:
            self.skipTest(str(e))
        self.hs = hs
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); self.dir = Path(t.name) / 'assign'; self.dir.mkdir()
        for name, value in (('ASSIGN', self.dir), ('PROFILES', Path(t.name)), ('_marks_cache', {'at': 0, 'value': None}), ('_marks_files', {})):
            p = patch.object(hs, name, value); p.start(); self.addCleanup(p.stop)

    def assign(self, ep, pid): (self.dir / f'{ep}.json').write_text(json.dumps({'profile': pid}))

    def test_stale_value_is_served_while_refreshing(self):
        hs = self.hs; self.assign('ep_a', 'one')
        self.assertEqual(hs.profile_marks('pc1')['assignments'], {'ep_a': 'one'})
        self.assign('ep_b', 'two'); hs._marks_cache['at'] -= 60
        gate, real, runs = threading.Event(), hs._read_profile_marks, []
        def slow(pc): runs.append(1); gate.wait(5); return real(pc)
        with patch.object(hs, '_read_profile_marks', slow):
            for _ in range(5): self.assertEqual(hs.profile_marks('pc1')['assignments'], {'ep_a': 'one'})   # 기다리지 않음
            gate.set()
            end = time.time() + 5
            while len(hs.profile_marks('pc1')['assignments']) < 2 and time.time() < end: time.sleep(0.02)
        self.assertEqual(hs.profile_marks('pc1')['assignments'], {'ep_a': 'one', 'ep_b': 'two'})
        self.assertEqual(len(runs), 1)                                                                 # 동시에 하나만 읽음

    def test_change_on_this_pc_is_seen_at_once(self):
        hs = self.hs; self.assign('ep_a', 'one'); hs.profile_marks('pc1')
        self.assign('ep_a', 'other'); hs._marks_cache['at'] = 0
        self.assertEqual(hs.profile_marks('pc1')['assignments'], {'ep_a': 'other'})
        (self.dir / 'ep_a.json').unlink(); hs._marks_cache['at'] = 0
        self.assertEqual(hs.profile_marks('pc1')['assignments'], {})


if __name__ == '__main__':
    unittest.main()
