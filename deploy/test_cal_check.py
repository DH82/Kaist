"""보정값(캘) 점검 판정과 알림 화면 API. 임시 폴더만 씁니다."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'code/platform'))
import cal_check as ui_cal
sys.path.insert(0, str(ROOT / 'worker/app/dags'))
import cal_apply
import importlib.util
spec = importlib.util.spec_from_file_location('cal_worker', ROOT / 'worker/app/dags/cal_check.py')
W = importlib.util.module_from_spec(spec); spec.loader.exec_module(W)
from fastapi.testclient import TestClient


def rot(axis, deg):
    a = np.radians(deg); x = np.asarray(axis, float) / np.linalg.norm(axis)
    K = np.array([[0, -x[2], x[1]], [x[2], 0, -x[0]], [-x[1], x[0], 0]])
    return np.eye(3) + np.sin(a) * K + (1 - np.cos(a)) * K @ K


def rig(scale=1.0, move=None):
    out = {}
    for i, (ax, deg, t) in enumerate([((0, 0, 1), 0, (0, 0, 0)), ((0, 1, 0), 80, (.5, .1, .3)), ((1, 1, 0), 120, (.1, .4, .5)), ((0, 1, 1), 150, (-.4, .2, .6))]):
        M = np.eye(4); M[:3, :3] = rot(ax, deg); M[:3, 3] = np.array(t) * scale; out[f'cam_{i+1}'] = M
    if move:
        out[move][:3, :3] = rot((1, 0, 0), 12) @ out[move][:3, :3]; out[move][:3, 3] += .06
    return out


class JudgeTests(unittest.TestCase):
    def judge(self, w2c, scan, ov=(2.7, 94.0)):
        return W.problems(W.compare_reference(w2c, rig()), scan, ov)

    def test_normal(self):
        self.assertEqual(self.judge(rig(), 1.03), ([], None))

    def test_scale_error_suggests_inverse(self):
        for s, scan in ((.867, 1.19), (.934, 1.11), (1.1, .94)):
            prob, f = self.judge(rig(s), scan)
            self.assertEqual(prob[0]['kind'], 'scale'); self.assertAlmostEqual(f, 1 / s, 4)

    def test_moved_camera_is_not_error_but_scale_still_found(self):
        ref = W.compare_reference(rig(move='cam_2'), rig())
        self.assertEqual(ref['moved_cameras'], ['cam_2']); self.assertEqual(W.problems(ref, 1.03, (2.8, 91)), ([], None))
        prob, f = self.judge(rig(.867, 'cam_2'), 1.19)
        self.assertEqual(prob[0]['basis'], 'reference'); self.assertAlmostEqual(f, 1 / .867, 2)

    def test_rig_really_resized_but_depth_agrees(self):
        self.assertEqual(self.judge(rig(.9), 1.03), ([], None))

    def test_without_reference_uses_depth(self):
        prob, f = W.problems(None, 1.19, (5, 70))
        self.assertEqual(prob[0]['basis'], 'depth'); self.assertAlmostEqual(f, 1.19 / 1.03, 4)

    def test_misaligned_has_no_suggestion(self):
        prob, f = self.judge(rig(), 1.03, (6.0, 60))
        self.assertEqual((prob[0]['kind'], f), ('misaligned', None))


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'cal'
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(Path(self.tmp.name) / 'catalog.sqlite'), KAIST_AIRFLOW_API_URL='', KAIST_CAL_CHECK_DIR=str(self.root))
        env.start(); self.addCleanup(env.stop)
        p = patch.object(ui_cal, 'CACHE_S', 0); p.start(); self.addCleanup(p.stop)
        ui_cal._cache[:] = [0.0, []]; ui_cal._reports.clear()
        self.s = 'a' * 12
        for n in ('ep_20261126_013252', 'ep_20261126_013300'):
            d = self.root / 'reports' / self.s / n; d.mkdir(parents=True)
            (d / 'cal_check.json').write_text(json.dumps({'pc': 'pc2', 'at': 5, 'problems': [{'text': 'x'}]})); (d / 'cal_current.jpg').write_bytes(b'jpg')
        (self.root / 'reports' / 'evil').mkdir()
        self.app = ui_cal_app(self)

    def test_list_file_decision(self):
        c = self.app
        rows = c.get('/api/cal-check').json()['sessions']
        self.assertEqual([(r['session'], r['raws']) for r in rows], [(self.s, ['ep_20261126_013252', 'ep_20261126_013300'])])
        self.assertEqual(c.get(f'/api/cal-check/file/{self.s}/cal_current.jpg').content, b'jpg')
        for bad in (f'/api/cal-check/file/{self.s}/cal_check.json', '/api/cal-check/file/evil/cal_current.jpg', '/api/cal-check/file/reference/reference.jpg'):
            self.assertEqual(c.get(bad).status_code, 404)
        self.assertEqual(c.post('/api/cal-check/decision', json={'session': self.s, 'decision': 'bad'}).status_code, 200)
        self.assertEqual(c.get('/api/cal-check').json()['sessions'][0]['decision']['by'], 'PC1')
        c.post('/api/cal-check/decision', json={'session': self.s, 'decision': 'open'})
        self.assertIsNone(c.get('/api/cal-check').json()['sessions'][0]['decision'])
        self.assertEqual(c.post('/api/cal-check/decision', json={'session': 'b' * 12, 'decision': 'bad'}).status_code, 404)
        self.assertEqual(c.post('/api/cal-check/decision', json={'session': '../x', 'decision': 'bad'}).status_code, 422)


class ApplyTests(unittest.TestCase):
    EXT = json.dumps({'cameras': ['cam_1', 'cam_2'], 'transforms': {'cam_2': {'R': [[1, 0, 0], [0, 1, 0], [0, 0, 1]], 'T': [[.1], [-.2], [.3]]}}}).encode()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); t = Path(self.tmp.name)
        self.root, self.raw = t / 'cal', t / 'raw'
        env = patch.dict(os.environ, KAIST_CAL_CHECK_DIR=str(self.root), KAIST_CAL_RAW_ROOT=str(self.raw), NAS_MOUNT=str(t / 'nas'))
        env.start(); self.addCleanup(env.stop)
        ui_cal._cache[:] = [0.0, []]; ui_cal._reports.clear(); ui_cal._running.clear()
        self.sha = ui_cal.sha(self.EXT); self.s = self.sha[:12]
        for i, n in enumerate(['ep_20261126_000001', 'ep_20261126_000002', 'ep_20261126_000003', 'ep_20261127_000001']):
            (self.raw / n).mkdir(parents=True); (self.raw / n / 'extrinsics.json').write_bytes(self.EXT if i < 3 else b'{"transforms": {}}')
        (t / 'nas/results/pc2/cloth/ep_20261126_000002_1').mkdir(parents=True)
        self.report(); self.user = {'name': 'PC2', 'role': 'operator'}
        case = self
        class Access:
            user = staticmethod(lambda req: case.user)
            audit = staticmethod(lambda req, text: None)
            @staticmethod
            def admin(req):
                if case.user['role'] != 'admin':
                    raise ui_cal.HTTPException(403, 'x')
                return case.user
        from fastapi import FastAPI
        app = FastAPI(); ui_cal.install(app, lambda *a, **k: None, Access); self.c = TestClient(app)

    def report(self, name='ep_20261126_000001', **sug):
        d = self.root / 'reports' / self.s / name; d.mkdir(parents=True, exist_ok=True)
        (d / 'cal_check.json').write_text(json.dumps({'raw': name, 'extrinsics_sha256': self.sha, 'overlap_share': 70, 'problems': [{'text': 'x'}], 'at': 1,
            'suggestion': dict({'factor': 1.156, 'basis': 'reference', 'overlap_mm': 2.7, 'overlap_share': 93}, **sug)}))

    def apply(self):
        return self.c.post('/api/cal-check/apply', json={'session': self.s})

    def wait(self):
        import time
        for _ in range(200):
            r = ui_cal.read(ui_cal.applied_path(self.s))
            if r and r['state'] == 'done' and self.s not in ui_cal._running:
                return r
            time.sleep(.01)
        self.fail('끝나지 않음')

    def ext(self, n):
        return (self.raw / n / 'extrinsics.json').read_bytes()

    def test_operator_applies_whole_session_and_only_it(self):
        t = self.c.get('/api/cal-check/targets/' + self.s).json()
        self.assertEqual((len(t['raws']), t['finished']), (3, ['ep_20261126_000002']))
        self.assertEqual(self.apply().status_code, 200)
        r = self.wait(); self.assertEqual((len(r['items']), r['errors'], r['by']), (3, [], 'PC2'))
        T = json.loads(self.ext('ep_20261126_000003'))['transforms']['cam_2']
        np.testing.assert_allclose(np.ravel(T['T']), np.array([.1, -.2, .3]) * 1.156); self.assertEqual(T['R'], [[1, 0, 0], [0, 1, 0], [0, 0, 1]])
        self.assertEqual(self.ext('ep_20261127_000001'), b'{"transforms": {}}')
        self.assertEqual((self.root / 'raw_backup/ep_20261126_000001/extrinsics.json').read_bytes(), self.EXT)
        self.assertEqual(self.apply().status_code, 409)
        self.assertEqual(self.c.post('/api/cal-check/decision', json={'session': self.s, 'decision': 'open'}).status_code, 409)
        self.assertEqual(self.c.get('/api/cal-check').json()['sessions'][0]['applied']['count'], 3)

    def test_revert_is_admin_only_and_restores_bytes(self):
        self.apply(); self.wait()
        late = self.raw / 'ep_20261126_000009'; late.mkdir(); (late / 'extrinsics.json').write_bytes(self.EXT)
        self.assertTrue(cal_apply.fix_raw(late, self.root)); self.assertFalse(cal_apply.fix_raw(late, self.root))
        self.assertEqual(self.ext('ep_20261126_000009'), self.ext('ep_20261126_000001'))   # Worker와 UI가 같은 바이트
        self.assertEqual(self.c.post('/api/cal-check/revert', json={'session': self.s}).status_code, 403)
        self.user = {'name': 'PC1', 'role': 'admin'}
        self.assertEqual(self.c.post('/api/cal-check/revert', json={'session': self.s}).status_code, 200)
        for n in ('ep_20261126_000001', 'ep_20261126_000003', 'ep_20261126_000009'):
            self.assertEqual(self.ext(n), self.EXT)
        self.assertIsNone(cal_apply.confirmed(self.root, self.sha)); self.assertIsNone(self.c.get('/api/cal-check').json()['sessions'][0]['decision'])
        self.assertEqual(self.apply().status_code, 200); self.assertEqual(len(self.wait()['items']), 3 + 1)

    def test_interrupted_apply_can_resume(self):
        self.apply(); self.wait(); p = ui_cal.applied_path(self.s); r = ui_cal.read(p)
        (self.raw / 'ep_20261126_000002/extrinsics.json').write_bytes(self.EXT)
        ui_cal.write(p, dict(r, state='running', updated=0, items=r['items'][:1])); ui_cal._cache[0] = 0
        self.assertTrue(self.c.get('/api/cal-check').json()['sessions'][0]['applied']['stuck'])
        self.assertTrue(self.apply().json()['resumed']); self.assertEqual(len(self.wait()['items']), 3)

    def test_unsafe_suggestions_are_refused(self):
        for sug in ({'basis': 'depth'}, {'factor': 1.2}, {'overlap_share': 75}, {'overlap_mm': 5.0}):
            self.report('ep_20261126_000002', **sug); self.assertEqual(self.apply().status_code, 409, sug)
        self.assertEqual(self.ext('ep_20261126_000001'), self.EXT); self.assertFalse(ui_cal.applied_path(self.s).exists())

    def test_one_low_scene_in_five_is_allowed(self):
        for i in range(2, 6):
            self.report(f'ep_20261126_00000{i}')
        self.report('ep_20261126_000002', overlap_share=78); self.assertEqual(self.c.get('/api/cal-check/targets/' + self.s).status_code, 200)
        self.report('ep_20261126_000002', overlap_share=69); self.assertEqual(self.apply().status_code, 409)

    def test_ignored_session_is_quiet_and_locked(self):
        ui_cal.write(self.root / 'decisions' / f'{self.s}.json', {'decision': 'ignored', 'by': 'x', 'at': 1})
        self.assertEqual(self.apply().status_code, 409); self.assertEqual(self.ext('ep_20261126_000001'), self.EXT)
        d = {'session': self.s, 'decision': 'open'}
        self.assertEqual(self.c.post('/api/cal-check/decision', json=d).status_code, 403)
        self.user = {'name': 'PC1', 'role': 'admin'}
        self.assertEqual(self.c.post('/api/cal-check/decision', json=d).status_code, 200); self.assertEqual(self.apply().status_code, 200); self.wait()

    def test_stale_marks_old_calibration_results(self):
        self.apply(); self.wait(); w = Path(self.tmp.name) / 'work'; d = w / '01_raw/ep_20261126_000002_1'; d.mkdir(parents=True)
        (d / 'extrinsics.json').write_bytes(self.EXT)
        self.assertTrue(cal_apply.stale(w, 'ep_20261126_000002_1', self.root, 'pc2')); ui_cal._cache[0] = 0
        self.assertEqual(self.c.get('/api/cal-check').json()['sessions'][0]['applied']['stale'], ['ep_20261126_000002_1'])


def ui_cal_app(case):
    from fastapi import FastAPI
    class Access:
        user = staticmethod(lambda req: {'name': 'PC1', 'role': 'operator'})
        audit = staticmethod(lambda req, text: None)
    app = FastAPI(); ui_cal.install(app, lambda *a, **k: None, Access)
    return TestClient(app)


if __name__ == '__main__':
    unittest.main()
