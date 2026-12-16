"""Pilot name sessions and episode ownership. Names are not verified identities."""
import secrets,time,json,threading,re,os
import intake
from fastapi import HTTPException

_schema_ready=set()  # intake.db와 같은 이유: 이 테이블들도 DB 파일마다 처음 한 번만 확인합니다.
def db():
 path=intake.db_path();key=str(path)
 if not path.exists():_schema_ready.discard(key);_extra_ready.clear()  # DB 파일이 새로 생기면 테이블을 다시 만듭니다.
 c=intake.db()
 if key not in _schema_ready:_schema(c);_schema_ready.add(key)
 return c

# 다른 모듈(platform_app 등)이 같은 DB에 만드는 테이블도 처음 한 번만 확인하게 합니다.
_extra_ready=set()
def schema_pending(name):
 return (str(intake.db_path()),name) not in _extra_ready
def schema_done(name):
 _extra_ready.add((str(intake.db_path()),name))

def _schema(c):
 c.execute('CREATE TABLE IF NOT EXISTS ui_sessions (token TEXT PRIMARY KEY,name TEXT,role TEXT,expires REAL)')
 c.execute('CREATE TABLE IF NOT EXISTS episode_owners (episode TEXT PRIMARY KEY,operator TEXT)')
 c.execute('CREATE TABLE IF NOT EXISTS execution_versions (run_id TEXT PRIMARY KEY, raw_episode TEXT NOT NULL, episode TEXT UNIQUE NOT NULL, number INTEGER NOT NULL, operator TEXT NOT NULL, UNIQUE(raw_episode,number))')
 c.execute('CREATE TABLE IF NOT EXISTS execution_workers (run_id TEXT PRIMARY KEY, episode TEXT UNIQUE NOT NULL, worker_id TEXT NOT NULL)')
 c.execute('CREATE TABLE IF NOT EXISTS ui_audit (at REAL,name TEXT,action TEXT)')
 # 목록에서 삭제(숨김): 실제 데이터·실행 기록은 지우지 않습니다. scope=jobs|outputs|review
 # 자동 배정(아직 실행 전): 실행을 시작하면 episode_owners/execution_versions의 담당으로 넘어가고 여기서는 빠집니다.
 c.execute('CREATE TABLE IF NOT EXISTS raw_assignments (episode TEXT PRIMARY KEY,operator TEXT NOT NULL,worker_id TEXT NOT NULL,at REAL)')
 c.execute('CREATE TABLE IF NOT EXISTS raw_exclusions (worker_id TEXT NOT NULL,episode TEXT NOT NULL,operator TEXT NOT NULL,at REAL,PRIMARY KEY(worker_id,episode,operator))')
 c.execute('CREATE TABLE IF NOT EXISTS ui_hidden (scope TEXT NOT NULL,key TEXT NOT NULL,episode TEXT,name TEXT,at REAL,PRIMARY KEY(scope,key))')
 # 다시 검수(NAS control/redo): 이 PC에 반영한 표시(raw_redo)와 그때 대체된 실행(raw_redo_runs). 대체된 실행은 담당·진행 판단에서 빠집니다.
 c.execute('CREATE TABLE IF NOT EXISTS raw_redo (episode TEXT PRIMARY KEY,at REAL NOT NULL,applied REAL,runs INTEGER)')
 c.execute('CREATE TABLE IF NOT EXISTS raw_redo_runs (run_id TEXT PRIMARY KEY,raw_episode TEXT NOT NULL,at REAL)')

# 로그인 이름은 PC1~PC6만 허용합니다. 이 이름(소문자)이 NAS 결과 폴더 results/pc1~pc6이 됩니다.
PC_NAMES=tuple(f'PC{i}' for i in range(1,7))
# 추가 로그인 이름(예: Test 스택의 PCT). KAIST_EXTRA_LOGIN_NAMES='PCT' 처럼 줍니다. 없으면 PC1~PC6만.
EXTRA_NAMES=tuple(n for n in (re.sub(r'[\s_-]+','',v).upper() for v in os.environ.get('KAIST_EXTRA_LOGIN_NAMES','').split(','))
                  if re.fullmatch(r'PC[A-Z0-9]{1,8}',n) and n not in PC_NAMES)
