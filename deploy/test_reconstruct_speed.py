"""3D 복원 계산 최적화: 묶음 계산이 예전 점 단위 반복문과 같은 결과를 내는지, 해시 재사용이 변경을 놓치지 않는지 검사합니다.

numpy·scipy가 필요한 검사는 없는 환경에서 건너뜁니다(GPU Worker의 phystwin-env에서 실행)."""
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'pipeline/current/project/00_scripts'
COPIES = [ROOT / p / 'kaist-full/PhysTwin/data_process' for p in ('pipeline/dependency-source', 'pipeline/current/workspace')]
CHANGED = ('motion_contract.py', 'data_process_track.py', 'data_process_mask.py', 'export_hand_track_data.py', 'align.py',
           'match_pairs.py', 'utils/align_util.py')
try:
    import numpy as np
    from scipy.spatial import cKDTree
except ImportError:
    np = None


def old_motion_filter(forward_valid, points, vis, r=0.01):
    source = forward_valid(vis)
    result = source.copy()
    for t in range(len(points) - 1):
        ids = np.flatnonzero(source[t])
        if not len(ids):
            continue
        xyz = points[t, ids]
        tree, motion = cKDTree(xyz), points[t + 1, ids] - xyz
        for k, j in enumerate(ids):
            nb = np.asarray(tree.query_ball_point(xyz[k], r), dtype=int)
            nb = nb[np.linalg.norm(xyz[nb] - xyz[k], axis=1) < r]
            if len(nb) < 5 or (np.linalg.norm(motion[k] - motion[nb], axis=1) < r / 2).sum() < .5 * len(nb):
                result[t, j] = False
    return result


class ReconstructSpeedTests(unittest.TestCase):
    def test_both_code_copies_match(self):
        for name in CHANGED:
            self.assertEqual((COPIES[0] / name).read_bytes(), (COPIES[1] / name).read_bytes(), name)

    @unittest.skipIf(np is None, 'numpy/scipy 없음')
    def test_motion_filter_matches_point_loop(self):
        sys.path.insert(0, str(COPIES[0]))
        from motion_contract import forward_valid, frozen_motion_filter
        rng = np.random.default_rng(0)
        points = rng.uniform(0, .06, (1, 600, 3)) + rng.normal(0, .002, (5, 600, 3)).cumsum(0)
        points[:, 1] = points[:, 0]  # 같은 좌표의 점
        vis = rng.random((5, 600)) > .2
        vis[2] = False  # 보이는 점이 없는 프레임
        new = frozen_motion_filter(points, vis)
        self.assertTrue(new.any() and (forward_valid(vis) & ~new).any())  # 남은 점과 걸러진 점이 모두 있어야 의미 있음
        np.testing.assert_array_equal(new, old_motion_filter(forward_valid, points, vis))

    @unittest.skipIf(sys.version_info < (3, 11), 'hashlib.file_digest는 Python 3.11부터')
    def test_hash_reuse_detects_changes(self):
        sys.path.insert(0, str(SCRIPTS))
        import resume_steps
        try:
            recon = importlib.import_module('10_reconstruct')
        except ModuleNotFoundError as ex:
            self.skipTest(f'{ex.name} 없음')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'pcd').mkdir()
            for i in range(5):
                (root / f'pcd/{i}.npz').write_bytes(bytes([i]) * 100)
            first = recon.snapshot([root / 'pcd'], root)
            self.assertEqual(list(first.items()), list(resume_steps.snapshot([root / 'pcd'], root).items()))
            target = root / 'pcd/3.npz'
            stat = target.stat()
            target.write_bytes(b'x' * 100)  # 같은 크기로 바꾸고 수정시각도 되돌림
            os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            changed = recon.snapshot([root / 'pcd'], root)
            self.assertNotEqual(first, changed)
            self.assertEqual(changed, resume_steps.snapshot([root / 'pcd'], root))
            with self.assertRaises(ValueError):
                recon.snapshot([root / 'missing'], root)


if __name__ == '__main__':
    unittest.main()
