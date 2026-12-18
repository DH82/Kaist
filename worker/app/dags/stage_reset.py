"""단계 초기화(재실행): 끝난 실행의 한 단계부터 결과를 보관하고 처음 상태로 되돌립니다.

UI '단계 초기화'가 Worker runner.py reset 으로 호출합니다. 원본 단계 스크립트는 기존 결과를 이어서(재개) 쓰므로,
단계 작업 상태만 되돌리면 같은 결과가 재사용됩니다. 그래서 선택한 단계와 그 뒤 단계의 에피소드 폴더를
99_history/reset/<ep>/<시각>/ 아래로 옮겨(삭제하지 않음) 새로 계산하게 합니다.

- 최종 저장 후 로컬 작업 폴더가 지워진 실행은 NAS work/<이 PC>에서 먼저 되돌려 받습니다.
- 실행 시작 후 파이프라인 코드가 바뀌었으면, 처음(RAW 준비)부터 초기화할 때 새 코드로 다시 고정합니다.
  3D 복원(prepare_reconstruction)부터는 코드만 바뀐 경우에 한해 새 코드로 다시 고정합니다(검수·승인한 마스크·추적은 그대로).
  그 밖의 중간 단계·설정 변경은 앞 단계 결과가 예전 코드·설정으로 만들어졌으므로 거부합니다(새 실행으로 시작).
- NAS에 저장된 최종 결과는 NAS work/<이 PC>/99_history/reset_results/<ep>/<시각>/ 로 옮깁니다.
  다시 저장(publish)할 때 '기존 NAS 결과와 다름'으로 실패하지 않게 하고, 이전 결과도 남깁니다.
"""
import datetime
import hashlib
import json
import shutil
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import kaist_runtime as rt  # noqa: E402  (digest/read와 SAM 추적 파일 경로를 실행 고정과 같게 씁니다)
import sync_work  # noqa: E402

# 초기화 시작점. 검수 확인 단계(mask_approved·tracking_approved)는 결과를 만들지 않으므로 시작점이 아닙니다.
STARTS = ('prepare_raw', 'sam3', 'preflight', 'prepare_reconstruction', 'hands', 'validate', 'publish')
# 시작점별로 보관할 에피소드 폴더(뒤 단계 폴더도 함께 보관합니다).
OUTPUTS = {
    'prepare_raw': ['01_raw', '02_qc', '03_prepared'],
    'sam3': ['04_masks/pending', '04_masks/approved', '04_masks'],
    'preflight': ['05_tracking/pending', '05_tracking/approved', '05_tracking'],
    'prepare_reconstruction': ['06_reconstruction'],
}


def stamp():
    return datetime.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]


def receipt_dir(cfg, episode, run_id):
    return Path(cfg['project_dir']).resolve() / '_airflow' / episode / hashlib.sha256(run_id.encode()).hexdigest()[:24]


def code_drift(cfg, pin):
    """실행 고정(identity.json) 중 코드·설정 해시가 지금과 다른 항목 → ({항목: 새 값}, [표시 이름])."""
    scripts = Path(cfg['scripts_dir']).resolve()
    expected = Path(cfg['pipeline_root']).resolve()
    code = {str(p): rt.digest(p) for base in [scripts, expected / 'kaist-full/PhysTwin/Mono/data_process']
            for p in sorted(base.rglob('*.py')) if '__pycache__' not in p.parts}
    new, names = {}, []
    # 결과 동일로 확인한 코드 변경(kaist_runtime.EQUIVALENT_CODE)은 차이로 치지 않습니다(실행할 때 자동으로 새 해시로 갱신).
    pin = dict(pin, code=rt.upgrade_equivalent_code(pin.get('code'), code)[0])
    if code != pin.get('code'):
        new['code'] = code
        names += sorted(Path(k).name for k in set(code) | set(pin.get('code') or {})
                        if code.get(k) != (pin.get('code') or {}).get(k))
    runtime = rt.read(scripts / 'runtime.local.json')
    if runtime != pin.get('runtime'):
        new['runtime'] = runtime; names.append('runtime.local.json')
    env = rt.digest(expected / 'kaist-full/config.env')
    if env != pin.get('config_env_sha256'):
        new['config_env_sha256'] = env; names.append('config.env')
    sam = dict(pin.get('sam_request') or {})
    for key, path in (('object_tracker_sha256', rt.OBJECT_TRACKER), ('object_point_tracker_sha256', rt.OBJECT_POINT_TRACKER),
                      ('hand_point_tracker_sha256', rt.HAND_POINT_TRACKER)):
        if key in sam and sam[key] != rt.digest(path):
            sam[key] = rt.digest(path); new['sam_request'] = sam; names.append(path.name)
    # 기준 프레임 추적기도 sam_request에 고정됩니다. 결과 동일 변경은 실행할 때 자동으로 갱신되므로(repin_equivalent) 차이로 치지 않습니다.
    seed, seed_now = sam.get('seed_tracker_sha256'), rt.digest(rt.SEED_TRACKER)
    if seed and seed != seed_now and not rt.equivalent_code(rt.SEED_TRACKER, seed, seed_now):
        sam['seed_tracker_sha256'] = seed_now; new['sam_request'] = sam; names.append(rt.SEED_TRACKER.name)
    return new, names


