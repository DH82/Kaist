"""Runs under server Python, using the existing mask approval implementation."""
import json
import os
import sys


# ---- 검수 프레임 사진: 상주 프로세스 ----
# Worker는 사진 한 장마다 이 스크립트를 새로 띄웁니다. 이미지 라이브러리를 매번 불러오면 프레임당 약 0.1초가 걸려,
# 여기(무거운 import 전)에서 상주 프로세스에 요청만 넘기고 바로 끝냅니다. 상주 프로세스가 없거나 답이 없으면
# 예전처럼 직접 그리고, 다음 요청을 위해 하나를 뒤에서 띄웁니다. 오래 쓰지 않으면 스스로 끝납니다.
IMAGE_SERVERS, IMAGE_IDLE_SEC, IMAGE_WAIT_SEC = 4, 600, 10
CODE_FILES = ('mask_review.py', 'resume_steps.py', 'stage_refs.py', 'mask_paths.py', 'sam_settings.py')


def image_socket(config):
    """코드·설정이 바뀌면 경로도 바뀌어, 예전 코드로 떠 있는 상주 프로세스에는 묻지 않습니다."""
    import zlib
    with open(config) as f:
        scripts = json.load(f)['scripts_dir']
    stamp = [os.path.abspath(config)]
    for path in (os.path.abspath(__file__), config, *(os.path.join(scripts, n) for n in CODE_FILES)):
        try:
            st = os.stat(path);stamp.append((st.st_mtime_ns, st.st_ino))
        except OSError:
            stamp.append(None)
    folder = f'/tmp/kaist-review-{os.getuid()}'
    os.makedirs(folder, mode=0o700, exist_ok=True)
    if os.stat(folder).st_uid != os.getuid():
        raise OSError('다른 사용자의 폴더입니다')
    return f'{folder}/{zlib.crc32(repr(stamp).encode()):08x}.sock'


def ask_image_server(argv):
    """상주 프로세스의 (성공 여부, 내용). 쓸 수 없으면 None(직접 그림)."""
    import socket
    try:
        config = argv[argv.index('--config') + 1]
        path = image_socket(config)
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(IMAGE_WAIT_SEC)
            try:
                s.connect(path)
            except (FileNotFoundError, ConnectionRefusedError):
                import subprocess
                # 출력 통로를 물려받으면 Worker가 이 요청이 끝나지 않은 줄 알고 기다리므로 모두 끊습니다.
                subprocess.Popen([sys.executable, os.path.abspath(__file__), 'serve', '--config', config, '--socket', path],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return None
            s.sendall(json.dumps(argv).encode() + b'\n')
            with s.makefile('rb') as f:
                head = json.loads(f.readline())
                body = f.read(head['size'])
            return (head['ok'], body) if len(body) == head['size'] else None
    except (OSError, ValueError, KeyError, IndexError):
        return None


if __name__ == '__main__' and sys.argv[1:2] == ['image']:
    answer = ask_image_server(sys.argv[1:])
    if answer:
        (sys.stdout if answer[0] else sys.stderr).buffer.write(answer[1])
        sys.exit(0 if answer[0] else 1)

import argparse
import hashlib
import io
import re
from pathlib import Path
from PIL import Image
from contextlib import contextmanager
import fcntl
import time


@contextmanager
def episode_lock(project, ep, wait=5.0):
    """에피소드 단위 잠금. 원본 mask_review.lock()은 프로젝트 전체 잠금(99_history/pipeline.lock)이라
    다른 에피소드의 SAM3가 돌면 검수가 막혔습니다. 같은 에피소드의 SAM3(sam3_episode.py)와만 서로 막습니다."""
    folder = Path(project) / '99_history/locks'
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / f'{ep}.lock').open('a') as f:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError('이 에피소드의 추론 또는 다른 작업이 실행 중입니다. 완료 후 검수하세요.')
                time.sleep(0.2)
        yield


