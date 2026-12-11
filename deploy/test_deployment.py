"""Regression tests for GPU-less builds and service readiness gates."""
import ast
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('scan_patch', ROOT / 'gpu/env/patch_selective_scan.py')
scan_patch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan_patch)
sys.path.insert(0, str(ROOT / 'repro'))
from weights import ASSETS, resolve_weights


class WeightPathsTests(unittest.TestCase):
    def test_independent_locations_and_shared_faces(self):
        with tempfile.TemporaryDirectory() as folder:
            overrides = []
            for key, _, relative, _ in ASSETS:
                if key == 'mano-faces-mono':
                    continue
                path = Path(folder) / key
                if relative.endswith(('.pkl', '.npz')):
                    path.touch()
                else:
                    path.mkdir()
                overrides.append(f'{key}={path}')
            result = resolve_weights(None, {}, overrides)
            self.assertEqual(len(result), 11)
            self.assertEqual(result['WEIGHT_MANO_FACES'], result['WEIGHT_MANO_FACES_MONO'])
            self.assertEqual(resolve_weights(None, result), result)

    def test_added_weight_is_fetched_from_nas_once(self):
        import hashlib
        import weights
        with tempfile.TemporaryDirectory() as folder:
            nas, root = Path(folder) / 'nas', Path(folder) / 'weights'
            src = nas / 'Weight/handquery/checkpoints'
            src.mkdir(parents=True); root.mkdir()
            (src / 'handquery_vitb.pt').write_bytes(b'checkpoint')
            good = {'handquery': {'handquery_vitb.pt': (10, hashlib.sha256(b'checkpoint').hexdigest())}}
            with patch.object(weights, 'NAS_FETCH', {'handquery': {'handquery_vitb.pt': (10, '0' * 64)}}):
                with self.assertRaises(ValueError):
                    weights.fetch_missing(root, {}, nas, Path(folder) / 'state', log=lambda *_: None)
            self.assertEqual(list((root / 'handquery/checkpoints').iterdir()), [])
            with patch.object(weights, 'NAS_FETCH', good):
                self.assertEqual(weights.fetch_missing(root, {}, nas, Path(folder) / 'state', log=lambda *_: None), {})
                self.assertEqual((root / 'handquery/checkpoints/handquery_vitb.pt').read_bytes(), b'checkpoint')
                (src / 'handquery_vitb.pt').unlink()   # 이미 있으면 NAS를 다시 보지 않음
                self.assertEqual(weights.fetch_missing(root, {}, nas, Path(folder) / 'state', log=lambda *_: None), {})
                # weight 폴더 없이 경로를 따로 지정하는 PC: 상태 폴더에 받고 변수를 돌려줌
                (src / 'handquery_vitb.pt').write_bytes(b'checkpoint')
                added = weights.fetch_missing(None, {}, nas, Path(folder) / 'state', log=lambda *_: None)
                self.assertEqual(added, {'WEIGHT_HANDQUERY': str((Path(folder) / 'state/handquery/checkpoints').resolve())})

    def test_missing_assets_and_unknown_names_fail(self):
        with self.assertRaises(ValueError):
            resolve_weights(None, {})
        with self.assertRaises(ValueError):
            resolve_weights(None, {}, ['unknown=/tmp'])


class ScanBuildTests(unittest.TestCase):
    def test_build_without_gpu_and_multiple_architectures(self):
        source = ROOT / 'pipeline/dependency-source/kaist-full/PhysTwin/Mono/data_process/Hamba/VMamba/kernels/selective_scan/setup.py'
        original = source.read_bytes()
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / 'setup.py'
            copy.write_bytes(original)
            scan_patch.patch(copy)
            patched = copy.read_text()
            tree = ast.parse(patched)
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'get_compute_capability')
            # No torch binding: any GPU access would fail this test.
            scope = {'os': os}
            exec(compile(ast.Module(body=[fn], type_ignores=[]), str(copy), 'exec'), scope)
            for archs, minimum in [('8.9', 89), ('8.9;12.0+PTX', 89), ('12.0', 120)]:
                with patch.dict(os.environ, TORCH_CUDA_ARCH_LIST=archs):
                    self.assertEqual(scope['get_compute_capability'](), minimum)
            self.assertNotIn('-arch=sm_', patched)
            scan_patch.patch(copy)
            self.assertEqual(copy.read_text(), patched)
        self.assertEqual(source.read_bytes(), original)

    def test_unexpected_source_fails_instead_of_silent_patch(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'setup.py'
            source.write_text('def get_compute_capability():\n    return 89\n')
            with self.assertRaises(ValueError):
                scan_patch.patch(source)


if __name__ == '__main__':
    unittest.main()