PC_NAMES=PC_NAMES+EXTRA_NAMES

def pc_name(name):
 """'pc1', 'PC 1', 'pc-1' → 'PC1'. 허용 목록에 없으면 None."""
 n=re.sub(r'[\s_-]+','',str(name or '')).upper()
 return n if n in PC_NAMES else None

# 관리자는 PC를 고르지 않고 이 이름으로 로그인합니다. 어느 PC 화면에서든 그 화면에서 바로 관리합니다.
# 실행·담당 기록에는 이 화면의 PC 이름(PC_ID)이 들어가므로 결과 폴더(results/pcN) 규칙은 그대로입니다.
ADMIN_NAME='관리자'

# 로그인 쿠키 이름. 브라우저 쿠키는 포트를 구분하지 않으므로, 같은 주소에 UI가 둘(정식 18083 · Test 28083) 있으면
# 서로 다른 이름을 줘야 한쪽 로그인이 다른 쪽을 풀지 않습니다(KAIST_SESSION_COOKIE, 기본 kaist_session).
SESSION_COOKIE=os.environ.get('KAIST_SESSION_COOKIE','').strip() or 'kaist_session'
if not re.fullmatch(r'[A-Za-z0-9_]{1,40}',SESSION_COOKIE):raise ValueError('KAIST_SESSION_COOKIE는 영문·숫자·_ 1~40자만 됩니다.')

def here_pc():
 here=os.environ.get('PC_ID','').strip().lower()
 return here.upper() if here.upper() in PC_NAMES else 'PC1'

def login(name,role):
 token=secrets.token_urlsafe(32)
 with db() as c:c.execute('INSERT INTO ui_sessions VALUES(?,?,?,?)',(token,name,role,time.time()+12*3600))
 return token

def user(req):
 # 한 요청 안에서는 처음 확인한 로그인을 다시 씁니다(목록의 줄마다 allowed()가 불러 DB를 반복 조회했음).
 state=getattr(req,'state',None)
 cached=getattr(state,'kaist_user',None) if state is not None else None
 if cached is not None:return dict(cached)
 u=_user(req)
 if state is not None:
  try:state.kaist_user=dict(u)
  except AttributeError:pass
 return u

def _user(req):
 with db() as c:r=c.execute('SELECT name,role FROM ui_sessions WHERE token=? AND expires>?',(req.cookies.get(SESSION_COOKIE,''),time.time())).fetchone()
 if r and r['role']=='admin' and r['name']==ADMIN_NAME:
  return {'name':here_pc(),'role':'admin','label':ADMIN_NAME,'admin_login':True}
 # PC1~PC6가 아닌 이름으로 만들어진 예전 세션은 다시 로그인해야 합니다.
 if not r or not pc_name(r['name']):raise HTTPException(401,'PC1~PC6 중 하나로 로그인하세요.')
 # 이 화면은 PC_ID의 PC만 조작합니다. 다른 PC 이름 세션(예전 로그인)은 다시 로그인 → 그 PC 화면으로 넘어갑니다.
 here=os.environ.get('PC_ID','').strip().lower()
 if here.upper() in PC_NAMES and r['name'].lower()!=here:raise HTTPException(401,f'이 화면은 {here.upper()}입니다. 다시 로그인하세요.')
 return dict(r)

def admin(req):
 u=user(req)
 if u['role']!='admin':raise HTTPException(403,'관리자만 사용할 수 있습니다.')
 return u

# owners()는 목록의 줄마다(권한 확인 allowed 포함) 불립니다. DB 파일이 바뀌지 않았으면 직전에 읽은 값을 그대로 씁니다.
# DB는 롤백 저널 방식이라 어느 연결이든 기록(commit)하면 파일 수정 시각·크기가 바뀝니다 → 그때만 다시 읽음.
# 1초가 지나도 다시 읽습니다(시각 해상도 등으로 변화를 놓치는 경우 대비).
_owners_cache={'sig':None,'at':0.0,'data':{}};_owners_lock=threading.Lock()

