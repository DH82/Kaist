#!/usr/bin/env python3
"""화면에서 사람이 확정한 캘(보정값) 제안을 이 PC의 실행에 적용합니다. 확정 기록: cal_check/applied/<회차>.json (UI가 씀)

- fix_raw: 확정된 회차의 RAW가 아직 옛 값이면(나중에 들어온 RAW) 전처리 복사 전에 NAS RAW를 고칩니다(원본 백업).
- regen  : 전처리는 했지만 3D를 시작하지 않은 실행의 03_prepared/calibrate.pkl · world_reorient_M.npy 를, 고친 RAW로
           전처리했을 때와 같은 파일로 바꿉니다. 확정이 취소(되돌리기)됐으면 원래 파일로 되돌립니다.
           3D를 이미 시작했거나 다른 도구가 바꿔 둔 파일은 건드리지 않습니다.
고치는 값은 이동(T)의 배율뿐이고 회전·나머지 항목은 그대로입니다. 같은 회차 = extrinsics.json 바이트가 같은 RAW.
"""
import hashlib, json, os, shutil, sys, time
from pathlib import Path

FILES = ('calibrate.pkl', 'world_reorient_M.npy')


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else Path(data).read_bytes()).hexdigest()


def corrected(data, factor):
    """extrinsics.json 바이트 → 이동(T)만 factor배 한 바이트. code/platform/cal_check.py와 같아야 합니다(시험으로 확인)."""
    d = json.loads(data)
    for t in d['transforms'].values():
        t['T'] = [[v * factor for v in row] if isinstance(row, list) else row * factor for row in t['T']]
    return json.dumps(d, indent=2).encode()


def confirmed(cal_dir, digest):
    """확정 기록(되돌리는 중이면 None)"""
    try:
        rec = json.loads((Path(cal_dir) / 'applied' / (digest[:12] + '.json')).read_text())
    except FileNotFoundError:
        return None
    return rec if rec.get('sha256') == digest and rec.get('state') in ('running', 'done') else None


def replace_bytes(path, data):
    tmp = Path(path).with_name(f'.{Path(path).name}.{os.getpid()}.cal-tmp')
    tmp.write_bytes(data)
    if Path(path).exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def fix_raw(raw, cal_dir):
    """NAS RAW 폴더 하나. 고쳤으면 True"""
    path = Path(raw) / 'extrinsics.json'
    data = path.read_bytes(); rec = confirmed(cal_dir, sha(data))
    if not rec:
        return False
    backup = Path(cal_dir) / 'raw_backup' / Path(raw).name / 'extrinsics.json'
    backup.parent.mkdir(parents=True, exist_ok=True)
    if not backup.exists():
        replace_bytes(backup, data)
    if sha(backup) != sha(data):
        raise RuntimeError(f'백업이 현재 RAW와 다릅니다: {backup}')
    replace_bytes(path, corrected(data, rec['factor']))
    return True


def build(pp, src, extr, settings):
    import io, pickle
    import numpy as np
    cams = pp.discover_cameras(src); Ks = [pp.load_intrinsic(src, c)[0] for c in cams]
    depths = [pp.depth_frames(src, c) for c in cams]
    to = pp.make_RT if settings['convention'] == 'c2w' else pp.w2c_to_c2w
    c2ws = [to(*extr[c]) for c in cams]
    # Same picks as preprocess_rgbd for both CSV formats (the new CSV ignores sync_tol_ms and uses its own 15ms limit).
    synced = pp.source_mapping(src, cams, float(settings['sync_tol_ms']) / 1000.0, float(settings['fps']))['raw_indices']; o = len(synced) // 2
    scene = np.concatenate([pp.lift_to_world(np.load(depths[i][synced[o][i]]), Ks[i], c2ws[i], zmin=0.1, zmax=3.0) for i in range(len(cams))], 0)
    M, c2ws, _ = pp.reorient_world_frame(c2ws, scene)
    b, m = io.BytesIO(), io.BytesIO(); pickle.dump([c for c in c2ws], b); np.save(m, M)
    return {'calibrate.pkl': b.getvalue(), 'world_reorient_M.npy': m.getvalue()}