def fingerprint(review, draft):
    # 양손 에피소드는 손별 라벨 층(hand_sides)도 포함합니다. 한 손 에피소드는 예전과 같은 값입니다.
    value = review.snapshot([draft/'mask', draft/'basis.json'] + ([draft/'hand_sides'] if (draft/'hand_sides').is_dir() else []), draft)
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def context(config, episode):
    import re
    if not re.fullmatch(r'ep_[A-Za-z0-9_]+', episode):
        raise ValueError('Invalid episode')
    cfg = json.loads(Path(config).read_text())
    if cfg['scripts_dir'] not in sys.path:
        sys.path.insert(0, cfg['scripts_dir'])
    import mask_review as review
    project = Path(cfg['project_dir'])
    return review, project, episode


def inspect(review, project, ep):
    with episode_lock(project, ep):
        draft = review.prepare_draft(project, ep)
        d = review.root(project, ep)
        prepared = review.source(d)
        meta = json.loads((prepared/'metadata.json').read_text())
        return {'episode': ep, 'frames': meta['frame_num'], 'cameras': 4,
                'basis': fingerprint(review, draft),
                'approval': review.approval_summary(project, ep),
                **({'hand_sides': list(getattr(review, 'HAND_SIDES', ()))} if (draft/'hand_sides').is_dir() else {})}


def missing_masks(review, project, ep):
    d = review.root(project, ep)
    draft = d/'review/draft'
    meta = json.loads((review.source(d)/'metadata.json').read_text())
    return [(c, o, f) for c in range(4) for o in range(2) for f in range(meta['frame_num'])
            if not (draft/f'mask/{c}/{o}/{f}.png').exists()]


def mask_exceptions(review, project, ep):
    """승인 함수(mask_review.approve)와 같은 기준으로 누락(파일 없음)·빈(값이 모두 0) 마스크 위치를 찾습니다."""
    d = review.root(project, ep)
    draft = d/'review/draft'
    meta = json.loads((review.source(d)/'metadata.json').read_text())
    found = []
    for c in range(4):
        for o in range(2):
            for f in range(meta['frame_num']):
                path = draft/f'mask/{c}/{o}/{f}.png'
                if not path.exists():
                    found.append((c, o, f, 'missing'))
                    continue
                with Image.open(path) as im:
                    if not im.convert('L').getbbox():
                        found.append((c, o, f, 'empty'))
    return found


def fill_missing_masks(review, project, ep):
    """손에 완전히 가려지는 등 SAM3가 대상을 찾지 못한 프레임은 마스크 파일이 아예 없습니다.
    추적·QC·복원은 모든 프레임에 마스크 파일이 있다고 보므로, 승인 직전에 초안의 빈 자리를 빈 마스크(전부 0)로 채웁니다.
    파이프라인 코드(00_scripts)는 실행마다 해시로 고정되므로 바꾸지 않고, 검수 서버에서 데이터만 채웁니다.
    채운 프레임은 승인 기록의 exceptions에 'empty'로 남습니다(승인 사유 필요)."""
    d = review.root(project, ep)
    draft = d/'review/draft'
    width, height = json.loads((review.source(d)/'metadata.json').read_text())['WH']
    filled = []
    for cam, obj, frame in missing_masks(review, project, ep):
        path = draft/f'mask/{cam}/{obj}/{frame}.png'
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix('.tmp')
        Image.new('L', (width, height), 0).save(temp, format='PNG')
        temp.replace(path)
        filled.append([cam, obj, frame])
    if filled:
        edits = json.loads((draft/'edits.json').read_text())
        edits['events'].append({'filled_empty_masks': filled, 'reason': 'SAM3 미검출 프레임을 승인 전 빈 마스크로 채움',
                                'time': time.strftime('%Y-%m-%dT%H:%M:%S%z')})
        review.save(draft/'edits.json', edits)
    return filled


