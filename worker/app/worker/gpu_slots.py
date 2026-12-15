"""GPU 동시 실행 슬롯 (기본 2개).

같은 gpu_4090_a.lock 파일 하나로 슬롯을 나눕니다. compose가 이 파일 하나만 호스트 Worker와
컨테이너에 공유하므로 새 파일을 만들지 않습니다.
- 슬롯 0: 파일 전체 flock (예전 Worker 코드와 같은 방식 → 예전 코드와도 서로 막힘)
- 슬롯 1..: 같은 파일의 바이트 범위 OFD 잠금 (flock과 독립)
두 잠금 모두 열린 파일(fd)에 붙으므로 pass_fds로 넘긴 하위 프로세스가 살아 있는 동안 유지됩니다.

SAM3 전용 제한: RTX 4090(24GB)에서는 SAM3 두 개가 함께 돌면 메모리가 모자라므로 SAM3 단계는 한 번에 1개만 실행합니다.
같은 파일의 SAM_BYTE.. 바이트 잠금을 쓰고, GPU 슬롯보다 먼저 잡습니다. 그래서 순서를 기다리는 SAM3는 GPU 슬롯을
차지하지 않고, 남은 슬롯에서 다른 단계(추적·3D 복원·MANO)가 SAM3 1개와 함께 실행됩니다.

RTX 5090(32GB)은 SAM3 2개까지 함께 실행하되, 검수 화면의 마법봉(SAM3.1, 최대 약 3GB)이 그 두 자리 중 마지막 자리를 함께 씁니다.
SAM3 2개(약 25GB)가 돌면 마법봉까지 올리기에는 메모리가 빠듯하기 때문입니다. 마법봉이 떠 있는 동안은 SAM3가 1개만 실행되고,
SAM3 2개가 도는 중에 마법봉을 누르면 '마법봉 대기' 표시(WANT_BYTE 잠금)가 켜져 다음 SAM3가 마지막 자리를 비워 둡니다.

마법봉 우선(GPU 메모리): 검수 화면의 마법봉이 GPU 메모리(또는 SAM 자리)를 기다리는 동안에는 'GPU 마법봉 우선' 표시
(WAND_WAIT_BYTE 잠금)가 켜지고, 그동안 새 GPU 단계(SAM3·추적·3D 복원·MANO 등)는 시작하지 않고 기다립니다.
그래도 메모리가 모자라면 worker_service가 실행 중인 GPU 작업을 가장 늦게 시작한 것부터 하나씩 멈추고(runner.py preempt,
시작 전으로 되돌려 마법봉을 다 쓴 뒤 이어서 실행), 작업을 멈춘 경우에는 마법봉이 내려갈 때까지 이 표시를 유지합니다.

추적 우선 모드(UI 사이드바 '지금 진행 중'에서 켬, worker/track_priority.json): 기다리는 추적이 SAM3·3D 복원·MANO보다 먼저
GPU 자리를 잡고, 추적은 GPU 자리 밖의 추적 전용 자리까지 써서 모두 설정한 개수(기본 3개)까지 함께 돕니다(acquire 설명).

순서(선착순): UI는 실행을 붙잡아 두지 않고 모두 바로 시작하므로, 기다리는 순서는 여기서 정합니다. 같은 자리를 기다리는 작업은
줄(Line: cpu·sam·gpu)에 서고 먼저 온 작업부터 잡습니다. SAM3 양보·마법봉 우선·추적 우선은 그대로 순서보다 앞섭니다.
"""
import errno,fcntl,json,os,struct,subprocess,time
from pathlib import Path
F_OFD_SETLK=getattr(fcntl,'F_OFD_SETLK',37)
def slot_count():
    try:return max(1,int(os.environ.get('KAIST_GPU_SLOTS','2')))
    except ValueError:return 2
