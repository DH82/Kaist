"""양손 손 포인트(작업자가 오른손·왼손을 나눠 찍음): Worker·UI 입력 검사, 손 구성 판정, 오른손 한 손 설정 유지. GPU 불필요."""
import importlib.util, json, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for folder in ('code/platform', 'code/dags', 'worker/app/dags', 'worker/app/worker'):
    sys.path.insert(0, str(ROOT / folder))
import kaist_runtime as rt

SCRIPTS = ROOT / 'pipeline/current/project/00_scripts'
R, L = [[0.3, 0.4, 1]], [[0.7, 0.4, 1], [0.9, 0.9, 0]]
LEGACY = {str(c): [[0.3, 0.4, 1], [0.7, 0.4, 1]] for c in range(4)}
BOTH = {str(c): {'right': R, 'left': L} for c in range(4)}


class RuntimeHandPointTests(unittest.TestCase):
    def test_legacy_list_is_unchanged(self):
        self.assertEqual(rt.parse_hand_points(LEGACY), rt.parse_object_points(LEGACY))
        self.assertEqual(rt.hand_sides_of(rt.parse_hand_points(LEGACY)), ['right'])

    def test_two_hands_and_left_only(self):
        both = rt.parse_hand_points(json.dumps(BOTH))
        self.assertEqual(both['2'], {'right': [[0.3, 0.4, 1]], 'left': [[0.7, 0.4, 1], [0.9, 0.9, 0]]})
        self.assertEqual(rt.hand_sides_of(both), ['right', 'left'])
        left = rt.parse_hand_points({c: {'left': L} for c in '0123'})
        self.assertEqual(rt.hand_sides_of(left), ['left'])

    def test_rejects_bad_layouts(self):
        bad = [
            {**BOTH, '3': {'right': R}},                         # 카메라마다 손 구성이 다름
            {**BOTH, '3': R},                                     # 형식이 섞임
            {c: {'right': R, 'up': R} for c in '0123'},           # 모르는 손
            {c: {'right': [[0.3, 0.4, 0]]} for c in '0123'},      # 포함 포인트 없음
            {c: {} for c in '0123'},
            {k: v for k, v in BOTH.items() if k != '3'},          # 카메라 부족
        ]
        for value in bad:
            with self.assertRaises(ValueError, msg=json.dumps(value)[:80]):
                rt.parse_hand_points(value)

    def test_tracked_sides_from_sam_records(self):
        tmp = Path(tempfile.mkdtemp())
        ep = 'ep_20261211_000001_1'
        root = tmp / '04_masks/pending' / ep
        for c in range(4):
            (root / 'hand_track' / str(c)).mkdir(parents=True)
        sides = lambda: rt.tracked_hand_sides(tmp, SCRIPTS, ep)
        self.assertEqual(sides(), ['right'])                      # 기록 없음 = 지금까지처럼 오른손
        for c in range(4):
            (root / 'hand_track' / str(c) / 'record.json').write_text(json.dumps({'note': 'one hand'}))
        self.assertEqual(sides(), ['right'])
        for c in range(4):
            (root / 'hand_track' / str(c) / 'record.json').write_text(json.dumps({'hand_sides': ['right', 'left']}))
        self.assertEqual(sides(), ['right', 'left'])
        (root / 'hand_track/3/record.json').write_text(json.dumps({'hand_sides': ['left']}))
        with self.assertRaisesRegex(ValueError, '카메라마다 손 추적 구성이 다릅니다'):
            sides()

    def test_execute_accepts_two_hand_points_and_still_checks_object_mode(self):
        with self.assertRaisesRegex(ValueError, 'hand points need object mode'):
            rt.execute('sam3', 'ep_20261118_000001', 'r', '/nonexistent', object_mode='text', hand_points=BOTH)
        with self.assertRaisesRegex(ValueError, '왼손'):
            rt.execute('sam3', 'ep_20261118_000001', 'r', '/nonexistent', object_mode='point_track',
                       object_points={c: R for c in '0123'}, hand_points={c: {'left': [[2, 0.4, 1]]} for c in '0123'})

    def test_equivalent_seed_tracker_change_is_repinned(self):
        """기준 프레임을 쓴 실행: 결과 동일 표에 있는 sam_seed_frame.py 변경만 고정 해시를 갱신하고, 그 밖은 그대로 둡니다."""
        pinned = Path(tempfile.mkdtemp()) / 'identity.json'
        old = {'code': {'a.py': '1'}, 'sam_request': {'prompt': 'towel', 'seed_raw': [5, 5, 5, 5], 'seed_tracker_sha256': 'old'}}
        new = {'code': {'a.py': '1'}, 'sam_request': {**old['sam_request'], 'seed_tracker_sha256': 'new'}}
        pinned.write_text(json.dumps(old))
        rt.repin_equivalent(pinned, new)
        self.assertEqual(json.loads(pinned.read_text()), old)                      # 표에 없으면 그대로(실행 멈춤)
        with patch.dict(rt.EQUIVALENT_CODE, {'sam_seed_frame.py': {'old': 'new'}}):
            rt.repin_equivalent(pinned, new)
        self.assertEqual(json.loads(pinned.read_text()), new)
        self.assertTrue(list(pinned.parent.glob('identity.json.bak-*')))


@unittest.skipUnless(importlib.util.find_spec('fastapi'), 'fastapi 없음(UI 이미지에서 실행)')
class UiHandPointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(Path(tmp.name) / 'catalog.sqlite'), KAIST_AIRFLOW_API_URL='')
        env.start(); self.addCleanup(env.stop)
        import platform_app as ui
        self.ui = ui

    def launch(self, hands):
        return self.ui.Launch(mode='pipeline', sam_object_mode='point_track', sam_hand_mode='point_track', sam_hand_points=hands)

    def test_ui_matches_worker(self):
        from fastapi import HTTPException
        self.assertEqual(self.ui.hand_points(self.launch(LEGACY)), rt.parse_hand_points(LEGACY))
        self.assertEqual(self.ui.hand_points(self.launch(BOTH)), rt.parse_hand_points(BOTH))
        left = {c: {'left': L} for c in '0123'}
        self.assertEqual(self.ui.hand_points(self.launch(left)), rt.parse_hand_points(left))
        for value in ({**BOTH, '3': {'right': R}}, {c: {'right': R, 'up': R} for c in '0123'}, {c: {'left': [[0.5, 0.5, 0]]} for c in '0123'}):
            with self.assertRaises(HTTPException):
                self.ui.hand_points(self.launch(value))


@unittest.skipUnless(importlib.util.find_spec('PIL'), 'PIL 없음(GPU 이미지 python3에서 실행)')
class HandStageSettingsTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SCRIPTS))
        spec = importlib.util.spec_from_file_location('fit_hands', SCRIPTS / '18_fit_hands.py')
        self.fh = importlib.util.module_from_spec(spec); spec.loader.exec_module(self.fh)

    def test_right_hand_settings_are_unchanged(self):
        right = self.fh.hq_settings('operator argument')
        self.assertEqual(right, self.fh.hq_settings('operator argument', 'right'))
        self.assertEqual(right['side'], 'right')
        self.assertFalse({'sides', 'hand_split', 'left_hand', 'shape_per_hand'} & set(right))

    def test_two_hand_settings(self):
        both = self.fh.hq_settings('operator argument', 'both')
        self.assertEqual((both['side'], both['sides']), ('both', ['right', 'left']))
        self.assertEqual(self.fh.hq_settings('x', 'left')['sides'], ['left'])


if __name__ == '__main__':
    unittest.main()
