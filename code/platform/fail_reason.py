"""실패한 3D 복원·MANO 단계의 로그에서 사람이 읽을 실패 이유를 찾습니다.

실제 오류가 남는 곳은 세 가지입니다.
- 세부 로그: 단계 기록(job.log)에는 '중단: 16 · align 실패 · <세부 로그 경로>'만 남습니다.
- 단계 기록: 중간 검사·상위 실행기·결과 검사·최종 저장의 오류(뒤에 'Command … non-zero' 같은 포장 문구가 붙음).
- '중단: …' 문구 자체: 단계 스크립트가 시작 전에 멈춘 경우.
여러 번 실행한 로그는 이어 붙으므로 항상 마지막 시도만 봅니다.
advice: retry = 다시 실행하면 되는 일시 문제 · delete = 다시 해도 같은 결과라 확인 후 제거할 것 · check = 사람이 로그를 확인
"""
import re
from pathlib import Path

_ANSI = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
TAIL = 200_000      # 세부 로그는 끝부분만 읽습니다
LOG_LINES = 40

_TRACE = re.compile(r'^\s*Traceback \(most recent call last\)')
_ERROR = re.compile(r'^(?:[\w.]*(?:Error|Exception|Interrupt|error)\b|중단:)')
_NATIVE = re.compile(r'Segmentation fault|core dumped|^Fatal Python error|^terminate called|^Aborted|^Killed')
# 실제 오류를 감싼 문구라 이유가 될 수 없는 줄(신호로 죽은 것은 이유가 됨)
_WRAPPER = re.compile(r"^(?:중단: |subprocess\.CalledProcessError: )Command '(?!.*died with <Signals)|^subprocess\.CalledProcessError: ")