SAM_BYTE=1024   # GPU 슬롯이 쓰는 바이트(0..)와 겹치지 않는 자리
WANT_BYTE=2048  # 마법봉이 SAM 자리를 기다리는 중이라는 표시
WAND_WAIT_BYTE=2049  # 마법봉이 GPU 메모리를 기다리는 중: 새 GPU 단계는 시작하지 않습니다(마법봉 우선)
WAND_ON_BYTE=2050    # 마법봉(SAM3.1)이 GPU에 떠 있는 중: 추적 우선 모드의 추적 전용 자리를 쓰지 않습니다(추적 3개 + 마법봉은 24GB를 넘김)
CPU_BYTE=3072   # GPU를 쓰지 않는 무거운 단계(RAW 전처리) 자리. GPU 슬롯과 따로 셉니다.
def _byte_lock(f,byte):fcntl.fcntl(f,F_OFD_SETLK,struct.pack('hhqqi4x',fcntl.F_WRLCK,os.SEEK_SET,byte,1,0))
def _try(path,slot,sam=False):
    f=Path(path).open('a')
    try:
        if sam:_byte_lock(f,slot if slot in (WANT_BYTE,WAND_WAIT_BYTE,WAND_ON_BYTE) else SAM_BYTE+slot)
        elif slot==0:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        else:_byte_lock(f,slot-1)
        return f
    except OSError as e:
        f.close()
        if isinstance(e,BlockingIOError) or e.errno in (errno.EAGAIN,errno.EACCES):return None
        raise
SAM_QUEUE_BYTE=4096  # 'SAM3가 실행 순서·GPU 자리를 기다리는 중' 표시(작업마다 한 바이트)
SAM_RUN_BYTE=5120    # 'SAM3가 GPU 자리를 잡고 계산 중' 표시(GPU 반납 때 끔)
TRACK_QUEUE_BYTE=6144  # '추적이 GPU 자리를 기다리는 중' 표시(작업마다 한 바이트). 추적 우선 모드에서만 봅니다.
TRACK_EXTRA_BYTE=7168  # 추적 우선 모드의 추적 전용 자리(GPU 자리 밖, 추적만)
# ---- 추적 우선 모드 ----
# 켜 두면(worker/track_priority.json, UI 사이드바 '지금 진행 중'에서 바꿈) 기다리는 추적이 SAM3·3D 복원·MANO보다 먼저 GPU 자리를 잡고,
# 추적은 GPU 자리 밖의 추적 전용 자리까지 써서 모두 slots개(기본 3개)까지 함께 돕니다. 추적 전용 자리는 SAM3가 GPU에서
# 계산 중이 아닐 때만 새로 잡습니다(SAM3와 추적 3개를 함께 올리면 24GB가 모자람).
PRIORITY_FILE='track_priority.json'
TRACK_SLOTS_DEFAULT,TRACK_SLOTS_MAX=3,4
def track_priority(path):
    """추적 우선 설정 {'on':bool,'slots':int}. 파일이 없거나 읽지 못하면 꺼짐."""
    try:d=json.loads(Path(path).with_name(PRIORITY_FILE).read_text())
    except (OSError,ValueError):return {'on':False,'slots':TRACK_SLOTS_DEFAULT}
    try:n=min(TRACK_SLOTS_MAX,max(1,int(d.get('slots',TRACK_SLOTS_DEFAULT))))
    except (TypeError,ValueError):n=TRACK_SLOTS_DEFAULT
    return {'on':d.get('on') is True,'slots':n}
def save_track_priority(path,on,slots,by=''):
    slots=min(TRACK_SLOTS_MAX,max(1,int(slots)))
    target=Path(path).with_name(PRIORITY_FILE);tmp=target.with_name(target.name+'.tmp')
    tmp.write_text(json.dumps({'on':bool(on),'slots':slots,'by':str(by)[:80],'at':time.time()}));os.replace(tmp,target)
    return track_priority(path)
def mark_track_queued(path):
    """추적 작업이 GPU 자리를 기다리는 동안 켜 두는 표시. 돌려준 파일을 닫으면 꺼집니다."""
    return _mark(path,TRACK_QUEUE_BYTE)
def track_waiting(path):return _marked(path,TRACK_QUEUE_BYTE)
def _try_byte(path,byte):
    f=Path(path).open('a')
    try:_byte_lock(f,byte);return f
    except OSError as e:
        f.close()
        if isinstance(e,BlockingIOError) or e.errno in (errno.EAGAIN,errno.EACCES):return None
        raise
MARK_N=32
def _mark(path,base):
    for i in range(MARK_N):
        f=Path(path).open('a')
        try:
            _byte_lock(f,base+i);return f
        except OSError as e:
            f.close()
            if not (isinstance(e,BlockingIOError) or e.errno in (errno.EAGAIN,errno.EACCES)):raise
    return None
