"""Worker-side adapter. No torch/Airflow imports; invoke existing revising CLIs."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def module(path):
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location('kaist_adapter_' + path.stem, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def inventory(root):
    return {str(p.relative_to(root)): {'size': p.stat().st_size, 'sha256': digest(p)}
            for p in sorted(root.rglob('*')) if p.is_file() and p.name != 'manifest.json'}


def publish(source, destination, required, provenance):
    """Copy selected artifacts, verify every byte, then rename within the NAS mount."""
    source, destination = Path(source), Path(destination)
    for name in required:
        rel = Path(name)
        if rel.is_absolute() or '..' in rel.parts:
            raise ValueError('Artifact paths must be relative')
        if not (source / rel).exists():
            raise FileNotFoundError(source / rel)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / ('.' + destination.name + '.upload-' + uuid.uuid4().hex)
    staging.mkdir()
    try:
        for name in required:
            src, dst = source / name, staging / name
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                # Selected output trees must be self-contained; reject directory links/cycles.
                if src.is_symlink() or any(p.is_symlink() for p in src.rglob('*')):
                    raise ValueError('Publish explicit files instead of linked output trees: ' + name)
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        records = inventory(staging)
        for name, rec in records.items():
            if rec['sha256'] != digest(source / name):
                raise RuntimeError('Source changed during upload: ' + name)
        manifest = {'provenance': provenance, 'files': records}
        (staging / 'manifest.json').write_text(json.dumps(manifest, indent=2))
        if destination.exists():
            if read(destination / 'manifest.json') != manifest or inventory(destination) != records:
                raise RuntimeError('Existing NAS result differs; choose a new run')
            return str(destination)
        # Never silently publish onto a local directory when the NAS is unmounted.
        staging.rename(destination)
        return str(destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def check_project_mount(cfg):
    # NAS 마운트가 없으면 같은 경로에 로컬 작업 파일을 생성하지 않습니다.
    mount = Path(cfg["nas_mount"]).resolve()
    mounted = mount.is_mount()
    if Path(cfg["project_dir"]).resolve().is_relative_to(mount) and not mounted:
        raise RuntimeError(f"NAS 작업 폴더의 마운트를 확인하세요: {mount}")
    return mounted


def target_folder(text):
    """SAM3 분할 대상(프롬프트) → NAS 폴더 이름. 경로 구분자·제어 문자만 바꾸고 나머지는 입력 그대로 둡니다."""
    name = re.sub(r'[\x00-\x1f\x7f/\\]+', '_', str(text or ''))
    name = re.sub(r'\s+', ' ', name).strip().strip('.').strip()
    return name[:120] or '미지정'


def sam_target(project, scripts, episode, prompt):
    """이번 실행의 SAM3 분할 대상. 실행 요청에 없으면 저장된 분할 설정(_resume/contract.json)을 씁니다."""
    if str(prompt or '').strip():
        return prompt.strip()
    try:
        dest = module(Path(scripts) / 'mask_paths.py').episode_root(Path(project), episode)
        return str(read(dest / '_resume/contract.json')['settings'].get('prompt') or '').strip()
    except (OSError, KeyError, ValueError, AttributeError):
        return ''


def code_by_role(code, cfg):
    """실행 고정(identity)의 코드 해시를 PC마다 다른 절대 경로 대신 파이프라인 안의 상대 경로로 바꿉니다."""
    bases = {'scripts/': Path(cfg['scripts_dir']),
             'data_process/': Path(cfg['pipeline_root']) / 'kaist-full/PhysTwin/Mono/data_process'}
    out = {}
    for path, sha in code.items():
        path = Path(path)
        for tag, base in bases.items():
            if path.is_relative_to(base):
                out[tag + str(path.relative_to(base))] = sha
                break
        else:
            out[str(path)] = sha
    return out


def adopt_transfer(cfg, project, episode, source_pc, source_key, identity, receipt):
    """MANO 이관 받기: 원본 PC 작업 폴더를 NAS에서 가져오고, 같은 파이프라인 코드인지 확인한 뒤 이 PC의 새 실행으로 고정합니다."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import sync_work
    nas_work = Path(cfg['nas_mount']) / 'work' / source_pc
    source_identity = read(nas_work / '_airflow' / episode / source_key / 'identity.json')
    mine, theirs = code_by_role(identity['code'], cfg), code_by_role(source_identity['code'], source_identity['config'])
    changed = sorted(k for k in set(mine) | set(theirs) if mine.get(k) != theirs.get(k))
    if changed:
        raise RuntimeError(f'원본 PC와 파이프라인 코드가 다릅니다 ({len(changed)}개 파일, 예: {", ".join(changed[:3])}). '
                           '두 PC의 파이프라인 버전을 맞춘 뒤 다시 이관하세요.')
    marker = receipt / 'transfer.json'
    record = sync_work.import_episode(cfg, source_pc, episode, lambda m: print(m, flush=True),
                                      allow_existing=marker.exists())
    marker.write_text(json.dumps({'from': source_pc, 'source_key': source_key, 'source_run_id': source_identity.get('run_id'),
                                  'source_identity_sha256': hashlib.sha256(json.dumps(source_identity, sort_keys=True).encode()).hexdigest(),
                                  'paths': record['paths'], 'bytes': record['bytes']}, ensure_ascii=False, indent=2))
    print(f'MANO 이관 받기 완료: {episode} ← {source_pc} (코드 {len(mine)}개 파일 일치)', flush=True)


HAND_PROFILE_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')


def hand_profile_dir(cfg):
    """사람별 손 형상(MANO 베타) 프로필과 RAW별 지정: NAS control/hand_profiles/ (UI 작업 현황 'MANO beta'가 만듦)."""
    return Path(cfg['nas_mount']) / 'control' / 'hand_profiles'


def worker_pc(cfg):
    """이 Worker의 PC 이름(pc1 등): 설정 "pc", 없으면 nas_results_subdir(results/pcN)의 끝."""
    return str(cfg.get('pc') or Path(cfg.get('nas_results_subdir') or '').name).lower()


def hand_profile_settings(cfg):
    """NAS control/hand_profiles/settings.json (없으면 {}).
    {"enabled_pcs": ["pc1"] 또는 "all", "auto_assign": [{"raw_prefix": "ep_20261203_", "profile": "User2"}, {"actor": "Jaeyun", "profile": "User2"}]}
    Worker 설정 파일을 고치면 실행 고정(identity)이 깨지므로, 켜기·자동 지정은 NAS 파일로 정합니다."""
    path = hand_profile_dir(cfg) / 'settings.json'
    return read(path) if path.is_file() else {}


def hand_profiles_enabled(cfg):
    """Worker 설정 "hand_profiles": true, 또는 NAS settings.json enabled_pcs에 이 PC가 있거나 "all"."""
    if cfg.get('hand_profiles'):
        return True
    pcs = hand_profile_settings(cfg).get('enabled_pcs') or []
    return pcs == 'all' or worker_pc(cfg) in [str(p).lower() for p in pcs]


def auto_assign_hand_profile(cfg, raw_episode):
    """지정이 없는 RAW가 settings.json auto_assign 규칙(raw_prefix 또는 촬영 기록 actor)에 맞으면 지정 파일을 만듭니다(RAW 목록에도 보임).
    이미 지정·해제한 RAW는 건드리지 않습니다(assign/history에 기록이 있으면 사람이 해제한 것)."""
    base = hand_profile_dir(cfg)
    path = base / 'assign' / (raw_episode + '.json')
    if path.exists() or any((base / 'assign' / 'history').glob(raw_episode + '.*.json')):
        return
    actor = None
    for rule in hand_profile_settings(cfg).get('auto_assign') or []:
        prefix, pid = str(rule.get('raw_prefix') or ''), str(rule.get('profile') or '')
        want = str(rule.get('actor') or '').strip()
        if want and not prefix:
            # 촬영 기록(NAS rgbd_raw/<RAW>/rgbd_episode.json)의 "actor"가 같으면(대소문자 무시) 지정. UI가 RAW 도착 때 먼저 지정하고, 이건 빠진 경우 대비.
            if actor is None:
                try:
                    actor = str(read(Path(cfg['nas_mount']) / 'rgbd_raw' / raw_episode / 'rgbd_episode.json').get('actor') or '').strip()
                except (OSError, ValueError, AttributeError):
                    actor = ''
            if not actor or actor.lower() != want.lower():
                continue
            label = f'actor={actor}'
        elif not prefix or not raw_episode.startswith(prefix):
            continue
        else:
            label = prefix + '*'
        if not HAND_PROFILE_ID.fullmatch(pid) or not (base / (pid + '.json')).is_file():
            raise FileNotFoundError(f'자동 지정 규칙의 손 형상 프로필이 없습니다: {pid}')
        import time
        now = time.time()
        record = {'profile': pid, 'sha256': digest(base / (pid + '.json')), 'by': f'자동 규칙 {label} ({worker_pc(cfg).upper()})',
                  'at': now, 'at_text': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now))}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1))
        tmp.replace(path)
        print('손 형상 프로필 자동 지정:', raw_episode, '→', pid, flush=True)
        return


