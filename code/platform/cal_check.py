"""보정값(캘) 이상 알림: 각 PC의 RAW 전처리 점검(worker/app/dags/cal_check.py)이 NAS에 남긴 보고를 보여 줍니다.

NAS cal_check/
  reference.json · reference.jpg              기준 보정과 정상 예시 그림
  reports/<회차>/<RAW>/cal_check.json ...     이상이 나온 RAW(회차 = extrinsics.json sha256 앞 12자리)
  decisions/<회차>.json                        사람이 확인한 결과(normal: 정상, bad: 캘 오류로 기록만, ignored: 무시 — 알림·적용 안 함) + 이름·시각
  applied/<회차>.json                          캘 오류 확정 → 제안값 일괄 적용 기록(대상·배율·이름). Worker(cal_apply.py)도 이 기록을 보고
                                               전처리만 끝난 실행과 나중에 들어온 같은 회차 RAW에 같은 보정을 적용합니다.
  raw_backup/<RAW>/extrinsics.json             고치기 전 RAW 원본
  stale/<회차>/<에피소드>.json                 옛 캘값으로 이미 만들어진 결과(Worker가 저장 단계에서 기록)

보정은 회차마다 한 번이라 회차 단위로 묶어 보여 주고 확인·적용도 회차 단위로 합니다. 작업자가 그림을 보고 적용하고, 되돌리기는 관리자가 합니다.
"""
import hashlib, json, os, re, secrets, shutil, statistics, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
import fleet

SESSION = re.compile(r'[0-9a-f]{12}')
FILES = {'cal_current.jpg': 'image/jpeg', 'cal_suggested.jpg': 'image/jpeg', 'cal_suggested_extrinsics.json': 'application/json'}
CACHE_S = 15
_cache = [0.0, []]
_reports = {}   # 보고 파일 → 내용. 회차당 수백 개라 한 번 읽은 것은 기억합니다(대표 보고만 매번 확인).


def root():
    return Path(os.environ.get('KAIST_CAL_CHECK_DIR') or fleet.CONTROL / 'cal_check')


def read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def brief(rec, session):
    """화면에 보낼 적용 기록 요약"""
    if not rec:
        return None
    try:
        old = sorted(n[:-5] for n in os.listdir(root() / 'stale' / session) if n.endswith('.json') and not n.startswith('.'))
    except OSError:
        old = []
    return {k: rec.get(k) for k in ('state', 'factor', 'by', 'at', 'updated', 'total', 'finished')} | {'count': len(rec['items']), 'errors': rec['errors'][:5], 'stale': old,
            'stuck': rec['state'] == 'running' and time.time() - (rec.get('updated') or 0) > 120}


def sessions(fresh=False):
    """이상 회차 목록(최근 것부터). 대표 보고 = 가장 먼저 걸린 RAW."""
    if not fresh and time.monotonic() - _cache[0] < CACHE_S:
        return _cache[1]
    out = []
    try:
        dirs = [d for d in (root() / 'reports').iterdir() if SESSION.fullmatch(d.name)]
    except OSError:
        dirs = []
    for d in dirs:
        try:
            names = sorted(p.name for p in d.iterdir() if fleet.RAW_NAME.fullmatch(p.name))
        except OSError:
            continue
        reports = []
        for n in names:
            key = str(d / n)
            rep = read(d / n / 'cal_check.json') if not reports or key not in _reports else _reports[key]
            if rep:
                _reports[key] = rep; reports.append((n, rep))
        if not reports:
            continue
        name, rep = reports[0]
        out.append({'session': d.name, 'raws': [n for n, _ in reports], 'pcs': sorted({r['pc'] for _, r in reports if r.get('pc')}),
                    'first': name, 'at': max(r.get('at') or 0 for _, r in reports), 'report': rep,
                    'files': [f for f in FILES if (d / name / f).is_file()], 'decision': read(root() / 'decisions' / f'{d.name}.json'), 'applied': brief(read(applied_path(d.name)), d.name)})
    out.sort(key=lambda s: -s['at'])
    _cache[:] = [time.monotonic(), out]
    return out


def raw_root():
    """RAW 원본 폴더(쓰기용). UI의 /data/raw는 읽기 전용 마운트라 NAS 경로를 직접 씁니다."""
    return Path(os.environ.get('KAIST_CAL_RAW_ROOT') or Path(os.environ.get('NAS_MOUNT', '/mnt/kaist-data')) / 'rgbd_raw')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def corrected(data, factor):
    """extrinsics.json 바이트 → 이동(T)만 factor배 한 바이트. worker/app/dags/cal_apply.py와 같아야 합니다(시험으로 확인)."""
    d = json.loads(data)
    for t in d['transforms'].values():
        t['T'] = [[v * factor for v in row] if isinstance(row, list) else row * factor for row in t['T']]
    return json.dumps(d, indent=2).encode()