def _marked(path,base):
    for i in range(MARK_N):
        f=Path(path).open('a')
        try:_byte_lock(f,base+i)
        except OSError:f.close();return True
        f.close()
    return False
def mark_sam_queued(path):
    """SAM3 작업이 순서·GPU 자리를 기다리는 동안 켜 두는 표시. 돌려준 파일을 닫으면 꺼집니다."""
    return _mark(path,SAM_QUEUE_BYTE)
def mark_sam_running(path):
    """SAM3가 GPU 자리를 잡고 계산하는 동안 켜 두는 표시. GPU를 돌려줄 때 닫습니다."""
    return _mark(path,SAM_RUN_BYTE)
def sam_needs_slot(path):
    """기다리는 SAM3가 있고, 지금 GPU에서 계산 중인 SAM3는 없음 = 다음 SAM3가 곧 GPU 자리를 잡으려 함.
    (SAM3가 계산 중이면 RTX 4090은 다음 SAM3가 어차피 시작할 수 없으므로 남는 자리는 다른 단계가 써도 됩니다.)"""
    return _marked(path,SAM_QUEUE_BYTE) and not _marked(path,SAM_RUN_BYTE)
def _other_slot_free(path,slot):
    for other in range(slot_count()):
        if other==slot:continue
        g=_try(path,other)
        if g:g.close();return True
    return False
def acquire(path,block=True,poll=3.0,yield_to_sam=False,grace=10.0,stage=None):
    """빈 슬롯의 열린 파일 객체와 번호를 돌려줍니다. block=False이고 빈 슬롯이 없으면 (None,None).

    yield_to_sam=True(추적·3D 복원·MANO 등 SAM3가 아닌 GPU 단계): GPU 자리가 필요한 SAM3가 기다리면 마지막 남은 자리는
    grace초 동안 잡지 않습니다. SAM3가 GPU를 반납한 직후 다음 SAM3보다 먼저 추적 두 개가 두 자리를 다 차지해
    SAM3가 추적이 끝날 때까지(3~4분) 서 있던 문제(12-08 오전 15건 중 3건) 때문입니다. SAM3가 GPU에서 계산 중이면
    양보하지 않으므로(sam_needs_slot) SAM3와 추적이 함께 실행되는 것은 그대로입니다. grace초가 지나면 그래도 잡습니다
    (표시만 남고 SAM3가 오지 않는 경우 대비).

    stage: 단계 이름. 추적 우선 모드(track_priority)에서 'track'은 SAM3에 양보하지 않고 추적 전용 자리까지 쓰며,
    다른 단계는 기다리는 추적(track_waiting)이 있으면 빈 자리를 추적에 넘깁니다. 돌려주는 번호가 slot_count() 이상이면 추적 전용 자리입니다."""
    last_since=None
    while True:
        yielded=False
        prio=track_priority(path);track=prio['on'] and stage=='track'
        n=slot_count()
        # 마법봉이 떠 있으면 추적은 GPU 자리 수까지만(12-14 PC6: 추적 3개 + 마법봉에 추적 2개가 OOM으로 실패).
        extra=max(0,prio['slots']-n) if track and not _marked(path,SAM_RUN_BYTE) and not wand_loaded(path) else 0
        for slot in range(n+extra):
            f=_try(path,slot) if slot<n else _try_byte(path,TRACK_EXTRA_BYTE+slot-n)
            if not f:continue
            # 추적 우선: 추적이 GPU 자리를 기다리면 다른 단계는 빈 자리를 추적에 넘깁니다.
            if prio['on'] and stage!='track' and track_waiting(path):
                f.close();yielded=True;break
            # 마법봉이 GPU 메모리를 기다리는 중이면 새 GPU 단계는 시작하지 않습니다(마법봉 우선).
            if wand_waiting(path):
                f.close();yielded=True;break
            if yield_to_sam and not track and not _other_slot_free(path,slot) and sam_needs_slot(path):
                now=time.monotonic()
                if last_since is None:last_since=now
                if now-last_since<grace:
                    f.close();yielded=True;break
            return f,slot
        if not yielded:last_since=None
        if not block:return None,None
        time.sleep(1.0 if yielded else poll)