# 3D 복원부터 다시: 코드(.py·SAM 추적 파일)만 바뀐 경우 새 코드로 다시 고정합니다. 앞 단계 결과(마스크·추적)는 사람이
# 검수·승인한 입력이고, 검수 경계(tracking_approved)에서도 코드만 바뀐 실행은 새 코드로 이어가므로(kaist_runtime.
# resume_review_identity) 같은 기준입니다. 설정(runtime.local.json·config.env)이 바뀌었으면 처음부터 해야 합니다.
CODE_ONLY = {'code', 'sam_request'}


def repin_allowed(start, new):
    return start == 'prepare_raw' or (start == 'prepare_reconstruction' and set(new) <= CODE_ONLY)


def refit_pin(cfg, pin):
    """MANO만 다시(재피팅, 2026-12-18): 3D 복원 결과는 그대로 두고, 실행 고정을 지금 코드·설정·이 PC 구성으로 바꿉니다.
    손 피팅 방식이 바뀌기 전(HandQuery 전환 전) 코드로 끝난 실행의 손 결과만 새 방식으로 다시 만들 때 씁니다.
    PC를 교체하기 전 실행(고정 기록의 config가 예전 PC 것)도 이 PC의 실행으로 이어받습니다.
    실행 요청(episode·run_id·분할 대상·포인트 등)은 그대로 둡니다. 반환: ({항목: 새 값}, [표시 이름])."""
    scripts = Path(cfg['scripts_dir']).resolve()
    expected = Path(cfg['pipeline_root']).resolve()
    new = {'code': {str(p): rt.digest(p) for base in [scripts, expected / 'kaist-full/PhysTwin/Mono/data_process']
                    for p in sorted(base.rglob('*.py')) if '__pycache__' not in p.parts},
           'runtime': rt.read(scripts / 'runtime.local.json'),
           'config_env_sha256': rt.digest(expected / 'kaist-full/config.env'),
           'config': cfg}
    sam = dict(pin.get('sam_request') or {})
    for key, path in (('object_tracker_sha256', rt.OBJECT_TRACKER), ('object_point_tracker_sha256', rt.OBJECT_POINT_TRACKER),
                      ('hand_point_tracker_sha256', rt.HAND_POINT_TRACKER), ('seed_tracker_sha256', rt.SEED_TRACKER)):
        if key in sam:
            sam[key] = rt.digest(path)
    new['sam_request'] = sam
    new = {k: v for k, v in new.items() if pin.get(k) != v}
    names = {'code': '파이프라인 코드', 'runtime': 'runtime.local.json', 'config_env_sha256': 'config.env',
             'config': 'Worker 설정(PC)', 'sam_request': 'SAM 추적 파일'}
    return new, [names[k] for k in new]


RECON_INPUT_KEYS = ('approval', 'tracking', 'depth_calibration')


