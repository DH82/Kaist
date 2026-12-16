"""업데이트가 기다리는 사이 GitHub에서 되돌린 파일은 재시작 범위에서 빠집니다."""
import sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
import test_updater as t


class NetChangeTests(t.UpdaterTests):
    def test_reverted_compose_turns_waiting_full_update_into_ui_update(self):
        self.commit('compose.yaml', 'a'); self.request(); self.tick()
        self.calls.clear()
        self.job('running')
        self.commit('compose.yaml', 'b'); self.commit('code/platform/x.py', '1')
        self.request(); self.assertEqual(self.tick()['state'], 'waiting')
        self.calls.clear()
        self.commit('compose.yaml', 'a')
        self.assertEqual(self.tick()['state'], 'done')
        self.assertEqual(self.calls, [('--build-only', '--no-gpu-check', '--services', 'ui'), ('--skip-build', '--services', 'ui')])


for name in [n for n in dir(t.UpdaterTests) if n.startswith('test_')]:
    setattr(NetChangeTests, name, None)   # 물려받은 시험은 deploy/test_updater.py에서 돎

if __name__ == '__main__':
    unittest.main()