def decide(review, project, ep, data):
    with episode_lock(project, ep):
        draft = review.prepare_draft(project, ep)
        if not data.get('basis') or data['basis'] != fingerprint(review, draft):
            raise ValueError('검수 중 마스크가 변경됐습니다. 화면을 새로 열고 다시 확인하세요.')
        if review.approval_summary(project, ep)['status'] == 'approved':
            raise ValueError('이미 승인됐습니다. 상태를 새로 확인하세요.')
        name = str(data.get('operator', '')).strip()
        if not name:
            raise ValueError('로그인한 검수자 정보가 필요합니다.')
        note = str(data.get('note', ''))
        if data['decision'] == 'approve':
            checked = data.get('checked')
            if not isinstance(checked, list) or len(checked) != 4 or any(v is not True for v in checked):
                raise ValueError('4개 카메라 검수 완료를 모두 확인하세요.')
            # 채운 뒤 승인이 사유 없음으로 실패하면 초안만 바뀌어 다음 승인 시 기준값이 어긋나므로, 채우기 전에 먼저 확인합니다.
            # 화면이 바로 해당 프레임으로 이동할 수 있도록 위치 목록을 메시지 끝에 [빈마스크:카메라,대상,프레임;...]로 붙입니다(0부터).
            if not note.strip():
                found = mask_exceptions(review, project, ep)
                if found:
                    first = found[0]
                    raise ValueError(f'누락·빈 마스크 {len(found)}건이 있습니다. 해당 프레임을 확인한 뒤 승인 사유를 검수 의견에 기록하세요. '
                                     f'첫 위치: 카메라 {first[0]+1} · {"물체" if first[1] == 0 else "손"} · 프레임 {first[2]+1}. 예: 손에 가려 물체가 보이지 않음 '
                                     '[빈마스크:' + ';'.join(f'{c},{o},{f}' for c, o, f, _ in found[:200]) + ']')
            filled = fill_missing_masks(review, project, ep)
            dest = review.approve(project, ep, name, checked, note)
            extra = f' 마스크가 없던 {len(filled)}개 프레임은 빈 마스크로 채웠습니다.' if filled else ''
            return {'status': 'approved', 'version': dest.name,
                    'message': '승인본을 저장했습니다.'+extra+' Airflow가 바로(몇 초 안에) 다음 단계로 진행합니다.'}
        if data['decision'] == 'hold':
            if not note.strip():
                raise ValueError('보류 사유를 입력하세요.')
            review.revoke(review.root(project, ep), '브라우저 검수 보류 · '+name+' · '+note)
            return {'status': 'held', 'message': '보류했습니다. 후속 단계는 진행하지 않습니다.'}
        raise ValueError('Invalid decision')


_basis_ok = {}


def check_basis(review, d, draft, ttl):
    """require_basis는 에피소드의 원본 마스크 전체를 확인합니다. 프레임을 넘기는 동안 사진마다 되풀이하지 않도록
    통과한 결과만 ttl초 다시 씁니다. 사진 표시에만 쓰며, 저장·승인은 늘 새로 확인합니다."""
    if not ttl:
        return review.require_basis(d, draft)
    stat = (draft/'basis.json').stat()
    key, now = (str(draft), stat.st_ino, stat.st_mtime_ns), time.monotonic()
    if now - _basis_ok.get(key, -ttl) < ttl:
        return
    review.require_basis(d, draft)
    if len(_basis_ok) > 100:
        _basis_ok.clear()
    _basis_ok[key] = now


def image(review, project, ep, cam, frame, mode, colors=None, basis_ttl=0):
    # Read-only requests must not compete for the nonblocking writer lock.
    # Draft creation and all mutations remain locked in inspect()/decide().
    d = review.root(project, ep)
    draft = d/'review/draft'
    if not draft.is_dir():
        raise ValueError('먼저 검수 시작을 눌러 초안을 불러오세요.')
    check_basis(review, d, draft, basis_ttl)
    prepared = review.source(d)
    n = json.loads((prepared/'metadata.json').read_text())['frame_num']
    if cam not in range(4) or frame not in range(n) or mode not in ('overlay','rgb','hand','object'):
        raise ValueError('Invalid image coordinates')
    rgb = Image.open(prepared/f'color/{cam}/{frame}.png').convert('RGB')
    result = rgb.copy()
    # 마스크 색: 작업자가 화면에서 바꾼 색(colors = {0: 물체 (r,g,b), 1: 손 (r,g,b)}), 없으면 기본 초록·분홍
    colors = {0: (40, 230, 90), 1: (245, 70, 205), **(colors or {})}
    for obj, color in [(0, colors[0]), (1, colors[1])]:
        if mode == 'rgb' or mode == 'hand' and obj != 1 or mode == 'object' and obj != 0:
            continue
        p = draft/f'mask/{cam}/{obj}/{frame}.png'
        if p.exists():
            with Image.open(p) as im:
                mask = im.convert('L').point(lambda v: 100 if v else 0)
            if obj == 1 and side_overlay(result, draft, cam, frame, mask, color):
                continue
            result.paste(Image.new('RGB', result.size, color), (0, 0), mask)
    out = io.BytesIO();result.save(out, format='JPEG', quality=90)
    return out.getvalue()

