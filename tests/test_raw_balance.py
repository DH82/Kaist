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
        self.assertEqual(list(self.goals([50, 133, 50, 50, 49, 50], 56).values()), [61, 133, 61, 61, 61, 61])

    def test_started_raws_stay_and_cap(self):
        goal = fleet.raw_share({'PC1': (90, 10), 'PC2': (0, 20)}, 10)
        self.assertEqual(goal, {'PC1': 100, 'PC2': 30})
        self.assertEqual(fleet.raw_share({'PC1': (0, 0)}, 500), {'PC1': fleet.QUEUE_MAX})


class BalanceTests(unittest.TestCase):
    until = fleet.BALANCE_UNTIL

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.tmp = Path(tmp.name)
        env = patch.dict(os.environ, KAIST_INTAKE_DB=str(self.tmp / 'pc1.sqlite'), KAIST_AIRFLOW_API_URL='')
        env.start(); self.addCleanup(env.stop)
        for obj, name, value in [(fleet, 'CONTROL', self.tmp / 'control'), (fleet, 'PC_ID', 'pc1'), (fleet, 'BALANCE_UNTIL', float('inf'))]:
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

    def test_assigned_raws_never_move_new_ones_fill_the_lower_pc(self):
        with patch.object(ui, 'call', return_value={'episodes': EPS[:40]}):
            for _ in range(3): self.tick('pc1')
            before = fleet.raw_claims(); self.assertEqual(self.claims(), {'pc1': 40})
            for _ in range(3): self.tick('pc2'); self.tick('pc1')
            self.assertEqual(fleet.raw_claims(), before)   # 늦게 켠 PC가 0개여도 이미 배정된 것은 그대로
        for _ in range(3): self.tick('pc1'); self.tick('pc2')
        now = fleet.raw_claims()
        self.assertEqual({ep: now[ep] for ep in before}, before)
        self.assertEqual(self.claims(), {'pc1': 40, 'pc2': 20})

    def test_continuous_queue_stays(self):
        for _ in range(3): self.tick('pc1')
        with ui.cont_db() as c:
            for i, ep in enumerate(EPS):
                c.execute("INSERT INTO sam_queue(raw_episode,operator,worker_id,sam_prompt,points,created,state) VALUES(?,'PC1',?,'t','{}',?,'waiting')", (ep, ui.DEFAULT_WORKER, i))
        for _ in range(4): self.tick('pc2'); self.tick('pc1')
        self.assertEqual(self.claims(), {'pc1': 60}); self.assertEqual(ui.cont_waiting_eps(), set(EPS))

    def test_stale_status_or_nas_error_keeps_assignments(self):
        for _ in range(3): self.tick('pc1')
        before = fleet.raw_claims(); self.assertEqual(len(before), 60)   # 큐 크기(5)보다 많음
        real = time.time
        with patch.object(fleet.time, 'time', side_effect=lambda: real() + fleet.BALANCE_STALE + 60):
            self.tick('pc1', publish=False)
        self.assertEqual(fleet.raw_claims(), before)
        with patch.object(fleet, 'raw_claims', side_effect=OSError('NAS')): self.tick('pc1', publish=False)
        self.assertEqual(fleet.raw_claims(), before)

    def test_manual_queue_returns_when_balance_ends(self):
        for _ in range(3): self.tick('pc1')
        self.assertEqual(self.claims(), {'pc1': 60})
        fleet.queue_target_set('PC1', 100, 'PC1')
        with patch.object(fleet, 'BALANCE_UNTIL', time.time() - 1):
            team = self.tick('pc1')   # 저장된 100개는 최대 50개로, 시작 전 배정 10개는 풀림
            self.assertIsNone(team['levels']); self.assertEqual(self.claims(), {'pc1': 50})
            self.assertEqual(ui.queue_target_info('PC1')['max'], 50)
            with self.assertRaises(ValueError): fleet.queue_target_set('PC1', 51, 'PC1')
            self.tick('pc2'); self.assertEqual(self.claims(), {'pc1': 50, 'pc2': 5})

    def test_relevel_moves_only_raws_without_points(self):
        for _ in range(3): self.tick('pc1')
        with ui.cont_db() as c:   # 늦은 촬영 20개는 포인트를 찍음(10개 대기, 10개 시작 실패)
            for i, ep in enumerate(EPS[40:]):
                c.execute("INSERT INTO sam_queue(raw_episode,operator,worker_id,sam_prompt,points,created,state) VALUES(?,'PC1',?,'t','{}',?,?)",
                          (ep, ui.DEFAULT_WORKER, i, 'waiting' if i < 10 else 'failed'))
        for _ in range(3): self.tick('pc2'); self.tick('pc1')
        self.assertEqual(self.claims(), {'pc1': 60})
        fleet.relevel_request('test')
        for _ in range(4): self.tick('pc1'); self.tick('pc2')
        self.assertEqual(self.claims(), {'pc1': 30, 'pc2': 30})
        self.assertEqual({ep for ep, pc in fleet.raw_claims().items() if pc == 'pc2'}, set(EPS[10:40]))
        before = fleet.raw_claims()
        real = time.time
        with patch.object(fleet.time, 'time', side_effect=lambda: real() + fleet.RELEVEL_SECONDS + 1): self.assertFalse(fleet.relevel_on())
        for _ in range(3): self.tick('pc2'); self.tick('pc1')
        self.assertEqual(fleet.raw_claims(), before)

    def test_balance_ends_dec_18_9am_kst(self):
        self.assertEqual(self.until, datetime.fromisoformat('2026-12-18T09:00:00+09:00').timestamp())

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
