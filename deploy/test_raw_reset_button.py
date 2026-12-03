"""작업 현황 '⟲ 처음부터 다시 (RAW로 되돌리기)': 실패한 실행의 작업 데이터를 지우고(Worker purge),
다시 검수 표시로 RAW를 처음 상태로 돌린 뒤 담당 작업자에게 다시 배정하는지. 임시 DB·임시 control·가짜 Airflow/Worker만 씁니다."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'code/platform'))
import access
import fleet
import platform_app as ui
from fastapi.testclient import TestClient

DAG = 'kaist_pc1_pipeline'
EP = 'ep_20261126_052121'


def run(run_id, raw, state='failed', queued='2026-12-03T01:10:34Z'):
    return {'dag_run_id': run_id, 'state': state, 'queued_at': queued, 'logical_date': queued,
            'conf': {'raw_episode_id': raw, 'episode_id': raw, 'operator_id': 'PC1'}}


class RawResetButtonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(Path(tmp.name) / 'c.sqlite'), KAIST_AIRFLOW_API_URL='')
        env.start(); self.addCleanup(env.stop)
        self.control = Path(tmp.name) / 'control'; self.control.mkdir()
        p = patch.object(fleet, 'CONTROL', self.control); p.start(); self.addCleanup(p.stop)
        ui._redo_cache[:] = [0.0, frozenset()]
        ui.RAW_REDOS.clear(); self.addCleanup(ui.RAW_REDOS.clear)
        self.runs = [run('ui_a', EP)]
        self.actions, self.refuse, self.purge_state = [], False, 'success'

        def action(name, payload, wid):
            self.actions.append(name)
            if name == 'purge' and self.refuse:
                raise ui.HTTPException(409, 'GPU PC 처리 실패: 이 에피소드의 단계 작업이 실행 중입니다.')
            if name == 'purge':
                return {'state': 'running', 'episode': payload['episode']}
            return {'state': self.purge_state, 'episode': payload['episode'], 'bytes': 1673381004, 'error': 'NAS 연결 끊김'}
        for name, value in [('UI_PASSWORD_FILE', ''), ('ALLOWED_HOSTS', {'testserver'}), ('RAW_REDO_POLL', 0.01)]:
            p = patch.object(ui, name, value); p.start(); self.addCleanup(p.stop)
        for name, value in [('active_runs', []), ('active_batch_sources', []), ('update_block', None),
                            ('active_dags', [('gpu_4090_a', 'pipeline', DAG)]), ('deferred_runs', {}), ('batch_history', {})]:
            p = patch.object(ui, name, return_value=value); p.start(); self.addCleanup(p.stop)
        p = patch.object(ui, 'worker_action', side_effect=action); p.start(); self.addCleanup(p.stop)
        p = patch.object(ui, 'airflow_runs', side_effect=lambda dag, **f: iter([r for r in self.runs if dag == DAG]))
        p.start(); self.addCleanup(p.stop)
        p = patch.object(ui, 'local_api', side_effect=lambda method, path, **k: next(r for r in self.runs if path.endswith(r['dag_run_id'])))
        p.start(); self.addCleanup(p.stop)
        with access.db() as c:
            c.execute('INSERT INTO execution_versions VALUES(?,?,?,?,?)', ('ui_a', EP, EP, 0, 'PC1'))
            c.execute('INSERT INTO episode_owners VALUES(?,?)', (EP, 'PC1'))
        fleet.raw_claim(EP)
        self.client = TestClient(ui.app); self.addCleanup(self.client.close)
        self.login('PC1', 'operator')
        self.h = {'Origin': 'http://testserver', 'X-Platform-CSRF': ui.CSRF}

    def login(self, name, role):
        self.client.cookies.set('kaist_session', access.login(name, role))

    def press(self, run_id='ui_a'):
        return self.client.post('/api/jobs/raw-redo', headers=self.h, json={'dag_id': DAG, 'run_id': run_id})

    def wait(self, run_id='ui_a'):
        deadline = time.time() + 5
        while ui.RAW_REDOS.get(run_id, {}).get('state') == 'running' and time.time() < deadline:
            time.sleep(0.02)
        return ui.RAW_REDOS.get(run_id)

    def test_failed_run_returns_to_raw_and_stays_with_operator(self):
        r = self.press(); self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.wait()['state'], 'success')
        self.assertEqual(self.actions[0], 'purge')
        self.assertIn(EP, fleet.raw_redo_marks())                    # NAS 다시 검수 표시(모든 PC에 반영)
        self.assertIn('ui_a', ui.redo_superseded(fresh=True))        # 이 실행은 대체됨 → 진행 판단에서 빠짐
        self.assertNotIn(EP, access.owners())                        # 담당은 풀리고
        self.assertEqual(access.assignments().get(EP), 'PC1')        # 시작 전 배정으로 같은 작업자에게 다시
        self.assertEqual(fleet.raw_owner(EP), fleet.PC_ID)           # NAS 선점도 이 PC로 유지

    def test_only_failed_runs(self):
        self.runs[0]['state'] = 'success'
        r = self.press(); self.assertEqual(r.status_code, 409)
        self.assertEqual(self.actions, [])

    def test_other_operator_cannot_press(self):
        self.login('PC2', 'operator')
        r = self.press(); self.assertEqual(r.status_code, 403)
        self.assertEqual(self.actions, [])

    def test_admin_press_reassigns_previous_operator(self):
        self.login(access.ADMIN_NAME, 'admin')
        r = self.press(); self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.wait()['state'], 'success')
        self.assertEqual(access.assignments().get(EP), 'PC1')

    def test_refused_when_newer_run_exists(self):
        self.runs.append(run('ui_b', EP, state='running', queued='2026-12-03T05:00:00Z'))
        r = self.press(); self.assertEqual(r.status_code, 409)
        self.assertIn('최근 실행', r.text)
        self.assertEqual(self.actions, [])

    def test_nothing_changes_when_worker_refuses(self):
        self.refuse = True
        r = self.press(); self.assertEqual(r.status_code, 409)
        self.assertNotIn(EP, fleet.raw_redo_marks())
        self.assertEqual(access.owners().get(EP), 'PC1')

    def test_purge_failure_keeps_raw_assigned(self):
        self.purge_state = 'failed'
        r = self.press(); self.assertEqual(r.status_code, 200, r.text)
        st = self.wait()
        self.assertEqual(st['state'], 'failed')
        self.assertIn('NAS 연결 끊김', st['message'])
        self.assertNotIn(EP, fleet.raw_redo_marks())                 # 데이터가 남았으면 RAW로 되돌리지 않음
        self.assertEqual(access.owners().get(EP), 'PC1')

    def test_second_press_after_success_is_refused(self):
        self.press(); self.wait()
        self.login(access.ADMIN_NAME, 'admin')
        r = self.press(); self.assertEqual(r.status_code, 409)

    def test_button_flag(self):
        f = ui.raw_redo_allowed
        self.assertTrue(f('failed', 'pipeline', 'PC1', {'name': 'PC1', 'role': 'operator'}, False, None))
        self.assertTrue(f('failed', 'day', 'PC1', {'name': 'admin', 'role': 'admin'}, False, None))
        self.assertFalse(f('success', 'pipeline', 'PC1', {'name': 'PC1', 'role': 'operator'}, False, None))
        self.assertFalse(f('failed', 'pipeline', 'PC2', {'name': 'PC1', 'role': 'operator'}, False, None))
        self.assertFalse(f('failed', 'test', 'PC1', {'name': 'PC1', 'role': 'operator'}, False, None))
        self.assertFalse(f('failed', 'pipeline', 'PC1', {'name': 'PC1', 'role': 'operator'}, True, None))
        self.assertFalse(f('failed', 'pipeline', 'PC1', {'name': 'PC1', 'role': 'operator'}, False, {'state': 'running'}))

    def test_calfix_hint(self):
        self.assertFalse(ui.calfix_pending(EP))
        (self.control / 'calfix_20261126' / 'fixes' / EP).mkdir(parents=True)
        self.assertTrue(ui.calfix_pending(EP))


if __name__ == '__main__':
    unittest.main()
