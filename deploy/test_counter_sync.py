"""새 촬영 CSV(frame_number · is_copy): 4대 시차 15ms 검사, 시각 검사, 프레임 번호 기준 15fps 선택. 예전 CSV는 그대로."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'pipeline/current/project/00_scripts'
DP = ('pipeline/current/workspace/kaist-full/PhysTwin/data_process', 'pipeline/dependency-source/kaist-full/PhysTwin/data_process')
sys.path.insert(0, str(SCRIPTS))
import sync_mapping as S

P = 1000 / 30
T0 = 1796001364000.0
CAMS = [f'cam_{c}' for c in range(1, 5)]
ALIGNED = {1: 0, 2: 4, 3: 9, 4: 2}


def write(folder, phase=ALIGNED, frames=300, lost=None, fill=False, clock=None, start=None, header=True):
    for c in range(1, 5):
        rows, idx = [], 0
        for n in range(frames):
            gone = n in (lost or {}).get(c, ())
            if gone and not fill:
                continue
            src = n - 1 if gone else n
            t = T0 + phase[c] + src * P + (clock(c, src) if clock else 0)
            num = (start or {}).get(c, 1000 * c) + src
            rows.append(f'{idx},{t:.3f},{(t + 20) / 1000:.6f}' + (f',{num},{int(gone)}' if header else ''))
            idx += 1
        head = 'frame_idx,hw_timestamp_ms,host_time_s' + (',frame_number,is_copy' if header else '')
        (Path(folder) / f'cam_{c}_timestamps.csv').write_text(head + '\n' + '\n'.join(rows) + '\n')


class CounterSyncTests(unittest.TestCase):
    def mapping(self, fps=15, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            write(tmp, **kw)
            return S.source_mapping(tmp, CAMS, fps=fps)

    def test_aligned_take_passes_with_every_frame(self):
        full, half = self.mapping(30), self.mapping(15)
        self.assertEqual(full['policy'], S.COUNTER_POLICY)
        self.assertEqual(full['sync_gate']['status'], 'PASS')
        self.assertAlmostEqual(full['sync_gate']['max_spread_ms'], 9, places=2)
        self.assertGreaterEqual(len(full['frames']), 299)
        self.assertGreaterEqual(len(half['frames']), 149)
        self.assertEqual((half['target_fps'], half['frame_stride'], half['sync_gate']['gaps']), (15.0, 2, []))

    def test_just_under_and_over_the_limit(self):
        self.assertEqual(self.mapping(phase={1: 0, 2: 14.9, 3: 5, 4: 2})['sync_gate']['status'], 'PASS')
        m = self.mapping(phase={1: 0, 2: 15.2, 3: 5, 4: 2})
        self.assertEqual(m['sync_gate']['status'], 'FAIL')
        self.assertGreater(m['sync_gate']['over_limit_sets'], 290)

    def test_spread_is_between_all_cameras_not_only_the_reference(self):
        # 기준에서 -8 / +8ms: 예전 25ms 허용 오차는 통과, 4대 시차 16ms는 실패
        self.assertEqual(self.mapping(phase={1: 8, 2: 0, 3: 16, 4: 8})['sync_gate']['status'], 'FAIL')

    def test_lost_frame_is_a_gap_and_does_not_shift_the_rest(self):
        for fill in (False, True):
            m = self.mapping(lost={3: [100]}, fill=fill)
            g = m['sync_gate']
            self.assertEqual((g['status'], g['missing_sets'], g['over_limit_sets'], g['lost_frames'][2]), ('PASS', 1, 0, 1))
            self.assertEqual(g['copies'], [0, 0, int(fill), 0])
            nums = [f['cameras'][0]['frame_number'] for f in m['frames']]
            self.assertEqual({n % 2 for n in nums}, {nums[0] % 2})
            self.assertFalse(any(v['duplicate_source'] for f in m['frames'] for v in f['cameras']))

    def test_gap_is_recorded_when_the_lost_frames_cover_a_slot(self):
        g = self.mapping(lost={3: [100, 101]})['sync_gate']
        self.assertEqual([x['missing'] for x in g['gaps']], [1])

    def test_copies_are_never_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(tmp, lost={2: [50, 51, 120]}, fill=True)
            m = S.source_mapping(tmp, CAMS, fps=30)
            copies = {i for i, r in S.read_rows(tmp, 'cam_2').items() if r['is_copy'] == '1'}
        self.assertEqual(len(copies), 3)
        self.assertFalse(copies & {r[1] for r in m['raw_indices']})

    def test_stretched_clock_is_refused(self):
        # 11-30 에피소드에서 잰 왜곡: 26.5ms 간격
        with self.assertRaisesRegex(ValueError, 'not uniform'):
            self.mapping(clock=lambda c, n: -(P - 26.5) * min(n, 18) if c == 1 else 0)

    def test_slow_drift_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'drifts'):
            self.mapping(clock=lambda c, n: n * .05 if c == 2 else 0)

    def test_counter_reset_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(tmp)
            f = Path(tmp) / 'cam_4_timestamps.csv'
            f.write_text(f.read_text().replace(',4200,0', ',5,0'))
            with self.assertRaisesRegex(ValueError, 'not increasing'):
                S.source_mapping(tmp, CAMS)

    def test_device_clock_and_mixed_formats_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(tmp)
            f = Path(tmp) / 'cam_1_timestamps.csv'
            old = f.read_text()
            lines = old.splitlines()
            f.write_text('\n'.join([lines[0]] + [','.join([x.split(',')[0], f'{i * P:.3f}'] + x.split(',')[2:]) for i, x in enumerate(lines[1:])]) + '\n')
            with self.assertRaisesRegex(ValueError, 'bad timestamp'):
                S.source_mapping(tmp, CAMS)
            f.write_text('\n'.join(','.join(x.split(',')[:3]) for x in lines) + '\n')
            with self.assertRaisesRegex(ValueError, 'Mixed'):
                S.source_mapping(tmp, CAMS)

    def test_frame_idx_must_follow_the_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            write(tmp)
            f = Path(tmp) / 'cam_1_timestamps.csv'
            f.write_text('\n'.join(l for i, l in enumerate(f.read_text().splitlines()) if i != 10) + '\n')
            with self.assertRaisesRegex(ValueError, 'frame_idx'):
                S.source_mapping(tmp, CAMS)

    def test_old_csv_has_no_gate(self):
        m = self.mapping(header=False)
        self.assertEqual(m['policy'], S.HW_POLICY)
        self.assertNotIn('sync_gate', m)
        self.assertEqual(m['sync_tol_ms'], 25.0)

    def test_sam3_fast_pins_match(self):
        # PINNED가 어긋나면 SAM3가 오류 없이 느린 pipeline.sam3()로 바뀝니다.
        sys.path.insert(0, str(ROOT / 'worker/app/dags'))
        import sam3_fast
        self.assertTrue(sam3_fast.compatible(SCRIPTS, ROOT / DP[0] / '..'))

    def test_three_copies_are_identical(self):
        for q in DP:
            self.assertEqual((SCRIPTS / 'sync_mapping.py').read_bytes(), (ROOT / q / 'sync_mapping.py').read_bytes())
        self.assertEqual(*[(ROOT / q / 'preprocess_rgbd.py').read_bytes() for q in DP])


if __name__ == '__main__':
    unittest.main()