def refit_recon_contract(cfg, episode, when, log=print):
    """MANO 재피팅: 3D 복원 결과 계약(06_reconstruction/<ep>/_resume/contract.json)의 코드·설정 항목만 지금 값으로 바꿉니다.
    손 피팅(18_fit_hands)은 시작할 때 3D 계약이 지금 코드와 같은지 확인하므로(10_reconstruct.verify_outputs), 그대로 두면
    '3D 입력/코드/설정 계약 변경'으로 멈춥니다. 입력 항목(추적 승인·깊이·캘리브레이션)은 그대로 두어 계속 검사됩니다.
    바꾸기 전 계약은 contract.json.refit-<시각>으로 남깁니다. 반환: 바뀐 항목 이름."""
    import importlib
    import tempfile
    cp = Path(cfg['project_dir']).resolve() / '06_reconstruction' / episode / '_resume' / 'contract.json'
    if not cp.is_file():
        raise RuntimeError('3D 복원 결과 계약이 없습니다(3D 복원이 끝난 실행이 아님): ' + str(cp))
    saved = rt.read(cp)
    recon = importlib.import_module('10_reconstruct')
    _, cwd, _ = recon.pipeline.runtime()
    with tempfile.TemporaryDirectory(prefix='refit-contract-') as empty:
        # 코드·설정 항목만 필요하므로 입력 자리는 빈 것으로 채웁니다(입력 항목은 아래에서 저장된 값을 그대로 둠).
        (Path(empty) / 'depth').mkdir()
        for name in ('calibrate.pkl', 'source_frames.json'):
            (Path(empty) / name).touch()
        now = recon.current_contract({'id': None, 'basis': None}, Path(empty), cwd)
    new = dict(saved, **{k: v for k, v in now.items() if k not in RECON_INPUT_KEYS})
    changed = sorted(k for k in new if saved.get(k) != new[k])
    if changed:
        shutil.copy2(cp, cp.with_name(f'contract.json.refit-{when}'))
        pending = cp.with_name(f'.contract.json.{uuid.uuid4().hex}.tmp')
        pending.write_text(json.dumps(new, indent=2))
        pending.replace(cp)
        log('MANO 재피팅: 3D 결과 계약의 코드·설정 항목을 지금 값으로 갱신 (' + ', '.join(changed) + ')')
    return changed


def refit_without_pcd(cfg, episode, log=print):
    """MANO 재피팅: 3D 점군(pcd) 없이 되돌려 받은 사본이면, 이 로컬 사본의 점군 검증 기록(_resume/12.json)을 비웁니다.
    손 피팅은 점군을 쓰지 않지만 시작할 때 3D 결과 전체를 해시로 확인하므로(10_reconstruct.verify_outputs), 점군이 없으면 멈춥니다.
    비운 기록은 이 로컬 사본에만 있고 NAS로 올라가지 않습니다(sync_work.PARTIAL_EXCLUDE). NAS의 점군과 원래 기록은 그대로입니다.
    반환: 점군 없이 진행하는지."""
    case = Path(cfg['project_dir']).resolve() / '06_reconstruction' / episode
    if not (case / sync_work.PARTIAL_MARK).is_file():
        return False
    receipt = case / sync_work.PCD_RECEIPT
    data = rt.read(receipt)
    files = data.get('files') or {}
    if any(not k.startswith('pcd/') for k in files):
        raise RuntimeError('점군 검증 기록에 점군이 아닌 파일이 있습니다: ' + str(receipt))
    if files:
        pending = receipt.with_name(f'.12.json.{uuid.uuid4().hex}.tmp')
        pending.write_text(json.dumps(dict(data, files={}), indent=2))
        pending.replace(receipt)
        log(f'MANO 재피팅: 3D 점군 {len(files)}개는 NAS에 둔 채 진행합니다(손 피팅에 쓰지 않음)')
    return True


def drift_report(cfg, episode, run_id):
    """MANO 일괄 실행의 '업데이트 전 3D 복원 다시' 판단: 이 실행의 고정 기록이 지금 코드와 다른지(읽기만 합니다)."""
    receipt = receipt_dir(cfg, episode, run_id)
    pinned = receipt / 'identity.json'
    if not pinned.is_file():
        return {'pinned': False, 'changed': [], 'code_only': False, 'transfer': False}
    new, changed = code_drift(cfg, rt.read(pinned))
    return {'pinned': True, 'changed': changed, 'code_only': repin_allowed('prepare_reconstruction', new),
            'transfer': (receipt / 'transfer.json').exists()}