# 양손 라벨 색: 오른손 = 손 색, 왼손 = 파랑. 라벨은 손 마스크를 빈틈없이 나눕니다(mask_review.partition_sides).
# 화면 편집(mask-editor.js HC_SIDE_COLORS)과 같은 색입니다.
SIDE_COLORS = {'left': (60, 150, 255)}


def side_overlay(result, draft, cam, frame, mask, color):
    """양손 초안이면 손 마스크를 라벨별 색으로 칠하고 True. mask = 손 마스크 알파(칠한 곳 100)."""
    base = draft/'hand_sides'/str(cam)
    if not base.is_dir():
        return False
    from PIL import ImageChops
    def label(side):
        q = base/side/f'{frame}.png'
        if not q.exists():
            return Image.new('L', mask.size, 0)
        with Image.open(q) as im:
            m = im.convert('L').point(lambda v: 100 if v else 0)
        return m if m.size == mask.size else m.resize(mask.size, Image.NEAREST)
    left = ImageChops.subtract(ImageChops.darker(mask, label('left')), ImageChops.darker(mask, label('right')))
    right = ImageChops.subtract(mask, left)
    for m, c in ((right, color), (left, SIDE_COLORS['left'])):
        if m.getbbox():
            result.paste(Image.new('RGB', result.size, c), (0, 0), m)
    return True


def tracking_context(project, ep):
    import tracking_review
    from tracking_paths import episode_root
    return tracking_review, episode_root(project, ep)


def tracking_inspect(project, ep):
    tracking, case = tracking_context(project, ep)
    state = tracking.status(case)
    if not state['ready']:
        raise ValueError(state.get('reason', '추적 결과가 아직 검수 가능한 상태가 아닙니다.'))
    from tracking_qc import verified
    qc = verified(case, tracking.base_basis(case))
    from stage_refs import source
    meta = json.loads((source(case)/'metadata.json').read_text())
    report = json.loads((case/'review/tracking_report.json').read_text())
    import subprocess
    from fractions import Fraction
    rates=[]
    for group in ('cotracker','cotracker_hand'):
        probe=subprocess.run(['ffprobe','-v','error','-select_streams','v:0',
            '-show_entries','stream=avg_frame_rate,nb_frames','-of','json',
            str(case/'review'/f'{group}_review.mp4')],capture_output=True,text=True,check=True,timeout=10)
        stream=json.loads(probe.stdout)['streams'][0]
        if int(stream['nb_frames']) != int(meta['frame_num']):
            raise ValueError('검수 영상과 추적 프레임 수가 다릅니다.')
        rates.append(float(Fraction(stream['avg_frame_rate'])))
    if rates[0]<=0 or rates[0]!=rates[1]:raise ValueError('천·손 검수 영상의 재생 속도가 다릅니다.')
    return {'episode': ep, 'frames': meta['frame_num'], 'fps': rates[0],
            'basis': state['token'], 'approval': state,
            'qc_status': qc['status'] if qc else 'not_available',
            'events': qc['events'] if qc else [], 'has_qc': qc is not None,
            'errors': qc.get('errors', []) if qc else [], 'report': report}


