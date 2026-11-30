"""실패한 3D 복원·MANO 단계의 로그에서 사람이 읽을 실패 이유를 찾습니다.

단계 작업(job.log)에는 '중단: 16 · align 실패 · <세부 로그 경로>'만 남고 실제 오류는 세부 로그에 있습니다.
여러 번 실행한 로그는 이어 붙으므로 항상 마지막 시도만 봅니다.
advice: retry = 다시 실행하면 되는 일시 문제 · delete = 다시 해도 같은 결과라 확인 후 제거할 것 · check = 사람이 로그를 확인
"""
import re
from pathlib import Path

_ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
TAIL = 200_000      # 세부 로그는 끝부분만 읽습니다
LOG_LINES = 40

_ERROR = re.compile(r'^(?:[\w.]*(?:Error|Exception|Interrupt|error)\b|AssertionError|중단:).*')
# 순서대로 처음 맞는 것. (종류, 조언, 문구, 패턴)
COMMON = [
    ('gpu_memory', 'retry', 'GPU 메모리 부족(다른 작업·마법봉과 겹침)', r'OutOfMemoryError|CUDA out of memory|CUDA error: out of memory'),
    ('network', 'retry', '인터넷 접속 오류(GitHub 등 외부 서버)', r'HTTP Error \d+|urlopen error|URLError|ConnectionError|Gateway Time-out|모델을 찾으러 인터넷에 접속'),
    ('contract', 'check', '입력·코드·승인이 바뀜(단계 초기화 후 다시 실행)', r'(?:입력|코드|계약|승인|결과)[^\n]{0,40}변경|Code/config changed'),
    ('hand_frames', 'delete', '손 보정에 쓸 프레임 부족(손이 잘 보이지 않음)', r'Too few geometrically consistent'),
    ('disk', 'check', '디스크 공간 부족', r'No space left on device'),
]
ALIGN = [
    ('align_mesh', 'delete', '정렬 실패: 3D 메시 변형 계산 불가(메시에 떨어진 조각 등)', r'Failed to build solver'),
    ('align_points', 'delete', '정렬 실패: 사진과 3D 메시에서 맞춘 점 부족', r'solvePnP|npoints'),
]


def last_attempt(text, mark):
    """이어 붙은 로그의 마지막 시도와 시도 횟수."""
    parts = re.split(mark, text, flags=re.M)
    return parts[-1], max(1, len(parts) - 1)


def clean(text):
    lines = [_ANSI.sub('', l).rstrip() for l in re.split(r'[\r\n]', text)]
    # 진행 막대(tqdm)와 경고는 이유를 찾는 데 필요 없습니다.
    return [l for l in lines if l.strip() and not re.search(r'\d+%\||it/s|s/it|Warning:', l)]


def sub_log(job, work, episode):
    """'중단: … · <경로>.log'가 가리키는 세부 로그. 이 에피소드의 3D 작업 폴더 안에 있는 것만 읽습니다."""
    found = re.findall(r'중단: [^\n]*?(/\S+\.log)', job)
    if not found or not work:
        return None, ''
    path = Path(found[-1])
    try:
        root = (Path(work) / '06_reconstruction' / episode).resolve()
        real = path.resolve()
        if not real.is_relative_to(root):
            return path.stem, ''
        with real.open('rb') as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - TAIL))
            return path.stem, f.read().decode(errors='replace')
    except OSError:
        return path.stem, ''


def explain(job, work, episode):
    job = last_attempt(_ANSI.sub('', job or ''), r'^WORKER stage=')[0]
    step, text = sub_log(job, work, episode)
    tries = 1
    if text:
        text, tries = last_attempt(_ANSI.sub('', text), r'^=== (?=\d)')
    lines = clean(text)
    errors = [l for l in lines if _ERROR.match(l)] or [l for l in clean(job) if l.startswith('중단:')]
    # 실행 중 잡아서 넘긴 앞쪽 오류가 이유로 보이지 않게 마지막 오류 몇 줄에서만 찾습니다.
    source = '\n'.join(errors[-3:])
    is_align = bool(step and step.endswith('align'))
    out = {'kind': 'unknown', 'advice': 'check', 'text': '원인을 자동으로 구분하지 못함', 'detail': '', 'step': step or '', 'tries': tries,
           'log': (lines or clean(job))[-LOG_LINES:]}
    hit = next(((k, a, t) for k, a, t, p in COMMON + (ALIGN if is_align else []) if re.search(p, source)), None)
    if hit:
        out.update(kind=hit[0], advice=hit[1], text=hit[2])
    elif is_align:
        out.update(kind='align_other', text='정렬 실패: 분류되지 않은 오류')
    elif text and not any(_ERROR.match(l) for l in lines):
        out.update(kind='crash', advice='retry', text='오류 문구 없이 종료됨(일시적인 프로그램 충돌)')
    detail = []
    if is_align:
        for label, pattern, fmt in (('맞춘 점 {}개', r'matched point number (\d+)', str), ('재투영 오차 {}px', r'Reprojection Error: ([\d.]+)', lambda v: f'{float(v):.1f}')):
            m = re.findall(pattern, text)
            if m:
                detail.append(label.format(fmt(m[-1])))
    if not hit and errors:
        detail.append(errors[-1][:160])
    if tries > 1:
        detail.append(f'이 단계 {tries}번째 시도')
    out['detail'] = ' · '.join(detail)
    return out