def replace_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.cal-tmp')
    tmp.write_bytes(data)
    if path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def write(path, d):
    replace_bytes(path, json.dumps(d, ensure_ascii=False, indent=1).encode())


def applied_path(session):
    return root() / 'applied' / f'{session}.json'


def find(session):
    return next((s for s in sessions(fresh=True) if s['session'] == session), None)


def applicable(session):
    """(회차 sha256, 배율) 또는 왜 일괄 적용할 수 없는지(HTTPException)"""
    reports = [r for r in (read(p / 'cal_check.json') for p in sorted((root() / 'reports' / session).iterdir()) if fleet.RAW_NAME.fullmatch(p.name)) if r]
    if not reports:
        raise HTTPException(404, '보고가 없습니다. 새로고침하세요.')
    digests = {r['extrinsics_sha256'] for r in reports}
    sug = [r.get('suggestion') for r in reports]
    if len(digests) != 1 or not all(sug):
        raise HTTPException(409, '거리 배율로 고칠 수 없는 문제입니다. 관리자에게 알려 주세요.')
    if any(x['basis'] != 'reference' for x in sug):
        raise HTTPException(409, '깊이로 추정한 제안(오차 ±3%)은 일괄 적용할 수 없습니다. 관리자에게 알려 주세요.')
    f = statistics.median(x['factor'] for x in sug)
    if not 0.6 < f < 1.6 or any(abs(x['factor'] / f - 1) > 0.003 for x in sug):
        raise HTTPException(409, 'RAW마다 제안값이 다릅니다. 관리자에게 알려 주세요.')
    worse = [r['raw'] for r, x in zip(reports, sug) if not x.get('overlap_share') or x['overlap_share'] <= r['overlap_share']]
    low = [r['raw'] for r, x in zip(reports, sug) if not x.get('overlap_mm') or x['overlap_mm'] > 4.0 or x['overlap_share'] < 80]
    # 11-25·26 오류 RAW 218개 중 1개는 제안값을 적용해도 78%였습니다(장면 탓) → 5개당 1개까지는 기준 미달을 허용합니다.
    if worse or len(low) > len(reports) // 5:
        raise HTTPException(409, '제안값을 적용해도 정렬이 정상이 되지 않는 RAW가 있습니다: ' + ', '.join((worse or low)[:3]) + '. 관리자에게 알려 주세요.')
    return digests.pop(), f


def raws_with(digests):
    """{RAW: sha256} — extrinsics.json이 digests 중 하나와 같은 RAW 원본.
    RAW 수천 개를 하나씩 읽으면 NAS 왕복 때문에 15초 넘게 걸려(12-07, 3440개) 버튼이 먹통처럼 보였습니다 → 여러 개를 동시에 읽습니다(0.8초)."""
    def one(n):
        try:
            return n, sha((raw_root() / n / 'extrinsics.json').read_bytes())
        except OSError:
            return n, None
    names = [n for n in sorted(os.listdir(raw_root())) if fleet.RAW_NAME.fullmatch(n)]
    with ThreadPoolExecutor(16) as ex:
        return {n: h for n, h in ex.map(one, names) if h in digests}


def finished(raws):
    """이미 NAS 최종 결과가 있는 RAW"""
    out = set(); base = Path(os.environ.get('NAS_MOUNT', '/mnt/kaist-data')) / 'results'
    try:
        for target in [t for pc in base.iterdir() if pc.is_dir() for t in pc.iterdir() if t.is_dir()]:
            out |= {m.group(0) for n in ([target.name] + os.listdir(target) if target.name.startswith('ep_') else os.listdir(target)) for m in [fleet.RAW_NAME.match(n)] if m}
    except OSError:
        pass
    return sorted(out & set(raws))


_running = set()
_run_lock = threading.Lock()