def tracking_decide(review, project, ep, data):
    with episode_lock(project, ep):
        tracking, case = tracking_context(project, ep)
        current = tracking_inspect(project, ep)
        if current['approval']['status'] == 'approved':
            raise ValueError('이미 승인됐습니다. 상태를 새로 확인하세요.')
        if not data.get('basis') or data['basis'] != current['basis']:
            raise ValueError('검수 중 추적 결과 또는 입력이 변경됐습니다. 다시 불러오세요.')
        decision = data.get('decision')
        views = data.get('checked_views', [])
        if decision == 'approve' and (len(views) != 8 or any(v is not True for v in views)):
            raise ValueError('천·손 각각 4개 카메라의 추적 검수 완료를 확인하세요.')
        # Legacy review expects anomaly checks when QC exists; otherwise eight views.
        checked = data.get('checked', []) if current['has_qc'] else views
        result = tracking.decide(case, {'approve':'approved','hold':'held'}.get(decision, ''),
                                 str(data.get('operator', '')), checked, str(data.get('note', '')),
                                 data['basis'], mode='human')
        return {'status': result['status'], 'decision_id': result['id'],
                'message': '추적 승인 완료. Airflow가 바로(몇 초 안에) 복원 단계로 진행합니다.'
                           if result['status']=='approved' else '추적 결과를 보류했습니다. 후속 단계는 진행하지 않습니다.'}


def tracking_video(project, ep, group):
    if group not in ('cotracker', 'cotracker_hand'):
        raise ValueError('Invalid tracking group')
    tracking, case = tracking_context(project, ep)
    state = tracking.status(case)
    if not state['ready']:
        raise ValueError(state.get('reason', '추적 결과를 확인할 수 없습니다.'))
    path = case/'review'/f'{group}_review.mp4'
    if not path.is_file():
        raise ValueError('추적 검수 영상이 없습니다.')
    return {'path': str(path.resolve())}


# ---- 검수 대기열 전용 해시 캐시 ----
# 대기열(queue)은 모든 에피소드의 승인·추적 상태를 원래 검증 코드 그대로 확인합니다. 그 검증이 매번 수십만 개 파일을
# sha256으로 다시 읽어 16초 이상 걸렸습니다(UI 대기 한도 15초 초과 → 작업 현황이 멈춤).
# 파일의 크기·수정 시각·inode·ctime이 그대로면 지난번 sha256을 다시 씁니다. 검증 로직 자체는 바꾸지 않고,
# 실제 단계 진행(승인 확인·추적·복원)은 이 캐시를 쓰지 않습니다.
def queue_digest_cache():
    import os, sqlite3, stat as stat_mod
    import resume_steps
    folder = Path(os.environ.get('KAIST_REVIEW_CACHE_DIR') or Path(__file__).resolve().parent.parent/'worker/review_cache')
    known, seen, fresh = {}, set(), {}
    db = None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(folder/'queue_digests.sqlite', timeout=5)
        db.execute('CREATE TABLE IF NOT EXISTS digests (path TEXT PRIMARY KEY,size INTEGER,mtime INTEGER,ino INTEGER,ctime INTEGER,sha TEXT)')
        known = {r[0]: r[1:] for r in db.execute('SELECT path,size,mtime,ino,ctime,sha FROM digests')}
    except (OSError, sqlite3.Error):
        db = None
    original_digest, original_snapshot = resume_steps.digest, resume_steps.snapshot

    def digest_stat(name, st):
        key = (st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)
        seen.add(name)
        hit = known.get(name)
        if hit and tuple(hit[:4]) == key:
            return hit[4]
        with open(name, 'rb') as f:
            sha = hashlib.file_digest(f, 'sha256').hexdigest()
        # 읽는 동안 바뀐 파일은 기록하지 않습니다.
        after = os.stat(name)
        if (after.st_size, after.st_mtime_ns, after.st_ino, after.st_ctime_ns) == key:
            known[name] = fresh[name] = (*key, sha)
        return sha

    def digest(p):
        name = os.fspath(p)
        return digest_stat(name, os.stat(name))

    def snapshot(paths, root):
        # resume_steps.snapshot과 같은 결과(상대 경로 → sha256)를 돌려줍니다.
        base = str(Path(root)); prefix = base.rstrip('/') + '/'
        result = {}
        def add(name):
            try:
                st = os.stat(name)
            except OSError:
                return
            if not stat_mod.S_ISREG(st.st_mode):
                return
            rel = name[len(prefix):] if name.startswith(prefix) else str(Path(name).relative_to(root))
            result[rel] = digest_stat(name, st)
        for p in paths:
            p = Path(p)
            if not p.exists():
                raise ValueError('Missing checkpoint output: ' + str(p))
            if p.is_dir():
                for folder_name, dirs, files in os.walk(str(p), followlinks=True):
                    for name in sorted(files):
                        add(os.path.join(folder_name, name))
            else:
                add(str(p))
        return result

    resume_steps.digest, resume_steps.snapshot = digest, snapshot
    for module in list(sys.modules.values()):
        if getattr(module, 'digest', None) is original_digest:
            module.digest = digest
        if getattr(module, 'snapshot', None) is original_snapshot:
            module.snapshot = snapshot

    def save():
        if db is None:
            return
        try:
            stale = [(name,) for name in known if name not in seen]
            if fresh or stale:
                with db:
                    db.executemany('INSERT OR REPLACE INTO digests VALUES(?,?,?,?,?,?)', [(name, *row) for name, row in fresh.items()])
                    db.executemany('DELETE FROM digests WHERE path=?', stale)
            db.close()
        except sqlite3.Error:
            pass
    return save