def regen(project, ep, preprocess, cal_dir):
    project = Path(project); case = project / '03_prepared' / ep; raw = project / '01_raw' / ep
    bak = project / '99_history/cal_apply' / ep; started = (project / '06_reconstruction' / ep / '_resume').exists()
    data = (raw / 'extrinsics.json').read_bytes(); rec = confirmed(cal_dir, sha(data))
    now = {n: sha(case / n) for n in FILES}
    done = json.loads((bak / 'record.json').read_text()) if (bak / 'record.json').exists() else None
    if not rec:
        if done and done['sha256'] == sha(data) and now == done['new'] and not started:
            for n in FILES:
                replace_bytes(case / n, (bak / n).read_bytes())
            (bak / 'record.json').rename(bak / f'record.reverted-{int(time.time())}.json')
            return '되돌림'
        return ''
    if done and now == done['new'] and done['factor'] == rec['factor']:
        return ''
    if started:
        return '3D를 이미 시작해 바꾸지 않음'
    settings = json.loads((case / 'preparation.json').read_text())['contract']['settings']
    if settings.get('no_reorient'):
        raise RuntimeError('좌표 재정렬을 하지 않은 전처리는 자동으로 바꿀 수 없습니다')
    import importlib.util
    sys.path.insert(0, str(Path(preprocess).parent))
    spec = importlib.util.spec_from_file_location('preprocess_rgbd', preprocess); pp = importlib.util.module_from_spec(spec); spec.loader.exec_module(pp)
    tmp = bak / '_new'; tmp.mkdir(parents=True, exist_ok=True)
    (tmp / 'extrinsics.json').write_bytes(corrected(data, rec['factor']))
    old = build(pp, str(raw), pp.load_extrinsics(str(raw)), settings)
    if {n: sha(b) for n, b in old.items()} != now:
        return '전처리 캘 파일이 이미 다른 값으로 바뀌어 있어 그대로 둠'
    new = build(pp, str(raw), pp.load_extrinsics(str(tmp)), settings); shutil.rmtree(tmp)
    for n in FILES:
        (bak / n).write_bytes(old[n])
    (bak / 'record.json').write_text(json.dumps({'sha256': sha(data), 'factor': rec['factor'], 'by': rec.get('by'), 'at': time.time(), 'old': now,
                                                 'new': {n: sha(b) for n, b in new.items()}}, ensure_ascii=False, indent=1))
    for n in FILES:
        replace_bytes(case / n, new[n])
    if {n: sha(case / n) for n in FILES} != {n: sha(b) for n, b in new.items()}:
        raise RuntimeError('교체한 파일을 확인하지 못했습니다')
    return f'캘 보정 적용(T × {rec["factor"]}, 확정: {rec.get("by")})'


def stale(project, ep, cal_dir, pc):
    """확정된 회차인데 옛 캘값으로 3D까지 만들어진 결과 → cal_check/stale/에 남깁니다(다시 할지는 사람이 결정)."""
    project = Path(project); rec = confirmed(cal_dir, sha(project / '01_raw' / ep / 'extrinsics.json'))
    if not rec or (project / '99_history/cal_apply' / ep / 'record.json').exists() or any((project / '99_history').glob(f'calfix_*/{ep}')):
        return False
    d = Path(cal_dir) / 'stale' / rec['sha256'][:12]; d.mkdir(parents=True, exist_ok=True)
    replace_bytes(d / f'{ep}.json', json.dumps({'episode': ep, 'pc': pc, 'at': time.time()}).encode())
    return True


if __name__ == '__main__':
    out = regen(*sys.argv[1:5])
    print('캘 보정:', out or '해당 없음', flush=True)