# 위에서부터 처음 맞는 것: (종류, 조언, 문구, 패턴, 세부 로그 단계 이름 패턴 또는 None=모든 단계)
RULES = [
    ('gpu_memory', 'retry', 'GPU 메모리 부족(다른 작업·마법봉과 겹침)', r'OutOfMemoryError|(?i:cuda[^\n]*\n?[^\n]*out of memory)|cudaMalloc', None),
    ('gpu_missing', 'check', 'GPU를 인식하지 못함(드라이버·컨테이너 확인)', r'CUDA GPU unavailable|No CUDA GPUs|Found no NVIDIA', None),
    ('gpu_error', 'retry', 'GPU 계산 오류(일시적일 수 있음)', r'CUSOLVER|cusolver|cuDNN|CUDNN|(?:CUDA|Cuda) error|CUDA kernel errors', None),
    ('disk', 'check', '디스크 공간 부족', r'No space left on device|Disk quota exceeded', None),
    ('ram', 'retry', 'PC 메모리(RAM) 부족', r'MemoryError|Unable to allocate|Cannot allocate memory|std::bad_alloc', None),
    ('nas_source', 'retry', '저장하는 동안 원본이 바뀜', r'Source changed during upload', None),
    ('nas_exists', 'check', 'NAS에 같은 이름의 다른 결과가 이미 있음', r'Existing NAS result differs', None),
    ('nas', 'retry', 'NAS 연결·읽기·쓰기 오류(연결 확인 후 다시 실행)', r'NAS is not mounted|NAS가 연결|NAS 작업 폴더의 마운트|Stale file handle|Input/output error|Host is down|Read-only file system', None),
    ('network', 'retry', '인터넷 접속 오류(GitHub 등 외부 서버)', r'HTTP Error \d+|urlopen error|URLError|ConnectionError|Gateway Time-out|모델을 찾으러 인터넷에 접속', None),
    ('profile', 'check', '손 형상 프로필 문제', r'손 형상 프로필|Shape profile|shape profile', None),
    ('contract', 'check', '입력·코드·승인이 바뀜(단계 초기화 후 다시 실행)',
     r'(?:입력|코드|계약|승인|결과|알고리즘|QC)[^\n]{0,40}변경|오래되었거나|다른 승인본|승인본과 다름|Code/config changed|code changed|settings changed|arguments differ|mismatch; use|Legacy checkpoint|Approved masks changed|does not match the frozen|Reference target mismatch', None),
    ('review', 'check', '검수·승인이 필요함', r'검수 승인이 필요|승인된 마스크가 없|QC 구조 오류|검수·승인', None),
    ('busy', 'retry', '같은 작업 폴더에서 다른 작업이 실행 중이었음', r'다른 작업이 실행 중', None),
    ('order', 'check', '앞 단계가 끝나지 않음', r'완료되지 않았습니다|실행 완료 후', None),
    ('hand_frames', 'delete', '손 보정에 쓸 프레임 부족(손이 잘 보이지 않음)', r'Too few geometrically consistent', None),
    ('hand_detect', 'check', '손을 찾지 못함(HaMBA 손 검출)', r'No frame-0 prediction|Incomplete HaMBA|HaMBA frame out of range|Invalid HaMBA|HandQuery: no frame with the hand mask', None),
    ('mask', 'check', '마스크 문제(물체·손 마스크가 비었거나 없음)', r'object mask in|hand mask|SAM3 mask|expected \d+ hand IDs|mask folder missing', None),
    ('hand_fit', 'check', '손 피팅 결과가 비정상', r'bone-length change guard|Non-finite (?:shared shape|fitted shape|HaMBA camera)|HandQuery: (?:non-finite|unexpected)|Invalid rotation|Invalid MANO|Incomplete MANO|MANO hand|LinAlgError', None),
    ('align_mesh', 'delete', '정렬 실패: 3D 메시 변형 계산 불가(메시에 떨어진 조각 등)', r'Failed to build solver', r'align$'),
    ('align_points', 'delete', '정렬 실패: 사진과 3D 메시에서 맞춘 점 부족', r'solvePnP|npoints', r'align$'),
    ('shape', 'check', '3D 형상(TRELLIS) 결과 이상', r'Invalid mesh|Invalid shape alpha|No valid meshes', None),
    ('shape', 'check', '3D 형상(TRELLIS) 입력·결과 이상', r'^AssertionError', r'^11_'),
    ('points', 'check', '추적점 부족·이상', r'No visible 3D points|Invalid 3D trajectories', None),
    ('points', 'check', '추적점 부족·이상(손 추적점 30개 미만 등)', r'^AssertionError', r'^14_'),
    ('depth', 'check', '깊이·점 데이터 이상', r'Nonfinite depth|Invalid RGB-D|Incomplete processed masks', None),
    ('preview', 'retry', '검수 영상 만들기 실패', r'Preview video encode failed|fit projection', None),
    ('model', 'check', '모델을 불러오지 못함(파일 없음)', r'LocalEntryNotFoundError|OfflineModeIsEnabled|Model missing', None),
    ('file_broken', 'check', '파일이 깨짐(중간 결과·이미지)', r'BadZipFile|EOFError|UnpicklingError|JSONDecodeError|truncated|UnidentifiedImageError|ImagingCore', None),
    ('permission', 'check', '파일 권한 문제', r'PermissionError|Permission denied', None),
    ('file_missing', 'check', '필요한 파일이 없음', r'FileNotFoundError|입력 누락|Reference target missing|Missing checkpoint output|Prepared input missing', None),
    ('env', 'check', '실행 환경 문제', r'xvfb-run|ModuleNotFoundError|ImportError', None),
    ('timeout', 'retry', '시간 초과', r'TimeoutError|TimeoutExpired|timed out', None),
    ('crash', 'retry', '프로그램이 갑자기 종료됨(일시적인 충돌)', r'Segmentation fault|core dumped|Fatal Python error|terminate called|^Aborted|^Killed|died with <Signals', None),
]
# 앞선 오류를 삼키고 나오는 오류: 앞쪽 오류로 이유를 알 수 있으면 그쪽을 씁니다(TRELLIS의 Hugging Face 오류).
MASKING = {'model'}