def assigned_hand_profile(cfg, raw_episode):
    """RAW 에피소드에 지정한 손 형상 프로필 파일 경로, 지정이 없으면 None.
    지정 파일(assign/<RAW>.json)에 적힌 sha256과 프로필 파일이 다르면(지정 뒤 프로필이 바뀜) 멈춥니다."""
    base = hand_profile_dir(cfg)
    if not Path(cfg['nas_mount']).resolve().is_mount():
        raise RuntimeError('NAS가 연결되지 않아 손 형상 프로필 지정을 확인할 수 없습니다: ' + cfg['nas_mount'])
    path = base / 'assign' / (raw_episode + '.json')
    if not path.exists():
        return None
    record = read(path)
    pid = str(record.get('profile') or '')
    if not pid:
        return None
    if not HAND_PROFILE_ID.fullmatch(pid):
        raise ValueError('잘못된 손 형상 프로필 지정: ' + str(path))
    profile = base / (pid + '.json')
    if not profile.is_file():
        raise FileNotFoundError('지정한 손 형상 프로필이 없습니다: ' + str(profile))
    if record.get('sha256') and digest(profile) != record['sha256']:
        raise ValueError(f'손 형상 프로필 {pid}이(가) 지정한 뒤 바뀌었습니다. RAW 목록에서 다시 지정하세요.')
    return profile


def result_artifacts(source, cfg):
    """최종 저장 파일 목록. 손 형상 프로필로 피팅한 실행은 공유 형상 보정(shared_shape.pkl)을 하지 않으므로
    대신 사용한 프로필 기록(shape_profile_used.json)을 저장합니다. 프로필 없는 실행은 설정 그대로입니다."""
    artifacts = list(cfg['artifacts'])
    try:
        settings = read(Path(source) / 'hands' / 'settings.json')
    except (OSError, ValueError):
        return artifacts
    # HandQuery 피팅(2026-12-11)도 공유 형상 보정 파일이 없고, 추정한 손 형상(β)을 shape_profile_used.json에 남깁니다.
    if settings.get('shape_profile') or str(settings.get('algorithm', '')).startswith('handquery'):
        artifacts = [a for a in artifacts if a != 'hands/hand_v1/shared_shape.pkl']
        artifacts.append('hands/hand_v1/shape_profile_used.json')
    return artifacts


def publish_result(source, cfg, episode, key, identity, receipt, result_pc=None, target=''):
    nas = Path(cfg['nas_mount'])
    nas_ready = check_project_mount(cfg)
    # NAS: results/<pc1~pc6>/<SAM3 분할 대상>/<에피소드>/<실행 키>. PC는 실행한 사용자(PC1~PC6), 없으면 이 PC 설정.
    sub = 'results/' + result_pc if result_pc else cfg['nas_results_subdir']
    root = (nas / sub if nas_ready else Path(cfg['project_dir']) / '07_deliverables' / 'local_results') / target_folder(target)
    destination = root / episode / key
    result = publish(source, destination, result_artifacts(source, cfg), identity)
    record = {'destination': result, 'storage': 'nas' if nas_ready else 'local',
              'nas_pending': not nas_ready, 'configured_nas': str(nas)}
    (Path(receipt) / 'published.json').write_text(json.dumps(record, indent=2))
    print(('NAS 저장 완료: ' if nas_ready else 'NAS 미연결 · GPU PC 로컬 저장 완료 (NAS 전송 대기): ') + result, flush=True)
    return result


def sam_settings_changed(project, scripts, episode, prompt, scene):
    dest = module(Path(scripts) / 'mask_paths.py').episode_root(Path(project), episode)
    contract = dest / '_resume/contract.json'
    if not contract.exists():
        return False
    old = read(contract)['settings']
    return old.get('prompt') != prompt.strip() or old.get('scene') != scene


def tracking_needs_new_attempt(project, scripts, episode, masks):
    """Use the native tracking fingerprint; never reuse a different approval/input."""
    out = module(Path(scripts) / 'tracking_paths.py').episode_root(Path(project), episode)
    if not out.exists():
        return False
    approval = module(Path(scripts) / 'mask_review.py').approved(Path(project), episode)
    prepared = module(Path(scripts) / 'stage_refs.py').source(Path(masks))
    current = module(Path(scripts) / 'tracking_contract.py').current_contract(prepared, approval, Path(scripts))
    contract = out / '_resume/contract.json'
    try:
        previous = read(contract)
    except (FileNotFoundError, json.JSONDecodeError):
        print('추적 실행 기록 없음: 기존 결과를 이력에 보관하고 새로 실행합니다.', flush=True)
        return True
    if previous == current:
        return False
    changed = sorted(k for k in set(previous) | set(current) if previous.get(k) != current.get(k))
    print('추적 기준 변경 (' + ', '.join(changed) + '): --new-attempt로 기존 결과를 보관합니다.', flush=True)
    return True


OBJECT_MODES = ('text', 'bbox_track', 'point_track')
OBJECT_TRACKER = Path(__file__).resolve().with_name('sam_object_track.py')
# point_track 전용. sam_object_track.py(진행 중 bbox 실행의 체크섬 고정 대상)는 그대로 두고 별도 파일로 둡니다.
OBJECT_POINT_TRACKER = Path(__file__).resolve().with_name('sam_object_point_track.py')
OBJECT_MULTI = Path(__file__).resolve().with_name('sam_object_multi.py')
SAM_COMBO = Path(__file__).resolve().with_name('sam_combo.py')
# 기준 프레임(테스트 옵션): 중간 프레임 k의 포인트에서 앞뒤로 추적합니다. 고정된 추적기는 그대로 두고 이 래퍼가 시간 순서 사본 위에서 부릅니다.
SEED_TRACKER = Path(__file__).resolve().with_name('sam_seed_frame.py')
GPU_RELEASE_MARK = 'KAIST_GPU_RELEASE'  # runner.py가 이 줄을 보면 GPU·SAM3 자리를 돌려줍니다
FILL_PRE = 'empty_fill_pre'             # 에피소드 폴더 안: sam_combo가 미리 계산한 빈 마스크 채우기 결과(Worker가 저장)


def sam_combo_enabled(hands, points):
    """손 포인트 + 물체 포인트 실행이면 손·물체·채우기를 한 프로세스(sam_combo.py)로 계산합니다. KAIST_SAM_COMBO=0이면 예전처럼."""
    return bool(hands and points) and os.environ.get('KAIST_SAM_COMBO', '1') != '0'


def sam_combo_prerun(scripts, project, episode, prepared, prompt, hands, points, gpu_uuid, fill, seed=0):
    """sam_combo.py로 손 추적·물체 추적·(fill이면) 빈 마스크 채우기 계산을 SAM3 모델 한 번 로드로 미리 합니다.
    결과는 project/99_history/staging 아래 임시 폴더(에피소드 폴더와 같은 디스크라 옮기기만 함)에 두고,
    sam3_episode.py(--prerun)와 object_bbox_track(prerun=)이 SAM3를 다시 돌리지 않고 그대로 씁니다.
    입력은 03_prepared 폴더를 직접 읽습니다(에피소드 폴더의 입력 보기도 같은 03_prepared 파일을 링크)."""
    import tempfile
    import sam3_fast
    pipeline = module(scripts / 'pipeline.py')
    live = module(scripts / 'live_log.py')
    root, source, env = pipeline.runtime()
    env.update(CUDA_VISIBLE_DEVICES=gpu_uuid, PYTHONDONTWRITEBYTECODE='1')
    staging = Path(project) / '99_history' / 'staging'
    staging.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f'.sam-combo-{episode}-', dir=staging))
    rotate = sam3_fast.hand_rotate_cams()
    (tmp / 'hand').mkdir()
    hand_jobs = [{'cam': c, 'points': hands[str(c)], 'out': str(tmp / 'hand' / f'cam{c}'),
                  **({'rotate': 180} if c in rotate else {}), **({'seed_frame': seed} if seed else {})} for c in range(4)]
    object_jobs = []
    for c in range(4):
        (tmp / 'object' / f'cam{c}').mkdir(parents=True)
        object_jobs.append({'cam': c, 'out': str(tmp / 'object' / f'cam{c}' / 'run'),
                            'args': ['--points', json.dumps(points[str(c)]), '--text', prompt],
                            **({'seed_frame': seed} if seed else {})})
    (tmp / 'hand_jobs.json').write_text(json.dumps(hand_jobs))
    (tmp / 'object_jobs.json').write_text(json.dumps(object_jobs))
    fill_req = None
    if fill:
        # 물체 이름은 mask_editor.sam_prompt()와 같은 곳(03_prepared/<ep>/sam3_settings.json)에서 읽습니다.
        try:
            name = str(read(prepared / 'sam3_settings.json')['settings'].get('prompt') or '')
        except (OSError, ValueError, KeyError, TypeError):
            name = ''
        fill_req = {'out': str(tmp / 'fill'), 'min_px': 64, 'gap': 10, 'texts': {'1': 'hand', '0': name}}
    try:
        live.execute([str(root / 'sam-env/bin/python'), str(SAM_COMBO), '--case', str(prepared),
                      '--hand-jobs', json.dumps(hand_jobs), '--object-tracker', str(OBJECT_POINT_TRACKER),
                      '--object-jobs', json.dumps(object_jobs), *(['--fill', json.dumps(fill_req)] if fill_req else []),
                      *(['--seed-frame', str(seed)] if seed else [])],
                     tmp / '05_combo.log', source, env)
        missing = [f'손 {j["cam"] + 1}' for j in hand_jobs if not (Path(j['out']) / 'record.json').is_file()] + \
                  [f'물체 {j["cam"] + 1}' for j in object_jobs if not (Path(j['out']) / 'record.json').is_file()]
        if missing:
            raise RuntimeError('한 프로세스 SAM3 계산 결과가 없습니다: ' + ', '.join(missing))
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return tmp


