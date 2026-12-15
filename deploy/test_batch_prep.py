"""RAW 전처리 일괄 실행 → SAM3 설정 대기 → 분할 대상 저장. 가짜 Airflow·워커와 임시 DB/NAS 폴더만 사용."""
import json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'code/platform'))
import access, fleet
import platform_app as ui
from fastapi.testclient import TestClient

DAG = 'kaist_direct_pipeline_4090'
EPS = [f'ep_20261116_10000{i}' for i in range(1, 6)]


class FakeAirflow:
    def __init__(self):
        self.runs = {}      # run_id -> {'state','conf','tasks':{stage:state}}
        self.cleared = []

    def api(self, method, path, **kw):
        if path.startswith('/api/v2/pools'):
            return {'slots': 6}
        if method == 'PATCH':
            return {}
        if 'clearTaskInstances' in path:
            self.cleared.append(kw['json']['task_ids']); return {}
        if path.endswith('/dagRuns') and method == 'POST':
            j = kw['json']; self.runs[j['dag_run_id']] = {'state': 'running', 'conf': j['conf'], 'tasks': {'prepare_raw': 'running'}}
            return {'dag_run_id': j['dag_run_id'], 'state': 'queued'}
        if path.endswith('/dagRuns'):
            want = (kw.get('params') or {}).get('state')
            rows = [{'dag_run_id': k, 'state': v['state'], 'conf': v['conf'], 'logical_date': k} for k, v in self.runs.items()]
            return {'dag_runs': [r for r in rows if not want or r['state'] in want]}
        if '/taskInstances/' in path:
            rid, stage = path.split('/dagRuns/')[1].split('/taskInstances/')
            return {'state': self.runs[rid]['tasks'].get(stage)}
        if path.endswith('/taskInstances'):
            rid = path.split('/dagRuns/')[1].split('/')[0]
            return {'task_instances': [{'task_id': k, 'state': v} for k, v in self.runs[rid]['tasks'].items()]}
        if '/dagRuns/' in path:
            rid = path.split('/dagRuns/')[1]; v = self.runs[rid]
            return {'dag_run_id': rid, 'state': v['state'], 'conf': v['conf']}
        raise AssertionError(path)


class BatchPrepTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(Path(tmp.name) / 'c.sqlite'), KAIST_AIRFLOW_API_URL='')
        env.start(); self.addCleanup(env.stop)
        self.af = FakeAirflow(); self.saved = []; self.prepared = set()
        def call(method, path, json=None, **kw):
            if path == '/worker/info': return {'episodes': EPS, 'intake_manifests': {}}
            if path.startswith('/worker/outputs/catalog'): return {'groups': []}
            if path.endswith('/status'): return {'state': 'success' if json['stage'] == 'prepare_raw' and json['run_id'] in self.prepared else 'not_started'}
            raise AssertionError(path)
        def worker_action(action, payload, wid):
            self.saved.append((action, payload)); return {'ok': True, 'settings': {'prompt': payload['prompt']}}
        for obj, name, value in [(ui, 'UI_PASSWORD_FILE', ''), (ui, 'ALLOWED_HOSTS', {'testserver'}), (fleet, 'CONTROL', Path(tmp.name) / 'control')]:
            p = patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)
        for name, fn in [('local_api', self.af.api), ('call', call), ('worker_action', worker_action),
                         ('active_dags', lambda: [('gpu_4090_a', 'pipeline', DAG)]), ('dag_worker', lambda d: 'gpu_4090_a'),
                         ('worker', lambda *a, **k: {'dag_id': DAG, 'pool': 'gpu_4090_a', 'label': 'PC 1', 'enabled': True})]:
            p = patch.object(ui, name, side_effect=fn); p.start(); self.addCleanup(p.stop)
        self.c = TestClient(ui.app); self.c.cookies.set('kaist_session', access.login('PC1', 'admin'))
        self.h = {'Origin': 'http://testserver', 'X-Platform-CSRF': ui.CSRF}

    def post(self, path, body):
        return self.c.post(path, headers=self.h, json=body)

    def test_batch_starts_all_without_prompt_beyond_limit(self):
        r = self.post('/api/run/batch-prep', {'episodes': EPS[:4]}).json()
        self.assertEqual([x['raw'] for x in r['started']], EPS[:4]); self.assertEqual(r['failed'], [])
        for run in self.af.runs.values():
            self.assertEqual((run['conf']['sam_prompt'], run['conf']['sam_settings_confirmed']), ('', False))

    def body(self, ep):
        return {'mode': 'pipeline', 'episode_id': ep, 'sam_prompt': 'towel', 'confirmed': True, 'preview_episode': ep}

    def started(self):
        return [r['conf'].get('raw_episode_id') for r in self.af.runs.values()]

    def test_launch_starts_at_once_however_many_run(self):
        """실행 대기열 없음: 몇 개가 돌고 있든 누른 순서대로 모두 바로 시작합니다(계산 순서는 Worker가 정함)."""
        for ep in EPS:
            r = self.post('/api/run', self.body(ep)); self.assertEqual(r.status_code, 200, r.text)
            self.assertNotIn('queued', r.json())
        self.assertEqual(self.started(), EPS)
        self.assertEqual(self.post('/api/run', self.body(EPS[0])).status_code, 409)   # 같은 RAW 두 번은 거부

    def old_queue(self, *rows):
        with access.db() as c:
            c.execute('CREATE TABLE run_queue (id INTEGER PRIMARY KEY AUTOINCREMENT,raw_episode TEXT NOT NULL,operator TEXT NOT NULL,role TEXT NOT NULL,'
                      "worker_id TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL,state TEXT NOT NULL,run_id TEXT,error TEXT,kind TEXT NOT NULL DEFAULT 'launch',reserved INTEGER NOT NULL DEFAULT 0)")
            for ep, state in rows:
                c.execute('INSERT INTO episode_owners VALUES(?,?)', (ep, 'PC1'))
                c.execute("INSERT INTO run_queue (raw_episode,operator,role,worker_id,payload,created,state,reserved) VALUES(?,'PC1','admin','gpu_4090_a',?,0,?,1)",
                          (ep, json.dumps(self.body(ep)), state))

    def states(self):
        with access.db() as c: return [r[0] for r in c.execute('SELECT state FROM run_queue ORDER BY id')]

    def test_items_left_in_old_run_queue_are_started_in_order(self):
        self.assertTrue(ui.drain_run_queue())                                  # 표가 없으면 할 일 없음
        self.old_queue((EPS[1], 'waiting'), (EPS[0], 'waiting'), (EPS[2], 'failed'), ('ep_gone', 'waiting'))
        with patch.object(fleet, 'update_pending', return_value={'requested_by': 'x'}):
            self.assertFalse(ui.drain_run_queue())                             # 업데이트 대기 중이면 그대로 두고 나중에
        self.assertEqual((self.started(), self.states()[0]), ([], 'waiting'))
        self.assertTrue(ui.drain_run_queue())
        self.assertEqual(self.started(), [EPS[1], EPS[0]])
        self.assertEqual(self.states(), ['started', 'started', 'cancelled', 'cancelled'])
        self.assertEqual(set(access.owners()), {EPS[0], EPS[1]})                # 시작하지 못한 RAW는 담당을 풂
        self.assertTrue(ui.drain_run_queue()); self.assertEqual(len(self.af.runs), 2)

    def test_sam_waiting_list_and_save(self):
        self.post('/api/run/batch-prep', {'episodes': EPS[:2]})
        rid = list(self.af.runs)[0]
        for run in self.af.runs.values():
            run['tasks'] = {'prepare_raw': 'success', 'sam_settings_ready': 'up_for_reschedule'}
        self.prepared.add(rid)
        runs = self.c.get('/api/run/sam-waiting').json()['runs']
        self.assertEqual(len(runs), 2); self.assertTrue(next(x for x in runs if x['run_id'] == rid)['prepared'])
        r = self.post('/api/run/sam-settings', {'dag_id': DAG, 'run_id': rid, 'sam_prompt': ' towel '})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.saved, [('sam-settings', {'episode': self.af.runs[rid]['conf']['episode_id'], 'prompt': 'towel'})])
        self.assertIn(['sam_settings_ready'], self.af.cleared)          # 바로 다시 확인
        other = list(self.af.runs)[1]                                     # 전처리 안 끝난 실행은 거부
        self.assertEqual(self.post('/api/run/sam-settings', {'dag_id': DAG, 'run_id': other, 'sam_prompt': 'cup'}).status_code, 409)


if __name__ == '__main__':
    unittest.main()