def move_aside(src, dst, log):
    """에피소드 폴더를 보관 위치로 옮깁니다. 파이프라인 stage_refs.move를 써서 바깥을 가리키는 링크를 유지합니다."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    from stage_refs import move
    move(src, dst)
    log(f'보관: {src} → {dst}')


def reset_outputs(cfg, episode, run_id, start, log=print, refit=False):
    """start 단계부터의 결과를 보관합니다. 반환: 기록 dict. 실패 시 예외(아무것도 옮기기 전 확인 실패면 변경 없음).
    refit=True(MANO 재피팅): MANO 피팅(hands)부터만 되며, 코드·설정이 바뀌었어도 3D 결과를 그대로 두고 다시 고정합니다(refit_pin)."""
    if start not in STARTS:
        raise ValueError('초기화할 수 없는 단계입니다: ' + str(start))
    if refit and start != 'hands':
        raise ValueError('MANO 재피팅은 MANO 피팅(hands)부터만 할 수 있습니다.')
    project = Path(cfg['project_dir']).resolve()
    sys.path.insert(0, str(Path(cfg['scripts_dir']).resolve()))

    restored = sync_work.restore_local(cfg, episode, log, skip_pcd=refit)
    if not refit:
        sync_work.complete_partial(cfg, episode, log)   # 재피팅용 사본(점군 없음)이 남아 있으면 온전히 채운 뒤 진행
    receipt = receipt_dir(cfg, episode, run_id)
    pinned = receipt / 'identity.json'
    if not pinned.is_file():
        raise RuntimeError('이 PC에 이 실행의 기록(identity.json)이 없습니다. 다른 PC에서 실행했거나 새 실행이 필요합니다.')
    pin = rt.read(pinned)
    if pin.get('run_id') != run_id or pin.get('episode') != episode:
        raise RuntimeError('실행 기록이 요청과 다릅니다: ' + str(pinned))
    new, changed = refit_pin(cfg, pin) if refit else code_drift(cfg, pin)
    if changed and not refit and not repin_allowed(start, new):
        raise RuntimeError('이 실행을 시작한 뒤 파이프라인 코드·설정이 바뀌었습니다(' + ', '.join(changed[:8]) +
                           (' 외' if len(changed) > 8 else '') + '). 앞 단계 결과가 예전 코드로 만들어져 중간부터 다시 할 수 없습니다. '
                           '처음(RAW 준비)부터 초기화하거나 새 실행으로 시작하세요.')

    when = stamp()
    archive = project / '99_history/reset' / episode / when
    moved = []
    # 뒤 단계부터 옮깁니다(앞 단계를 가리키는 링크는 옮길 때 다시 맞춰집니다).
    for stage in reversed(STARTS[STARTS.index(start):]):
        for rel in OUTPUTS.get(stage, []):
            src = project / rel / episode
            if src.exists() or src.is_symlink():
                move_aside(src, archive / rel / episode, log); moved.append(f'{rel}/{episode}')
    hands = project / '06_reconstruction' / episode / 'hands'
    if start == 'hands' and (hands.exists() or hands.is_symlink()):
        move_aside(hands, archive / 'hands' / episode, log); moved.append(f'06_reconstruction/{episode}/hands')
    manifest = project / '99_history/manifests' / f'{episode}.json'
    if start == 'prepare_raw' and manifest.is_file():
        (archive / 'manifests').mkdir(parents=True, exist_ok=True)
        shutil.move(str(manifest), str(archive / 'manifests' / manifest.name)); moved.append(str(manifest.relative_to(project)))

    # 최종 저장 결과: 어느 단계부터 초기화하든 다시 저장하므로 이전 결과를 옮겨 둡니다.
    published = receipt / 'published.json'
    result = None
    if published.is_file():
        rec = rt.read(published)
        dest = Path(rec.get('destination') or '')
        if rec.get('storage') == 'nas':
            target = sync_work.work_root(cfg) / '99_history/reset_results' / episode / when / dest.name
        else:
            target = archive / 'local_results' / dest.name
        if dest.name and dest.is_dir():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dest), str(target))
            log(f'이전 최종 결과 보관: {dest} → {target}')
            try:
                dest.parent.rmdir()  # 결과 폴더(<ep>)가 비면 지웁니다.
            except OSError:
                pass
            result = {'from': str(dest), 'to': str(target)}
        published.rename(receipt / f'published.json.reset-{when}')

    recon_changed = refit_recon_contract(cfg, episode, when, log) if refit else []
    pcd_on_nas = refit_without_pcd(cfg, episode, log) if refit else False
    if changed:
        shutil.copy2(pinned, receipt / f'identity.json.reset-{when}')
        pin.update(new)
        pinned.write_text(json.dumps(pin, indent=2))
        log(('MANO 재피팅(3D 결과 그대로)' if refit else '처음부터' if start == 'prepare_raw' else '3D 복원부터') + ' 다시 실행: 바뀐 코드로 실행 기록을 다시 고정했습니다 ('
            + ', '.join(changed[:8]) + (' 외' if len(changed) > 8 else '') + ')')

    record = {'episode': episode, 'run_id': run_id, 'start': start, 'at': when, 'archive': str(archive),
              'moved': moved, 'restored_from_nas': restored, 'published_result': result, 'repinned': changed, 'refit': bool(refit),
              'recon_contract': recon_changed, 'pcd_on_nas': pcd_on_nas}
    archive.mkdir(parents=True, exist_ok=True)
    (archive / 'reset.json').write_text(json.dumps(record, ensure_ascii=False, indent=2))
    log(f'초기화 완료: {episode} · {start}부터 · 보관 {len(moved)}개 → {archive}')
    return record