def release_gpu():
    """GPU 계산이 끝났음을 runner.py에 알리고, 넘겨받은 잠금 fd(KAIST_LOCK_FDS)를 닫습니다.
    runner도 자기 쪽 잠금 파일을 닫으면 잠금이 풀려 다음 SAM3가 바로 시작합니다. 이후 단계(마스크 변환·점검·설치)는 CPU만 씁니다."""
    print(GPU_RELEASE_MARK, flush=True)
    for fd in filter(None, os.environ.get('KAIST_LOCK_FDS', '').split(',')):
        try:
            os.close(int(fd))
        except (OSError, ValueError):
            pass
# 손 포인트 방식(선택 옵션): 텍스트 기준선·손 ROI 대신 첫 프레임 포인트에서 손을 추적합니다. 물체 bbox/포인트 추적과 함께만 씁니다.
HAND_POINT_TRACKER = Path(__file__).resolve().with_name('sam_hand_point_track.py')


def parse_object_points(value):
    """{"0".."3": [[x, y, label], ...]} normalized to the first prepared frame; label 1=include, 0=exclude."""
    data = json.loads(value) if isinstance(value, str) else value
    if not isinstance(data, dict) or sorted(data) != ['0', '1', '2', '3']:
        raise ValueError('포인트 물체 추적은 카메라 4대 모두의 첫 프레임 포인트가 필요합니다.')
    return {cam: clean_camera_points(cam, pts) for cam, pts in data.items()}


def clean_camera_points(cam, pts):
    """카메라 한 대의 [[x, y, label], ...] 검사·정리(parse_object_points와 parse_hand_points가 같이 씁니다)."""
    if not isinstance(pts, list) or not 1 <= len(pts) <= 20:
        raise ValueError('포인트 형식이 잘못되었습니다: camera ' + cam)
    clean = []
    for pt in pts:
        if (not isinstance(pt, list) or len(pt) != 3
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in pt)):
            raise ValueError('포인트 형식이 잘못되었습니다: camera ' + cam)
        x, y, label = float(pt[0]), float(pt[1]), int(pt[2])
        if not (0 <= x <= 1 and 0 <= y <= 1) or label not in (0, 1):
            raise ValueError('포인트가 화면 밖이거나 표시가 잘못되었습니다: camera ' + cam)
        clean.append([x, y, label])
    if not any(l == 1 for _, _, l in clean):
        raise ValueError('카메라마다 포함(왼쪽 클릭) 포인트가 하나 이상 필요합니다: camera ' + cam)
    return clean


HAND_SIDES = ('right', 'left')


def parse_hand_points(value):
    """손 포인트. 두 형식:
      - {"0".."3": [[x, y, label], ...]}                      지금까지의 형식(오른손 한 손, 결과·고정 내용 그대로)
      - {"0".."3": {"right": [[x, y, label], ...], "left": [...]}}  작업자가 손마다 찍은 양손(또는 왼손만) 형식
    양손 형식은 카메라 4대가 같은 손 구성이어야 합니다(손 단계가 손마다 카메라 4대를 함께 씁니다)."""
    data = json.loads(value) if isinstance(value, str) else value
    if not isinstance(data, dict) or not any(isinstance(v, dict) for v in data.values()):
        return parse_object_points(data)
    if sorted(data) != ['0', '1', '2', '3'] or not all(isinstance(v, dict) for v in data.values()):
        raise ValueError('양손 포인트는 카메라 4대 모두 {"right": [...], "left": [...]} 형식이어야 합니다.')
    result, layout = {}, None
    for cam, by_side in data.items():
        if not by_side or set(by_side) - set(HAND_SIDES):
            raise ValueError('손 포인트는 right/left로만 나눕니다: camera ' + cam)
        sides = tuple(s for s in HAND_SIDES if by_side.get(s))
        if layout is None:
            layout = sides
        elif sides != layout:
            raise ValueError('카메라마다 같은 손(오른손/왼손)에 포인트를 찍어야 합니다: camera ' + cam)
        result[cam] = {}
        for side in sides:
            try:
                result[cam][side] = clean_camera_points(cam, by_side[side])
            except ValueError as e:
                raise ValueError(('오른손 ' if side == 'right' else '왼손 ') + str(e)) from e
    if not layout:
        raise ValueError('손 포인트가 없습니다.')
    return result


def hand_sides_of(points):
    """손 포인트가 가리키는 손 목록. 지금까지의 형식(리스트)은 오른손 한 손입니다."""
    first = (points or {}).get('0')
    return [s for s in HAND_SIDES if first.get(s)] if isinstance(first, dict) else ['right']


def tracked_hand_sides(project, scripts, episode):
    """SAM 손 추적 기록(04_masks/<ep>/hand_track/<cam>/record.json)의 손 구성. 기록이 없거나 한 손 형식이면 ['right'].
    양손 형식 기록이 카메라마다 다르면 멈춥니다(손 단계가 손마다 카메라 4대를 함께 씁니다)."""
    root = module(scripts / 'mask_paths.py').episode_root(project, episode)
    found = set()
    for cam in range(4):
        rec = root / 'hand_track' / str(cam) / 'record.json'
        sides = read(rec).get('hand_sides') if rec.is_file() else None
        found.add(tuple(sides) if sides else ('right',))
    if len(found) != 1:
        raise ValueError(f'카메라마다 손 추적 구성이 다릅니다: {sorted(found)}. 손 포인트를 다시 찍어 SAM3를 새로 실행하세요.')
    return list(found.pop())


def parse_object_bboxes(value):
    """{"0".."3": [x, y, w, h]} normalized to the first prepared frame of each camera."""
    data = json.loads(value) if isinstance(value, str) else value
    if not isinstance(data, dict) or sorted(data) != ['0', '1', '2', '3']:
        raise ValueError('bbox 물체 추적은 카메라 4대 모두의 첫 프레임 bbox가 필요합니다.')
    result = {}
    for cam, box in data.items():
        if (not isinstance(box, list) or len(box) != 4
                or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in box)):
            raise ValueError('bbox 형식이 잘못되었습니다: camera ' + cam)
        x, y, w, h = map(float, box)
        if not (0 <= x < 1 and 0 <= y < 1 and w >= 0.01 and h >= 0.01 and x + w <= 1.0001 and y + h <= 1.0001):
            raise ValueError('bbox가 화면 밖이거나 너무 작습니다: camera ' + cam)
        result[cam] = [x, y, w, h]
    return result


def mask_digest(folder):
    return {p.name: digest(p) for p in sorted(Path(folder).glob('*.png'))}


def park_object_tracks(scripts, project, episode):
    """Before (re)running 05_sam3, put the baseline object links back exactly as the
    ROI workflow left them, so its receipts and 'object mask unchanged' check still hold.
    Tracked masks are parked in roi_candidate/object_track/<cam>/0 for reuse."""
    dest = module(Path(scripts) / 'mask_paths.py').episode_root(Path(project), episode)
    candidate = dest / 'roi_candidate'
    if not candidate.is_dir():
        return
    steps = module(Path(scripts) / 'resume_steps.py')
    from stage_refs import link
    for cam in range(4):
        target = candidate / f'mask/{cam}/0'
        if target.is_symlink() or not target.is_dir():
            continue
        home = candidate / 'object_track' / str(cam)
        if (home / 'record.json').is_file():
            steps.preserve(home / '0', dest)
            target.rename(home / '0')
        else:
            steps.preserve(target, dest)
        if (dest / f'mask/{cam}/0').exists():
            link(target, dest / f'mask/{cam}/0')
        print(f'[bbox 물체 추적] camera {cam + 1}: 기준선 링크 복원 후 SAM3 재개', flush=True)