def _db_signature():
 p=intake.db_path();sig=[]
 for f in (p,p.with_name(p.name+'-wal'),p.with_name(p.name+'-journal')):
  try:st=f.stat();sig.append((st.st_mtime_ns,st.st_size))
  except OSError:sig.append(None)
 return (str(p),tuple(sig))

def owners():
 with _owners_lock:
  sig=_db_signature()
  if sig==_owners_cache['sig'] and time.monotonic()-_owners_cache['at']<1:return dict(_owners_cache['data'])
  with db() as c:
   out={r['episode']:r['operator'] for r in c.execute('SELECT * FROM episode_owners')}
   # 다시 검수로 대체된 실행은 담당 근거가 아닙니다(그 RAW는 공용 대기열로 돌아감).
   out.update({r['episode']:r['operator'] for r in c.execute('SELECT episode,operator FROM execution_versions WHERE run_id NOT IN (SELECT run_id FROM raw_redo_runs)')})
   # 입고 명세(metadata, 파일별 해시라 큼)는 읽지 않습니다.
   out.update({r['episode']:r['operator'] for r in c.execute("SELECT episode,operator FROM episodes WHERE operator IS NOT NULL AND operator!='' ORDER BY updated")})
  _owners_cache.update(sig=sig,at=time.monotonic(),data=out)
  return dict(out)

def allowed(req,episode):
 u=user(req)
 return u['role']=='admin' or owners().get(episode)==u['name']

def require(req,episode):
 if not allowed(req,episode):raise HTTPException(403,'본인에게 배정된 에피소드만 사용할 수 있습니다.')

def audit(req,action):
 with db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),user(req)['name'],action))

def selectable(req,episode,worker_id=None):
 u=user(req);owner=owners().get(episode)
 if u['role']=='admin':return True
 if episode in excluded_raw(u['name'],worker_id):return False
 if owner:return owner==u['name']
 # 담당자가 없는 RAW는 자동 배정받은 작업자만 시작할 수 있습니다.
 return assignments().get(episode)==u['name']

def execution_worker(episode):
 with db() as c:r=c.execute('SELECT worker_id FROM execution_workers WHERE episode=?',(episode,)).fetchone()
 return r['worker_id'] if r else 'gpu_4090_a'


# ---- RAW 자동 배정: 로그인한 작업자(관리자 제외)마다 진행 중인 RAW를 ASSIGN_TARGET개로 유지 ----
ASSIGN_TARGET=5
HOLD_KEEP=2   # 자동 균등이 건드리지 않는 연속 모드 대기열 맨 앞 개수
_assign_lock=threading.Lock()

def logged_in():
 """지금 세션이 유효한 사용자. 같은 이름이 작업자로도 로그인했으면 작업자로 셉니다."""
 with db() as c:rows=c.execute("SELECT name,MAX(role='operator') op FROM ui_sessions WHERE expires>? GROUP BY name",(time.time(),)).fetchall()
 rows=[r for r in rows if pc_name(r['name']) or (r['name']==ADMIN_NAME and not r['op'])]  # 예전 이름 세션은 무효 → 배정 대상에서 제외
 ops=sorted(r['name'] for r in rows if r['op'])
 return {'total':len(rows),'operators':ops,'admins':len(rows)-len(ops)}

def assignments():
 with db() as c:return {r['episode']:r['operator'] for r in c.execute('SELECT episode,operator FROM raw_assignments')}

def excluded_raw(name,worker_id=None):
 with db() as c:
  if worker_id is None:rows=c.execute('SELECT episode FROM raw_exclusions WHERE operator=?',(name,))
  else:rows=c.execute('SELECT episode FROM raw_exclusions WHERE operator=? AND worker_id=?',(name,worker_id))
  return {r['episode'] for r in rows}