def last_attempt(text, mark):
    """이어 붙은 로그의 마지막 시도와 시도 횟수."""
    parts = re.split(mark, text, flags=re.M)
    return parts[-1], max(1, len(parts) - 1)


def clean(text):
    lines = [_ANSI.sub('', l).rstrip() for l in re.split(r'[\r\n]', text)]
    # 진행 막대(tqdm)와 경고는 이유를 찾는 데 필요 없습니다.
    return [l for l in lines if l.strip() and not re.search(r'\d+%\||it/s|s/it|Warning:', l)]


def errors_of(lines):
    """오류 문구들(나온 순서). Traceback 뒤의 첫 문구는 이름과 관계없이 오류이고, 이어지는 줄 하나까지 붙입니다."""
    out, trace, ignored = [], False, False
    for i, line in enumerate(lines):
        if line.startswith('Exception ignored'):     # 종료 과정의 잡음(뒤따르는 Traceback 포함)
            ignored = True
            continue
        if _TRACE.match(line):
            trace = True
            continue
        if trace and (line[0].isspace() or re.match(r'[|+]', line)):
            continue
        if trace or _ERROR.match(line) or _NATIVE.search(line):
            more = lines[i + 1] if i + 1 < len(lines) else ''
            joined = not (_TRACE.match(more) or _ERROR.match(more) or more.startswith(('During handling', 'The above exception', 'WORKER ', '===')))
            if not _WRAPPER.match(line) and not (ignored and trace):
                out.append(line + ('\n' + more if more and joined and not line.startswith('중단:') else ''))
        if trace:
            trace = ignored = False
    return out


def classify(errors, step):
    """마지막 오류부터 거슬러 올라가며(최대 4개) 처음 구분되는 이유. (규칙, 그 오류)"""
    masked = None
    for error in reversed(errors[-4:]):
        rule = next((r for r in RULES if (r[4] is None or (step and re.search(r[4], step))) and re.search(r[3], error, re.M)), None)
        if rule and rule[0] in MASKING:
            masked = masked or (rule, error)
        elif rule:
            return rule, error
        elif not masked:
            return None, error      # 마지막 오류를 모르면 앞쪽(이미 처리된) 오류로 추측하지 않습니다.
    return masked or (None, '')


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
    lines = clean(text) if text else clean(job)
    is_align = bool(step and step.endswith('align'))
    errors = errors_of(lines)
    if not text:
        # '중단: 16 · align 실패 · <경로>'는 세부 로그를 가리킬 뿐 이유가 아닙니다(세부 로그를 못 읽으면 원문으로만 보여 줌).
        pointer = [e for e in errors if e.startswith('중단:') and re.search(r'/\S+\.log', e)]
        errors = [e for e in errors if e not in pointer]
    rule, error = classify(errors, step)
    out = {'kind': 'unknown', 'advice': 'check', 'text': '원인을 자동으로 구분하지 못함', 'detail': '', 'step': step or '', 'tries': tries, 'log': lines[-LOG_LINES:]}
    if rule:
        out.update(kind=rule[0], advice=rule[1], text=rule[2])
    elif text and not errors:
        out.update(kind='crash', advice='retry', text='오류 문구 없이 종료됨(일시적인 프로그램 충돌)')
    elif is_align:
        out.update(kind='align_other', text='정렬 실패: 분류되지 않은 오류')
    detail = []
    if is_align:
        for label, pattern, fmt in (('맞춘 점 {}개', r'matched point number (\d+)', str), ('재투영 오차 {}px', r'Reprojection Error: ([\d.]+)', lambda v: f'{float(v):.1f}')):
            m = re.findall(pattern, text)
            if m:
                detail.append(label.format(fmt(m[-1])))
    if out['advice'] == 'check':    # 사람이 확인할 것은 오류 원문도 함께
        raw = error or (pointer[-1] if not text and pointer else '')
        if raw:
            detail.append(re.sub(r'^중단: ', '', raw.split('\n')[0])[:160])
    if tries > 1:
        detail.append(f'이 단계 {tries}번째 시도')
    out['detail'] = ' · '.join(detail)
    return out