LINE_DIR='gpu_line'
class Line:
    """선착순 줄. 기다리는 작업마다 파일 하나(이름 = 줄-온 시각-단계-pid)를 flock으로 쥐고, 앞 번호가 모두 빠지면 차례입니다.
    작업이 죽으면 잠금이 풀리므로 남은 파일은 다음 확인 때 치웁니다. 폴더를 쓸 수 없으면 순서 없이 진행합니다(예전 방식)."""
    def __init__(self,path,name,since=None,stage=''):
        self.lock=path;self.name=name;self.stage=stage;self.f=None
        self.dir=Path(path).with_name(LINE_DIR)
        self.me=f'{name}-{int((since or time.time())*1000):015d}-{stage}-{os.getpid()}'
        try:
            self.dir.mkdir(exist_ok=True)
            # 잠근 뒤에 이름을 붙입니다: 잠그기 전 파일을 다른 작업이 '죽은 작업'으로 보고 지우지 않게.
            tmp=self.dir/('.'+self.me);self.f=tmp.open('w')
            fcntl.flock(self.f,fcntl.LOCK_EX);os.replace(tmp,self.dir/self.me)
        except OSError:self.close()
    def ahead(self):
        """나보다 먼저 온, 아직 기다리는 작업 수. 추적 우선 모드의 추적은 다른 추적만 셉니다(다른 단계는 추적에 자리를 넘기고 기다리므로)."""
        if self.f is None:return 0
        only_track=self.stage=='track' and track_priority(self.lock)['on'];n=0
        try:names=sorted(x.name for x in self.dir.iterdir() if x.name.startswith(self.name+'-') and x.name<self.me)
        except OSError:return 0
        for name in names:
            if only_track and name.split('-')[2]!='track':continue
            try:
                with (self.dir/name).open() as g:
                    try:fcntl.flock(g,fcntl.LOCK_SH|fcntl.LOCK_NB)
                    except BlockingIOError:n+=1;continue
                    (self.dir/name).unlink(missing_ok=True)
            except OSError:continue
        return n
    def wait(self,poll=0.5):
        told=False
        while n:=self.ahead():
            if not told:print(f'먼저 온 작업 {n}개 뒤에서 순서를 기다립니다.',flush=True);told=True
            time.sleep(poll)
        return self
    def close(self):
        if self.f is None:return
        try:(self.dir/self.me).unlink(missing_ok=True)
        except OSError:pass
        self.f.close();self.f=None
    def __enter__(self):return self
    def __exit__(self,*a):self.close()
def cpu_slot_count():
    try:return max(1,int(os.environ.get('KAIST_CPU_SLOTS','2')))
    except ValueError:return 2
def acquire_cpu(path,poll=3.0):
    """RAW 전처리처럼 GPU를 쓰지 않는 단계의 자리(기본 2개, KAIST_CPU_SLOTS). GPU 슬롯과 상관없이 잡습니다.
    예전에는 GPU 슬롯을 잡아 SAM3·추적이 두 자리를 쓰는 동안 기다렸고, 여러 개를 한꺼번에 시작해도 2개씩 돌았습니다(그 제한은 유지)."""
    while True:
        for i in range(cpu_slot_count()):
            f=Path(path).open('a')
            try:
                _byte_lock(f,CPU_BYTE+i);return f
            except OSError as e:
                f.close()
                if not (isinstance(e,BlockingIOError) or e.errno in (errno.EAGAIN,errno.EACCES)):raise
        time.sleep(poll)
def gpu_name(uuid=None):
    """Worker가 쓰는 GPU 이름(예: 'NVIDIA GeForce RTX 4090'). 조회하지 못하면 ''."""
    try:
        rows=[[v.strip() for v in line.split(',')] for line in subprocess.check_output(
            ['nvidia-smi','--query-gpu=uuid,name','--format=csv,noheader'],text=True,timeout=10).splitlines() if ',' in line]
    except (OSError,subprocess.SubprocessError):return ''
    return next((n for u,n in rows if u==uuid),rows[0][1] if rows else '')
def sam_limit(uuid=None):
    """SAM3 단계 동시 실행 수. KAIST_SAM3_SLOTS(0=제한 없음)가 우선이고, 없으면 RTX 4090은 1개, RTX 5090은 2개(마지막 자리는 마법봉과 공유)입니다. None=제한 없음."""
    value=os.environ.get('KAIST_SAM3_SLOTS','').strip()
    if value:
        try:return max(0,int(value)) or None
        except ValueError:pass
    name=gpu_name(uuid)
    return 1 if '4090' in name else 2 if '5090' in name else None
