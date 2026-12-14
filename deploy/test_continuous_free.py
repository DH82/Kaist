"""SAM3 연속 모드 '건너뛰기': 할당되지 않은 RAW(아무에게도 배정·분배되지 않은 RAW)를 고르고, 완료하면 그 작업자가 실행합니다.
격리된 DB와 임시 NAS 관제 폴더, 가짜 Worker만 사용합니다."""
import os, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'code/platform'))
import access, fleet
import platform_app as ui
from fastapi.testclient import TestClient

MINE, OTHERS, FREE, EXCLUDED = 'ep_20990101_000001', 'ep_20990101_000002', 'ep_20990101_000003', 'ep_20990101_000004'
POINTS = {str(c): [[0.5, 0.5, 1]] for c in range(4)}


class ContinuousFreeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        control = Path(tmp.name) / 'control'; control.mkdir()
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(Path(tmp.name) / 'c.sqlite'), KAIST_AIRFLOW_API_URL='')
        env.start(); self.addCleanup(env.stop)
        for obj, name, value in [(ui, 'UI_PASSWORD_FILE', ''), (ui, 'ALLOWED_HOSTS', {'testserver'}), (fleet, 'CONTROL', control)]:
            p = patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)
        eps = [MINE, OTHERS, FREE, EXCLUDED]
        for name, fn in [('call', lambda *a, **k: {'episodes': eps, 'project_dir': '/x'}), ('raw_frames', lambda: []),
                         ('local_api', lambda *a, **k: {'state': 'running'}), ('cont_kick', lambda: None), ('global_excluded', lambda view=False: {})]:
            p = patch.object(ui, name, side_effect=fn); p.start(); self.addCleanup(p.stop)
        with ui._info_cond: ui._info_cache.clear()   # 다른 테스트가 기억해 둔 RAW 목록·NAS 기록을 쓰지 않게
        self.addCleanup(lambda: ui._info_cache.clear())
        with access.db() as c:
            c.execute('INSERT INTO raw_assignments VALUES(?,?,?,?)', (MINE, 'PC1', ui.DEFAULT_WORKER, time.time()))
            c.execute('INSERT INTO raw_assignments VALUES(?,?,?,?)', (OTHERS, 'PC2', ui.DEFAULT_WORKER, time.time()))
            c.execute('INSERT INTO raw_exclusions VALUES(?,?,?,?)', (ui.DEFAULT_WORKER, EXCLUDED, 'PC3', time.time()))
        self.client = TestClient(ui.app); self.client.cookies.set('kaist_session', access.login('PC1', 'operator'))

    def submit(self, ep):
        return self.client.post('/api/continuous/submit', json={'episode': ep, 'sam_prompt': 'towel', 'points': POINTS},
                                headers={'Origin': 'http://testserver', 'X-Platform-CSRF': ui.CSRF})

    def test_status_lists_unassigned_raws_separately(self):
        d = self.client.get('/api/continuous').json()
        self.assertEqual([t['episode'] for t in d['todo']], [MINE])
        self.assertEqual([t['episode'] for t in d['free']], [FREE])   # 남에게 배정·제외된 RAW는 빠짐

    def test_unassigned_raw_can_be_queued_and_started_but_not_someone_elses(self):
        self.assertEqual(self.submit(OTHERS).status_code, 403)
        self.assertEqual(self.submit(EXCLUDED).status_code, 403)
        r = self.submit(FREE); self.assertEqual(r.status_code, 200, r.text)
        with ui.cont_db() as c:
            row = c.execute('SELECT free,state FROM sam_queue WHERE raw_episode=?', (FREE,)).fetchone()
        self.assertEqual((row['free'], row['state']), (1, 'waiting'))
        # 대기열에 있는 동안 자동 배정은 이 RAW를 다른 작업자에게 주지 않습니다.
        access.login('PC2', 'operator')
        access.rebalance(ui.DEFAULT_WORKER, [MINE, OTHERS, FREE], set(), set(), hold=ui.cont_waiting_eps())
        self.assertNotIn(FREE, access.assignments())
        self.assertNotIn(FREE, [t['episode'] for t in self.client.get('/api/continuous').json()['free']])
        # 차례가 되면 넣은 작업자로 시작합니다.
        launched = []
        with patch.object(ui, 'update_block', lambda: None), \
             patch.object(ui, '_launch', lambda data, req, bypass_limit=False: launched.append(data.episode_id) or
                          {'run_id': 'r1', 'dag_id': 'd', 'episode': data.episode_id}):
            ui.cont_tick()
        self.assertEqual(launched, [FREE])
        with ui.cont_db() as c:
            self.assertEqual(c.execute('SELECT state FROM sam_queue WHERE raw_episode=?', (FREE,)).fetchone()[0], 'started')

    def test_free_row_fails_if_someone_else_got_it_meanwhile(self):
        self.assertEqual(self.submit(FREE).status_code, 200)
        with access.db() as c:
            c.execute('INSERT INTO raw_assignments VALUES(?,?,?,?)', (FREE, 'PC2', ui.DEFAULT_WORKER, time.time()))
        with patch.object(ui, 'update_block', lambda: None), patch.object(ui, '_launch', side_effect=AssertionError('started')):
            ui.cont_tick()
        with ui.cont_db() as c:
            self.assertEqual(c.execute('SELECT state FROM sam_queue WHERE raw_episode=?', (FREE,)).fetchone()[0], 'failed')


if __name__ == '__main__':
    unittest.main()