def object_bbox_track(scripts, project, episode, prompt, bboxes, gpu_uuid, points=None, prerun=None, seed=0):
    """Optional object mode, after the unchanged baseline + hand ROI run (05_sam3.py).
    Replaces only roi_candidate/mask/<cam>/0 (the review draft source) with a single
    object tracked from the operator's first-frame bbox. Baseline masks stay untouched."""
    import tempfile
    import time
    scripts, project = Path(scripts).resolve(), Path(project).resolve()
    dest = module(scripts / 'mask_paths.py').episode_root(project, episode)
    candidate = dest / 'roi_candidate'
    state_path = dest / 'state.json'
    state = read(state_path)
    if state.get('status') not in ('mask_review_pending', 'object_bbox_tracking'):
        raise RuntimeError('SAM3 기준선/손 ROI 결과가 완료되지 않았습니다: ' + str(state.get('status')))
    if (dest / 'review/draft').exists() or (dest / 'review/approved.json').exists():
        raise RuntimeError('이미 검수가 시작된 결과입니다. 물체 마스크를 교체하지 않습니다. 새 실행을 사용하세요.')
    pipeline = module(scripts / 'pipeline.py')
    live = module(scripts / 'live_log.py')
    steps = module(scripts / 'resume_steps.py')
    root, source, env = pipeline.runtime()
    env.update(CUDA_VISIBLE_DEVICES=gpu_uuid, PYTHONDONTWRITEBYTECODE='1')
    sam_python, preview_python = root / 'sam-env/bin/python', root / 'phystwin-env/bin/python'
    frames = read(module(scripts / 'stage_refs.py').source(dest) / 'metadata.json')['frame_num']
    # Hide the episode from the review queue while object masks are being replaced.
    (state_path.with_suffix('.tmp')).write_text(json.dumps({**state, 'status': 'object_bbox_tracking'}, indent=2))
    state_path.with_suffix('.tmp').replace(state_path)
    started = time.monotonic()
    records = {}
    mode = 'point_track' if points else 'bbox_track'
    def install(cam, work):
        rec = read(work / 'record.json')
        rec['mask_sha256'] = mask_digest(work / '0')
        (work / 'record.json').write_text(json.dumps(rec, indent=2, ensure_ascii=False))
        home = candidate / 'object_track' / str(cam)
        target = candidate / f'mask/{cam}/0'
        if home.exists():
            steps.preserve(home, dest)
        home.parent.mkdir(exist_ok=True)
        work.rename(home)
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            steps.preserve(target, dest)
        (home / '0').rename(target)

    pending = []
    for cam in range(4):
        box = points[str(cam)] if points else bboxes[str(cam)]
        home = candidate / 'object_track' / str(cam)
        target = candidate / f'mask/{cam}/0'
        rec = read(home / 'record.json') if (home / 'record.json').is_file() else None
        if points:
            same = bool(rec and rec.get('mode') == 'point_track' and rec.get('points_norm') == box
                        and rec['text'] == prompt and rec['frames'] == frames and rec.get('seed_frame', 0) == seed)
        else:
            same = bool(rec and rec.get('mode', 'bbox_track') == 'bbox_track' and rec['bbox_norm_xywh'] == box
                        and rec['text'] == prompt and rec['frames'] == frames)
        if same and target.is_dir() and not target.is_symlink() and mask_digest(target) == rec['mask_sha256']:
            print(f'[bbox 물체 추적] camera {cam + 1}: 완료 결과 재사용', flush=True)
        elif same and (home / '0').is_dir() and mask_digest(home / '0') == rec['mask_sha256']:
            if target.is_symlink():
                target.unlink()
            elif target.exists():
                raise RuntimeError('예상하지 못한 물체 마스크 폴더: ' + str(target))
            (home / '0').rename(target)
            print(f'[bbox 물체 추적] camera {cam + 1}: 보관된 추적 결과 재사용', flush=True)
        else:
            pending.append(cam)
    if pending and prerun is not None:
        # sam_combo.py가 같은 포인트·텍스트로 미리 추적한 결과(GPU 자리는 이미 돌려줌 → 없으면 새로 돌리지 않고 실패).
        done = {j['cam']: j for j in json.loads((Path(prerun) / 'object_jobs.json').read_text())}
        for cam in pending:
            job = done.get(cam)
            if not job or job['args'] != ['--points', json.dumps(points[str(cam)]), '--text', prompt] \
                    or job.get('seed_frame', 0) != seed or not (Path(job['out']) / 'record.json').is_file():
                raise RuntimeError(f'미리 계산한 물체 추적이 없거나 요청과 다릅니다: camera {cam + 1}')
            install(cam, Path(job['out']))
        print(f'[SAM3 한 번 로드] 물체 추적: 미리 계산한 결과 사용 (카메라 {", ".join(str(c + 1) for c in pending)})', flush=True)
    elif pending:
        # 카메라마다 프로세스를 새로 띄우면 SAM3 모델을 매번(약 8초) 다시 읽습니다. 고정된 추적기 파일은
        # 그대로 두고, sam_object_multi.py가 한 프로세스에서 카메라별 main()을 차례로 호출합니다.
        with tempfile.TemporaryDirectory(prefix='.object-track-', dir=candidate) as tmp:
            jobs = []
            for cam in pending:
                box = points[str(cam)] if points else bboxes[str(cam)]
                seed_args = ['--points', json.dumps(box)] if points else ['--bbox', *map(str, box)]
                jobs.append({'cam': cam, 'out': str(Path(tmp) / f'cam{cam}' / 'run'),
                             'args': [*seed_args, '--text', prompt]})
            for job in jobs:
                Path(job['out']).parent.mkdir()
            try:
                if seed:
                    # 기준 프레임 k에서 앞뒤로(sam_seed_frame.py가 같은 추적기를 시간 순서 사본 위에서 부름)
                    live.execute([str(sam_python), str(SEED_TRACKER), 'object', '--tracker', str(OBJECT_POINT_TRACKER),
                                  '--case', str(dest), '--seed-frame', str(seed), '--jobs', json.dumps(jobs)],
                                 dest / '05_object.log', source, env)
                else:
                    live.execute([str(sam_python), str(OBJECT_MULTI), '--tracker',
                                  str(OBJECT_POINT_TRACKER if points else OBJECT_TRACKER), '--case', str(dest),
                                  '--jobs', json.dumps(jobs)], dest / '05_object.log', source, env)
            finally:
                # 실패해도 끝난 카메라 결과는 설치해 두어 재시도 때 재사용합니다.
                for job in jobs:
                    if (Path(job['out']) / 'record.json').is_file():
                        install(job['cam'], Path(job['out']))
    for cam in range(4):
        rec = read(candidate / 'object_track' / str(cam) / 'record.json')
        records[str(cam)] = {k: rec[k] for k in ('points_px' if points else 'bbox_px_xyxy', 'seed_attempt_used',
                                                 'selected_candidate', 'nonempty_frames', 'frames', 'wall_s')}
    # Review previews/report must describe the masks that will actually be reviewed.
    live.execute([str(preview_python), str(scripts / 'process_input_worker.py'), 'masks', str(candidate),
                  '--out', str(candidate)], dest / '06_object.log', source, env)
    live.execute([str(preview_python), str(scripts / 'inspect_masks.py'), '--case', str(candidate),
                  '--out', str(candidate)], dest / '06_object.log', source, env)
    seconds = round(time.monotonic() - started, 1)
    index = dest / 'index.html'
    marker = '<!-- point_object_track -->' if points else '<!-- bbox_object_track -->'
    # 손만 계산한 기준선은 sam3_fast가 페이지 위에 따로 안내합니다.
    baseline_note = ('' if (dest / '_resume/baseline_groups.json').is_file()
                     and all(v == 'controller' or str(v).startswith('points:') for v in read(dest / '_resume/baseline_groups.json').values())
                     else '왼쪽 기준선은 기존 텍스트 방식입니다. ')
    text = index.read_text()
    if points and marker not in text:
        note = (marker + ('<p><b>물체 분할 방식: 기준 프레임 %d 포인트 + 텍스트 → 앞뒤로 단일 물체 추적 (테스트 옵션).</b> ' % seed
                          if seed else '<p><b>물체 분할 방식: 첫 프레임 포인트 + 텍스트 → 단일 물체 추적 (테스트 옵션).</b> ') +
                '오른쪽 후보의 초록(물체)은 포인트로 고른 초기 마스크 하나만 추적한 결과입니다. '
                + baseline_note +
                '초기 마스크(초록 점=포함, 빨간 점=제외): '
                + ' · '.join(f'<a href="roi_candidate/object_track/{c}/seed/selected.jpg">Camera {c + 1}</a>' for c in range(4)) + '. '
                '첫 프레임, 빠른 움직임, 가림 후 복구, 마지막 프레임과 그림자 혼입을 확인하세요.</p>')
        text = text.replace('<p>', note + '<p>', 1)
        index.write_text(text)
    elif marker not in text:
        note = (marker + '<p><b>물체 분할 방식: 첫 프레임 bbox + 텍스트 → 단일 물체 추적 (테스트 옵션).</b> '
                '오른쪽 후보의 초록(물체)은 bbox로 고른 초기 마스크 하나만 추적한 결과입니다. '
                + baseline_note +
                '초기 후보는 bbox 안 면적 기준으로 자동 선택했습니다. 선택된 초기 마스크: '
                + ' · '.join(f'<a href="roi_candidate/object_track/{c}/seed/selected.jpg">Camera {c + 1}</a>' for c in range(4)) + '. '
                '첫 프레임, 빠른 움직임, 가림 후 복구, 마지막 프레임과 그림자 혼입을 확인하세요.</p>')
        text = text.replace('<p>', note + '<p>', 1)
        index.write_text(text)
    report = read(candidate / 'mask_report.json')
    warnings = sum(len(obj['empty_or_missing_frames']) for cam in report['cameras'].values() for obj in cam.values())
    completion_path = dest / 'completion.json'
    if completion_path.is_file():
        completion = read(completion_path)
        completion.update(object_mode=mode, object_track_seconds=seconds, candidate_warning_count=warnings)
        completion_path.write_text(json.dumps(completion, indent=2, ensure_ascii=False))
    if points:
        if seed:
            state['seed_frame'] = seed
        state.update(status='mask_review_pending', object_mode='point_track', object_prompt=prompt,
                     object_points=points, object_tracks=records,
                     method=str(state.get('method', '')).split('+point_object_track')[0] + '+point_object_track_v1')
    else:
        state.update(status='mask_review_pending', object_mode='bbox_track', object_prompt=prompt,
                     object_bboxes=bboxes, object_tracks=records,
                     method=str(state.get('method', '')).split('+bbox_object_track')[0] + '+bbox_object_track_v1')
    state_path.with_suffix('.tmp').write_text(json.dumps(state, indent=2, ensure_ascii=False))
    state_path.with_suffix('.tmp').replace(state_path)
    print(f'[{"포인트" if points else "bbox"} 물체 추적] 4개 카메라 완료 ({seconds}초) · 후보 누락·빈 마스크 {warnings}건 · 사람 검수 대기', flush=True)


