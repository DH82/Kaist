"""MANO 재피팅 처리기: 끝난 단계는 같은 호출에서 바로 다음 단계로 넘어갑니다."""
import os, sys, unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'code/platform'))
import platform_app as ui

KEY = 'a' * 24
PIN = {'episode': 'ep_1', 'run_id': 'r1'}


class RefitSteps(unittest.TestCase):
    def run_handler(self, step, states, reset='success'):
        """states: 단계별 Worker 상태를 차례로 돌려줍니다(마지막 값은 계속 반복)."""
        calls, updates = [], []
        seq = {k: list(v) for k, v in states.items()}

        def worker_action(action, req, worker):
            calls.append((action, req.get('stage')))
            if action == 'reset-status':
                return {'state': reset, 'refit': True}
            q = seq[req['stage']]
            if action == 'start':
                return {'state': 'queued'}
            return {'state': q.pop(0) if len(q) > 1 else q[0]}

        with patch.object(ui, 'refit_pin', return_value=PIN), patch.object(ui, 'refit_request', side_effect=lambda pin, stage: {'stage': stage}), \
                patch.object(ui, 'worker_action', side_effect=worker_action), patch.object(ui, 'call', return_value={'log': 'boom'}), \
                patch.object(ui, 'task_update', side_effect=lambda id, **kw: updates.append(kw)), patch.object(ui.time, 'sleep'):
            err = None
            try:
                ui.fleet_mano_refit({'id': 't', 'step': step}, {'episode': 'ep_1', 'run_key': KEY})
            except RuntimeError as e:
                err = str(e)
        return calls, updates, err

    def test_reset_done_starts_hands_in_the_same_call(self):
        calls, updates, err = self.run_handler('reset', {'hands': ['not_started']})
        self.assertIn(('start', 'hands'), calls)
        self.assertEqual((updates[-1]['state'], updates[-1]['step']), ('running', '0'))
        self.assertIsNone(err)

    def test_reset_still_running_waits(self):
        calls, updates, err = self.run_handler('reset', {}, reset='running')
        self.assertEqual(calls, [('reset-status', None)])
        self.assertEqual(updates, [])

    def test_finished_hands_runs_validate_and_publish_to_the_end(self):
        calls, updates, err = self.run_handler('0', {'hands': ['success'], 'validate': ['not_started', 'running', 'success'], 'publish': ['not_started', 'success']})
        self.assertEqual([c for c in calls if c[0] == 'start'], [('start', 'validate'), ('start', 'publish')])
        self.assertEqual(len(updates), 1)
        self.assertEqual((updates[0]['state'], updates[0]['step']), ('done', '2'))

    def test_running_hands_is_not_waited_for(self):
        calls, updates, err = self.run_handler('0', {'hands': ['running']})
        self.assertEqual(calls, [('status', 'hands')])
        self.assertEqual((updates[0]['state'], updates[0]['step']), ('running', '0'))

    def test_slow_publish_is_left_for_the_next_tick(self):
        with patch.object(ui, 'REFIT_INLINE_WAIT', 0):
            calls, updates, err = self.run_handler('1', {'validate': ['success'], 'publish': ['running']})
        self.assertEqual((updates[0]['state'], updates[0]['step']), ('running', '2'))

    def test_failed_stage_raises_with_the_log(self):
        calls, updates, err = self.run_handler('0', {'hands': ['success'], 'validate': ['failed']})
        self.assertIn('결과 검사 실패', err)
        self.assertIn('boom', err)


if __name__ == '__main__':
    unittest.main()