def queue_items(review, project):
    try:
        save_digests = queue_digest_cache()
    except Exception:
        save_digests = None  # 캐시를 못 쓰면 예전처럼 전부 다시 읽습니다.
    try:
        return scan_queue(review, project)
    finally:
        if save_digests:
            save_digests()


JOBS = Path(__file__).resolve().parent.parent / 'worker' / 'jobs'


def sam3_busy_episodes(max_age=6 * 3600):
    """SAM3 작업(자동 정리 포함)이 아직 끝나지 않은 에피소드. state.json은 손·물체 계산이 끝나면 바로
    mask_review_pending이 되지만, 그 뒤 빈 마스크 채우기·손목·빈틈·겹침 정리가 끝나 Worker 작업이 성공으로 바뀌기 전까지는
    마스크를 수정할 수 없습니다(mask_editor.idle()). 그동안은 검수 목록·알림에 넣지 않습니다.
    작업 폴더가 수천 개라 status.json이 최근(max_age)에 바뀐 것만 읽습니다(실행·대기 중인 작업은 시작할 때 status.json을 씀)."""
    busy, now = set(), time.time()
    try:
        entries = list(os.scandir(JOBS))
    except OSError:
        return busy
    for entry in entries:
        try:
            if now - os.stat(os.path.join(entry.path, 'status.json')).st_mtime > max_age:
                continue
            status = json.loads(Path(entry.path, 'status.json').read_text())
            if status.get('stage') != 'sam3' or status.get('state') not in ('queued', 'running'):
                continue
            busy.add(json.loads(Path(entry.path, 'request.json').read_text())['episode'])
        except (OSError, ValueError, KeyError):
            continue
    return busy


def scan_episode(review, project, prepared, busy):
    """에피소드 하나의 검수 항목(마스크·추적)."""
    items, ep = [], prepared.name
    if not (prepared/'metadata.json').is_file():
        return items
    frames = json.loads((prepared/'metadata.json').read_text())['frame_num']
    d = review.root(project, ep)
    if (d/'state.json').is_file():
        state = json.loads((d/'state.json').read_text())
        if state.get('status') == 'mask_review_pending' and ep not in busy:
            approval = review.approval_summary(project, ep)
            items.append({'episode':ep, 'stage':'mask', 'frames':frames,
                          'status':approval['status'], 'ready':True,
                          'label':'마스크 검수', 'events':0})
    tracking, case = tracking_context(project, ep)
    if case.is_dir() and (case/'review/tracking_report.json').is_file():
        state = tracking.status(case)
        qc_path = case/'qc/report.json'
        qc = json.loads(qc_path.read_text()) if qc_path.exists() else {}
        items.append({'episode':ep, 'stage':'tracking', 'frames':frames,
                      'status':state['status'], 'ready':state['ready'],
                      'reason':state.get('reason', ''), 'label':'추적 검수',
                      'events':len(qc.get('events', []))})
    return items