def excluded_any(worker_id=None):
 """이 PC에서 누구든 '내 작업에서 제외'한 RAW → 제외한 작업자"""
 with db() as c:
  rows=c.execute('SELECT episode,operator FROM raw_exclusions'+(' WHERE worker_id=?' if worker_id else ''),(worker_id,) if worker_id else ())
  return {r['episode']:r['operator'] for r in rows}

def exclude_raw(name,worker_id,episode,excluded=True):
 """Remove only this operator's assignment; retain RAW, ownership and run history."""
 with _assign_lock:
  owner=owners().get(episode)
  with db() as c:
   c.execute('BEGIN IMMEDIATE')
   previous=c.execute('SELECT 1 FROM raw_exclusions WHERE worker_id=? AND episode=? AND operator=?',(worker_id,episode,name)).fetchone()
   assigned=c.execute('SELECT operator,worker_id FROM raw_assignments WHERE episode=?',(episode,)).fetchone()
   if excluded:
    mine=owner==name or (not owner and assigned and assigned['operator']==name and assigned['worker_id']==worker_id)
    if not mine and not previous:raise HTTPException(403,'본인의 내 작업 항목만 제외할 수 있습니다.')
    c.execute('INSERT OR REPLACE INTO raw_exclusions VALUES(?,?,?,?)',(worker_id,episode,name,time.time()))
    c.execute('DELETE FROM raw_assignments WHERE episode=? AND operator=? AND worker_id=?',(episode,name,worker_id))
   else:
    if not previous:raise HTTPException(404,'본인이 제외한 항목이 아닙니다.')
    c.execute('DELETE FROM raw_exclusions WHERE worker_id=? AND episode=? AND operator=?',(worker_id,episode,name))
   c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),name,('exclude_raw ' if excluded else 'restore_raw ')+worker_id+' '+episode))

def capture_key(ep):
 # ep_YYYYMMDD_HHMMSS → 촬영 시각 순서(오래된 것부터)
 return ep