def copy_versioned_raw(pipeline, project, source, episode):
    # Native verified copy: the capture folder stays unchanged; no writable links to RAW.
    pipeline.raw.validate(source)
    rec = pipeline.raw.inventory(source)
    rec['raw_episode'] = source.name
    rec['episode'] = episode
    dest = project / '01_raw' / episode
    if dest.exists():
        pipeline.raw.verify(dest, rec)
    else:
        pipeline.raw.stage_copy(source, dest, rec)
    pipeline.save(pipeline.manifest(project, episode), rec)


# 결과가 같다고 확인한 코드 변경(옛 sha256 → 새 sha256). 업데이트 전에 시작한 실행(3D 복원·MANO 대기 등)이 이 변경
# 때문에 'Code/config changed during run'으로 멈추거나 일괄 실행이 3D 복원부터 다시 하지 않도록, 고정 기록의 해당
# 항목만 자동으로 새 해시로 바꿉니다(백업 *.bak-<시각>-equivalent). 표에 없는 변경은 예전처럼 막습니다.
# 항목을 더할 때는 결과 동일 근거를 주석으로 남길 것.
EQUIVALENT_CODE = {
    'kaist-full/PhysTwin/Mono/data_process/Hamba/script_hand_recon.py': {
        # 2026-12-03 손별 디버그 렌더(.png/.obj) 생략 + gc.freeze: 1카메라 40프레임 벤치에서 results.pt 차이 0.
        '574e48b95a219afc182bbaafd815310182a36dce424e38f828f380337fa14f3f':
            'b13787a064a6b933dc1f147cbcebfc41782065a1a28047d7d7d199d53c644117',
    },
    '00_scripts/18_fit_hands.py': {
        # 2026-12-14 양손·왼손 추가: 오른손 한 손(기존 실행)은 설정·계약·결과 동일(convert pickle 바이트 동일, 기준 프레임은 sides 없으면 그대로).
        '3e22cef524808e48a3c77c110ec2f9bee0d8dbdc583a2f0e34dcc2983a9b7125':
            '508683dee3e85108354e154a77ebf3a00d4bc4eb7144ebe185a65b15ca18c1ac',
        # 2026-12-14 양손 손별 라벨(마스크 검수에서 오른손/왼손 수정): 한 손 에피소드는 라벨을 만들지 않아 동작·결과 동일.
        'b82048007a76fee0a8756ce13567cd62eeb4a852e7b275aaa05a6821de136f75':
            '508683dee3e85108354e154a77ebf3a00d4bc4eb7144ebe185a65b15ca18c1ac',
    },
    '00_scripts/hq_stage_worker.py': {
        # 2026-12-14 양손·왼손 추가: 오른손 한 손(기존 실행)은 설정·계약·결과 동일(convert pickle 바이트 동일, 기준 프레임은 sides 없으면 그대로).
        '4a9fe04b127792e46c1c24fd7f2f6287dd9c1bd90b6c34a61355614106a2b4f6':
            '769086a4d53e46f4700a822d8c1e3d3e6b65f8daff6f454ae8c1b1e5f1eb0212',
        # 2026-12-14 양손 손별 라벨(마스크 검수에서 오른손/왼손 수정): 한 손 에피소드는 라벨을 만들지 않아 동작·결과 동일.
        '2d921842739e3c98674221207889af6fd469e5a38268d02381e0c4e750a551b7':
            '769086a4d53e46f4700a822d8c1e3d3e6b65f8daff6f454ae8c1b1e5f1eb0212',
    },
    '00_scripts/mask_review.py': {
        # 2026-12-14 양손 손별 라벨(마스크 검수에서 오른손/왼손 수정): 한 손 에피소드는 라벨을 만들지 않아 동작·결과 동일.
        '37a307366e7811fad8d76d9d3a4a78e877d9a297dd57b1f7277f98ca735e1824':
            '6c57b0bf3eefd2baa0ea39fd19898357b084fb72a5701b70daebeed212f07490',
        '641ef86f319417a6f9f5ffd516f63bca2535a35f40bbda479d47ddbb8b8f1b01':
            '6c57b0bf3eefd2baa0ea39fd19898357b084fb72a5701b70daebeed212f07490',
    },
    'sam_seed_frame.py': {
        # 2026-12-14 양손·왼손 추가: 오른손 한 손(기존 실행)은 설정·계약·결과 동일(convert pickle 바이트 동일, 기준 프레임은 sides 없으면 그대로).
        '423543ce345321cd847238520776c8a5df91d61e421acbadf805f59ff007d725':
            '8ad2b8a5c759463ea2c875895eb4731d9edf750cdb7d98a966e0cf3ceae21112',
    },
}


def equivalent_code(path, pinned_hash, current_hash):
    p = str(path).replace(os.sep, '/')
    return any(p.endswith('/' + rel) and table.get(pinned_hash) == current_hash
               for rel, table in EQUIVALENT_CODE.items())


def upgrade_equivalent_code(pinned_code, current_code):
    """고정된 code 해시 중 결과 동일 변경만 지금 해시로 바꾼 사본과 바뀐 파일 이름 목록."""
    out, changed = dict(pinned_code or {}), []
    for key, old in out.items():
        new = (current_code or {}).get(key)
        if new and new != old and equivalent_code(key, old, new):
            out[key] = new
            changed.append(Path(key).name)
    return out, changed


def _rewrite_with_backup(path, value, label):
    backup = path.with_name(f'{path.name}.bak-{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex[:6]}-equivalent')
    shutil.copy2(path, backup)
    pending = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    pending.write_text(json.dumps(value, indent=2))
    pending.replace(path)
    print(f'결과 동일 코드 변경 자동 반영({label}): 고정 해시 갱신, 백업 {backup.name}', flush=True)