def scan_queue(review, project):
    """모든 에피소드의 검수 목록. 훑는 동안 승인(폴더 이동)·로컬 정리로 한 에피소드의 파일이 사라지거나 깨져 있어도
    나머지 목록은 그대로 보여 줍니다(한 번 다시 읽고, 그래도 안 되면 그 에피소드만 건너뜀)."""
    items = []
    busy = sam3_busy_episodes()
    for prepared in sorted((project/'03_prepared').glob('ep_*')):
        for attempt in (0, 1):
            try:
                items += scan_episode(review, project, prepared, busy)
                break
            except Exception as ex:
                if attempt:
                    print(f'검수 목록: {prepared.name} 건너뜀: {ex!r}', file=sys.stderr)
                else:
                    time.sleep(0.2)
    return {'reviews': items}


def hex_colors(object_color, hand_color):
    # 'rrggbb' 형식만 받습니다. 잘못된 값은 무시하고 기본 색을 씁니다.
    out = {}
    for obj, value in ((0, object_color), (1, hand_color)):
        if re.fullmatch(r'[0-9a-fA-F]{6}', value or ''):
            out[obj] = tuple(int(value[i:i+2], 16) for i in (0, 2, 4))
    return out


def image_args(a, basis_ttl=0):
    review, project, ep = context(a.config, a.episode)
    return image(review, project, ep, a.cam, a.frame, a.mode, hex_colors(a.object_color, a.hand_color), basis_ttl)


def serve_one(conn):
    conn.settimeout(IMAGE_WAIT_SEC)
    with conn, conn.makefile('rb') as f:
        argv = json.loads(f.readline())
        try:
            ok, value = True, image_args(parser().parse_args(argv), basis_ttl=5)
        except Exception as ex:
            ok, value = False, (str(ex) + '\n').encode()
        conn.sendall(json.dumps({'ok': ok, 'size': len(value)}).encode() + b'\n' + value)


def serve(path):
    """사진 상주 프로세스 IMAGE_SERVERS개. 같은 경로에는 한 벌만 뜹니다(파일 잠금)."""
    import socket
    with open(path + '.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with socket.socket(socket.AF_UNIX) as s:
            Path(path).unlink(missing_ok=True)
            s.bind(path);s.listen(64);s.settimeout(IMAGE_IDLE_SEC)
            children = []
            for _ in range(IMAGE_SERVERS - 1):
                pid = os.fork()
                if not pid:
                    children = None
                    break
                children.append(pid)
            while True:
                try:
                    conn, _ = s.accept()
                except TimeoutError:
                    break
                try:
                    serve_one(conn)
                except (OSError, ValueError):  # 요청한 쪽이 먼저 끊음
                    pass
            if children is None:
                os._exit(0)
            for pid in children:
                os.waitpid(pid, 0)
            Path(path).unlink(missing_ok=True)


def parser():
    p = argparse.ArgumentParser();p.add_argument('action', choices=['inspect','image','serve','decision','queue','tracking_inspect','tracking_decision','tracking_video'])
    p.add_argument('--config',required=True);p.add_argument('--episode',default='')
    p.add_argument('--cam',type=int);p.add_argument('--frame',type=int);p.add_argument('--mode',default='overlay');p.add_argument('--group')
    p.add_argument('--object-color',default='');p.add_argument('--hand-color',default='')
    p.add_argument('--socket')
    return p


if __name__ == '__main__':
    a = parser().parse_args()
    if a.action == 'serve':
        serve(a.socket);sys.exit(0)
    try:
        review, project, ep = context(a.config,a.episode)
        if a.action == 'queue':
            print(json.dumps(queue_items(review,project),ensure_ascii=False))
        elif a.action == 'tracking_inspect':
            print(json.dumps(tracking_inspect(project,ep),ensure_ascii=False))
        elif a.action == 'tracking_decision':
            print(json.dumps(tracking_decide(review,project,ep,json.load(sys.stdin)),ensure_ascii=False))
        elif a.action == 'tracking_video':
            print(json.dumps(tracking_video(project,ep,a.group)))
        elif a.action == 'image':
            sys.stdout.buffer.write(image_args(a))
        else:
            result = inspect(review,project,ep) if a.action == 'inspect' else decide(review,project,ep,json.load(sys.stdin))
            print(json.dumps(result,ensure_ascii=False))
    except Exception as ex:
        print(str(ex), file=sys.stderr);sys.exit(1)