def run_apply(session):
    """확정 기록(applied)대로 NAS RAW를 고칩니다. 중간에 끊겨도 다시 부르면 남은 것만 이어서 합니다."""
    path = applied_path(session)
    try:
        rec = read(path); done = {i['raw'] for i in rec['items']}; last = time.time()
        for n in raws_with({rec['sha256']}):
            f = raw_root() / n / 'extrinsics.json'; data = f.read_bytes()
            if sha(data) != rec['sha256']:
                continue
            backup = root() / 'raw_backup' / n / 'extrinsics.json'
            if not backup.exists():
                replace_bytes(backup, data)
            if sha(backup.read_bytes()) != rec['sha256']:
                rec['errors'].append({'raw': n, 'error': '백업이 현재 RAW와 다름'}); continue
            new = corrected(data, rec['factor']); replace_bytes(f, new)
            if sha(f.read_bytes()) != sha(new):
                rec['errors'].append({'raw': n, 'error': '저장 확인 실패'}); continue
            if n not in done:
                rec['items'].append({'raw': n, 'old': rec['sha256'], 'new': sha(new)})
            if time.time() - last > 2:
                rec['updated'] = last = time.time(); write(path, rec)
        # 중간에 끊겼다 이어서 한 경우까지 포함해, 실제로 고쳐진 RAW(백업 있음)를 다시 셉니다.
        new = sha(corrected((root() / 'raw_backup' / rec['items'][0]['raw'] / 'extrinsics.json').read_bytes(), rec['factor'])) if rec['items'] else None
        rec['items'] = [{'raw': n, 'old': rec['sha256'], 'new': new} for n in (raws_with({new}) if new else {}) if (root() / 'raw_backup' / n / 'extrinsics.json').is_file()]
        rec.update(state='done', updated=time.time()); write(path, rec)
    except Exception as e:
        print('캘 일괄 적용 실패:', session, e, flush=True)
        rec = read(path)
        if rec:
            rec['errors'].append({'raw': '', 'error': str(e)[:200]}); rec['updated'] = 0; write(path, rec)
    finally:
        with _run_lock:
            _running.discard(session)
        _cache[0] = 0.0


def start(session):
    with _run_lock:
        if session in _running:
            return
        _running.add(session)
    threading.Thread(target=run_apply, args=(session,), name='kaist-cal-apply', daemon=True).start()


class Target(BaseModel):
    session: str = Field(pattern=r'^[0-9a-f]{12}$')


class Decision(BaseModel):
    session: str = Field(pattern=r'^[0-9a-f]{12}$')
    decision: str = Field(pattern=r'^(normal|bad|open)$')
    note: str = Field(default='', max_length=500)