def repin_equivalent(pinned, identity):
    """실행 고정(identity.json)의 결과 동일 코드 변경만 새 해시로 바꿉니다. 다른 차이는 그대로 두어 아래 검사에서 막힙니다."""
    if not pinned.exists():
        return
    previous = read(pinned)
    if previous == identity:
        return
    code, changed = upgrade_equivalent_code(previous.get('code'), identity['code'])
    # 기준 프레임 추적기(sam_seed_frame.py)는 sam_request에 따로 고정됩니다. 결과 동일 변경이면 같이 갱신합니다.
    request = dict(previous.get('sam_request') or {})
    old, new = request.get('seed_tracker_sha256'), (identity.get('sam_request') or {}).get('seed_tracker_sha256')
    if old and new and old != new and equivalent_code(SEED_TRACKER, old, new):
        request['seed_tracker_sha256'] = new
        changed.append(SEED_TRACKER.name)
    if changed:
        _rewrite_with_backup(pinned, dict(previous, code=code, sam_request=request), 'identity: ' + ', '.join(changed))


def repin_equivalent_hands(recon):
    """손 단계 결과 계약(hands/_resume/contract.json)의 code 해시도 같은 표로 갱신합니다(18_fit_hands가 검사)."""
    contract = recon / 'hands' / '_resume' / 'contract.json'
    if not contract.is_file():
        return
    try:
        saved = read(contract)
        current = {k: digest(k) for k in (saved.get('code') or {}) if Path(k).is_file()}
    except (OSError, ValueError):
        return
    code, changed = upgrade_equivalent_code(saved.get('code'), current)
    if changed:
        _rewrite_with_backup(contract, dict(saved, code=code), 'hands contract: ' + ', '.join(changed))


def resume_review_identity(pinned, identity, stage):
    """검수 경계에서 코드만 갱신. 입력·설정은 고정하고 이전 코드 기록은 보존합니다."""
    if stage not in ('sam_settings_ready', 'mask_approved', 'tracking_approved') or not pinned.exists():
        return
    previous = read(pinned)
    def inputs(value):
        value = dict(value)
        value.pop('code', None)
        request = dict(value.get('sam_request', {}))
        for key in ('object_tracker_sha256', 'object_point_tracker_sha256', 'hand_point_tracker_sha256', 'seed_tracker_sha256'):
            request.pop(key, None)
        value['sam_request'] = request
        return value
    if previous == identity or inputs(previous) != inputs(identity):
        return
    archive = pinned.parent / ('identity.json.review-' + uuid.uuid4().hex)
    archive.write_text(json.dumps({'stage': stage, 'previous': previous, 'next': identity}, indent=2))
    pending = pinned.with_suffix('.tmp')
    pending.write_text(json.dumps(identity, indent=2))
    pending.replace(pinned)
    print('검수 대기 중 코드 업데이트: 이전 코드 기록을 보관하고 새 코드로 이어갑니다.', flush=True)


def cal_dir(cfg):
    """보정값 점검·확정 기록 폴더(NAS). NAS가 없으면 빈 문자열."""
    return os.environ.get('KAIST_CAL_CHECK_DIR') or (str(Path(cfg['nas_mount']) / 'control/cal_check') if Path(cfg['nas_mount']).is_mount() else '')


def apply_calibration(runtime, cfg, project, episode):
    """사람이 확정한 캘 보정을 3D 시작 전 전처리 파일에 적용합니다. 실패하면 틀린 값으로 3D를 만들지 않도록 멈춥니다."""
    if not cal_dir(cfg) or not (project / '03_prepared' / episode / 'preparation.json').exists():
        return
    env = dict(os.environ, OMP_NUM_THREADS='2', CUDA_VISIBLE_DEVICES='', PYTHONDONTWRITEBYTECODE='1')
    try:
        subprocess.run([runtime['qc_python'], str(Path(__file__).with_name('cal_apply.py')), str(project), episode,
                        str(Path(runtime['pipeline_root']) / 'kaist-full/PhysTwin/data_process/preprocess_rgbd.py'), cal_dir(cfg)], env=env, timeout=300, check=True)
    except (subprocess.SubprocessError, OSError) as e:
        raise RuntimeError('확정된 캘 보정을 적용하지 못해 3D를 시작하지 않습니다. 관리자에게 알려 주세요.') from e


def check_calibration(runtime, cfg, project, episode, raw_episode):
    """RAW 카메라 보정값 자동 점검(경고만). 이상이면 화면이 보여 줄 비교 그림과 보정 제안을 남깁니다. 실패해도 전처리는 그대로 성공입니다."""
    try:
        nas = cal_dir(cfg)
        subprocess.run([runtime['qc_python'], str(Path(__file__).with_name('cal_check.py')), str(project / '01_raw' / episode), str(project / '02_qc' / episode),
                        *(['--nas', nas] if nas else []), '--raw-name', raw_episode or episode, '--pc', os.environ.get('PC_ID', '')],
                       env=dict(os.environ, OMP_NUM_THREADS='2', CUDA_VISIBLE_DEVICES='', PYTHONDONTWRITEBYTECODE='1'), timeout=120, check=True)
    except Exception as e:
        print('보정값 점검을 하지 못했습니다(전처리는 정상):', e, flush=True)


