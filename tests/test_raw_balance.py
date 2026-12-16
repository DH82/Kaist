"""PC 간 RAW 자동 균등 + 기간 목표(260개) 집계. 임시 NAS 폴더만 사용."""
import json, os, sys, tempfile, time, unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'code/platform'))
import access, fleet
import platform_app as ui

EPS = [f'ep_20261216_{i:06d}' for i in range(1, 61)]


class ShareTests(unittest.TestCase):
    def goals(self, loads, free, active=0):
        return fleet.raw_share({f'PC{i}': (active, n - active) for i, n in enumerate(loads, 1)}, free)

    def test_new_raw_goes_to_lowest(self):
        self.assertEqual(list(self.goals([58, 59, 59, 59, 59, 59], 0).values()), [58, 59, 59, 59, 59, 59])
        self.assertEqual(list(self.goals([58, 59, 59, 59, 59, 59], 1).values()), [59] * 6)
        self.assertEqual(sorted(self.goals([50, 133, 50, 50, 49, 50], 56).values()), [73] * 6)

    def test_started_raws_stay_and_cap(self):
        goal = fleet.raw_share({'PC1': (90, 10), 'PC2': (0, 20)}, 10)
        self.assertEqual(goal, {'PC1': 90, 'PC2': 40})
        self.assertEqual(fleet.raw_share({'PC1': (0, 0)}, 500), {'PC1': fleet.QUEUE_MAX})


class BalanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.tmp = Path(tmp.name)
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(self.tmp / 'pc1.sqlite'), KAIST_AIRFLOW_API_URL='')
        env.start(); self.addCleanup(env.stop)
        for obj, name, value in [(fleet, 'CONTROL', self.tmp / 'control'), (fleet, 'PC_ID', 'pc1')]:
            p = patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)
        (self.tmp / 'control').mkdir()
        for name in ('PC1', 'PC2'): fleet.queue_target_set(name, 5, name)
        ui._info_cache.clear(); self.addCleanup(ui._info_cache.clear)
        for name, value in [('worker', {}), ('call', {'episodes': EPS}), ('active_dags', [])]:
            p = patch.object(ui, name, return_value=value); p.start(); self.addCleanup(p.stop)

    def tick(self, pc, publish=True, login=True):
        """한 PC의 fleet_tick: 배정 → 상태 게시"""
        ui._info_cache.clear()
        with patch.object(fleet, 'PC_ID', pc), patch.dict(os.environ, KAIST_INTAKE_DB=str(self.tmp / f'{pc}.sqlite')):
            if login: access.login(pc.upper(), 'operator')
            a = ui.raw_assign(ui.DEFAULT_WORKER)
            if publish:
                snap = {'meta': {'raw_active': ui._raw_active[0]}}
                fleet.publish_status(snap)
            return a['team']

    def claims(self):
        c = list(fleet.raw_claims().values()); return {pc: c.count(pc) for pc in sorted(set(c))}

    def test_old_version_pc_keeps_manual_queue(self):
        with patch.object(fleet, 'PC_ID', 'pc2'): fleet.publish_status({'meta': {}})
        self.tick('pc1'); team = self.tick('pc1')
        self.assertIsNone(team['levels']); self.assertEqual(self.claims(), {'pc1': 5})

    def test_levels_converge_and_do_not_churn(self):
        for _ in range(4): self.tick('pc1'); self.tick('pc2')
        self.assertEqual(self.claims(), {'pc1': 30, 'pc2': 30})
        before = fleet.raw_claims()
        for _ in range(3): self.tick('pc1'); self.tick('pc2')
        self.assertEqual(fleet.raw_claims(), before)

    def test_late_pc_gets_unstarted_raws_from_others(self):
        for _ in range(3): self.tick('pc1')
        self.assertEqual(self.claims(), {'pc1': 60})
        for _ in range(4): self.tick('pc2'); self.tick('pc1')
        c = self.claims(); self.assertEqual(sum(c.values()), 60); self.assertLessEqual(abs(c['pc1'] - c['pc2']), 1)
        mine = sorted(ep for ep, pc in fleet.raw_claims().items() if pc == 'pc1')
        self.assertEqual(mine[:20], EPS[:20])   # 먼저 촬영한 것은 원래 작업자에게 남음

    def test_continuous_queue_is_released_but_head_stays(self):
        for _ in range(3): self.tick('pc1')
        with ui.cont_db() as c:
            for i, ep in enumerate(EPS):
                c.execute("INSERT INTO sam_queue(raw_episode,operator,worker_id,sam_prompt,points,created,state) VALUES(?,'PC1',?,'t','{}',?,'waiting')", (ep, ui.DEFAULT_WORKER, i))
        for _ in range(4): self.tick('pc2'); self.tick('pc1')
        c = self.claims(); self.assertLessEqual(abs(c['pc1'] - c['pc2']), 1); self.assertEqual(sum(c.values()), 60)
        left = ui.cont_waiting_eps(); self.assertEqual(left, set(EPS[:len(left)])); self.assertLess(len(left), 32)
        held = {ep for ep, pc in fleet.raw_claims().items() if pc == 'pc1'}
        self.assertLessEqual(left, held)

    def test_logged_out_pc_takes_no_share(self):
        self.tick('pc2', login=False)
        for _ in range(3): self.tick('pc1')
        self.assertEqual(self.claims(), {'pc1': 60})


class GoalTests(unittest.TestCase):
    def test_counts_both_days_once(self):
        at = lambda s: datetime.strptime(s, '%Y-%m-%d %H:%M').timestamp()
        jobs = [('a', '2026-12-15 23:59'), ('b', '2026-12-16 00:00'), ('b', '2026-12-17 09:00'), ('c', '2026-12-17 23:59'), ('d', '2026-12-18 00:00')]
        status = lambda d: ({'stage': 'tracking_approved', 'state': 'success', 'finished': at(d[1])}, {'episode': d[0]})
        with patch.object(ui, 'guard'), patch.object(ui, 'selected_worker', return_value=ui.DEFAULT_WORKER), patch.object(ui, '_job_dirs', return_value=jobs), \
             patch.object(ui, '_job_status', side_effect=status), patch.object(ui, 'stage_estimates', return_value={}), patch.object(ui.time, 'time', return_value=at('2026-12-17 23:59')):
            d = ui.activity(None)
        self.assertEqual((d['goal']['done'], d['goal']['count'], d['ready_today']), (2, 260, 3))
        self.assertIsNone(ui.done_goal_range(at('2026-12-18 00:00'))); self.assertIsNone(ui.done_goal_range(at('2026-12-15 23:59')))


if __name__ == '__main__':
    unittest.main()