def install(app, guard, access):
    @app.get('/api/cal-check')
    def cal_list(req: Request):
        guard(req); access.user(req)
        ref = read(root() / 'reference.json')
        return {'sessions': sessions(), 'reference': ref and {k: ref.get(k) for k in ('raw', 'overlap_mm', 'overlap_share')}}

    @app.get('/api/cal-check/file/{session}/{name}')
    def cal_file(session: str, name: str, req: Request):
        guard(req); access.user(req)
        if session == 'reference' and name == 'reference.jpg':
            path, media = root() / 'reference.jpg', 'image/jpeg'
        else:
            if not SESSION.fullmatch(session) or name not in FILES:
                raise HTTPException(404, '파일이 없습니다.')
            s = next((x for x in sessions() if x['session'] == session), None)
            if not s:
                raise HTTPException(404, '보고가 없습니다.')
            path, media = root() / 'reports' / session / s['first'] / name, FILES[name]
        if not path.is_file():
            raise HTTPException(404, '파일이 없습니다.')
        return FileResponse(path, media_type=media, headers={'Cache-Control': 'private, max-age=300'})

    @app.post('/api/cal-check/decision')
    def cal_decide(data: Decision, req: Request):
        guard(req); user = access.user(req)
        if not any(s['session'] == data.session for s in sessions(fresh=True)):
            raise HTTPException(404, '보고가 없습니다. 새로고침하세요.')
        if read(applied_path(data.session)):
            raise HTTPException(409, '이미 일괄 적용한 회차입니다. 바꾸려면 관리자가 되돌려야 합니다.')
        path = root() / 'decisions' / f'{data.session}.json'
        if (read(path) or {}).get('decision') == 'ignored':
            access.admin(req)
        if data.decision == 'open':
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
            tmp.write_text(json.dumps({'decision': data.decision, 'by': user['name'], 'role': user['role'], 'at': time.time(), 'note': data.note}, ensure_ascii=False))
            os.replace(tmp, path)
        access.audit(req, f'cal-check {data.session} {data.decision}')
        _cache[0] = 0.0
        return {'ok': True}

    @app.get('/api/cal-check/targets/{session}')
    def cal_targets(session: str, req: Request):
        """일괄 적용 전 확인: 대상 RAW 수와 이미 결과가 있는 RAW"""
        guard(req); access.user(req)
        if not SESSION.fullmatch(session):
            raise HTTPException(404, '보고가 없습니다.')
        digest, f = applicable(session); raws = raws_with({digest})
        return {'factor': f, 'raws': list(raws), 'finished': finished(raws)}

    @app.post('/api/cal-check/apply')
    def cal_apply(data: Target, req: Request):
        """캘 오류 확정 + 제안값 일괄 적용(작업자 가능). NAS RAW 원본을 백업하고 이동(T)만 고칩니다."""
        guard(req); user = access.user(req); path = applied_path(data.session); rec = read(path)
        if rec:
            if rec['state'] == 'running' and time.time() - (rec.get('updated') or 0) > 120:
                start(data.session); return {'ok': True, 'resumed': True}
            raise HTTPException(409, '이미 적용했거나 적용 중입니다. 새로고침하세요.')
        if (read(root() / 'decisions' / f'{data.session}.json') or {}).get('decision') == 'ignored':
            raise HTTPException(409, '무시하기로 한 회차입니다. 적용하려면 관리자가 먼저 확인 취소를 하세요.')
        digest, f = applicable(data.session); raws = raws_with({digest})
        rec = {'state': 'running', 'session': data.session, 'sha256': digest, 'factor': f, 'raw_root': str(raw_root()), 'by': user['name'], 'role': user['role'],
               'at': time.time(), 'updated': time.time(), 'total': len(raws), 'finished': finished(raws), 'items': [], 'errors': []}
        path.parent.mkdir(parents=True, exist_ok=True)
        try:   # 두 PC에서 동시에 눌러도 한 번만
            with open(path, 'x') as h:
                json.dump(rec, h, ensure_ascii=False)
        except FileExistsError:
            raise HTTPException(409, '다른 화면에서 방금 적용을 시작했습니다.')
        write(root() / 'decisions' / f'{data.session}.json', {'decision': 'applied', 'by': user['name'], 'role': user['role'], 'at': time.time(), 'note': ''})
        access.audit(req, f'cal-check {data.session} apply x{f} ({len(raws)} RAW)')
        _cache[0] = 0.0; start(data.session)
        return {'ok': True, 'total': len(raws)}

    @app.post('/api/cal-check/revert')
    def cal_revert(data: Target, req: Request):
        """일괄 적용 되돌리기(관리자): 이 적용이 고친 RAW만 원본으로. 3D 시작 전 전처리 파일은 Worker가 3D 시작 때 되돌립니다."""
        guard(req); user = access.admin(req); path = applied_path(data.session); rec = read(path)
        if not rec:
            raise HTTPException(404, '적용 기록이 없습니다.')
        if rec['state'] == 'running' and (data.session in _running or time.time() - (rec.get('updated') or 0) <= 120):
            raise HTTPException(409, '적용이 끝난 뒤 되돌리세요.')
        rec['state'] = 'reverting'; write(path, rec)   # 이때부터 Worker는 이 보정을 쓰지 않습니다.
        left = []; new = sha(corrected((root() / 'raw_backup' / rec['items'][0]['raw'] / 'extrinsics.json').read_bytes(), rec['factor'])) if rec['items'] else ''
        for n in raws_with({new} if new else set()):   # 나중에 Worker가 고친 같은 회차 RAW도 함께
            backup = root() / 'raw_backup' / n / 'extrinsics.json'
            try:
                data_ = backup.read_bytes()
                if sha(data_) != rec['sha256']:
                    raise OSError('백업 불일치')
                replace_bytes(raw_root() / n / 'extrinsics.json', data_)
            except OSError as e:
                left.append(f'{n}: {e}')
        if left:
            raise HTTPException(500, '되돌리지 못한 RAW가 있습니다: ' + ', '.join(left[:3]))
        os.replace(path, path.with_name(f'{data.session}.reverted-{int(time.time())}.json'))
        (root() / 'decisions' / f'{data.session}.json').unlink(missing_ok=True)
        access.audit(req, f'cal-check {data.session} revert'); _cache[0] = 0.0
        return {'ok': True}

    @app.get('/assets/cal-check.js')
    def cal_script(req: Request):
        guard(req)
        return FileResponse(Path(__file__).parent / 'cal-check.js', media_type='application/javascript', headers={'Cache-Control': 'no-store'})