def execute(stage, episode, run_id, config_path, sam_prompt='', sam_scene='2d', sam_confirmed=False, raw_episode=None,
            object_mode='text', object_bboxes=None, object_points=None, result_pc=None,
            transfer_from=None, transfer_key=None, target_fps=30, defer_work_sync=False, hand_points=None, seed_raw=None):
    # 처리 fps: 30(모든 프레임, 이 옵션이 생기기 전 실행과 같음) 또는 15(동기화된 프레임을 하나 걸러 하나 사용).
    if target_fps not in (15, 30):
        raise ValueError('Unsupported target fps')
    if result_pc is not None and not re.fullmatch(r'pc[1-6]', result_pc):
        raise ValueError('Invalid result PC')
    if (stage == 'adopt') != bool(transfer_from) or bool(transfer_from) != bool(transfer_key):
        raise ValueError('adopt stage needs transfer_from and transfer_key (and only adopt uses them)')
    if transfer_from and (not re.fullmatch(r'pc[1-6]', transfer_from) or not re.fullmatch(r'[0-9a-f]{24}', transfer_key)):
        raise ValueError('Invalid transfer source')
    if object_mode not in OBJECT_MODES:
        raise ValueError('Unknown object mode')
    bboxes = parse_object_bboxes(object_bboxes) if object_mode == 'bbox_track' else None
    points = parse_object_points(object_points) if object_mode == 'point_track' else None
    if object_mode != 'bbox_track' and object_bboxes:
        raise ValueError('bbox is only used with object mode bbox_track')
    if object_mode != 'point_track' and object_points:
        raise ValueError('points are only used with object mode point_track')
    if hand_points and object_mode == 'text':
        raise ValueError('hand points need object mode bbox_track or point_track')
    try:
        hands = parse_hand_points(hand_points) if hand_points else None
    except ValueError as e:
        raise ValueError('손 ' + str(e).replace('포인트 물체 추적은', '포인트 추적은')) from e
    seed_raw = json.loads(seed_raw) if isinstance(seed_raw, str) else seed_raw
    if seed_raw is not None and (object_mode != 'point_track' or not isinstance(seed_raw, list) or len(seed_raw) != 4
                                 or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in seed_raw)):
        raise ValueError('기준 프레임은 물체 포인트 추적에서 카메라 4대의 RAW 프레임 번호로만 지정합니다.')
    if raw_episode is not None and (not re.fullmatch(r'ep_[A-Za-z0-9_]+', raw_episode) or not re.fullmatch(re.escape(raw_episode)+r'_[1-9][0-9]*',episode)):
        raise ValueError('Invalid RAW/output episode mapping')
    if not re.fullmatch(r'ep_[A-Za-z0-9_]+', episode):
        raise ValueError('Invalid episode id')
    cfg = read(config_path)
    check_project_mount(cfg)
    scripts = Path(cfg['scripts_dir']).resolve()
    project = Path(cfg['project_dir']).resolve()
    expected = Path(cfg['pipeline_root']).resolve()
    if not scripts.is_relative_to(expected.parent.parent):
        raise ValueError('scripts_dir must belong to the configured revising checkout')
    runtime = read(scripts / 'runtime.local.json')
    if Path(runtime['pipeline_root']).resolve() != expected:
        raise ValueError('runtime.local.json points to another pipeline')
    key = hashlib.sha256(run_id.encode()).hexdigest()[:24]
    receipt = project / '_airflow' / episode / key
    receipt.mkdir(parents=True, exist_ok=True)
    code = {str(p): digest(p) for base in [scripts, expected / 'kaist-full/PhysTwin/Mono/data_process']
            for p in sorted(base.rglob('*.py')) if '__pycache__' not in p.parts}
    identity = {'episode': episode, 'run_id': run_id, 'config': cfg, 'code': code,
                'runtime': runtime, 'sam_request': {'prompt': sam_prompt, 'scene': sam_scene, 'confirmed': sam_confirmed}, 'config_env_sha256': digest(expected / 'kaist-full/config.env')}
    if object_mode == 'bbox_track':
        # Only the optional mode extends the pinned request, so existing runs keep their identity.
        identity['sam_request'].update(object_mode=object_mode, object_bboxes=bboxes,
                                       object_tracker_sha256=digest(OBJECT_TRACKER))
    elif object_mode == 'point_track':
        # 포인트 추적은 sam_object_track.py의 공통 함수도 가져다 쓰므로 두 파일 모두 고정합니다.
        identity['sam_request'].update(object_mode=object_mode, object_points=points,
                                       object_tracker_sha256=digest(OBJECT_TRACKER),
                                       object_point_tracker_sha256=digest(OBJECT_POINT_TRACKER))
    if hands:
        # 손 포인트 방식일 때만 키를 더합니다(다른 실행의 고정 내용은 그대로). 손 추적기는 물체 추적기 두 파일의 공통 함수도 씁니다.
        identity['sam_request'].update(hand_mode='point_track', hand_points=hands,
                                       hand_point_tracker_sha256=digest(HAND_POINT_TRACKER),
                                       object_tracker_sha256=digest(OBJECT_TRACKER),
                                       object_point_tracker_sha256=digest(OBJECT_POINT_TRACKER))
    if seed_raw:
        # 기준 프레임(테스트 옵션)을 쓴 실행에만 키를 더합니다.
        identity['sam_request'].update(seed_raw=seed_raw, seed_tracker_sha256=digest(SEED_TRACKER))
    if raw_episode:
        identity['raw_episode'] = raw_episode
    if target_fps != 30:
        # 30fps 실행은 키를 넣지 않아, 옵션이 생기기 전에 시작한 실행의 고정 내용이 그대로 유지됩니다.
        identity['target_fps'] = target_fps
    pinned = receipt / 'identity.json'
    if stage == 'adopt':
        # 이관 받은 실행: 가져오기·코드 확인이 끝난 뒤에만 이 PC의 실행으로 고정합니다(MANO 단계만 이어서 실행).
        if pinned.exists() and read(pinned) == identity and (receipt / 'transfer.json').exists():
            return True
        adopt_transfer(cfg, project, episode, transfer_from, transfer_key, identity, receipt)
        pinned.write_text(json.dumps(identity, indent=2))
        return True
    if raw_episode and not pinned.exists():
        for stage_dir in ('01_raw','02_qc','03_prepared','04_masks/pending','04_masks/approved','05_tracking/pending','05_tracking/approved','06_reconstruction'):
            if (project / stage_dir / episode).exists():
                raise RuntimeError('Output episode already exists without this run identity; refusing reuse: '+episode)
    if stage in ('prepare_raw', 'preflight') and not pinned.exists():
        pinned.write_text(json.dumps(identity, indent=2))
    repin_equivalent(pinned, identity)
    resume_review_identity(pinned, identity, stage)
    if not pinned.exists() or read(pinned) != identity:
        raise RuntimeError('Code/config changed during run; restore it or start a new run')
    repin_equivalent_hands(project / '06_reconstruction' / episode)
    env = os.environ.copy()
    env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1',
               PYOPENGL_PLATFORM='egl', CUDA_VISIBLE_DEVICES=cfg['gpu_uuid'])
    env.pop('DISPLAY', None)
    env.pop('XAUTHORITY', None)
    prepared = project / '03_prepared' / episode
    recon = project / '06_reconstruction' / episode
    python = cfg['control_python']
    adapter = str(Path(__file__).resolve())
    os.environ['KAIST_PROGRESS_STAGE'] = stage
    env['KAIST_PROGRESS_STAGE'] = stage
    from pipeline_progress import install
    sys.path.insert(0, str(scripts))
    install()
    progress_cli = str(Path(__file__).with_name('pipeline_progress.py'))
    def cli(name, *args):
        # 원본 스크립트의 mask_review.lock()(프로젝트 전체 잠금)을 에피소드 단위 잠금으로 바꿔 실행합니다.
        # 그래야 MANO·추적·복원이 도는 동안에도 다른 에피소드가 진행됩니다. (episode_cli.py)
        subprocess.run([python, str(Path(__file__).with_name('episode_cli.py')), episode, str(scripts / name),
                        *map(str, args)], env=env, cwd=scripts, check=True)
    if stage == 'prepare_raw':
        pipeline = module(scripts / 'pipeline.py')
        pipeline.init(project)
        source = Path(cfg['raw_root']) / (raw_episode or episode)
        if cal_dir(cfg):
            # 확정된 캘 오류 회차의 RAW가 아직 옛 값이면(확정 뒤에 들어온 RAW) 복사 전에 고칩니다.
            import cal_apply
            if (source / 'extrinsics.json').exists() and cal_apply.fix_raw(source, cal_dir(cfg)):
                print('확정된 캘 보정을 RAW에 적용했습니다:', source.name, flush=True)
        if raw_episode:
            copy_versioned_raw(pipeline, project, Path(cfg['raw_root']) / raw_episode, episode)
        else:
            pipeline.copy_raw(project, [Path(cfg['raw_root']) / episode])
        if (project / '02_qc' / episode / 'qc.json').exists():
            pipeline.gate(project, episode)
            pipeline.prepare(project, episode, fps=target_fps)
        else:
            pipeline.run_qc(project, episode, open_setup=False, fps=target_fps)
        check_calibration(runtime, cfg, project, episode, raw_episode)
    elif stage == 'sam_settings_ready':
        settings_module = module(scripts / 'sam_settings.py')
        changed = sam_confirmed and sam_settings_changed(project, scripts, episode, sam_prompt, sam_scene)
        if sam_confirmed:
            if not sam_prompt.strip():
                raise ValueError('Confirmed SAM3 request requires an object prompt')
            module(scripts / 'sam_local_setup.py').approve_only(project, episode, sam_prompt, sam_scene, new=changed)
            if changed:
                print('분할 설정 변경: 기존 결과를 이력에 보관하고 새 분할을 시작합니다.', flush=True)
        else:
            print('Waiting for saved operator-confirmed SAM3 settings, or a new run with sam_settings_confirmed=true')
        try:
            settings_module.choose(project, episode, new=changed)
        except (ValueError, FileNotFoundError):
            return False
        return True
    elif stage == 'sam3':
        changed = sam_confirmed and sam_settings_changed(project, scripts, episode, sam_prompt, sam_scene)
        if bboxes or points:
            park_object_tracks(scripts, project, episode)
        # 원본 05_sam3.py는 프로젝트 전체 잠금을 잡아 다른 에피소드의 SAM3·검수를 막으므로,
        # 같은 pipeline.sam3()를 에피소드 단위 잠금으로 실행합니다(동시 실행 2개 지원).
        hand_file = receipt / 'hand_points.json'
        if hands:
            hand_file.write_text(json.dumps(hands))
        seed = 0
        if seed_raw:
            seed_mod = module(SEED_TRACKER)
            seed, gap = seed_mod.resolve_seed(prepared / 'source_frames.json', seed_raw)
            print(f'[기준 프레임] RAW {seed_raw} → 처리 프레임 {seed}' + (f' (가장 가까운 프레임, {gap}프레임 차이)' if gap else '')
                  + (' · 첫 프레임이라 기존 방식으로 추적' if seed == 0 else ' · 앞뒤로 추적'), flush=True)
        # 손 포인트 + 물체 포인트(연속 모드 기본): 손·물체·빈 마스크 채우기 계산을 SAM3 모델 한 번 로드로 먼저 하고
        # GPU 자리를 돌려준 뒤, 나머지(결과 설치·마스크 변환·점검)는 CPU로 합니다. 이어서 하는 실행(완료 체크포인트가 있는
        # 에피소드)은 일부 카메라만 다시 계산할 수 있어 예전 방식 그대로 둡니다.
        prerun = None
        dest_now = module(scripts / 'mask_paths.py').episode_root(project, episode)
        if sam_combo_enabled(hands, points) and (changed or not (dest_now / '_resume/contract.json').exists()):
            try:
                prerun = sam_combo_prerun(scripts, project, episode, prepared, sam_prompt.strip(), hands, points, cfg['gpu_uuid'],
                                          fill=os.environ.get('KAIST_SAM_EMPTY_FILL') == '1', seed=seed)
            except Exception as ex:
                # 안전장치: 한 프로세스 계산이 어떤 이유로든 실패하면 GPU 자리를 쥔 채 예전 방식(손·물체 따로)으로 계산합니다.
                # 물체 포인트가 물체 위에 없는 경우처럼 예전 방식에서도 실패할 입력은 예전 방식에서 같은 메시지로 다시 실패합니다.
                print(f'[SAM3 한 번 로드] 실패 → 예전 방식으로 다시 계산합니다: {ex}', flush=True)
                prerun = None
            if prerun:
                release_gpu()
        try:
            subprocess.run([python, str(Path(__file__).with_name('sam3_episode.py')), str(scripts), str(prepared), str(project),
                            *(['--new-attempt'] if changed else []),
                            # 손 포인트 방식: 텍스트 기준선·손 ROI 대신 첫 프레임 포인트에서 손을 추적합니다.
                            *(['--hand-points', str(hand_file)] if hands else []),
                            *(['--prerun', str(prerun)] if prerun else []),
                            *(['--seed-frame', str(seed)] if hands and seed else []),
                            # bbox/포인트 모드는 물체를 추적기로 따로 계산하므로 기준선에서는 손만 계산합니다.
                            *(['--object-tracked'] if bboxes or points else [])], env=env, cwd=scripts, check=True)
            if bboxes or points:
                object_bbox_track(scripts, project, episode, sam_prompt.strip(), bboxes, cfg['gpu_uuid'], points=points,
                                  prerun=prerun, seed=seed)
            if prerun:
                import shutil
                dest = module(scripts / 'mask_paths.py').episode_root(project, episode)
                shutil.copy2(prerun / '05_combo.log', dest / '05_combo.log')
                pre = dest / FILL_PRE
                if pre.exists():
                    shutil.rmtree(pre)
                if (prerun / 'fill' / 'record.json').is_file():
                    (prerun / 'fill').rename(pre)  # Worker(runner.empty_fill_auto)가 mask_editor apply_fill로 저장한 뒤 지웁니다
        finally:
            if prerun:
                import shutil
                shutil.rmtree(prerun, ignore_errors=True)
    elif stage == 'mask_approved':
        review = module(scripts / 'mask_review.py')
        try:
            review.approved(project, episode)
        except (ValueError, OSError, KeyError):
            return False
        return True
    elif stage == 'preflight':
        if not prepared.is_dir():
            raise FileNotFoundError('Run existing RAW QC/preprocessing/SAM3 and approve masks first')
        subprocess.run(['nvidia-smi', '-i', cfg['gpu_uuid'], '--query-gpu=uuid,name',
                        '--format=csv,noheader'], check=True)
        masks = module(scripts / 'mask_paths.py').episode_root(project, episode)
        cli('07_track.py', masks, '--check')
    elif stage == 'track':
        masks = module(scripts / 'mask_paths.py').episode_root(project, episode)
        fresh = tracking_needs_new_attempt(project, scripts, episode, masks)
        cli('07_track.py', masks, *(['--new-attempt'] if fresh else []))
    elif stage == 'tracking_approved':
        paths = module(scripts / 'tracking_paths.py')
        review = module(scripts / 'tracking_review.py')
        try:
            review.require_approved(paths.episode_root(project, episode))
        except (ValueError, OSError, KeyError):
            return False  # No auto-approval; existing review UI remains authoritative.
        return True
    elif stage == 'prepare_reconstruction':
        apply_calibration(runtime, cfg, project, episode)
        paths = module(scripts / 'tracking_paths.py')
        cli('10_prepare_reconstruction.py', paths.episode_root(project, episode))
    elif stage == 'reconstruct':
        apply_calibration(runtime, cfg, project, episode)
        paths = module(scripts / 'tracking_paths.py')
        # 10_reconstruct consumes approved tracking; it creates 06_reconstruction itself.
        # 마스크 재승인 → 재추적, 또는 코드 변경으로 기준이 바뀌면 기존 결과를 보관하고 새로 실행합니다(track과 동일).
        cli('10_reconstruct.py', paths.episode_root(project, episode), '--no-view', '--auto-new-attempt')
    elif stage == 'hands':
        # 사람별 손 형상(선택 기능): 켜져 있고 RAW에 프로필을 지정한 에피소드만 --hand-profile을 넘깁니다.
        # 사람별 손 형상 프로필은 Worker 설정 "hand_profiles": true 또는 NAS hand_profiles/settings.json enabled_pcs에
        # 이 PC가 있을 때만 씁니다(기본: 에피소드마다 β 보정). raw_episode는 실행 이름과 다를 때만 옵니다.
        profile = None
        if hand_profiles_enabled(cfg):
            auto_assign_hand_profile(cfg, raw_episode or episode)
            profile = assigned_hand_profile(cfg, raw_episode or episode)
        if profile:
            print('손 형상 프로필 지정:', profile, flush=True)
        # 손 구성: SAM 손 추적 기록(작업자가 손마다 찍은 포인트)에서 읽습니다. 기록이 없거나 한 손 형식이면 지금까지처럼 오른손.
        sides = tracked_hand_sides(project, scripts, episode)
        side = sides[0] if len(sides) == 1 else 'both'
        if side != 'right':
            print('손 구성:', ', '.join('오른손' if s == 'right' else '왼손' for s in sides), flush=True)
        cli('18_fit_hands.py', recon, '--hand-side', side, *(['--hand-profile', str(profile)] if profile else []), '--no-view')
    elif stage == 'validate':
        module(scripts / '18_fit_hands.py').verify(recon / 'hands')
    elif stage == 'publish':
        try:
            if cal_dir(cfg):
                import cal_apply
                if cal_apply.stale(project, episode, cal_dir(cfg), os.environ.get('PC_ID', '')):
                    print('주의: 확정된 캘 오류 회차인데 옛 캘값으로 만든 결과입니다. 다시 할지 관리자가 확인해야 합니다.', flush=True)
        except Exception as e:
            print('캘 오류 회차 확인 건너뜀:', e, flush=True)
        result = publish_result(recon, cfg, episode, key, identity, receipt, result_pc,
                                sam_target(project, scripts, episode, sam_prompt))
        if defer_work_sync:
            # Worker(runner.py)가 이 작업이 끝난 직후 작업 폴더 미러링·로컬 정리를 백그라운드 업로드로 이어서 합니다.
            # 최종 결과(results)는 위에서 이미 검증 저장됐으므로, 수 GB 미러링을 기다리지 않고 다음 에피소드로 넘어갑니다.
            print('작업 폴더 NAS 미러링은 백그라운드 업로드로 넘깁니다.', flush=True)
        elif check_project_mount(cfg):
            # 예전(NAS 작업 폴더) 방식과 같게: 이 에피소드의 단계별 작업 폴더 전체를 NAS work/<pc>에 미러링
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import sync_work
            record = sync_work.sync_episode(cfg, episode, lambda m: print(m, flush=True))
            # 최종 결과 + 작업 폴더가 모두 NAS에 검증 저장됐으면 이 PC의 로컬 사본은 지웁니다.
            # 삭제 실패는 최종 저장을 실패로 만들지 않습니다(로컬 파일이 남을 뿐).
            try:
                sync_work.purge_local(cfg, episode, record, lambda m: print(m, flush=True))
            except Exception as e:
                print('로컬 작업 파일 삭제 건너뜀:', e, flush=True)
        return result
    else:
        raise ValueError(stage)
    return True


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('stage'); p.add_argument('episode'); p.add_argument('run_id')
    p.add_argument('--config', required=True)
    p.add_argument('--raw-episode')
    p.add_argument('--result-pc', default=None, help='NAS results/<pc1~pc6> (실행한 사용자)')
    p.add_argument('--transfer-from', default=None, help='adopt: 원본 PC (pc1~pc6)')
    p.add_argument('--transfer-key', default=None, help='adopt: 원본 실행 키')
    p.add_argument('--sam-prompt', default='')
    p.add_argument('--sam-scene', choices=['2d'], default='2d')
    p.add_argument('--sam-confirmed', action='store_true')
    p.add_argument('--object-mode', choices=OBJECT_MODES, default='text')
    p.add_argument('--object-bboxes', default=None, help='JSON {"0".."3": [x,y,w,h]} normalized')
    p.add_argument('--object-points', default=None, help='JSON {"0".."3": [[x,y,label],...]} normalized')
    p.add_argument('--hand-points', default=None, help='손 포인트 방식: JSON {"0".."3": [[x,y,label],...]} normalized')
    p.add_argument('--seed-raw', default=None, help='기준 프레임(테스트 옵션): JSON [c1,c2,c3,c4] 카메라별 RAW 프레임 번호')
    p.add_argument('--fps', type=int, choices=[15, 30], default=30, help='처리 fps (30fps 촬영을 15fps로 줄여 처리)')
    p.add_argument('--defer-work-sync', action='store_true',
                   help='publish: 작업 폴더 NAS 미러링을 하지 않고 끝냄(Worker가 백그라운드 업로드로 이어서 함)')
    a = p.parse_args()
    result = execute(a.stage, a.episode, a.run_id, a.config, a.sam_prompt, a.sam_scene, a.sam_confirmed, a.raw_episode,
                     a.object_mode, a.object_bboxes, a.object_points, a.result_pc, a.transfer_from, a.transfer_key, a.fps,
                     a.defer_work_sync, a.hand_points, a.seed_raw)
    print(json.dumps(result))
    if result is False:
        sys.exit(75)