def acquire_sam(path,uuid=None,poll=3.0,waiting=None):
    """SAM3 실행 순서를 잡습니다(제한이 없는 GPU면 None). 다른 SAM3가 돌고 있으면 끝날 때까지 기다리며, 처음 기다릴 때 waiting()을 부릅니다."""
    limit=sam_limit(uuid)
    if not limit:return None
    while True:
        # 마법봉이 자리를 기다리는 중이면 마법봉과 함께 쓰는 마지막 자리는 비워 둡니다.
        # 마법봉이 GPU 메모리를 기다리는 중이면 새 SAM3는 시작하지 않습니다(마법봉 우선).
        for i in range(0 if wand_waiting(path) else limit-1 if limit>1 and wand_wanted(path) else limit):
            f=_try(path,i,sam=True)
            if f:
                if wand_waiting(path):f.close();break  # 잡는 사이 마법봉이 기다리기 시작함
                return f
        if waiting:waiting();waiting=None
        time.sleep(poll)
def acquire_wand(path,uuid=None):
    """마법봉용 SAM 자리. (자리가 필요한 GPU인지, 잡은 잠금 또는 None)을 돌려줍니다. SAM3를 2개 이상 함께 돌리는 GPU에서만 필요합니다."""
    limit=sam_limit(uuid)
    if not limit or limit<2:return False,None
    # 빈 SAM 자리 아무 곳이나(마지막 자리부터). 마지막 자리만 보면, 마법봉이 자리를 만들려고 가장 늦게 시작한 SAM3를
    # 멈췄는데 그 SAM3가 첫 자리를 쥐고 있던 경우 자리를 못 잡고 나머지 SAM3까지 멈췄습니다. SAM3+마법봉 합계는 그대로 limit개입니다.
    for i in reversed(range(limit)):
        f=_try(path,i,sam=True)
        if f:return True,f
    return True,None
def _set_mark(path,byte,tries=25,pause=0.02):
    """표시를 켭니다. 표시 확인(wand_waiting 등)은 같은 잠금을 잠깐 잡았다 놓으므로, 그 순간과 겹치면 조금 뒤 다시 시도합니다.
    한 번만 시도하면 None을 받아 표시 없이 진행하고, 그러면 새 GPU 작업이 마법봉보다 먼저 시작했습니다."""
    for i in range(tries):
        f=_try(path,byte,sam=True)
        if f:return f
        if i+1<tries:time.sleep(pause)
    return None
def want_wand(path):
    """'마법봉 대기' 표시를 켭니다. 돌려준 파일을 닫으면 꺼집니다."""
    return _set_mark(path,WANT_BYTE)
def wand_wanted(path):
    f=_try(path,WANT_BYTE,sam=True)
    if f:f.close()
    return f is None
def wait_wand(path):
    """'GPU 마법봉 우선' 표시를 켭니다. 켜져 있는 동안 새 GPU 단계·SAM3는 시작하지 않습니다. 돌려준 파일을 닫으면 꺼집니다."""
    return _set_mark(path,WAND_WAIT_BYTE)
def wand_waiting(path):
    f=_try(path,WAND_WAIT_BYTE,sam=True)
    if f:f.close()
    return f is None
def mark_wand_loaded(path):
    """'마법봉이 GPU에 떠 있음' 표시를 켭니다. 돌려준 파일을 닫으면 꺼집니다."""
    return _set_mark(path,WAND_ON_BYTE)
def wand_loaded(path):
    f=_try(path,WAND_ON_BYTE,sam=True)
    if f:f.close()
    return f is None
WAND_HOLD_SETTLE=20  # 마법봉이 뜬 뒤 메모리 자리를 잡을 때까지 기다리는 시간(초)
def wand_hold_done(loaded_seconds,free_mb,need_mb):
    """작업을 멈추고 띄운 마법봉의 'GPU 마법봉 우선' 표시를 이제 풀어도 되는지. 마법봉이 뜬 뒤 GPU 메모리가 need_mb 이상 남으면
    풀어서 멈춘 작업이 다시 돌게 합니다(12-14 PC6: 마법봉을 계속 쓰는 동안 메모리가 17GB 남아도 모든 GPU 작업이 10분 넘게 멈춤)."""
    return loaded_seconds>=WAND_HOLD_SETTLE and free_mb is not None and free_mb>=need_mb
