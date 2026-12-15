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
        access.rebalance(ui.DEFAULT_WORKER, [MINE, OTHERS, FREE], set(), set(), hold=ui.cont_waiting_ops())
        self.assertNotIn(FREE, access.assignments())
        self.assertNotIn(FREE, [t['episode'] for t in self.client.get('/api/continuous').json()['free']])
        # 차례가 되면 넣은 작업자로 시작합니다.
        launched = []
        with patch.object(ui, 'update_block', lambda: None), \
             patch.object(ui, '_launch', lambda data, req, from_cont=False: launched.append(data.episode_id) or
                          {'run_id': 'r1', 'dag_id': 'd', 'episode': data.episode_id}):
            ui.cont_tick()
        self.assertEqual(launched, [FREE])
        with ui.cont_db() as c:
            self.assertEqual(c.execute('SELECT state FROM sam_queue WHERE raw_episode=?', (FREE,)).fetchone()[0], 'started')

    def test_waiting_raws_count_toward_queue_size_and_survive_logout(self):
        eps = [f'ep_20990102_{i:06d}' for i in range(12)]
        def balance(target=4):
            return access.rebalance(ui.DEFAULT_WORKER, eps, set(), set(), target=target, hold=ui.cont_waiting_ops())[0]
        def mine(): return {e for e, op in access.assignments().items() if op == 'PC1' and e in eps}
        with access.db() as c: c.execute('DELETE FROM raw_assignments')
        balance(); self.assertEqual(mine(), set(eps[:4]))
        for ep in eps[:2]:   # 배정받은 RAW 2개를 대기열에 넣음
            with ui.cont_db() as c:
                c.execute("INSERT INTO sam_queue(raw_episode,operator,worker_id,sam_prompt,points,defer_mano,created,state) VALUES(?,'PC1',?,'t','{}',0,0,'waiting')", (ep, ui.DEFAULT_WORKER))
        # 작업자 로그아웃(관리자 전환) → 대기 중인 배정만 유지. 다시 로그인해도 합계는 큐 크기 그대로
        with access.db() as c: c.execute('DELETE FROM ui_sessions')
        balance(); self.assertEqual(mine(), set(eps[:2]))
        access.login('PC1', 'operator')
        balance(); self.assertEqual(mine(), set(eps[:4]))
        # 큐를 줄여도 대기 중인 배정은 풀지 않음
        balance(target=1); self.assertEqual(mine(), set(eps[:2]))
        # 배정 기록이 이미 사라진 대기 항목(건너뛰기로 넣은 것 포함)도 큐 크기에 포함: 새 배정은 2개만
        with access.db() as c: c.execute('DELETE FROM raw_assignments')
        balance(); self.assertEqual(mine(), set(eps[2:4]))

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