def rebalance(worker_id,episodes,done,started,target=ASSIGN_TARGET,claim=None,release=None,blocked=(),targets=None,hold=None,balance=None,unhold=None,keep=()):
 """episodes: 이 PC의 RAW 목록, done: 3D 복원까지 끝난 RAW, started: 실행 기록이 있는 RAW.
 - 회수: 실행을 시작했거나(담당자 생김) 목록에서 사라졌거나 배정받은 작업자의 세션이 없으면 배정을 풉니다.
 - 부하: 작업자별 (시작 전 배정) + (본인 담당이면서 3D 복원이 끝나지 않은 RAW)
 - 채우기: 담당자·실행 기록·배정이 없는 RAW를 오래된 촬영부터, 부하가 가장 적은 작업자에게 하나씩 줍니다.
 - 제외: 누구든 '내 작업에서 제외'한 RAW(이 PC 기록 + blocked: 다른 PC가 NAS에 남긴 제외)는 아무에게도 배정하지 않습니다.
 - hold: SAM3 연속 모드 대기열에서 기다리는 RAW → 넣은 작업자. 새로 배정하지 않고, 배정이 없어도 그 작업자의 부하로 셉니다.
   이미 있는 배정은 로그아웃(관리자 전환 포함)하거나 큐를 줄여도 풀지 않습니다(풀면 차례가 왔을 때 시작하지 못함).
 - balance(작업자별 부하, 시작한 RAW 수, 남은 RAW 수) → {이름: 목표}: PC 간 자동 균등. 돌려준 작업자는 큐 크기 대신 이 목표에 맞춥니다.
   목표보다 2개 이상 많으면 시작 전 RAW를 내놓습니다(1개 차이는 새로 들어오는 RAW로 맞춤): 배정만 된 것은 늦은 촬영부터, 그다음
   연속 모드 대기열은 나중에 넣은 것부터 unhold(ep)로 뺍니다. 곧 시작할 대기열 앞 HOLD_KEEP개와 keep(이 PC에 분배된 RAW)은 그대로 둡니다.
 - 큐 크기: targets(이름 → 개수 함수)로 작업자마다 다르게 정할 수 있고, 줄이면 시작 전 배정 중 늦은 촬영부터 풉니다."""
 def tgt(u):
  v=targets(u) if targets else None
  return target if v is None else v
 hold=hold or {}
 with _assign_lock:
  users=logged_in();ops=users['operators'];own=owners();eps=set(episodes)
  with db() as c:
   excluded={(r['worker_id'],r['episode'],r['operator']) for r in c.execute('SELECT worker_id,episode,operator FROM raw_exclusions')}
   rows={r['episode']:(r['operator'],r['worker_id']) for r in c.execute('SELECT episode,operator,worker_id FROM raw_assignments')}
   blocked=set(blocked)|{e for w,e,_ in excluded if w==worker_id}
   for ep,(op,wid) in list(rows.items()):
    if own.get(ep) or ep in started or (op not in ops and hold.get(ep)!=op) or (wid==worker_id and ep not in eps) or (wid,ep,op) in excluded or ep in blocked:
     c.execute('DELETE FROM raw_assignments WHERE episode=?',(ep,));del rows[ep]
     # 시작하지 않고 풀린 배정은 PC 간 선점(NAS)도 풀어 다른 PC가 가져갈 수 있게 합니다.
     if release and not own.get(ep) and ep not in started:release(ep)
   load={u:0 for u in ops};active={u:0 for u in ops}  # active: 시작했지만 첫 실행이 끝나지 않은 RAW
   for op in [op for op,_ in rows.values()]+[op for ep,op in hold.items() if ep not in rows and not own.get(ep) and ep not in started]:
    if op in load:load[op]+=1
   for ep in eps:
    o=own.get(ep)
    if o in load and ep not in done and (worker_id,ep,o) not in excluded:load[o]+=1;active[o]+=1
   pool=[ep for ep in sorted(eps,key=capture_key) if not own.get(ep) and ep not in started and ep not in rows and ep not in blocked and ep not in hold]
   goal={u:tgt(u) for u in ops}
   even={u:n for u,n in balance(dict(load),dict(active),len(pool)).items() if u in goal} if balance else {}
   goal.update(even)
   # 큐를 줄였으면: 시작 전 배정(이 PC)을 늦은 촬영부터 풀어 목표 개수에 맞춥니다(시작한 RAW는 그대로).
   for u in ops:
    extra=load[u]-goal[u]
    if extra<=0 or (u in even and extra<2):continue
    mine=sorted((ep for ep,(op,wid) in rows.items() if op==u and wid==worker_id and ep not in hold and not (u in even and ep in keep)),key=capture_key,reverse=True)
    if u in even and unhold:mine+=[ep for ep,op in hold.items() if op==u and ep in eps and not own.get(ep) and ep not in started][HOLD_KEEP:][::-1]
    for ep in mine:
     if load[u]<=goal[u]:break
     if ep in hold and (ep in keep or not unhold(ep,c)):continue   # 그 사이 시작함
     c.execute('DELETE FROM raw_assignments WHERE episode=?',(ep,));rows.pop(ep,None);load[u]-=1
     if release and not own.get(ep):release(ep)
     pool.append(ep)
   pool.sort(key=capture_key)
   for ep in pool:
    needy=[u for u in ops if load[u]<goal[u] and (worker_id,ep,u) not in excluded]
    if not needy:continue
    if claim and not claim(ep):continue  # 다른 PC가 먼저 선점한 RAW
    u=min(needy,key=lambda n:(load[n],n))
    c.execute('INSERT INTO raw_assignments VALUES(?,?,?,?)',(ep,u,worker_id,time.time()));rows[ep]=(u,worker_id);load[u]+=1
  return {ep:op for ep,(op,_) in rows.items()},dict(users,load=load,active=active,target=target,targets=goal)
