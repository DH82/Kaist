import base64,hashlib,json,os,secrets,sqlite3,subprocess,sys,threading,time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager,contextmanager
import asyncio
from functools import lru_cache
from pathlib import Path
from datetime import datetime,timezone
from urllib.parse import urlsplit,quote
import httpx
from fastapi import FastAPI,Request,HTTPException
from fastapi.responses import HTMLResponse,Response,StreamingResponse,FileResponse,RedirectResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel,Field
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(Path(__file__).parent))
import intake,access,re,fleet,hand_shape,fail_reason
sys.path.insert(0,str(ROOT/'dags'))
from direct_worker import call,worker_client,no_cookie_jar,token,request_for,MANO_STAGES,mano_cutoff,MANO_CUTOFF_HOUR,REDO_STAGES,REDO_LABELS,REDO_START,BATCH_STAGES,BATCH_LABELS

# ---- Worker 단계 상태 조회(표시용) 기억 ----
# Worker는 상태 조회를 한 번에 1건씩 처리합니다(요청마다 runner.py를 새로 띄움). 목록 화면들(작업 현황·RAW 목록·3D 복원 대기·
# 일괄 실행 로그·PC 관제)이 실행마다 단계별로 물어 2분에 1,300~2,000건이 몰려 Worker가 꽉 찼습니다(2026-12-03 측정).
# 화면 표시용 조회는 결과 상태에 따라 잠깐 기억합니다. 끝난 단계(success·failed)는 사람이 다시 실행·초기화하기 전에는 바뀌지 않으므로 길게,
# 진행 중이거나 곧 시작할 수 있는 단계는 짧게. 이 화면에서 Worker 작업을 바꾸는 요청(retry·reset·stop·skip 등)을 보내거나
# 3D 복원 일괄 실행을 시작하면 전부 잊고 다시 묻습니다. 실행·재시도 판단에는 쓰지 말고 call()로 바로 물으세요.
STATUS_VIEW_TTL={'success':300,'failed':120,'interrupted':120,'not_started':30,'waiting':10}
STATUS_VIEW_ACTIVE_TTL=5   # 일괄 실행 중인 에피소드·진행 중 단계: 곧 바뀔 수 있음
_status_view={};_status_view_lock=threading.Lock()
_READONLY_ACTIONS=('/worker/jobs/status','/worker/jobs/sync-status','/worker/jobs/reset-status','/worker/jobs/purge-status')
_worker_call=call
def call(method,path,**kwargs):
 if path.startswith('/worker/jobs/') and path not in _READONLY_ACTIONS:forget_status_view()
 return _worker_call(method,path,**kwargs)

def forget_status_view():
 with _status_view_lock:_status_view.clear()

# 화면 표시용 단계 상태는 Worker에 묻지 않고 이 PC Worker 작업 폴더(jobs/<id>/status.json)를 바로 읽습니다.
# Worker의 상태 조회는 건마다 runner.py를 새로 띄워 1건 35~95ms가 걸리고, RAW 목록·작업 현황은 줄마다 최대 5번을
# 차례로 물어 새로고침이 5~17초 걸렸습니다(2026-12-03). 폴더 위치는 runner.folder()와 같은 규칙입니다.
# 진행 중(queued·running)이면 Worker가 프로세스 생존 확인(사라졌으면 interrupted로 바꿈)을 해야 하므로 Worker에 묻습니다.
# 다른 PC Worker·폴더를 못 읽는 경우도 None → Worker에 물음. 실행·판단 경로는 그대로 Worker에 묻습니다.
def local_job_status(stage,run_id,conf,worker_id=None):
 if worker_id not in (None,DEFAULT_WORKER):return None
 try:
  root=worker_jobs_dir()
  if not root or not root.is_dir():return None
  req=request_for(stage,run_id,conf)
  d=root/hashlib.sha256((req['run_id']+'\0'+req['episode']+'\0'+req['stage']).encode()).hexdigest()[:32]
  f=d/'status.json'
  if not f.exists():return {'state':'not_started'}
  st=json.loads(f.read_text())
 except (OSError,ValueError,KeyError,TypeError):return None
 if not isinstance(st,dict) or st.get('state') in (None,'queued','running'):return None
 return st

def display_status(stage,run_id,conf,worker_id=None,timeout=15):
 """표시용 단계 상태(기억하지 않음): 작업 폴더에서 읽고, 못 읽거나 진행 중이면 Worker에 묻습니다."""
 st=local_job_status(stage,run_id,conf,worker_id)
 if st is not None:return st
 kw={'json':request_for(stage,run_id,conf),'timeout':timeout}
 if worker_id:kw['worker_id']=worker_id
 return _worker_call('POST','/worker/jobs/status',**kw)

def job_status_view(stage,run_id,conf,active=False,worker_id=None,timeout=None):
 """표시용 Worker 단계 상태(위 설명 참고). active: 일괄 실행 중이라 곧 바뀔 수 있는 에피소드."""
 key=(worker_id or DEFAULT_WORKER,stage,run_id);now=time.monotonic()
 with _status_view_lock:hit=_status_view.get(key)
 if hit and now<hit[0]:return hit[1]
 kw={'json':request_for(stage,run_id,conf)}
 if worker_id:kw['worker_id']=worker_id
 if timeout:kw['timeout']=timeout
 st=local_job_status(stage,run_id,conf,worker_id) or _worker_call('POST','/worker/jobs/status',**kw)
 state=st.get('state')
 ttl=STATUS_VIEW_TTL.get(state,STATUS_VIEW_ACTIVE_TTL)   # queued·running 등은 짧게
 if active and state!='success':ttl=min(ttl,STATUS_VIEW_ACTIVE_TTL)
 with _status_view_lock:
  if len(_status_view)>5000:_status_view.clear()
  _status_view[key]=(time.monotonic()+ttl*(1+(hash(key)%30)/100),st)   # 만료가 한꺼번에 몰리지 않게 조금씩 다르게
 return st
from workers import workers,worker,dag_entries,dag_worker,DEFAULT_WORKER,DAY_DAG,BATCH_DAG,MAX_PARALLEL_RUNS,POOL_SLOTS
DIRECT_DAGS={"test":"kaist_mac_to_4090_test","pipeline":"kaist_direct_pipeline_4090","raw":"kaist_direct_raw_4090"}
if os.environ.get('KAIST_GPU_TEST_ENABLED','true').lower()=='false':DIRECT_DAGS.pop('test')
@asynccontextmanager
async def lifespan(app):
 task=None
 if os.environ.get('KAIST_AIRFLOW_API_URL'):
  task=asyncio.create_task(prepare_worker_pools())
  threading.Thread(target=cont_loop,name='kaist-continuous',daemon=True).start()
 try:
  yield
 finally:
  _cont_stop.set()
  if task:
   task.cancel()
   await asyncio.gather(task,return_exceptions=True)

app=FastAPI(docs_url=None,redoc_url=None,lifespan=lifespan)
CSRF=secrets.token_urlsafe(32)
ALLOWED_HOSTS=set(os.environ.get('KAIST_UI_ALLOWED_HOSTS','127.0.0.1:18083,localhost:18083').split(','))
AIRFLOW_API=os.environ.get('KAIST_AIRFLOW_API_URL','http://127.0.0.1:18082').rstrip('/')
AIRFLOW_PUBLIC=os.environ.get('KAIST_AIRFLOW_PUBLIC_URL','http://localhost:18082').rstrip('/')
AIRFLOW_USERS=Path(os.environ.get('KAIST_AIRFLOW_USERS_FILE',str(ROOT/'verified_state/simple_auth_manager_passwords.json.generated')))
UI_PASSWORD_FILE=os.environ.get('KAIST_UI_PASSWORD_FILE','')
lock=threading.Lock()

def selected_worker(req):
 wid=req.query_params.get('worker_id',DEFAULT_WORKER)
 try:worker(wid)
 except ValueError as e:raise HTTPException(400,str(e))
 return wid

# ---- 느린 조회 기억(워커 RAW 목록, NAS 관제 기록) ----
# RAW 목록 화면은 15초마다 워커의 RAW 폴더 목록과 NAS의 선점·제외·분배 기록(파일 수백 개)을 읽습니다.
# NAS가 느리면 한 번에 몇 분이 걸려, 부를 때마다 새로 읽으면 RAW 큐가 비거나 '단계 확인 중'에서 멈췄습니다.
# 마지막으로 읽은 값을 바로 쓰고, 오래됐으면 뒤에서 한 번만(항목별로 동시에 하나만) 다시 읽습니다.
# 읽은 적이 없을 때만 first초까지 기다립니다. 화면 표시에만 쓰고, 실행·선점처럼 겹치면 안 되는 판단은 NAS를 직접 읽습니다.
INFO_FRESH=10      # 이보다 새 값은 그대로 씀(초)
INFO_WAIT=1        # 오래된 값이 있을 때 새 값을 기다려 보는 시간(초)
INFO_TIMEOUT=900   # 뒤에서 워커 목록을 다시 받을 때 응답을 기다리는 시간(초)
NAS_FRESH=20       # NAS 관제 기록(선점·제외·분배·큐 크기)을 그대로 쓰는 시간(초)
NAS_WAIT=0.3       # 오래된 NAS 기록이 있을 때 새 값을 기다려 보는 시간(초): 읽는 데 수십 초 걸릴 수 있어 거의 기다리지 않음
SLOW_REQUEST_S=5   # 이보다 오래 걸린 요청은 로그에 남김(초)
NAS_FIRST=150      # NAS 관제 기록을 읽은 적이 없을 때 기다리는 시간(초)
_info_cache={};_info_cond=threading.Condition()
# 기억해 둔 값은 파일에도 남겨, UI를 재시작한 직후에도 마지막 값으로 바로 화면을 띄웁니다
# (예전에는 재시작할 때마다 NAS를 처음부터 다시 읽느라 몇 분 동안 RAW 목록이 비었음). 오래된 파일(VIEW_KEEP초)은 쓰지 않습니다.
VIEW_FILE=Path(os.environ['KAIST_INTAKE_DB']).parent/'view_cache.json' if os.environ.get('KAIST_INTAKE_DB') else None
VIEW_KEEP=6*3600
VIEW_SAVE_EVERY=5
_view_save_lock=threading.Lock();_view_saved=[0.0]

def views_save(force=False):
 if VIEW_FILE is None or not _view_save_lock.acquire(blocking=force):return
 try:
  if not force and time.time()-_view_saved[0]<VIEW_SAVE_EVERY:return
  with _info_cond:snap={k:{'data':v['data'],'at':v['at'] or v.get('saved',0.0)} for k,v in _info_cache.items() if v['have']}  # 파일에서 올린 뒤 아직 새로 못 읽은 값은 원래 시각 유지
  tmp=VIEW_FILE.with_name(VIEW_FILE.name+f'.{os.getpid()}.tmp')
  tmp.write_text(json.dumps(snap,ensure_ascii=False));os.replace(tmp,VIEW_FILE);_view_saved[0]=time.time()
 except (OSError,TypeError,ValueError):pass
 finally:_view_save_lock.release()

def views_load():
 """재시작 직후: 파일에 남긴 값을 '오래된 값'으로 올려 둡니다(바로 쓰되 곧 뒤에서 새로 읽음)."""
 if VIEW_FILE is None:return 0
 try:snap=json.loads(VIEW_FILE.read_text())
 except (OSError,ValueError):return 0
 n=0
 with _info_cond:
  for key,v in snap.items() if isinstance(snap,dict) else []:
   if not isinstance(v,dict) or time.time()-float(v.get('at') or 0)>VIEW_KEEP or key in _info_cache:continue
   _info_cache[key]={'data':v.get('data'),'have':True,'at':0.0,'saved':float(v.get('at') or 0),'busy':False,'error':None,'gen':0};n+=1
 return n

def _remember_fetch(key,fetch):
 while True:
  with _info_cond:
   if key not in _info_cache:return
   gen=_info_cache[key]['gen']
  data=error=None
  try:data=fetch()
  except Exception as e:error=f'{type(e).__name__}: {e}'[:200]
  with _info_cond:
   slot=_info_cache.get(key)
   if slot is None:_info_cond.notify_all();return
   if slot['gen']!=gen:continue  # 읽는 사이 이 PC가 값을 바꿨음(forget): 바뀐 뒤 값으로 다시 읽음
   slot['busy']=False;slot['error']=error
   if error is None:slot.update(data=data,at=time.time(),have=True)
   _info_cond.notify_all()
  if error is None:views_save()
  return

def remembered(key,fetch,fresh=None,wait=None,first=150):
 """기억해 둔 값(없으면 None). fetch는 예외로 실패를 알립니다."""
 with _info_cond:
  slot=_info_cache.setdefault(key,{'data':None,'have':False,'at':0.0,'busy':False,'error':None,'gen':0})
  if time.time()-slot['at']>=(INFO_FRESH if fresh is None else fresh):
   if not slot['busy']:
    slot['busy']=True;threading.Thread(target=_remember_fetch,args=(key,fetch),daemon=True).start()
   seen=slot['at'];until=time.time()+((INFO_WAIT if wait is None else wait) if slot['have'] else first)
   while slot['busy'] and slot['at']==seen and time.time()<until:_info_cond.wait(max(0.05,min(1,until-time.time())))
  return (slot['data'] if slot['have'] else None),slot['have'],slot['error']

def forget(*keys):
 """이 PC가 방금 바꾼 NAS 기록: 다음 조회는 새로 읽은 값을 기다립니다."""
 with _info_cond:
  for key in keys:
   slot=_info_cache.get(key)
   if slot:slot.update(have=False,data=None,at=0.0,gen=slot['gen']+1)

views_load()

_project_dirs={}
def worker_project_dir(wid):
 """Worker 작업 폴더 경로(바뀌지 않는 값). 한 번 알아내면 기억해, 로그 조회가 RAW 목록 갱신을 기다리지 않게 합니다."""
 if wid not in _project_dirs:_project_dirs[wid]=raw_worker_info(wid,first=15)['project_dir']
 return _project_dirs[wid]

def raw_worker_info(wid=DEFAULT_WORKER,first=150):
 data,have,error=remembered(wid,lambda:call('GET','/worker/info',worker_id=wid,timeout=INFO_TIMEOUT),first=first)
 if not have:
  raise HTTPException(503,'GPU PC가 NAS의 RAW 목록을 아직 읽고 있습니다. NAS 응답이 느립니다. 잠시 뒤 다시 열어 주세요.'+(' ('+error+')' if error else ''))
 return dict(data)

def nas_view(name,fetch):
 """NAS 관제 기록을 화면 표시용으로 읽습니다(기억해 둔 값 우선). 아직 읽지 못했으면 예외."""
 data,have,error=remembered('nas:'+name,fetch,fresh=NAS_FRESH,wait=NAS_WAIT,first=NAS_FIRST)
 if not have:raise OSError('NAS 관제 기록을 아직 읽지 못했습니다: '+(error or name))
 return dict(data) if isinstance(data,dict) else data

def active_dags():
 return [(wid,mode,dag) for wid,mode,dag in dag_entries() if worker(wid,False)['enabled']]

@lru_cache(maxsize=32)
def review_queue_lock(worker_id):
 return threading.Lock()

# worker_id → (새로 확인할 시각, 항목, 받은 시각). 화면 요청은 이 값을 바로 받고, 오래된 값은 뒤에서 새로 받아 옵니다.
review_queue_cache = {}
review_queue_state = {'gen':{}, 'refreshing':set(), 'failed':{}}
review_refresh_lock = threading.Lock()
REVIEW_QUEUE_FRESH=15     # 이 시간(초) 안에는 Worker에 다시 묻지 않음
REVIEW_QUEUE_STALE=120    # 이보다 오래된 값은 쓰지 않고 새로 받아 올 때까지 기다림
REVIEW_QUEUE_TIMEOUT=60

def invalidate_review_queue(worker_id):
 """검수 결정·마스크 수정 등으로 대기열이 바뀌었을 때: 다음 요청은 Worker에서 새로 받아 옵니다."""
 state=review_queue_state
 state['gen'][worker_id]=state['gen'].get(worker_id,0)+1
 state['failed'].pop(worker_id,None)
 review_queue_cache.pop(worker_id,None)

def fetch_review_queue(pc):
 worker_id=pc['id']
 result=call('GET','/kaist-review/dags/'+pc['review_dag']+'/queue',worker_id=worker_id,timeout=REVIEW_QUEUE_TIMEOUT)
 return [dict(row,worker_id=worker_id,worker_label=pc['label']) for row in result['reviews']
         if access.execution_worker(row['episode'])==worker_id]

def refresh_review_queue(pc,gen):
 worker_id=pc['id'];state=review_queue_state
 try:
  items=fetch_review_queue(pc)
  if state['gen'].get(worker_id,0)==gen:
   now=time.monotonic();review_queue_cache[worker_id]=(now+REVIEW_QUEUE_FRESH,items,now)
 except Exception as exc:
  # 실패하면 지금 값을 조금 더 쓰고, REVIEW_QUEUE_STALE이 지나면 '연결 불가'로 바뀝니다.
  print('검수 대기열 갱신 실패:',worker_id,type(exc).__name__,flush=True)
  cached=review_queue_cache.get(worker_id)
  if cached and state['gen'].get(worker_id,0)==gen:
   review_queue_cache[worker_id]=(time.monotonic()+10,cached[1],cached[2])
 finally:
  state['refreshing'].discard(worker_id)

# 검수 승인 직후 Airflow가 승인 단계를 끝내고 다음 단계를 시작하기까지 몇 초가 걸립니다. 그 사이 목록이 그대로
# '… 승인 대기'로 보이면 작업자가 승인이 안 된 줄 압니다(2026-12-03). 승인한 에피소드·단계를 잠깐 기억해
# RAW 목록·작업 현황에 '승인 완료 · 다음 단계 준비 중'으로 보여 주고, 표시용 상태 캐시를 비워 바로 새 상태를 읽게 합니다.
# 표시 전용: 실행·판단에는 쓰지 않습니다.
APPROVED_SHOW_S=90
_approved_recent={}
def state_is_gate(task):
 return task['task_id'] in ('mask_approved','tracking_approved') and task['state'] not in ('failed','up_for_retry')

def mark_approved(episode,stage):
 _approved_recent[(episode,stage)]=time.monotonic()
 forget_status_view()
 with _tasks_view_lock:_tasks_view.clear()

def just_approved(episode,stage):
 t=_approved_recent.get((episode,stage))
 return bool(t and time.monotonic()-t<APPROVED_SHOW_S)

def nudge_gate(worker_id,episode,stage):
 """검수 승인 직후 그 에피소드 실행의 승인 대기 센서(mask_approved/tracking_approved)를 바로 다시 확인하게 합니다.
 센서는 5초 간격으로도 확인하므로, 실패해도 조금 늦게 진행될 뿐입니다."""
 nudged=[]
 for wid,_,dag in active_dags():
  if wid!=worker_id:continue
  runs=local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'limit':50,'order_by':'-logical_date','state':['running']})['dag_runs']
  for run in runs:
   if run.get('conf',{}).get('episode_id')!=episode:continue
   base=f'/api/v2/dags/{dag}/dagRuns/'+quote(run['dag_run_id'],safe='')
   try:ti=local_api('GET',base+'/taskInstances/'+stage)
   except Exception:continue
   if ti.get('state')!='up_for_reschedule':continue
   local_api('POST',f'/api/v2/dags/{dag}/clearTaskInstances',json={'dag_run_id':run['dag_run_id'],'task_ids':[stage],'only_failed':False,
    'reset_dag_runs':False,'include_upstream':False,'include_downstream':False,'dry_run':False,'note':'review approved: check gate now'})
   nudged.append(run['dag_run_id'])
 return nudged

def worker_review_queue(pc):
 worker_id=pc['id'];state=review_queue_state
 unavailable=[{'worker_id':worker_id,'unavailable':True}]
 cached=review_queue_cache.get(worker_id);now=time.monotonic()
 if cached and now-cached[2]<REVIEW_QUEUE_STALE:
  if now>=cached[0]:
   with review_refresh_lock:
    start=worker_id not in state['refreshing']
    if start:state['refreshing'].add(worker_id)
   if start:threading.Thread(target=refresh_review_queue,args=(pc,state['gen'].get(worker_id,0)),daemon=True).start()
  return cached[1]
 with review_queue_lock(worker_id):
  cached=review_queue_cache.get(worker_id);now=time.monotonic()
  if cached and now<cached[0]:return cached[1]
  if now<state['failed'].get(worker_id,0):return unavailable
  gen=state['gen'].get(worker_id,0)
  try:items=fetch_review_queue(pc)
  except (httpx.HTTPError,OSError,ValueError,subprocess.SubprocessError):
   # 실패도 잠깐 기억해, 줄 선 요청들이 차례로 다시 기다리지 않게 합니다.
   state['failed'][worker_id]=time.monotonic()+10
   return unavailable
  if state['gen'].get(worker_id,0)==gen:
   now=time.monotonic();review_queue_cache[worker_id]=(now+REVIEW_QUEUE_FRESH,items,now)
  return items

def all_review_items(worker_id=None):
 items=[]
 for pc in workers():
  if pc['enabled'] and (worker_id is None or pc['id']==worker_id):
   items.extend(worker_review_queue(pc))
 return items

@app.get('/api/workers')
def worker_list(req:Request):
 guard(req)
 return {'workers':[{'id':w['id'],'label':w['label'],'enabled':w['enabled']} for w in workers()]}

airflow_client = httpx.Client(base_url=AIRFLOW_API, trust_env=False, timeout=20)
airflow_auth_lock = threading.Lock()
airflow_token = None

def local_api(method, path, **kwargs):
 global airflow_token
 rejected = None
 for attempt in range(2):
  with airflow_auth_lock:
   if airflow_token is None or airflow_token == rejected:
    users = json.loads(AIRFLOW_USERS.read_text())
    name = os.environ.get('KAIST_AIRFLOW_USER') or next(iter(users))
    auth = airflow_client.post('/auth/token', json={'username': name, 'password': users[name]})
    auth.raise_for_status()
    airflow_token = auth.json()['access_token']
   current = airflow_token
  response = airflow_client.request(method, path, headers={'Authorization': 'Bearer ' + current}, **kwargs)
  if response.status_code == 401 and attempt == 0:
   rejected = current
   continue
  response.raise_for_status()
  return response.json()

def ensure_worker_pool(pc):
 path='/api/v2/pools/'+quote(pc['pool'],safe='')
 try:
  current=local_api('GET',path)
  # 예전 1슬롯 풀을 동시 실행 수에 맞춰 늘립니다.
  if current.get('slots',0)<POOL_SLOTS:
   # 실패해도 실행은 막지 않습니다(슬롯 1개로 순서 대기). Airflow 화면 Admin→Pools에서 직접 늘릴 수 있습니다.
   try:local_api('PATCH',path,params={'update_mask':'slots'},json={'name':pc['pool'],'slots':POOL_SLOTS,'include_deferred':current.get('include_deferred',False)})
   except httpx.HTTPError as exc:print('GPU 풀 슬롯 변경 실패:',pc['pool'],exc,flush=True)
  return
 except httpx.HTTPStatusError as exc:
  if exc.response.status_code!=404:raise
 try:
  local_api('POST','/api/v2/pools',json={'name':pc['pool'],'slots':POOL_SLOTS,'description':pc['label']})
 except httpx.HTTPStatusError as exc:
  if exc.response.status_code!=409:raise
  local_api('GET',path)

async def prepare_worker_pools():
 # NAS에서 UI가 Airflow보다 먼저 시작될 수 있습니다.
 while True:
  try:
   for pc in workers():
    if pc['enabled']:await asyncio.to_thread(ensure_worker_pool,pc)
   return
  except (OSError,httpx.HTTPError,ValueError) as exc:
   print('GPU 슬롯 초기화 재시도:',type(exc).__name__,flush=True)
   await asyncio.sleep(30)

def guard(req,nonce=True):
 if req.headers.get('host') not in ALLOWED_HOSTS:raise HTTPException(403,'허용되지 않은 주소입니다.')
 if req.method=='POST':
  if urlsplit(req.headers.get('origin','')).netloc!=req.headers.get('host'):raise HTTPException(403,'같은 화면에서 요청하세요.')
  if nonce and not secrets.compare_digest(req.headers.get('x-platform-csrf',''),CSRF):raise HTTPException(403,'화면을 새로고침하세요.')
 if req.url.path.startswith(('/api/','/kaist-review/')) and req.url.path not in ('/api/session','/api/login'):
  access.user(req)

@app.middleware('http')
async def errors(req,call_next):
 if UI_PASSWORD_FILE:
  expected_user=os.environ.get('KAIST_UI_USER','operator')
  try:
   scheme,encoded=req.headers.get('authorization','').split(' ',1)
   username,password=base64.b64decode(encoded,validate=True).decode().split(':',1)
   valid=scheme.lower()=='basic' and secrets.compare_digest(username.encode(),expected_user.encode()) and secrets.compare_digest(password.encode(),Path(UI_PASSWORD_FILE).read_text().strip().encode())
  except (ValueError,UnicodeError):valid=False
  # PC 연동: 다른 PC에서 로그인해 넘어온 1회용 토큰(/sso)과, 그렇게 만든 유효한 로그인 세션은 이 PC의
  # 사이트 비밀번호를 다시 묻지 않습니다(세션은 비밀번호를 통과한 PC의 로그인으로만 생깁니다).
  if not valid and req.url.path=='/sso':valid=True
  if not valid and req.cookies.get(access.SESSION_COOKIE):
   try:access.user(req);valid=True
   except HTTPException:pass
  if not valid:return Response('로그인이 필요합니다.',status_code=401,headers={'WWW-Authenticate':'Basic realm="KAIST"'},media_type='text/plain')
 began=time.time()
 try:
  response=await call_next(req)
  # 느린 요청은 기록해 둡니다(NAS가 느릴 때 어느 화면이 밀리는지 로그로 확인).
  if time.time()-began>=SLOW_REQUEST_S:print(f'slow request {time.time()-began:.1f}s {req.method} {req.url.path}',flush=True)
  return response
 except Exception as e:
  print(type(e).__name__,str(e)[:500],flush=True)
  return Response(json.dumps({'detail':'서버 연결 또는 처리에 실패했습니다. 연결 상태와 작업 로그를 확인하세요.'},ensure_ascii=False),status_code=502,media_type='application/json')

@app.get('/')
def home(req:Request):
 guard(req)
 page=(Path(__file__).parent/'index.html').read_text().replace('__CSRF__',CSRF)
 if access.EXTRA_NAMES:page=page.replace('<option>PC6</option>','<option>PC6</option>'+''.join(f'<option>{n}</option>' for n in access.EXTRA_NAMES),1)  # 추가 로그인 이름(KAIST_EXTRA_LOGIN_NAMES)
 if not hand_shape.ui_enabled():page=hand_shape.strip_ui(page)  # 사람별 손 형상 화면을 쓰지 않는 PC(기본)
 return HTMLResponse(page,headers={'Cache-Control':'no-store','Content-Security-Policy':"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; frame-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'"})

class Login(BaseModel):
 name:str=Field(default='',max_length=80)
 role:str='operator'
 password:str=''

@app.get('/guide')
def guide_page(req:Request):
 """사이드바 '작업 가이드': worker-guide/README.md를 그대로 보여 줍니다."""
 guard(req)
 import guide
 page=guide.page()
 if not page:raise HTTPException(404,'가이드 문서가 이 PC에 없습니다.')
 return HTMLResponse(page,headers={'Cache-Control':'no-store','Content-Security-Policy':"default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'"})

@app.get('/guide/img/{name}')
def guide_image(name:str,req:Request):
 guard(req)
 import guide
 p=guide.image(name)
 if not p:raise HTTPException(404,'그림이 없습니다.')
 return FileResponse(p,media_type='image/png')

@app.get('/api/session')
def session(req:Request):
 guard(req)
 try:return access.user(req)
 except HTTPException:return {'name':None,'role':None}

@app.post('/api/login')
def login(data:Login,req:Request):
 guard(req)
 if data.role not in ('operator','admin'):raise HTTPException(400,'이름과 역할을 확인하세요.')
 if data.role=='admin':
  # 관리자: PC 선택 없이 비밀번호만 확인하고 이 화면에서 바로 관리합니다(다른 PC로 넘기지 않음).
  users=json.loads(AIRFLOW_USERS.read_text())
  expected=users.get(os.environ.get('KAIST_AIRFLOW_USER','admin'),'')
  if not expected or not secrets.compare_digest(data.password.encode(),expected.encode()):raise HTTPException(403,'관리자 비밀번호가 일치하지 않습니다.')
  token=access.login(access.ADMIN_NAME,'admin')
  with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),access.ADMIN_NAME,'login-admin on '+access.here_pc()))
  response=Response(json.dumps({'name':access.here_pc(),'role':'admin','label':access.ADMIN_NAME,'admin_login':True},ensure_ascii=False),media_type='application/json')
  response.set_cookie(access.SESSION_COOKIE,token,httponly=True,samesite='strict',secure=req.url.scheme=='https',max_age=43200)
  return response
 name=access.pc_name(data.name)
 if not name:raise HTTPException(403,'PC1 ~ PC6 중 하나의 이름으로만 로그인할 수 있습니다.')
 # 로그인 이름 = 조작할 PC. 다른 PC 이름이면 그 PC의 UI로 넘겨줍니다(NAS 1회용 토큰, 다시 로그인 불필요).
 if fleet.MACHINE_PC and name.lower()!=fleet.MACHINE_PC:
  target=name.lower();st=fleet.read_pc(target) if fleet.available() else None
  url=((st or {}).get('meta') or {}).get('ui_url')
  if not st or not st.get('online') or not url:
   raise HTTPException(409,f'{name} 화면에 연결할 수 없습니다. {name}의 UI가 켜져 있고 NAS에 연결되어 있는지 확인하세요. (이 화면은 {fleet.MACHINE_PC.upper()}입니다)')
  token_value=fleet.handoff_create(target,name,data.role)
  with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),name,'login-handoff '+fleet.MACHINE_PC+'->'+target))
  return {'name':name,'role':data.role,'redirect':url.rstrip('/')+'/sso?t='+quote(token_value)}
 token=access.login(name,data.role)
 response=Response(json.dumps({'name':name,'role':data.role}),media_type='application/json')
 response.set_cookie(access.SESSION_COOKIE,token,httponly=True,samesite='strict',secure=req.url.scheme=='https',max_age=43200)
 return response

@app.get('/sso')
def sso(req:Request,t:str=''):
 """다른 PC 화면에서 이 PC 이름으로 로그인했을 때 넘어오는 곳. 토큰은 한 번만, 60초 안에만 쓸 수 있습니다."""
 guard(req)
 h=fleet.handoff_take(t)
 if not h:return HTMLResponse('<meta charset="utf-8"><p>로그인 연결이 만료되었거나 이미 사용되었습니다. <a href="/">다시 로그인</a>하세요.</p>',status_code=403)
 token_value=access.login(h['name'],h['role'])
 with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),h['name'],'login-sso from '+str(h.get('from'))))
 response=RedirectResponse('/',status_code=303)
 response.set_cookie(access.SESSION_COOKIE,token_value,httponly=True,samesite='lax',secure=req.url.scheme=='https',max_age=43200)
 return response

@app.post('/api/logout')
def logout(req:Request):
 guard(req)
 with access.db() as c:c.execute('DELETE FROM ui_sessions WHERE token=?',(req.cookies.get(access.SESSION_COOKIE,''),))
 response=Response('{}',media_type='application/json');response.delete_cookie(access.SESSION_COOKIE);return response

@app.get('/api/operators')
def operators(req:Request):
 guard(req);access.admin(req)
 with access.db() as c:names=[r[0] for r in c.execute("SELECT DISTINCT name FROM ui_sessions WHERE role='operator' ORDER BY name")]
 own=access.owners()
 return {'names':names,'episodes':[{'episode':ep,'operator':own.get(ep)} for ep in raw_worker_info()['episodes']]}

@app.post('/api/operators/assign')
def operator_assign(data:dict,req:Request):
 guard(req);access.admin(req)
 ep=data.get('episode');name=str(data.get('operator','')).strip()
 if ep not in raw_worker_info()['episodes'] or not name or len(name)>80:raise HTTPException(400,'에피소드와 이름을 확인하세요.')
 if any(r['episode']==ep for r in intake.rows()):
  try:intake.assign(ep,name,'gpu_4090_a')
  except ValueError as e:raise HTTPException(409,str(e))
 else:
  # Existing local episodes can be assigned without inventing NAS upload records.
  with access.db() as c:
   old=c.execute('SELECT operator FROM episode_owners WHERE episode=?',(ep,)).fetchone()
   if old and old[0]!=name:raise HTTPException(409,'기존 배정 변경은 아직 지원하지 않습니다.')
   c.execute('INSERT OR REPLACE INTO episode_owners VALUES(?,?)',(ep,name))
 access.audit(req,'assign '+ep+' '+name)
 return {'ok':True}

# RAW 대기열 시작일: 이 날짜(촬영일) 이전 RAW는 새로 배정·표시하지 않습니다.
# 이미 담당자나 실행 기록이 있는 RAW는 진행 중 작업이므로 그대로 보여 줍니다.
RAW_QUEUE_START='20261116'

def raw_in_queue(ep,owners,started=()):
 m=re.match(r'ep_(\d{8})_',ep)
 return bool(m and m.group(1)>=RAW_QUEUE_START) or bool(owners.get(ep)) or ep in started

def raw_row(ep,owner,user):
 can_run=not owner or owner==user['name']
 visible=can_run or user['role']=='admin'
 return {'episode':ep,'operator':owner if visible else None,'can_run':can_run}

@app.get('/api/info')
def info(req:Request):
 guard(req)
 wid=selected_worker(req)
 d=raw_worker_info(wid)
 d['central_ready']=local_api('GET','/api/v2/monitor/health')['scheduler']['status']=='healthy'
 d['server_ready']=True
 d['airflow_public_url']=AIRFLOW_PUBLIC
 d['gpu_test_enabled']='test' in DIRECT_DAGS and access.user(req)['role']=='admin'
 owners=access.owners();user=access.user(req)
 try:elsewhere=nas_view('taken',fleet.raw_taken_elsewhere) if fleet.available() else {}
 except Exception:elsewhere={}
 d['episodes']=[ep for ep in d['episodes'] if raw_in_queue(ep,owners) and (ep not in elsewhere or owners.get(ep))]
 d['raw_episodes']=[raw_row(ep,owners.get(ep),user) for ep in d['episodes']]
 d['episodes']=[ep for ep in d['episodes'] if access.selectable(req,ep)]
 return d

class Launch(BaseModel):
 worker_id:str=DEFAULT_WORKER
 mode:str
 defer_mano:bool=False
 episode_id:str=Field(default='',pattern=r'^(ep_[A-Za-z0-9_]+)?$')
 sam_prompt:str=Field(default='',max_length=200)
 confirmed:bool=False
 preview_episode:str=''
 sam_object_mode:str='text'
 sam_object_bboxes:dict|None=None
 sam_object_points:dict|None=None
 sam_hand_mode:str='text'  # 손 분할: text(텍스트 기준선+손 ROI) 또는 point_track(첫 프레임 포인트 → 손 추적, 텍스트 손 분할 생략)
 sam_hand_points:dict|None=None
 sam_seed_raw:list|None=None  # 기준 프레임(테스트 옵션): 포인트를 찍은 프레임의 카메라 1~4 RAW 번호. None=첫 프레임
 target_fps:int=15  # 처리 fps: 15(기본 · 30fps 촬영에서 프레임을 하나 걸러 하나 사용) 또는 30(모든 프레임)
 hand_profile:str|None=Field(default=None,max_length=64)  # 손 형상(MANO β): 프로필 ID, ''=에피소드마다 β 보정, None=자동(날짜 규칙 → 지정 → 이 PC 기본값)
 prep:bool=False  # True: RAW 전처리만 하고 'SAM3 설정 대기'에서 멈춤(분할 대상은 나중에 입력)

gpu_cache={}
def local_gpu_status():
 """Worker에 /worker/gpu가 아직 배포되지 않았을 때(재시작 전) UI와 같은 PC의 nvidia-smi로 대신 조회합니다."""
 out=subprocess.check_output(['nvidia-smi','--query-gpu=index,name,uuid,memory.used,memory.total,utilization.gpu','--format=csv,noheader,nounits'],text=True,timeout=10)
 num=lambda v:int(float(v)) if v.replace('.','',1).isdigit() else None
 rows=[[v.strip() for v in line.split(',')] for line in out.strip().splitlines() if ',' in line]
 return {'gpus':[{'index':num(i),'name':n,'uuid':u,'used_mb':num(used),'total_mb':num(total),'util':num(util),'processes':[]} for i,n,u,used,total,util in rows],'worker_gpu_uuid':None}

@app.get('/api/gpu')
def gpu_usage(req:Request):
 guard(req)
 wid=selected_worker(req)
 hit=gpu_cache.get(wid)
 if hit and time.monotonic()-hit[0]<2:return hit[1]
 try:d=call('GET','/worker/gpu',worker_id=wid)
 except (httpx.HTTPError,OSError,ValueError) as exc:
  if wid!=DEFAULT_WORKER:raise HTTPException(503,'GPU 상태를 불러오지 못했습니다.') from exc
  try:d=local_gpu_status()
  except (OSError,subprocess.SubprocessError) as err:raise HTTPException(503,'GPU 상태를 불러오지 못했습니다.') from err
 gpu_cache[wid]=(time.monotonic(),d)
 return d

# ---- 사이드바 '지금 진행 중': 이 PC Worker의 실행·대기 단계 + 단계별 예상 소요 시간 ----
# 예상 시간 = 단계별 '프레임당 평균 시간'(ESTIMATE_SINCE 이후 성공 기록만, 오류·실패·중단 제외 · 재시도 전 시도 포함) × 이 에피소드 프레임 수.
# 프레임 수(전처리 후 프레임, 이후 단계에서 변하지 않음)를 아직 모르면 같은 기간 평균 소요 시간을 씁니다.
ESTIMATE_SINCE=datetime.fromisoformat(os.environ.get('KAIST_ESTIMATE_SINCE','2026-11-17T15:00:00+09:00')).timestamp()
ESTIMATE_SKIP={'sam_settings_ready','mask_approved','tracking_approved'}   # 검수·설정 대기 관문: 시간은 작업자에게 달림
ACTIVITY_STALE_SECONDS=12*3600
_estimate_cache=[0.0,{}]

def _job_dirs():
 root=worker_jobs_dir()
 try:return [d for d in root.iterdir() if d.is_dir() and not d.name.startswith('_')] if root and root.is_dir() else []
 except OSError:return []

def stage_estimates():
 """{stage:{per_frame,frames,runs,mean,timed}} 60초 캐시. per_frame=총 소요 시간/총 프레임(프레임 수를 아는 기록만)."""
 if time.monotonic()-_estimate_cache[0]<60:return _estimate_cache[1]
 try:frames={r['episode']:r['prepared'] for r in episode_frame_rows() if r.get('prepared')}
 except Exception:frames={}
 acc={}
 for d in _job_dirs():
  try:req=json.loads((d/'request.json').read_text())
  except (OSError,ValueError):continue
  files=[d/'status.json']+(sorted((d/'attempts').glob('*/status.json')) if (d/'attempts').is_dir() else [])
  for f in files:
   try:st=json.loads(f.read_text())
   except (OSError,ValueError):continue
   s,e=st.get('started'),st.get('finished')
   if st.get('state')!='success' or st.get('error') or not s or not e or s<ESTIMATE_SINCE or e<s:continue
   a=acc.setdefault(req.get('stage'),{'secs':0.0,'frames':0,'fsecs':0.0,'runs':0,'timed':0})
   a['secs']+=e-s;a['timed']+=1
   n=frames.get(req.get('episode'))
   if n:a['fsecs']+=e-s;a['frames']+=n;a['runs']+=1
 out={k:{'per_frame':a['fsecs']/a['frames'] if a['frames'] else None,'frames':a['frames'],'runs':a['runs'],
         'mean':a['secs']/a['timed'],'timed':a['timed']} for k,a in acc.items() if k}
 _estimate_cache[:]=[time.monotonic(),out]
 return out

def episode_prepared_frames(ep,cache):
 if ep not in cache:
  n=stage_frames(Path(WORK_DIR),ep).get('prepared') if WORK_DIR and re.fullmatch(r'ep_[A-Za-z0-9_]+',ep or '') else None
  if not n:
   try:
    with frames_db() as c:row=c.execute('SELECT prepared FROM episode_frames WHERE episode=?',(ep,)).fetchone()
    n=row[0] if row else None
   except Exception:n=None
  cache[ep]=n
 return cache[ep]

# 작업 폴더(jobs/<id>)의 status.json·request.json을 읽은 값. status.json 수정 시각·크기가 그대로면 다시 읽지 않습니다.
# (정식 PC1은 작업 폴더가 수천 개라, 진행 상황 표시가 5초마다 전부 다시 읽어 CPU를 많이 썼음)
_job_status_cache={}
def _job_status(d):
 try:sig=(d/'status.json').stat();sig=(sig.st_mtime_ns,sig.st_size)
 except OSError:_job_status_cache.pop(str(d),None);return None,None
 hit=_job_status_cache.get(str(d))
 if hit and hit[0]==sig:return hit[1],hit[2]
 try:st=json.loads((d/'status.json').read_text())
 except (OSError,ValueError):return None,None
 try:rq=json.loads((d/'request.json').read_text())
 except (OSError,ValueError):rq=None
 if rq is not None:_job_status_cache[str(d)]=(sig,st,rq)  # request.json이 아직 없으면 기억하지 않고 다음에 다시 읽음
 return st,rq

# ---- 추적 우선 모드(이 PC Worker 설정): 기다리는 추적이 SAM3·3D 복원·MANO보다 먼저 GPU 자리를 잡고,
# 추적은 설정한 개수(기본 3개)까지 함께 돕니다. 값은 Worker(worker/track_priority.json)에 두고 다음 자리 배분부터 바로 적용됩니다.
class TrackPriority(BaseModel):
 on:bool
 slots:int=3

def _track_priority_call(method,**kw):
 try:return {'available':True,**call(method,'/worker/track-priority',worker_id=DEFAULT_WORKER,**kw)}
 except httpx.HTTPStatusError as e:
  if e.response.status_code==404:return {'available':False}   # Worker가 아직 이 기능 이전 버전
  try:detail=e.response.json().get('detail')
  except ValueError:detail=None
  raise HTTPException(e.response.status_code,detail or 'Worker 요청 실패')
 except httpx.HTTPError as e:raise HTTPException(503,'Worker에 연결하지 못했습니다: '+str(e)[:200])

@app.get('/api/track-priority')
def get_track_priority(req:Request):
 guard(req)
 return _track_priority_call('GET')

@app.post('/api/track-priority')
def set_track_priority(data:TrackPriority,req:Request):
 guard(req);u=access.user(req)
 if not 1<=data.slots<=4:raise HTTPException(400,'추적 동시 실행 수는 1~4개입니다.')
 r=_track_priority_call('POST',json={'on':data.on,'slots':data.slots,'by':u.get('label') or u['name']})
 access.audit(req,f"track-priority {'on' if data.on else 'off'} slots={data.slots}")
 return r

@app.get('/api/activity')
def activity(req:Request):
 guard(req)
 wid=selected_worker(req)
 if wid!=DEFAULT_WORKER:return {'available':False,'items':[]}   # 작업 기록은 이 PC Worker 폴더에서만 읽습니다
 now=time.time();items=[];frame_cache={};ready_today=set()
 t=time.localtime(now);midnight=time.mktime((t.tm_year,t.tm_mon,t.tm_mday,0,0,0,0,0,-1))
 for d in _job_dirs():
  st,rq=_job_status(d)
  if st is None:continue
  # 오늘(이 PC 시간대 0시 이후) 추적 검수까지 통과 = 첫 실행을 끝내 3D 복원 일괄 실행 대기가 된 에피소드(같은 에피소드 재실행은 1개로 셈)
  if st.get('stage')=='tracking_approved' and st.get('state')=='success' and (st.get('finished') or 0)>=midnight:
   if rq is not None:ready_today.add(rq.get('episode'))
   continue
  if st.get('state') not in ('running','queued') or st.get('stage') in ESTIMATE_SKIP:continue
  if now-(st.get('started') or st.get('created') or 0)>ACTIVITY_STALE_SECONDS:continue
  if rq is None:continue
  items.append({'episode':rq.get('episode'),'stage':rq.get('stage'),'run_id':rq.get('run_id'),'state':st['state'],
                'created':st.get('created'),'started':st.get('started') if st['state']=='running' else None,
                'gpu_slot':st.get('gpu_slot'),'progress':st.get('progress')})
 est=stage_estimates()
 for it in items:
  e=est.get(it['stage']);n=episode_prepared_frames(it['episode'],frame_cache)
  it['frames']=n
  if e and e['per_frame'] and n:it['estimate']={'seconds':e['per_frame']*n,'per_frame':e['per_frame'],'basis':'frames','runs':e['runs']}
  elif e:it['estimate']={'seconds':e['mean'],'basis':'mean','runs':e['timed']}
  else:it['estimate']=None
  ref=it['started'] if it['state']=='running' else it['created']
  it['elapsed']=max(0,now-ref) if ref else None
 items.sort(key=lambda x:(x['state']!='running',x['started'] or x['created'] or 0))
 # 실행 대기열(동시 실행 2개가 차 있을 때 넣은 새 실행·실패 단계 다시 실행): 사이드바에 순서대로 보여 줍니다.
 try:queue=[dict(q,waited=max(0,now-q['created'])) for q in run_queue_view()['items'] if q['worker_id']==wid]
 except Exception:queue=[]
 return {'available':True,'items':items,'queue':queue,'since':ESTIMATE_SINCE,'ready_today':len(ready_today-{None})}

def object_bboxes(value):
 # 선택 옵션: 첫 프레임 bbox(카메라 1~4 → 0~3, 정규화 x,y,w,h). Worker에서도 같은 기준으로 다시 검사합니다.
 if not isinstance(value,dict) or sorted(value)!=['0','1','2','3']:raise HTTPException(400,'bbox 물체 추적은 카메라 4대 모두 첫 프레임에서 물체 bbox를 그려야 합니다.')
 result={}
 for cam,box in value.items():
  if not isinstance(box,list) or len(box)!=4 or any(isinstance(v,bool) or not isinstance(v,(int,float)) for v in box):raise HTTPException(400,'bbox 형식이 잘못되었습니다.')
  x,y,w,h=(round(float(v),4) for v in box)
  if not (0<=x<1 and 0<=y<1 and w>=0.01 and h>=0.01 and x+w<=1.0001 and y+h<=1.0001):raise HTTPException(400,f'카메라 {int(cam)+1} bbox가 화면 밖이거나 너무 작습니다.')
  result[cam]=[x,y,w,h]
 return result

def hand_points(data):
 """손 포인트 방식(선택): 물체 bbox/포인트 추적과 함께만. 형식은 물체 포인트와 같습니다(카메라 4대 모두, 포함 포인트 1개 이상)."""
 if data.sam_hand_mode not in ('text','point_track'):raise HTTPException(400,'손 분할 방식을 확인하세요.')
 if data.sam_hand_mode=='text':
  if data.sam_hand_points:raise HTTPException(400,'손 포인트는 손 포인트 방식에서만 보냅니다.')
  return None
 if data.sam_object_mode not in ('bbox_track','point_track'):raise HTTPException(400,'손 포인트 방식은 물체 포인트(또는 bbox) 추적과 함께만 쓸 수 있습니다.')
 value=data.sam_hand_points
 if isinstance(value,dict) and any(isinstance(v,dict) for v in value.values()):return hand_points_by_side(value)
 try:return object_points(value)
 except HTTPException as e:raise HTTPException(400,'손 포인트: '+str(e.detail).replace('포인트 물체 추적은','손 포인트 방식은').replace('물체를 클릭','손을 클릭')) from e

HAND_SIDES={'right':'오른손','left':'왼손'}
def hand_points_by_side(value):
 """양손 형식 {"0".."3": {"right": [...], "left": [...]}}: 작업자가 손마다 찍은 포인트. 왼손만 있어도 됩니다.
 카메라 4대가 같은 손 구성이어야 합니다(MANO가 손마다 카메라 4대를 함께 씁니다). Worker(parse_hand_points)도 같은 기준으로 다시 검사합니다."""
 if sorted(value)!=['0','1','2','3'] or not all(isinstance(v,dict) for v in value.values()):raise HTTPException(400,'손 포인트 방식은 카메라 4대 모두 손을 클릭해야 합니다.')
 layout=None
 for cam,by in value.items():
  if not by or set(by)-set(HAND_SIDES):raise HTTPException(400,'손 포인트는 오른손/왼손으로만 나눕니다.')
  sides=tuple(s for s in HAND_SIDES if by.get(s))
  if layout is None:layout=sides
  elif sides!=layout:raise HTTPException(400,f'카메라 {int(cam)+1}: 찍은 손(오른손/왼손)이 다른 카메라와 다릅니다. 찍은 손은 카메라 4대 모두에 찍으세요.')
 if not layout:raise HTTPException(400,'손 포인트가 없습니다.')
 result={c:{} for c in value}
 for side in layout:
  try:pts=object_points({c:value[c][side] for c in value})
  except HTTPException as e:raise HTTPException(400,HAND_SIDES[side]+' 포인트: '+str(e.detail).replace('포인트 물체 추적은','손 포인트 방식은').replace('물체를 클릭','손을 클릭')) from e
  for c,p in pts.items():result[c][side]=p
 return result

# ---- 기본 분할 방식(이 PC 설정) ----
# 실행 화면을 열었을 때 미리 선택되는 분할 방식. 이 PC의 UI DB에만 저장합니다(PC마다 따로). 실행할 때마다 바꿀 수 있습니다.
SAM_MODES={'point_track':'물체 포인트 + 손 텍스트','point_track_hand':'물체 포인트 + 손 포인트','text':'텍스트만','bbox_track':'물체 bbox + 손 텍스트 (테스트)'}
SAM_MODE_DEFAULT='point_track'

def settings_db():
 c=access.db()
 c.execute('CREATE TABLE IF NOT EXISTS ui_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL,by TEXT,at REAL)')
 return c

def sam_default_mode():
 with settings_db() as c:r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='sam_default_mode'").fetchone()
 mode=r['value'] if r and r['value'] in SAM_MODES else SAM_MODE_DEFAULT
 return {'mode':mode,'label':SAM_MODES[mode],'by':r['by'] if r else None,'at':r['at'] if r else None,'modes':SAM_MODES}

@app.get('/api/sam-default')
def get_sam_default(req:Request):
 guard(req)
 return sam_default_mode()

class SamDefault(BaseModel):
 mode:str

@app.post('/api/sam-default')
def set_sam_default(data:SamDefault,req:Request):
 """이 PC의 기본 분할 방식을 바꿉니다(이 PC에 로그인한 작업자·관리자)."""
 guard(req);u=access.user(req)
 if data.mode not in SAM_MODES:raise HTTPException(400,'분할 방식을 확인하세요.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('sam_default_mode',?,?,?)",(data.mode,u.get('label') or u['name'],time.time()))
 access.audit(req,'sam-default '+data.mode)
 return sam_default_mode()

# ---- SAM3 후 손·물체 겹침 자동 정리(이 PC 설정) ----
# 켜 두면 이후 이 PC에서 시작하는 모든 파이프라인 실행(연속 모드·전처리 일괄·대기열 포함)이 SAM3 직후 겹친 부분을 한쪽에서 지웁니다.
# 설정 기록이 없으면 끔입니다(작업자가 실행 설정의 'SAM3 후 자동 정리'에서 이 PC 기본값을 바꿉니다).
OVERLAP_MODES={'off':'끔','object':'손 위의 물체 (기본)','hand':'물체 위의 손'}
def overlap_clean_default():
 with settings_db() as c:r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='overlap_clean_auto'").fetchone()
 mode=r['value'] if r and r['value'] in OVERLAP_MODES else 'object'
 return {'mode':mode,'label':OVERLAP_MODES[mode],'by':r['by'] if r else None,'at':r['at'] if r else None,'modes':OVERLAP_MODES}

@app.get('/api/overlap-clean-default')
def get_overlap_clean_default(req:Request):
 guard(req)
 return overlap_clean_default()

class OverlapCleanDefault(BaseModel):
 mode:str

@app.post('/api/overlap-clean-default')
def set_overlap_clean_default(data:OverlapCleanDefault,req:Request):
 guard(req);u=access.user(req)
 if data.mode not in OVERLAP_MODES:raise HTTPException(400,'겹침 자동 정리 설정을 확인하세요.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('overlap_clean_auto',?,?,?)",(data.mode,u.get('label') or u['name'],time.time()))
 access.audit(req,'overlap-clean-default '+data.mode)
 return overlap_clean_default()

# ---- SAM3 후 빈 마스크 자동 채우기(이 PC 설정, 기본 켬) ----
# 켜 두면 이후 이 PC에서 시작하는 파이프라인 실행이 SAM3 직후, 비어 있는 손·물체 마스크를 이웃 프레임 마스크를 따라 채웁니다
# (검수 화면 '빈 마스크 일괄 적용'의 이어 붙이기를 클릭 없이 자동으로). 설정 기록이 없으면 켬입니다.
EMPTY_FILL_MODES={'off':'끔','on':'켬 (기본)'}
def empty_fill_default():
 with settings_db() as c:r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='empty_fill_auto'").fetchone()
 mode=r['value'] if r and r['value'] in EMPTY_FILL_MODES else 'on'
 return {'mode':mode,'label':EMPTY_FILL_MODES[mode],'by':r['by'] if r else None,'at':r['at'] if r else None,'modes':EMPTY_FILL_MODES}

@app.get('/api/empty-fill-default')
def get_empty_fill_default(req:Request):
 guard(req)
 return empty_fill_default()

@app.post('/api/empty-fill-default')
def set_empty_fill_default(data:OverlapCleanDefault,req:Request):
 guard(req);u=access.user(req)
 if data.mode not in EMPTY_FILL_MODES:raise HTTPException(400,'빈 마스크 자동 채우기 설정을 확인하세요.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('empty_fill_auto',?,?,?)",(data.mode,u.get('label') or u['name'],time.time()))
 access.audit(req,'empty-fill-default '+data.mode)
 return empty_fill_default()

# ---- SAM3 버전(이 PC 설정, 기본 새 버전) ----
# slim=새 버전(모델 가중치를 16비트로 두어 GPU 메모리를 줄임, worker dags/sam_slim.py), stock=이전 버전(원래 모델 그대로).
# 이후 이 PC에서 시작하는 실행에 적용됩니다. conf에 키가 없는 실행(이 옵션이 생기기 전에 시작해 대기 중인 실행 포함)은 새 버전으로 계산합니다.
SAM_VERSIONS={'slim':'새 버전 · GPU 메모리 절약 (기본)','stock':'이전 버전'}
def sam_version_default():
 with settings_db() as c:r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='sam_version'").fetchone()
 mode=r['value'] if r and r['value'] in SAM_VERSIONS else 'slim'
 return {'mode':mode,'label':SAM_VERSIONS[mode],'by':r['by'] if r else None,'at':r['at'] if r else None,'modes':SAM_VERSIONS}

@app.get('/api/sam-version-default')
def get_sam_version_default(req:Request):
 guard(req)
 return sam_version_default()

@app.post('/api/sam-version-default')
def set_sam_version_default(data:OverlapCleanDefault,req:Request):
 guard(req);u=access.user(req)
 if data.mode not in SAM_VERSIONS:raise HTTPException(400,'SAM3 버전 설정을 확인하세요.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('sam_version',?,?,?)",(data.mode,u.get('label') or u['name'],time.time()))
 access.audit(req,'sam-version-default '+data.mode)
 return sam_version_default()

# ---- SAM3 후 손목 경계 자동 정리(이 PC 설정, 기본 켬) ----
# 켜 두면 이후 이 PC에서 시작하는 파이프라인 실행이 SAM3 직후, 손 마스크의 들쭉날쭉한 손목 경계를 팔 축에 수직인 직선으로 자르고
# 앞뒤 프레임과 위치·기울기를 맞춥니다(검수 화면 '손목 경계 정리'를 자동으로). 설정 기록이 없으면 끔입니다.
WRIST_CLEAN_MODES={'off':'끔','on':'켬 (기본)'}
def wrist_clean_default():
 with settings_db() as c:r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='wrist_clean_auto'").fetchone()
 mode=r['value'] if r and r['value'] in WRIST_CLEAN_MODES else 'on'
 return {'mode':mode,'label':WRIST_CLEAN_MODES[mode],'by':r['by'] if r else None,'at':r['at'] if r else None,'modes':WRIST_CLEAN_MODES}

@app.get('/api/wrist-clean-default')
def get_wrist_clean_default(req:Request):
 guard(req)
 return wrist_clean_default()

@app.post('/api/wrist-clean-default')
def set_wrist_clean_default(data:OverlapCleanDefault,req:Request):
 guard(req);u=access.user(req)
 if data.mode not in WRIST_CLEAN_MODES:raise HTTPException(400,'손목 경계 자동 정리 설정을 확인하세요.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('wrist_clean_auto',?,?,?)",(data.mode,u.get('label') or u['name'],time.time()))
 access.audit(req,'wrist-clean-default '+data.mode)
 return wrist_clean_default()

# ---- SAM3 후 손가락 사이 빈틈 자동 채우기(이 PC 설정, 기본 켬) ----
# 켜 두면 SAM3 직후, 손·물체 마스크 사이에 끼어 둘 다 비어 있는 곳(손 윤곽의 틈·손가락 사이) 가운데 물체 색인 픽셀을 물체 마스크로 채웁니다.
GAP_FILL_MODES={'off':'끔','on':'켬 (기본)'}
def gap_fill_default():
 with settings_db() as c:r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='gap_fill_auto'").fetchone()
 mode=r['value'] if r and r['value'] in GAP_FILL_MODES else 'on'
 return {'mode':mode,'label':GAP_FILL_MODES[mode],'by':r['by'] if r else None,'at':r['at'] if r else None,'modes':GAP_FILL_MODES}

@app.get('/api/gap-fill-default')
def get_gap_fill_default(req:Request):
 guard(req)
 return gap_fill_default()

@app.post('/api/gap-fill-default')
def set_gap_fill_default(data:OverlapCleanDefault,req:Request):
 guard(req);u=access.user(req)
 if data.mode not in GAP_FILL_MODES:raise HTTPException(400,'손가락 사이 빈틈 자동 채우기 설정을 확인하세요.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('gap_fill_auto',?,?,?)",(data.mode,u.get('label') or u['name'],time.time()))
 access.audit(req,'gap-fill-default '+data.mode)
 return gap_fill_default()

# ---- SAM3 후 바닥 그림자 자동 지우기(이 PC 설정, 기본 켬) ----
# 켜 두면 SAM3 직후(빈 마스크 채우기 다음, 손목·빈틈·겹침 정리 전), 손가락 사이로 보이는 그림자 진 책상을 SAM3가 손으로 잡은 곳을 손 마스크에서 뺍니다(shadow_cut.py).
SHADOW_CUT_MODES={'off':'끔','on':'켬 (기본)'}
# 지우는 기준 dark(피부 밝기 대비 %, 0~100, 기본 30): 낮출수록 더 어두운 곳만 지웁니다(덜 지움). 자동 실행과 검수 화면 '그림자' 버튼에 같이 씁니다.
SHADOW_DARK_DEFAULT,SHADOW_DARK_MIN,SHADOW_DARK_MAX=30,0,100
def shadow_cut_default():
 with settings_db() as c:
  r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='shadow_cut_auto'").fetchone()
  q=c.execute("SELECT value,by,at FROM ui_settings WHERE key='shadow_cut_dark'").fetchone()
 mode=r['value'] if r and r['value'] in SHADOW_CUT_MODES else 'on'
 # 저장값: '55'(카메라 4대 공통) 또는 '55,55,45,55'(카메라별). darks = 항상 카메라 4대, dark = 4대가 같을 때 그 값(다르면 None).
 try:
  vals=[int(x) for x in q['value'].split(',')] if q else [SHADOW_DARK_DEFAULT]
  darks=vals*4 if len(vals)==1 else vals
  if len(darks)!=4 or not all(SHADOW_DARK_MIN<=x<=SHADOW_DARK_MAX for x in darks):raise ValueError
 except ValueError:darks=[SHADOW_DARK_DEFAULT]*4
 dark=darks[0] if len(set(darks))==1 else None
 return {'mode':mode,'label':SHADOW_CUT_MODES[mode],'by':r['by'] if r else None,'at':r['at'] if r else None,'modes':SHADOW_CUT_MODES,
         'dark':dark,'darks':darks,'dark_default':SHADOW_DARK_DEFAULT,'dark_min':SHADOW_DARK_MIN,'dark_max':SHADOW_DARK_MAX,'dark_by':q['by'] if q else None,'dark_at':q['at'] if q else None}

@app.get('/api/shadow-cut-default')
def get_shadow_cut_default(req:Request):
 guard(req)
 return shadow_cut_default()

@app.post('/api/shadow-cut-default')
def set_shadow_cut_default(data:OverlapCleanDefault,req:Request):
 guard(req);u=access.user(req)
 if data.mode not in SHADOW_CUT_MODES:raise HTTPException(400,'바닥 그림자 자동 지우기 설정을 확인하세요.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('shadow_cut_auto',?,?,?)",(data.mode,u.get('label') or u['name'],time.time()))
 access.audit(req,'shadow-cut-default '+data.mode)
 return shadow_cut_default()

class ShadowCutLevel(BaseModel):
 dark:int|None=None          # 카메라 4대 공통
 darks:list[int]|None=None   # 카메라별 [cam0,cam1,cam2,cam3]

@app.post('/api/shadow-cut-level')
def set_shadow_cut_level(data:ShadowCutLevel,req:Request):
 guard(req);u=access.user(req)
 darks=data.darks if data.darks is not None else [data.dark]*4 if data.dark is not None else None
 if darks is None or len(darks)!=4 or not all(SHADOW_DARK_MIN<=x<=SHADOW_DARK_MAX for x in darks):raise HTTPException(400,f'그림자 지우기 기준은 {SHADOW_DARK_MIN}~{SHADOW_DARK_MAX}% 사이로 입력하세요.')
 value=str(darks[0]) if len(set(darks))==1 else ','.join(map(str,darks))
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('shadow_cut_dark',?,?,?)",(value,u.get('label') or u['name'],time.time()))
 access.audit(req,f'shadow-cut-level {value}')
 return shadow_cut_default()

# ---- 손 형상(MANO β) 기본값(이 PC 설정) ----
# 실행 화면에서 미리 선택되는 손 형상 프로필. ''=에피소드마다 β 보정(기존 방식). 자동 지정 규칙(예: 12-03 촬영분 → User2)에 맞는 RAW는 규칙이 우선합니다.
def hand_profile_default():
 with settings_db() as c:r=c.execute("SELECT value,by,at FROM ui_settings WHERE key='hand_profile_default'").fetchone()
 return {'profile':r['value'] if r else '','by':r['by'] if r else None,'at':r['at'] if r else None}

class HandProfileDefault(BaseModel):
 profile:str=Field(default='',max_length=64)

@app.post('/api/hand-profile-default')
def set_hand_profile_default(data:HandProfileDefault,req:Request):
 guard(req);u=access.user(req)
 pid=data.profile.strip()
 if pid and pid not in [p['id'] for p in hand_shape.profile_marks(fleet.PC_ID).get('profiles') or []]:raise HTTPException(400,f'손 형상 프로필 {pid}이(가) 없습니다.')
 with settings_db() as c:c.execute("INSERT OR REPLACE INTO ui_settings VALUES('hand_profile_default',?,?,?)",(pid,u.get('label') or u['name'],time.time()))
 access.audit(req,'hand-profile-default '+(pid or '(episode)'))
 return hand_profile_default()

def hand_profile_choice(raw,explicit):
 """실행할 RAW에 남길 손 형상: 프로필 ID, ''(에피소드마다 β 보정) 또는 None(손대지 않음). 이 PC에서 꺼져 있으면 None."""
 marks=hand_shape.profile_marks(fleet.PC_ID)
 if not marks.get('enabled'):return None
 ids=[p['id'] for p in marks.get('profiles') or []]
 if explicit is not None:
  explicit=explicit.strip()
  if explicit and explicit not in ids:raise HTTPException(400,f'손 형상 프로필 {explicit}이(가) 없습니다.')
  return explicit
 # 자동(일괄 실행·연속 모드·예전 화면): 날짜 규칙이나 이미 지정한 RAW는 그대로, 아니면 이 PC 기본값
 if hand_shape.rule_for(raw) or raw in (marks.get('assignments') or {}) or raw in (marks.get('released') or []):return None  # 규칙·지정·해제(기본 방식 선택)는 그대로
 d=hand_profile_default()['profile']
 return d if d in ids else None

def object_points(value):
 # 선택 옵션: 첫 프레임 포인트(카메라 1~4 → 0~3, [x,y,label] 정규화, label 1=포함 0=제외). Worker에서도 다시 검사합니다.
 if not isinstance(value,dict) or sorted(value)!=['0','1','2','3']:raise HTTPException(400,'포인트 물체 추적은 카메라 4대 모두 첫 프레임에서 물체를 클릭해야 합니다.')
 result={}
 for cam,pts in value.items():
  if not isinstance(pts,list) or not 1<=len(pts)<=20:raise HTTPException(400,f'카메라 {int(cam)+1} 포인트는 1~20개여야 합니다.')
  clean=[]
  for pt in pts:
   if not isinstance(pt,list) or len(pt)!=3 or any(isinstance(v,bool) or not isinstance(v,(int,float)) for v in pt):raise HTTPException(400,'포인트 형식이 잘못되었습니다.')
   x,y,label=round(float(pt[0]),4),round(float(pt[1]),4),int(pt[2])
   if not (0<=x<=1 and 0<=y<=1) or label not in (0,1):raise HTTPException(400,f'카메라 {int(cam)+1} 포인트가 화면 밖입니다.')
   clean.append([x,y,label])
  if not any(l==1 for _,_,l in clean):raise HTTPException(400,f'카메라 {int(cam)+1}에 포함(왼쪽 클릭) 포인트가 하나 이상 필요합니다.')
  result[cam]=clean
 return result

# 사람의 입력을 기다리는 단계. 실행이 이 단계에 있으면 GPU를 쓰지 않으므로 PC당 동시 실행 한도에서 뺍니다.
WAIT_STAGES=('sam_settings_ready','mask_approved','tracking_approved')
PIPELINE_ORDER=['prepare_raw','sam_settings_ready','sam3','mask_approved','preflight','track','tracking_approved','prepare_reconstruction','reconstruct','hands','validate','publish']

def current_stage(dag,run_id):
 """실행의 현재 단계(순서상 첫 미완료 단계)와 그 태스크 상태"""
 tasks={t['task_id']:t for t in run_tasks(dag,run_id)}
 for stage in PIPELINE_ORDER:
  t=tasks.get(stage)
  if t and t['state'] not in ('success','skipped'):return stage,t['state']
 return None,None

def run_waiting(dag,run):
 """설정·검수 승인을 기다리는 실행인지(실패한 단계가 아니라 대기 중일 때만)"""
 try:stage,state=current_stage(dag,run['dag_run_id'])
 except Exception:return False
 return stage in WAIT_STAGES and state in ('up_for_reschedule','scheduled','queued','running',None)

def run_holds_slot(dag,run,ignore_sam=False):
 """PC당 동시 실행 자리(MAX_PARALLEL_RUNS)를 차지하는 실행인지. 설정·검수 승인 대기는 GPU를 쓰지 않아 세지 않습니다.
 ignore_sam: 시작하려는 작업이 SAM3 뒤 단계(추적·3D 등)일 때 True → RAW 전처리·SAM3 단계 실행도 세지 않습니다.
 SAM3는 Worker의 SAM3 잠금(gpu_slots.acquire_sam, 4090은 1개)이 따로 조절하므로, SAM3만 돌 때 GPU가 남는데도
 추적 다시 실행 등이 '실행 대기열'에 묶여 있지 않게 합니다. 새 실행(SAM3부터 시작)은 그대로 세어 SAM3 대기만 쌓이지 않게 합니다."""
 try:stage,state=current_stage(dag,run['dag_run_id'])
 except Exception:return True
 if stage in WAIT_STAGES and state in ('up_for_reschedule','scheduled','queued','running',None):return False
 if ignore_sam and stage in ('prepare_raw','sam3') and state!='failed':return False   # RAW 전처리는 GPU 슬롯을 쓰지 않음(fe705e7)
 return True

def after_sam(stage):
 """SAM3 뒤 단계인지(이 단계부터 다시 실행하면 SAM3 자리를 쓰지 않음)"""
 return stage in PIPELINE_ORDER and PIPELINE_ORDER.index(stage)>PIPELINE_ORDER.index('sam3')

def update_block():
 """관리자가 이 PC의 GitHub 업데이트를 요청해 두었으면 새 실행 시작을 막습니다(진행 중인 작업은 계속)."""
 try:pending=fleet.update_pending()
 except Exception:pending=None
 if pending:raise HTTPException(503,'이 PC는 프로그램 업데이트 대기 중입니다. 진행 중인 작업이 끝나 업데이트가 반영되면 다시 시작할 수 있습니다. (요청: '+str(pending.get('requested_by') or '관리자')+')')

class RunLimitFull(HTTPException):
 """PC당 동시 실행 한도가 찼을 때만 쓰는 409. 다른 검사는 모두 통과한 상태라 /api/run이 실행 대기열에 넣습니다."""

@app.post('/api/run')
def launch(data:Launch,req:Request):
 guard(req)
 q=run_queue_view()['launches'].get(data.episode_id) if data.mode=='pipeline' else None
 if q and q['operator']==access.user(req)['name']:return {'queued':True,'already':True,'id':q['id'],'position':q['position'],'raw_episode':q['episode'],'kind':'launch'}
 try:return _launch(data,req)
 except RunLimitFull as e:
  if data.mode!='pipeline' or data.prep:raise
  return run_queue_added(run_queue_add(data,req,e.detail),e)

def _launch(data,req,bypass_limit=False,from_queue=None):
 """bypass_limit: SAM3 연속 모드 대기열(cont_tick)에서만 True. PC당 동시 실행 한도를 적용하지 않습니다.
 from_queue: 실행 대기열(run_queue_tick)에서 시작할 때 그 항목 id. 같은 RAW의 대기 항목 검사를 건너뜁니다."""
 guard(req)
 if data.mode!='test':update_block()
 if data.mode=='test':access.admin(req)
 elif access.owners().get(data.episode_id) not in (None,access.user(req)['name']):raise HTTPException(403,'다른 작업자가 선택한 에피소드입니다.')
 elif not raw_startable(req,data.episode_id,data.worker_id):raise HTTPException(403,'본인에게 배정된 RAW만 시작할 수 있습니다. RAW 목록의 내 배정을 확인하세요.')
 if data.mode not in DIRECT_DAGS:raise HTTPException(400,'실행 모드를 선택하세요.')
 try:pc=worker(data.worker_id)
 except ValueError as e:raise HTTPException(400,str(e))
 if data.mode=='test' and data.worker_id!=DEFAULT_WORKER:raise HTTPException(400,'GPU 연결 테스트는 '+local_pc_label()+'에서만 실행할 수 있습니다.')
 dag=pc['dag_id'] if data.mode=='pipeline' else DIRECT_DAGS[data.mode]
 if data.mode=='raw' and data.worker_id!=DEFAULT_WORKER:raise HTTPException(400,'RAW 전용 호환 실행은 '+local_pc_label()+'에서만 할 수 있습니다.')
 if data.defer_mano:
  if data.worker_id!=DEFAULT_WORKER or data.mode!='pipeline':raise HTTPException(400,local_pc_label()+' 전체 파이프라인에서만 선택할 수 있습니다.')
  dag=DAY_DAG
 with lock:
  if data.mode in ('raw','pipeline') and not raw_startable(req,data.episode_id,data.worker_id):
   raise HTTPException(403,'배정이 변경되었거나 내 작업에서 제외한 RAW입니다. 목록을 새로고침하세요.')
  if data.mode in ('raw','pipeline') and not bypass_limit and data.episode_id in cont_waiting_eps():
   raise HTTPException(409,'SAM3 연속 모드 대기열에 있는 RAW입니다. 순서가 되면 자동으로 시작합니다(직접 실행하려면 대기열에서 빼세요).')
  if data.mode in ('raw','pipeline') and data.episode_id in run_queue_waiting_eps(exclude=from_queue):
   raise HTTPException(409,'실행 대기열에 이미 들어 있는 RAW입니다. 자리가 나면 자동으로 시작합니다(다시 넣으려면 대기열에서 빼세요).')
  # PC 간 중복 실행 방지: 다른 PC가 선점한 RAW는 시작하지 않습니다(이 PC에 이미 담당·실행 기록이 있으면 예외).
  if data.mode in ('raw','pipeline') and not access.owners().get(data.episode_id) and not fleet.raw_claim(data.episode_id):
   raise HTTPException(409,f'이 RAW는 {(fleet.raw_owner(data.episode_id) or "다른 PC").upper()}에서 작업 중입니다.')
  active=local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'limit':100,'order_by':'-logical_date'})
  # MANO 대기(3D 복원 완료)와 MANO 일괄 실행은 동시 실행 수에 넣지 않습니다(퇴근 후 일괄 실행용).
  # 실제 GPU 동시 연산은 Worker의 GPU 슬롯(gpu_slots.py)이 제한하므로, 겹치면 GPU 작업이 잠시 queued로 기다립니다.
  used_names=set();running_here=0
  for wid,other_mode,other_dag in active_dags():
   if wid!=data.worker_id:continue
   rows=active if other_dag==dag else local_api('GET',f'/api/v2/dags/{other_dag}/dagRuns',params={'limit':100,'order_by':'-logical_date'})
   for row in rows['dag_runs']:
    conf=row.get('conf') or {}
    used_names.add(conf.get('episode_id'))
    if row['state'] not in ('queued','running'):continue
    # 같은 RAW를 같은 PC에서 동시에 두 번 돌리지 않습니다.
    if data.mode in ('pipeline','raw') and (conf.get('raw_episode_id') or conf.get('episode_id'))==data.episode_id:raise HTTPException(409,'이 RAW는 선택한 PC에서 이미 실행 중입니다.')
    # 설정·검수 승인을 기다리는 실행은 GPU를 쓰지 않으므로 세지 않습니다.
    if run_holds_slot(other_dag,row):running_here+=1
  # PC 한 대에서 최대 MAX_PARALLEL_RUNS개까지 동시에 진행합니다.
  # RAW 전처리 일괄 실행(prep)은 한도와 무관하게 시작합니다. 실제 GPU 동시 계산은 GPU PC의 GPU 슬롯이 2개로 제한합니다.
  # 한도 초과는 나머지 검사(입력·RAW·NAS 확인)를 모두 마친 뒤 알립니다. /api/run은 이 경우 실행 대기열에 넣습니다.
  limit_full=running_here>=MAX_PARALLEL_RUNS and not data.prep and not bypass_limit
  # 새치기 막기: 이 PC의 실행 대기열에 기다리는 작업이 있으면 자리가 비어 있어도 그 뒤에 줄을 섭니다(누른 순서대로 시작).
  ahead=data.mode=='pipeline' and not data.prep and not bypass_limit and from_queue is None and run_queue_waiting_on(data.worker_id)
  if data.mode=='pipeline':
   for other_wid,_,other_dag in active_dags():
    if other_wid==data.worker_id:continue
    rows=local_api('GET',f'/api/v2/dags/{other_dag}/dagRuns',params={'limit':100,'order_by':'-logical_date'})['dag_runs']
    if any(r['state'] in ('queued','running') and (r.get('conf',{}).get('raw_episode_id') or r.get('conf',{}).get('episode_id'))==data.episode_id for r in rows):raise HTTPException(409,'이 RAW가 다른 PC에서 실행 중입니다.')
  conf={}
  if data.mode in ('raw','pipeline'):
   if data.prep and (data.mode!='pipeline' or data.sam_object_mode!='text'):raise HTTPException(400,'RAW 전처리 일괄 실행은 기본 분할 방식만 지원합니다.')
   if data.mode=='pipeline' and not data.prep and data.preview_episode!=data.episode_id:raise HTTPException(400,'선택한 에피소드 이미지를 먼저 확인하세요.')
   if data.mode=='pipeline' and not data.prep and (not data.episode_id or not data.sam_prompt.strip() or not data.confirmed):raise HTTPException(400,'에피소드와 SAM3 대상을 입력하고 설정을 확인하세요.')
   if data.sam_object_mode not in ('text','bbox_track','point_track'):raise HTTPException(400,'물체 분할 방식을 확인하세요.')
   if data.target_fps not in (15,30):raise HTTPException(400,'처리 fps는 15 또는 30만 선택할 수 있습니다.')
   bboxes=object_bboxes(data.sam_object_bboxes) if data.mode=='pipeline' and data.sam_object_mode=='bbox_track' else None
   points=object_points(data.sam_object_points) if data.mode=='pipeline' and data.sam_object_mode=='point_track' else None
   hands=hand_points(data) if data.mode=='pipeline' else None
   # Validate against live server episode list; no arbitrary path input.
   captures=raw_worker_info(data.worker_id)['episodes']
   used_names.update(ep for ep in captures if ep!=data.episode_id)
   if data.episode_id not in captures:raise HTTPException(400,'서버 RAW 목록에 없는 에피소드입니다.')
   catalog=call('GET','/worker/outputs/catalog',params={'root':'project'},worker_id=data.worker_id)
   used_names.update(ep['episode'] for group in catalog['groups'] for ep in group['episodes'])
   try:assignment=intake.for_launch(data.episode_id,operator=access.user(req)['name'])
   except ValueError as e:raise HTTPException(409,str(e))
   if assignment:
    worker_info=call('GET','/worker/info',params={'episode':data.episode_id},worker_id=data.worker_id)
    expected=hashlib.sha256(assignment['metadata'].encode()).hexdigest()
    actual=worker_info.get('intake_manifests',{}).get(data.episode_id)
    if json.loads(assignment['metadata']).get('source')=='manual_nas_copy':
     actual=call('GET','/worker/intake/fingerprint',params={'episode':data.episode_id},worker_id=data.worker_id,timeout=600)['fingerprint']
    if actual!=expected:raise HTTPException(409,'GPU PC가 같은 NAS 에피소드를 읽는지 확인되지 않았습니다. Worker 업데이트와 NAS 마운트를 확인하세요.')
   conf={'episode_id':data.episode_id,'operator_id':access.user(req)['name'],'worker_id':data.worker_id,'target_fps':data.target_fps}
   if data.mode=='pipeline' and data.prep:conf.update(sam_prompt='',sam_scene='2d',sam_settings_confirmed=False)
   elif data.mode=='pipeline':conf.update(sam_prompt=data.sam_prompt.strip(),sam_scene='2d',sam_settings_confirmed=True)
   if bboxes:conf.update(sam_object_mode='bbox_track',sam_object_bboxes=bboxes)
   if points:conf.update(sam_object_mode='point_track',sam_object_points=points)
   if hands:conf.update(sam_hand_mode='point_track',sam_hand_points=hands)
   if data.sam_seed_raw is not None:
    if not points:raise HTTPException(400,'기준 프레임은 물체 포인트 방식에서만 고를 수 있습니다.')
    conf['sam_seed_raw']=seed_raw_value(data.sam_seed_raw)
   # SAM3 후 겹침 자동 정리(이 PC 설정): 켜져 있을 때만 키를 넣습니다(꺼짐이면 실행 conf가 그대로).
   if data.mode=='pipeline' and (ov:=overlap_clean_default()['mode'])!='off':conf['sam_overlap_clean']=ov
   # SAM3 버전(이 PC 설정): 이전 버전을 골랐을 때만 키를 넣습니다. 키가 없으면 새 버전(메모리 절약).
   if data.mode=='pipeline' and sam_version_default()['mode']=='stock':conf['sam_stock']=True
   # SAM3 후 빈 마스크 자동 채우기(이 PC 설정, 기본 켬)
   if data.mode=='pipeline' and empty_fill_default()['mode']=='on':conf['sam_empty_fill']=True
   # SAM3 후 손목 경계 자동 정리(이 PC 설정, 기본 켬)
   if data.mode=='pipeline' and wrist_clean_default()['mode']=='on':conf['sam_wrist_clean']=True
   # SAM3 후 손가락 사이 빈틈 자동 채우기(이 PC 설정, 기본 켬)
   if data.mode=='pipeline' and gap_fill_default()['mode']=='on':conf['sam_gap_fill']=True
   # SAM3 후 바닥 그림자 자동 지우기(이 PC 설정, 기본 켬)
   if data.mode=='pipeline' and (sc:=shadow_cut_default())['mode']=='on':
    conf['sam_shadow_cut']=True
    # 지우는 기준이 기본값(55%)이 아닐 때만 키를 넣습니다(기본이면 실행 conf가 그대로). 카메라별로 다르면 4개 목록.
    if sc['dark'] is None:conf['sam_shadow_dark']=sc['darks']
    elif sc['dark']!=SHADOW_DARK_DEFAULT:conf['sam_shadow_dark']=sc['dark']
  hand_choice=hand_profile_choice(data.episode_id,data.hand_profile) if data.mode=='pipeline' else None
  if limit_full:raise RunLimitFull(409,f'선택한 PC에서 이미 {running_here}개 작업이 실행 중입니다. (최대 {MAX_PARALLEL_RUNS}개 동시 실행)')
  if ahead:
   e=RunLimitFull(409,f'선택한 PC의 실행 대기열에 먼저 기다리는 작업이 {ahead}개 있습니다.');e.ahead=True;raise e
  if hand_choice is not None:
   # 손 형상 선택을 RAW 지정(NAS control/hand_profiles/assign)에 남깁니다. Worker가 손 단계에서 읽습니다.
   try:hand_shape.apply_choice(data.episode_id,hand_choice,access.user(req)['name'])
   except (hand_shape.UserError,OSError) as e:raise HTTPException(409,'손 형상 지정 실패: '+str(e))
  ensure_worker_pool(pc)
  local_api('PATCH',f'/api/v2/dags/{dag}',json={'is_paused':False})
  now=datetime.now(timezone.utc);run='ui_'+now.strftime('%Y%m%dT%H%M%S_')+secrets.token_hex(3)
  with access.db() as ownership:
   ownership.execute('BEGIN IMMEDIATE')
   if data.mode in ('raw','pipeline'):
    old=ownership.execute('SELECT operator FROM episode_owners WHERE episode=?',(data.episode_id,)).fetchone()
    if old and old[0]!=access.user(req)['name']:raise HTTPException(409,'다른 작업자가 먼저 실행했습니다.')
    if not old:ownership.execute('INSERT INTO episode_owners VALUES(?,?)',(data.episode_id,access.user(req)['name']))
    ownership.execute('UPDATE episodes SET operator=COALESCE(operator,?),worker=COALESCE(worker,?) WHERE episode=?',(access.user(req)['name'],data.worker_id,data.episode_id))
   if data.mode in ('raw','pipeline'):
    number=ownership.execute('SELECT COALESCE(MAX(number),-1)+1 FROM execution_versions WHERE raw_episode=?',(data.episode_id,)).fetchone()[0]
    # 처음은 RAW와 같은 이름이고, 이미 사용된 작업 폴더는 재사용하지 않습니다.
    while True:
     output_episode=data.episode_id if number==0 else f'{data.episode_id}_{number}'
     if output_episode not in used_names and not ownership.execute('SELECT 1 FROM execution_versions WHERE episode=?',(output_episode,)).fetchone():break
     number+=1
    ownership.execute('INSERT INTO execution_versions VALUES(?,?,?,?,?)',(run,data.episode_id,output_episode,number,access.user(req)['name']))
    ownership.execute('INSERT INTO execution_workers VALUES(?,?,?)',(run,output_episode,data.worker_id))
    conf.update(raw_episode_id=data.episode_id,episode_id=output_episode,execution_number=number)
   result=local_api('POST',f'/api/v2/dags/{dag}/dagRuns',json={'dag_run_id':run,'logical_date':now.isoformat(),'conf':conf})
  if data.mode in ('raw','pipeline') and assignment:intake.bind(data.episode_id,run,dag)
  return {'run_id':run,'dag_id':dag,'state':result['state'],'episode':conf.get('episode_id'),'raw_episode':data.episode_id}


def airflow_runs(dag, **filters):
 offset=0
 while True:
  page=local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'order_by':'-logical_date','limit':100,'offset':offset,**filters})
  rows=page['dag_runs']
  yield from rows
  offset+=len(rows)
  if not rows or offset>=page['total_entries']:return

def batch_active():
 return sum(r['state'] in ('running','queued') for r in airflow_runs(BATCH_DAG))

def local_pc_label():
 """화면에 보일 이 PC 이름(예: 'PC 6 · RTX 4090'). 내부 식별자(gpu_4090_a, kaist_pc1_*, /api/pc1/…)는 그대로 둡니다."""
 try:return worker(DEFAULT_WORKER)['label']
 except (ValueError,KeyError,OSError):return (fleet.MACHINE_PC or 'pc1').upper()

def check_batch_idle():
 if any(r['state'] in ('running','queued') for r in airflow_runs(BATCH_DAG)):
  raise HTTPException(409,local_pc_label()+' MANO 일괄 실행이 진행 중입니다.')

BATCH_OF={}  # run_id → 그 실행이 들어 있는 가장 최근 MANO 일괄 실행 ID (batch_history가 갱신)

def batch_history():
 history={};batch_of={}
 for batch in airflow_runs(BATCH_DAG):
  for source in batch['conf'].get('sources',[]):
   history.setdefault(source['run_id'],batch['state']);batch_of.setdefault(source['run_id'],batch['dag_run_id'])
 BATCH_OF.clear();BATCH_OF.update(batch_of)
 return history

# ---- 단계 초기화로 '3D 복원까지만' 다시 실행한 전체 파이프라인 실행 ----
# Airflow의 MANO 단계(hands·validate·publish)는 skipped로 두고, 낮 실행(DAY_DAG)처럼 'MANO 대기' → MANO 일괄 실행으로 이어 갑니다.
# MANO 일괄 실행은 이 PC Worker(DEFAULT_WORKER)에서만 하므로 그 PC의 전체 파이프라인 실행만 해당합니다.
def deferred_db():
 c=access.db()
 if access.schema_pending('mano_deferred'):
  c.execute('CREATE TABLE IF NOT EXISTS mano_deferred (run_id TEXT PRIMARY KEY,dag_id TEXT NOT NULL,at REAL)');access.schema_done('mano_deferred')
 return c

def deferred_runs():
 with deferred_db() as c:return {r[0]:r[1] for r in c.execute('SELECT run_id,dag_id FROM mano_deferred')}

def set_deferred(dag,run_id,on):
 with deferred_db() as c:
  if on:c.execute('INSERT OR REPLACE INTO mano_deferred VALUES(?,?,?)',(run_id,dag,time.time()))
  else:c.execute('DELETE FROM mano_deferred WHERE run_id=?',(run_id,))

def mano_dag(run_id):
 """MANO 대기 실행이 들어 있는 DAG: 낮 실행 또는 '3D까지만' 초기화한 전체 파이프라인"""
 return deferred_runs().get(run_id,DAY_DAG)

def mano_ready_runs():
 """3D 복원까지 끝난(성공) 낮 실행 + '3D까지만' 초기화한 뒤 성공한 전체 파이프라인 실행. 다시 검수로 대체된 실행은 뺍니다."""
 gone=redo_superseded()
 for run in airflow_runs(DAY_DAG,state='success'):
  if run['dag_run_id'] not in gone:yield run
 for run_id,dag in deferred_runs().items():
  if run_id in gone:continue
  try:run=local_api('GET',f'/api/v2/dags/{dag}/dagRuns/'+quote(run_id,safe=''))
  except Exception:continue
  if run.get('state')=='success':yield run

# ---- 다시 검수(NAS control/redo/<RAW>.json, fleet.raw_redo_mark) ----
# 표시 시각 전에 시작한 그 RAW의 실행을 '대체됨'(access 테이블 raw_redo_runs)으로 기록하고, 담당(episode_owners·
# 입고 기록 operator)·시작 전 배정·NAS 선점을 풉니다 → RAW 목록에서 공용 대기열(미배정)로 돌아가 다시 자동 배정됩니다.
# 대체된 실행은 RAW 진행 판단·NAS 시작 기록(raw_started)·3D 대기 목록에서 빠지고, 작업 현황 기록에는 남습니다.
_redo_cache=[0.0,frozenset()]
def redo_superseded(fresh=False):
 """다시 검수로 대체된 실행(run_id). 목록을 그릴 때 실행마다 묻기 때문에 2초 동안 기억합니다."""
 if fresh or time.time()-_redo_cache[0]>2:
  with access.db() as c:rows=c.execute('SELECT run_id FROM raw_redo_runs').fetchall()
  _redo_cache[:]=[time.time(),frozenset(r[0] for r in rows)]
 return _redo_cache[1]

def run_started_at(r):
 """Airflow 실행이 만들어진 시각(epoch). 모르면 0(=아주 예전)."""
 for key in ('queued_at','start_date','logical_date','run_after'):
  v=r.get(key)
  if v:
   try:return datetime.fromisoformat(str(v).replace('Z','+00:00')).timestamp()
   except ValueError:pass
 return 0.0

def fleet_redo_apply():
 """NAS 다시 검수 표시 중 이 PC에 아직 반영하지 않은 것을 반영합니다(fleet_tick에서 20초마다). → 반영한 RAW 목록"""
 try:marks=fleet.raw_redo_marks() if fleet.available() else {}
 except Exception:marks={}
 if not marks:return []
 with access.db() as c:seen={r[0]:r[1] for r in c.execute('SELECT episode,at FROM raw_redo')}
 todo={ep:m for ep,m in marks.items() if seen.get(ep,-1.0)<m['at']}
 if not todo:return []
 runs={}
 for _wid,_mode,dag in active_dags():
  for r in airflow_runs(dag):
   conf=r.get('conf') or {};raw=conf.get('raw_episode_id') or conf.get('episode_id')
   if raw in todo:runs.setdefault(raw,[]).append(r)
 applied=[]
 for ep,m in todo.items():
  old=[r for r in runs.get(ep,[]) if run_started_at(r)<m['at']]
  newer={r['dag_run_id'] for r in runs.get(ep,[]) if run_started_at(r)>=m['at']}
  if any(r['state'] in ('queued','running') for r in old):
   print('다시 검수 반영 보류(진행 중인 실행이 끝나면 반영):',ep,flush=True);continue
  with access._assign_lock:
   with access.db() as c:
    versions=[r[0] for r in c.execute('SELECT run_id FROM execution_versions WHERE raw_episode=?',(ep,))]
    ids={r['dag_run_id'] for r in old}|{v for v in versions if v not in newer}
    c.executemany('INSERT OR IGNORE INTO raw_redo_runs VALUES(?,?,?)',[(i,ep,m['at']) for i in sorted(ids)])
    if not newer:  # 표시 뒤 이 PC에서 새로 시작한 실행이 없으면 담당·배정을 모두 풉니다.
     c.execute('DELETE FROM episode_owners WHERE episode=?',(ep,))
     c.execute('UPDATE episodes SET operator=NULL,worker=NULL WHERE episode=?',(ep,))
     c.execute('DELETE FROM raw_assignments WHERE episode=? AND COALESCE(at,0)<?',(ep,m['at']))
    c.execute('INSERT OR REPLACE INTO raw_redo VALUES(?,?,?,?)',(ep,m['at'],time.time(),len(ids)))
    c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),str(m.get('by') or 'NAS'),f'raw-redo {ep} 대체 {len(ids)}개'))
  if not newer:
   try:fleet.raw_release(ep)
   except Exception:pass
  applied.append(ep)
 if applied:
  redo_superseded(fresh=True);forget('nas:claims','nas:taken','nas:started')
  print('다시 검수 반영:',len(applied),'개 RAW',flush=True)
 return applied

# ---- MANO 일괄 실행 대기열에서 에피소드 하나 제거 ----
def mano_removed_db():
 c=access.db()
 if access.schema_pending('mano_removed'):
  c.execute('CREATE TABLE IF NOT EXISTS mano_removed (batch_run_id TEXT NOT NULL,run_id TEXT NOT NULL,episode TEXT,name TEXT,at REAL,PRIMARY KEY(batch_run_id,run_id))');access.schema_done('mano_removed')
 return c

def mano_removed(batch_run_id=None):
 with mano_removed_db() as c:
  rows=c.execute('SELECT batch_run_id,run_id FROM mano_removed'+(' WHERE batch_run_id=?' if batch_run_id else ''),(batch_run_id,) if batch_run_id else ()).fetchall()
 return {(r[0],r[1]) for r in rows}

# ---- 3D 복원 일괄 실행 '대기 목록'에서 에피소드 제거(시작 전) ----
# 제거 = 작업 환경 전체에서 내리고 작업 데이터를 바로 지웁니다(되돌릴 수 없음):
#  - 이 PC 작업 폴더와 NAS 작업 사본의 이 에피소드 삭제(Worker purge). RAW 원본과 NAS 최종 결과는 그대로.
#  - 대기 목록·전체 실행·다른 PC 이관 대상·작업 현황·RAW 목록에서 빠지고, RAW는 모든 PC에서 제외(NAS control/excluded).
# 실행 기록(Airflow)은 지우지 않고 '데이터 삭제됨'으로 남깁니다(작업 현황의 '제외·삭제한 항목 보기').
def mano_excluded_db():
 c=access.db()
 c.execute('CREATE TABLE IF NOT EXISTS mano_excluded (run_id TEXT PRIMARY KEY,episode TEXT,name TEXT,at REAL)')
 cols={r[1] for r in c.execute('PRAGMA table_info(mano_excluded)')}
 for col in ('dag_id','raw_episode'):
  if col not in cols:
   try:c.execute(f'ALTER TABLE mano_excluded ADD COLUMN {col} TEXT')
   except sqlite3.OperationalError:pass
 return c

# 기록은 두 종류입니다. dag_id가 있으면 데이터까지 삭제한 것(되돌릴 수 없음), 없으면 삭제 기능 이전에
# '목록에서만 제외'해 둔 것(데이터 그대로 · 되돌리기 가능 · 삭제하려면 다시 확인을 받아야 함).
_mano_excluded=[0.0,frozenset(),frozenset()]
def mano_excluded(fresh=False):
 """대기 목록에서 뺀 실행(run_id) 전체. 목록을 그릴 때 실행마다 묻기 때문에 2초 동안 기억합니다."""
 if fresh or time.time()-_mano_excluded[0]>2:
  with mano_excluded_db() as c:rows=c.execute('SELECT run_id,dag_id FROM mano_excluded').fetchall()
  _mano_excluded[:]=[time.time(),frozenset(r[0] for r in rows),frozenset(r[0] for r in rows if r[1])]
 return _mano_excluded[1]
def mano_purged(fresh=False):
 """그중 작업 데이터까지 삭제한 실행."""
 mano_excluded(fresh);return _mano_excluded[2]

MANO_DONE=set()  # publish까지 끝난 실행(run_id)은 다시 묻지 않습니다.

RECON_DONE=set();_recon_seen={}  # 3D 복원이 끝난 실행(run_id) · 아직인 실행은 2~3분 동안 다시 묻지 않음(실행마다 시각을 흩어 한 요청에 몰리지 않게)

def recon_done(run):
 """이 실행의 3D 복원이 끝났는지(예전 'MANO 대기'처럼 3D까지 끝난 실행인지)."""
 run_id=run['dag_run_id']
 if run_id in RECON_DONE:return True
 hit=_recon_seen.get(run_id)
 if hit and time.monotonic()-hit<120*(1+(hash(run_id)%50)/100):return False
 try:ok=display_status('reconstruct',run_id,run['conf'])['state']=='success'
 except (httpx.HTTPError,OSError,ValueError):ok=False
 if ok:RECON_DONE.add(run_id)
 else:_recon_seen[run_id]=time.monotonic()
 return ok

def waiting_label(run):
 return 'MANO 대기' if recon_done(run) else '3D 복원 대기'

def mano_progress(run,history):
 """3D 복원 일괄 실행 기준 진행 표시. (표시, 일괄 실행에 고를 수 있는지)
 첫 실행(낮 실행)은 추적 검수까지만 하므로 대기 중이면 '3D 복원 대기', 이미 3D까지 끝난 예전 실행은 'MANO 대기'."""
 run_id=run['dag_run_id']
 if run_id in mano_purged():return '데이터 삭제됨',False
 state=history.get(run_id)
 if not state:return waiting_label(run),True
 if BATCH_OF.get(run_id) and (BATCH_OF[run_id],run_id) in mano_removed(BATCH_OF[run_id]):
  return waiting_label(run)+' · 일괄 실행에서 제거됨',True
 if run_id in MANO_DONE:return '전체 완료',False
 in_batch=state in ('running','queued')
 status='not_started'
 for stage in reversed(BATCH_STAGES):
  st=job_status_view(stage,run_id,run['conf'],active=in_batch)
  status=st['state'];label=BATCH_LABELS[stage]
  if status in ('failed','interrupted'):
   _fail_seen[run_id]=fail_key(stage,st)
   return label+(' · 강제 종료' if st.get('stopped_by_user') else ' · 실패'),not in_batch
  if status=='success':
   if stage=='publish':MANO_DONE.add(run_id);return '전체 완료',False
   break
  if status in ('queued','running'):return label+' · 진행 중',False
 if in_batch:return '일괄 실행 순서 대기',False
 # 일괄 실행이 끝났는데 시작하지 않은 에피소드(평일 오전 9시 이후 대기로 남김 등)
 return (waiting_label(run),True) if status=='not_started' else ('일괄 실행 재개 대기',True)

# ---- 실패 이유: 대기 목록의 '… · 실패' 옆에 보여 주고, 확인한 사람이 '⊘ 제거'할 수 있게 합니다(fail_reason.py) ----
_fail_seen={}    # run_id → (단계, 끝난 시각): mano_progress가 진행 표시를 만들며 이미 확인한 것(Worker에 다시 묻지 않기 위해)
_fail_cache={}   # run_id → ((단계, 끝난 시각), 이유). 다시 실행해 또 실패하면 끝난 시각이 달라져 로그를 새로 읽습니다.

def fail_key(stage,st):
 return stage,st.get('finished') or st.get('started')

def fail_reason_of(run,key=None):
 """일괄 실행 단계 중 실패한 단계의 이유(없으면 None). 로그를 읽지 못해도 목록은 그대로 보여 줍니다.
 key=(단계, 끝난 시각)을 알면 Worker에 상태를 묻지 않고, 이유를 이미 찾았으면 로그도 다시 읽지 않습니다."""
 run_id,conf=run['dag_run_id'],run['conf']
 try:
  if not key:
   for stage in reversed(BATCH_STAGES):
    st=display_status(stage,run_id,conf)
    if st['state']=='not_started':continue
    if st['state'] not in ('failed','interrupted') or st.get('stopped_by_user'):return None
    key=fail_key(stage,st);break
   else:return None
  hit=_fail_cache.get(run_id)
  if hit and hit[0]==key:return hit[1]
  job=call('POST','/worker/log',json=request_for(key[0],run_id,conf),timeout=15).get('log','')
  reason={**fail_reason.explain(job,WORK_DIR,conf['episode_id']),'stage':key[0],'label':BATCH_LABELS[key[0]]}
  if len(_fail_cache)>2000:_fail_cache.clear()
  _fail_cache[run_id]=(key,reason)
  return reason
 except (httpx.HTTPError,HTTPException,OSError,ValueError,KeyError):pass
 return None

def fail_summary(reason):
 """목록용: 로그 본문을 뺀 이유."""
 return {k:v for k,v in reason.items() if k!='log'} if reason else None

@app.get('/api/pc1/mano/fail')
def mano_fail(req:Request,run_id:str):
 """실패 이유와 세부 로그 끝부분."""
 guard(req)
 dag=mano_dag(run_id)
 try:run=local_api('GET',f'/api/v2/dags/{dag}/dagRuns/'+quote(run_id,safe=''))
 except httpx.HTTPStatusError:raise HTTPException(404,'실행을 찾지 못했습니다. 목록을 새로고침하세요.')
 access.require(req,run['conf'].get('episode_id',''))
 reason=fail_reason_of(run)
 if not reason:raise HTTPException(404,'실패한 단계가 없습니다. 목록을 새로고침하세요.')
 return reason

class ManoSelection(BaseModel):
 runs:list[str]=Field(min_length=1)
 # 업데이트 전 대기열: 업데이트 전 코드로 고정된 에피소드만 3D 복원부터 다시 한 뒤 MANO 진행(그 밖의 에피소드는 MANO만)
 redo_3d:bool=True  # 기본값: 업데이트 전 결과는 3D 복원부터 다시(그대로 MANO만 하면 'Code/config changed'로 실패)

@app.get('/api/pc1/mano')
def mano_candidates(req:Request):
 guard(req)
 history=batch_history();excluded=mano_excluded()
 rows=[]
 for run in mano_ready_runs():
  conf=run['conf']
  if not access.allowed(req,conf['episode_id']) or run['dag_run_id'] in excluded:continue
  label,ready=mano_progress(run,history)
  # ready_at: MANO 대기가 된 시각(3D 복원까지 끝난 실행의 종료 시각) · UI가 날짜별로 나눠 보여 줍니다.
  if not ready:continue
  reason=fail_reason_of(run,_fail_seen.get(run['dag_run_id'])) if label.endswith(' · 실패') else None
  rows.append({'run':run['dag_run_id'],'episode':conf['episode_id'],'status':label,'ready_at':run.get('end_date') or run.get('start_date'),
               'reason':fail_summary(reason)})
 return list(reversed(rows))

def purge_status_view(episode):
 """표시용 삭제 진행 상태. 삭제가 끝난(success) 항목은 다시 묻지 않고 10분 기억, 진행 중·실패는 5초.
 (제거한 항목이 수십 개라 목록을 그릴 때마다 Worker에 항목 수만큼 물었음) 삭제를 다시 시작하면 call()이 기억을 지웁니다."""
 key=('purge',episode);now=time.monotonic()
 with _status_view_lock:hit=_status_view.get(key)
 if hit and now<hit[0]:return hit[1]
 st=worker_action('purge-status',{'episode':episode},DEFAULT_WORKER)
 with _status_view_lock:_status_view[key]=(time.monotonic()+(600 if st.get('state')=='success' else 5),st)
 return st

@app.get('/api/pc1/mano/deleted')
def mano_deleted(req:Request):
 """대기 목록에서 제거(데이터 삭제)한 에피소드와 삭제 진행 상태. 최근 30일."""
 guard(req)
 with mano_excluded_db() as c:rows=[dict(r) for r in c.execute('SELECT run_id,episode,name,at,dag_id FROM mano_excluded WHERE at>? ORDER BY at DESC',(time.time()-30*86400,))]
 out=[]
 for r in rows:
  if not access.allowed(req,r['episode']):continue
  if not r['dag_id']:  # 목록에서만 제외해 둔 것: 데이터는 그대로
   out.append({'run':r['run_id'],'episode':r['episode'],'by':r['name'],'at':r['at'],'state':'listed_only'});continue
  try:st=purge_status_view(r['episode'])
  except Exception as e:st={'state':'unknown','error':str(getattr(e,'detail',e))[:200]}
  out.append({'run':r['run_id'],'episode':r['episode'],'by':r['name'],'at':r['at'],'state':st.get('state'),'bytes':st.get('bytes'),'error':st.get('error')})
 return out

class ManoDelete(BaseModel):
 run_id:str=Field(min_length=1,max_length=250)

@app.post('/api/pc1/mano/delete')
def mano_delete(data:ManoDelete,req:Request):
 """대기 목록에서 제거: 작업 환경 전체에서 내리고 작업 데이터를 바로 지웁니다. 이미 제거한 것을 다시 부르면 삭제만 다시 시도합니다."""
 guard(req)
 with lock:
  dag=mano_dag(data.run_id)
  try:run=local_api('GET',f'/api/v2/dags/{dag}/dagRuns/'+quote(data.run_id,safe=''))
  except httpx.HTTPStatusError:raise HTTPException(404,'실행을 찾지 못했습니다. 목록을 새로고침하세요.')
  conf=run['conf'];ep=conf.get('episode_id','');raw=conf.get('raw_episode_id') or ep;access.require(req,ep)
  again=data.run_id in mano_purged(fresh=True)
  if not again:
   if run['state']!='success' or not mano_progress(run,batch_history())[1]:raise HTTPException(409,'3D 복원 대기(또는 MANO 대기) 중인 실행만 제거할 수 있습니다. 목록을 새로고침하세요.')
   reset_busy(data.run_id)
   if active_batch_sources(episode=ep) or active_runs(ep):raise HTTPException(409,'이 에피소드의 대기·실행 중인 작업이 있습니다. 먼저 강제 종료하세요.')
  # Worker가 실행 중인 단계·업로드·초기화를 다시 확인한 뒤 삭제를 시작합니다. 여기서 거절되면 아무것도 바꾸지 않습니다.
  st=worker_action('purge',{'episode':ep},DEFAULT_WORKER)
  who=access.user(req)['name']
  with mano_excluded_db() as c:
   if not again:c.execute('INSERT OR REPLACE INTO mano_excluded(run_id,episode,name,at,dag_id,raw_episode) VALUES(?,?,?,?,?,?)',(data.run_id,ep,who,time.time(),dag,raw))
   # 작업 현황에서도 내립니다('제외·삭제한 항목 보기'에 '데이터 삭제됨'으로 남음).
   c.execute('INSERT OR REPLACE INTO ui_hidden VALUES(?,?,?,?,?)',('jobs',json.dumps([dag,data.run_id],separators=(',',':'),ensure_ascii=False),ep,who,time.time()))
  mano_excluded(fresh=True)
  # RAW는 어느 PC에도 다시 배정·표시되지 않게 NAS에 제외 표시를 남깁니다.
  try:fleet.raw_exclude(raw);forget('nas:excluded','nas:taken')
  except Exception:pass
  access.audit(req,'mano-delete '+ep+' '+data.run_id+(' retry' if again else ''))
  return {'ok':True,'episode':ep,'state':st.get('state'),'again':again}

@app.post('/api/pc1/mano/restore')
def mano_restore(data:ManoDelete,req:Request):
 """목록에서만 제외해 둔 에피소드를 대기 목록으로 되돌립니다. 데이터를 삭제한 것은 되돌릴 수 없습니다."""
 guard(req)
 with mano_excluded_db() as c:
  row=c.execute('SELECT episode,dag_id FROM mano_excluded WHERE run_id=?',(data.run_id,)).fetchone()
  if not row:raise HTTPException(404,'제외 기록이 없습니다. 목록을 새로고침하세요.')
  access.require(req,row['episode'])
  if row['dag_id']:raise HTTPException(409,'작업 데이터를 삭제한 에피소드는 되돌릴 수 없습니다.')
  c.execute('DELETE FROM mano_excluded WHERE run_id=?',(data.run_id,))
 mano_excluded(fresh=True)
 access.audit(req,'mano-include '+row['episode']+' '+data.run_id)
 return {'ok':True,'episode':row['episode']}

@app.post('/api/pc1/mano')
def launch_mano(data:ManoSelection,req:Request):
 guard(req);update_block();forget_status_view()
 if len(set(data.runs))!=len(data.runs):raise HTTPException(400,'중복된 실행입니다.')
 if set(data.runs)&mano_excluded():raise HTTPException(409,'대기 목록에서 제거한 에피소드가 들어 있습니다. 목록을 새로고침하세요.')
 if set(data.runs)&redo_superseded(fresh=True):raise HTTPException(409,'다시 검수로 대체된 실행입니다. 이 RAW는 공용 대기열에서 새로 시작하세요.')
 with lock:
  check_batch_idle()
  # MANO 일괄 실행은 동시 실행 한도(MAX_PARALLEL_RUNS)와 무관하게 시작합니다. GPU 연산 겹침은 Worker GPU 슬롯이 조절합니다.
  sources=[]
  history=batch_history()
  for run_id in data.runs:
   reset_busy(run_id)
   run=local_api('GET',f'/api/v2/dags/{mano_dag(run_id)}/dagRuns/'+quote(run_id,safe=''))
   conf=run['conf']
   access.require(req,conf['episode_id'])
   if run['state']!='success' or not mano_progress(run,history,fresh=True)[1]:
    raise HTTPException(409,'추적 검수까지 끝나 3D 복원 대기(또는 MANO 대기) 중인 실행만 선택하세요.')
   sources.append({'run_id':run_id,'conf':conf})
  for source in sources:
   if history.get(source['run_id']):
    # 3D 복원 다시는 일괄 실행 안에서만 실행되므로, 앞선 일괄 실행에서 실패·중단된 것도 다시 시작합니다.
    for stage in BATCH_STAGES:  # 3D 복원 단계도 일괄 실행이 하므로, 앞선 일괄 실행에서 실패·중단된 3D 단계도 다시 시작
     payload=request_for(stage,source['run_id'],source['conf'])
     if call('POST','/worker/jobs/status',json=payload)['state'] in ('failed','interrupted'):
      call('POST','/worker/jobs/retry',json=payload)
  ensure_worker_pool(worker(DEFAULT_WORKER))
  local_api('PATCH',f'/api/v2/dags/{BATCH_DAG}',json={'is_paused':False})
  now=datetime.now(timezone.utc)
  result=local_api('POST',f'/api/v2/dags/{BATCH_DAG}/dagRuns',json={'dag_run_id':'mano_'+secrets.token_hex(10),'logical_date':now.isoformat(),'conf':{'sources':sources,'redo_3d':data.redo_3d}})
  access.audit(req,'mano '+result['dag_run_id']+(' redo_3d' if data.redo_3d else ''))
  return {'run_id':result['dag_run_id'],'count':len(sources),'redo_3d':data.redo_3d}

def needs_hc(state,predecessor_state,approval,worker_state=None):
 return bool(state not in ('success','failed','skipped') and predecessor_state=='success' and
             ((approval.get('ready') and approval.get('status')!='approved') or worker_state=='waiting'))

def run_tasks(dag,run_id):
 return local_api('GET',f'/api/v2/dags/{dag}/dagRuns/'+quote(run_id,safe='')+'/taskInstances')['task_instances']

# 화면 표시 전용: 진행 중인 실행의 단계 상태를 4초 동안 기억합니다. 작업 현황·RAW 목록이 같은 실행을 묻고,
# 탭을 여러 개 열면 같은 질문이 몇 배로 늘어 Airflow 응답을 기다리는 시간이 길어졌습니다(자동 갱신 간격 5초보다 짧게).
# 실행·재시도 판단에는 쓰지 말고 run_tasks를 쓰세요.
_tasks_view={};_tasks_view_lock=threading.Lock()
def run_tasks_view(dag,run_id):
 key=(dag,run_id);now=time.monotonic()
 with _tasks_view_lock:
  hit=_tasks_view.get(key)
  if hit and now-hit[0]<4:return hit[1]
 tasks=run_tasks(dag,run_id)
 with _tasks_view_lock:
  if len(_tasks_view)>2000:_tasks_view.clear()
  _tasks_view[key]=(time.monotonic(),tasks)
 return tasks

@lru_cache(maxsize=256)
def finished_tasks(dag,run_id,state,end_date,refresh_window):
 # Clearing/retrying a run changes state; also bound the lifetime of terminal snapshots.
 return run_tasks(dag,run_id)

JOB_LIST_LIMIT=100   # 작업 현황에 보이는 DAG별 최근 실행 수(하루 40개 안팎 → 이틀 치 이상)
@app.get('/api/jobs')
def jobs(req:Request):
 guard(req);out=[]
 user=access.user(req)
 owners=access.owners()
 summary=req.query_params.get('summary')=='1'
 expanded=set(req.query_params.getlist('expanded'))
 reviews={}
 def approval_for(wid,episode,stage):
  if wid not in reviews:
   reviews[wid]={(x['episode'],x['stage']):x for x in all_review_items(wid) if not x.get('unavailable')}
  return reviews[wid].get((episode,stage),{})
 history=None;deferred=deferred_runs();rq=run_queue_view();superseded=redo_superseded()
 entries=active_dags()+([(DEFAULT_WORKER,'test',DIRECT_DAGS['test'])] if 'test' in DIRECT_DAGS else [])
 for wid,mode,dag in entries:
  d=local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'limit':JOB_LIST_LIMIT,'order_by':'-logical_date'})
  for r in d['dag_runs']:
   if user['role']!='admin' and owners.get(r.get('conf',{}).get('episode_id',''))!=user['name']:continue
   item={'dag_id':dag,'run_id':r['dag_run_id'],'state':r['state'],'start':r.get('start_date') or r.get('queued_at'),'mode':mode,'episode':r.get('conf',{}).get('episode_id','GPU 연결 테스트')}
   item.update(worker_id=wid,worker_label=worker(wid)['label'])
   if mode=='test':
    safe=''.join(c if c.isalnum() or c in '-_.' else '_' for c in r['dag_run_id'])
    p=ROOT/'results'/safe/'result.json'
    if p.exists():item['result']=json.loads(p.read_text())
   else:
    from direct_worker import request_for
    detailed=not summary or json.dumps([dag,r['dag_run_id']],separators=(',',':'),ensure_ascii=False) in expanded
    if not detailed and r['state']=='success':
     # Reopened approvals remain visible even for a finished run.
     tasks=[{'task_id':stage+'_approved','state':'success'} for stage in ('mask','tracking')
            if mode!='raw' and approval_for(wid,item['episode'],stage).get('status')=='needs_approval']
    elif r['state'] in ('success','failed'):
     tasks=finished_tasks(dag,r['dag_run_id'],r['state'],r.get('end_date'),int(time.monotonic()//30))
    else:
     tasks=run_tasks_view(dag,r['dag_run_id'])
    item['tasks']=[]
    for t in tasks:
     entry={'task':t['task_id'],'state':t['state']}
     if t['state'] in ('up_for_reschedule','running'):
      try:
       st=job_status_view(t['task_id'],r['dag_run_id'],r.get('conf',{}),active=True,worker_id=wid,timeout=15)
       entry['worker_state']=st['state']
       if st.get('progress'):entry['progress']=st['progress']
       if st['state']=='waiting':entry['state']='review_waiting'
      except (httpx.HTTPError,OSError,ValueError,subprocess.SubprocessError):
       entry['worker_state']='unavailable';item['connection_error']=True
     if t['task_id'] in ('mask_approved','tracking_approved'):
      review_stage='mask' if t['task_id']=='mask_approved' else 'tracking'
      predecessor='sam3' if review_stage=='mask' else 'track'
      prior=next((x for x in tasks if x['task_id']==predecessor),{})
      approval={}
      if (t['state']=='success') or (prior.get('state')=='success' and t['state'] not in ('success','failed','skipped')):
       approval=approval_for(wid,item['episode'],review_stage)
      entry['review_stage']=review_stage
      entry['review_invalidated']=t['state']=='success' and approval.get('status')=='needs_approval'
      entry['review_required']=entry['review_invalidated'] or needs_hc(t['state'],prior.get('state'),approval,entry.get('worker_state'))
      if t['state']!='success' and just_approved(item['episode'],t['task_id']) and not entry['review_invalidated']:
       entry['review_required']=False;entry['approved_pending']=True
     item['tasks'].append(entry)
    if mode=='raw' and r['state']=='success':item['prepared_path']='03_prepared/'+item['episode']
   if r['dag_run_id'] in deferred:
    # '3D까지만' 초기화한 실행: Airflow의 MANO 단계(skipped) 대신 Worker 상태(MANO 일괄 실행)를 보여 줍니다.
    item['mano_deferred']=True
    if 'tasks' in item:item['tasks']=[t for t in item['tasks'] if t['task'] not in MANO_STAGES]
   if (mode=='day' or r['dag_run_id'] in deferred) and r['state']=='success':
     if history is None:history=batch_history()
     item['mano_progress'],ready=mano_progress(r,history)
     if item['mano_progress'].endswith(' · 실패'):
      # 실패 이유(최근 실행 줄 아래). 일괄 실행이 아직 도는 중이면 제거 버튼은 내지 않습니다.
      item['fail']=fail_summary(fail_reason_of(r,_fail_seen.get(r['dag_run_id'])));item['fail_removable']=bool(ready)
     # MANO 일괄 실행 단계(손·검사·저장)도 단계 목록과 로그 창에 보이도록 Worker 상태를 붙입니다.
     if detailed:
      for stage in MANO_STAGES:
       try:st=display_status(stage,r['dag_run_id'],r.get('conf',{}),worker_id=wid)
       except (httpx.HTTPError,OSError,ValueError):break
       state={'success':'success','running':'running','queued':'queued','failed':'failed','interrupted':'failed'}.get(st['state'])
       entry={'task':stage,'state':state,'worker_state':st['state'],'mano':True}
       if st.get('progress'):entry['progress']=st['progress']
       item.setdefault('tasks',[]).append(entry)
   item['review_required']=next((t['review_stage'] for t in item.get('tasks',[]) if t.get('review_required')),None)
   if mode!='test' and detailed and r['state'] in ('success','failed') and (user['role']=='admin' or owner_of(r.get('conf',{}))==user['name']):
    # 단계 초기화 · 다시 실행: 끝났거나 실패한 실행에서 앞 단계가 모두 완료된 결과 단계
    item['reset_stages']=resettable_stages(item.get('tasks',[]))
   if r['dag_run_id'] in RESETS:item['reset']=RESETS[r['dag_run_id']]
   item['can_retry']=bool(r['state']=='failed' and (owners.get(item['episode']) or r.get('conf',{}).get('operator_id'))==user['name'] and any(t.get('state')=='failed' for t in item.get('tasks',[])))
   # ⟲ 처음부터 다시 (RAW로 되돌리기): 진행 상황과 버튼 표시 여부
   if r['dag_run_id'] in RAW_REDOS:item['raw_redo']=RAW_REDOS[r['dag_run_id']]
   item['can_raw_redo']=raw_redo_allowed(r['state'],mode,owners.get(item['episode']) or r.get('conf',{}).get('operator_id'),user,r['dag_run_id'] in superseded,RAW_REDOS.get(r['dag_run_id']))
   if item['can_raw_redo']:item['raw_redo_calfix']=calfix_pending(r.get('conf',{}).get('raw_episode_id') or item['episode'])
   if mode!='test' and summary and not detailed:
    item['tasks']=[t for t in item['tasks'] if t['state'] not in ('success','skipped')]
    item['summary_only']=True
   item['operator']=owners.get(item['episode']) or r.get('conf',{}).get('operator_id') or '—'
   q=rq['retries'].get(r['dag_run_id'])
   if q and r['state']=='failed':item.update(run_queue=q,can_retry=False)
   out.append(item)
 # 실행 대기열의 새 실행: 아직 Airflow 실행이 없으므로 표시용 줄을 만듭니다(작업 현황의 '실행 대기열' 표).
 for q in rq['launches'].values():
  if user['role']!='admin' and q['operator']!=user['name']:continue
  out.append({'queue_item':True,'run_queue':q,'dag_id':'run_queue','run_id':'q%d'%q['id'],'state':'run_queued','mode':'pipeline','episode':q['episode'],
              'start':datetime.fromtimestamp(q['created'],timezone.utc).isoformat(),'worker_id':q['worker_id'],'worker_label':worker(q['worker_id'])['label'],
              'tasks':[],'operator':q['operator'],'can_retry':False})
 legacy=ROOT/'legacy_jobs.json'
 if legacy.exists():
  for item in json.loads(legacy.read_text()):
   if item['dag_id']!=DIRECT_DAGS.get('test') and access.allowed(req,item.get('episode','')):
    item['legacy']=True;out.append(item)
 return sorted(out,key=lambda x:x['start'] or '',reverse=True)

# ---- 단계별 로그 · 진행률 (작업 현황 화면의 로그 창) ----
JOB_STAGES=['prepare_raw','sam_settings_ready','sam3','mask_approved','preflight','track','tracking_approved','prepare_reconstruction','reconstruct','hands','validate','publish']
_ANSI=re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')
_TQDM=re.compile(r'(?:(?P<label>[^|\r\n]{0,80}?):?\s*)?(?P<pct>\d{1,3})%\|[^|]*\|\s*(?P<done>\d+)\s*/\s*(?P<total>\d+)\s*\[(?P<elapsed>[0-9:]+)(?:<(?P<eta>[0-9:?]+))?(?:,\s*(?P<rate>[^\]]+))?\]')

def clean_log(text,limit=400):
 """ANSI 제거, \r 진행줄은 마지막 상태만, 진행률 원본줄·상태 상자는 숨기고 연속 중복을 합칩니다.
 진행률은 bars로 따로 돌려줍니다(라벨별 마지막 값, 처음 본 순서)."""
 bars={};lines=[]
 for raw in text.replace('\r\n','\n').split('\n'):
  seg=[s for s in raw.split('\r') if s.strip()]
  for line in ([seg[-1]] if seg else [''] ):
   line=_ANSI.sub('',line).rstrip()
   if 'PIPELINE_PROGRESS ' in line:
    try:
     v=json.JSONDecoder().raw_decode(line.split('PIPELINE_PROGRESS ',1)[1])[0]
     if v.get('total'):
      label=_short(v['label']);bars.pop(label,None)
      bars[label]={'label':label,'done':v['done'],'total':v['total'],'unit':v.get('unit','항목'),'percent':v.get('percent')}
    except (ValueError,KeyError,TypeError):pass
    continue
   m=_TQDM.search(line)
   if m:
    label=_short((m['label'] or '').strip(' :|')) or '진행';bars.pop(label,None)
    bars[label]={'label':label,'done':int(m['done']),'total':int(m['total']),'unit':'항목','percent':round(100*int(m['done'])/max(1,int(m['total'])),1),
                 'elapsed':m['elapsed'],'eta':m['eta'],'rate':(m['rate'] or '').strip()}
    continue
   if line.startswith('[진행] ') or ('──' in line and '|' in line):continue  # 진행 요약·상태 상자(진행률 막대로 대체)
   if not line.strip() and lines and not lines[-1].strip():continue
   if lines and line==lines[-1]:continue
   lines.append(line)
 while lines and not lines[-1].strip():lines.pop()
 # tqdm처럼 두 줄: 단계 전체 작업 수(구간) + 가장 최근에 갱신된 세부 작업
 order=list(bars.values())
 overall=[b for b in order if b['unit']=='구간' or b['label'].startswith('단계 내')]
 current=[b for b in order if b not in overall]
 return lines[-limit:],([overall[-1]] if overall else [])+([current[-1]] if current else [])

def _short(label):
 # 임시 폴더 경로는 파일 이름만 남깁니다: /tmp/wfm-stage-view-x/ep/color/1.mp4 → 1.mp4
 return re.sub(r'(?:/[^\s/·]+)+/([^\s/·]+)',r'\1',str(label)).strip()

@app.get('/api/jobs/log')
def job_log(req:Request,dag_id:str,run_id:str,stage:str):
 guard(req)
 if stage not in JOB_STAGES or not re.fullmatch(r'[A-Za-z0-9_\-]+',dag_id):raise HTTPException(400,'단계를 확인하세요.')
 from workers import dag_worker
 run=local_api('GET',f'/api/v2/dags/{dag_id}/dagRuns/'+quote(run_id,safe=''))
 conf=run.get('conf',{});ep=conf.get('episode_id','')
 user=access.user(req)
 if user['role']!='admin' and (access.owners().get(ep) or conf.get('operator_id'))!=user['name']:raise HTTPException(403,'본인 작업의 로그만 볼 수 있습니다.')
 return stage_log(dag_worker(dag_id),stage,run_id,conf)

def stage_log(wid,stage,run_id,conf):
 """Worker 단계 작업의 상태·정리된 로그·진행률(+세부 로그 파일)을 돌려줍니다. 작업 현황·MANO 일괄 로그 공용."""
 request=request_for(stage,run_id,conf)
 st=call('POST','/worker/jobs/status',json=request,worker_id=wid,timeout=15)
 text=call('POST','/worker/log',json=request,worker_id=wid,timeout=15).get('log','')
 lines,bars=clean_log(text)
 out={'stage':stage,'state':st.get('state'),'progress':st.get('progress'),'started':st.get('started'),'finished':st.get('finished'),
      'log':lines,'bars':bars,'sub':None}
 # 세부 로그: 진행 표시줄의 "로그: <파일>"(예: hands/logs/19_mano.log)을 작업 폴더 기준으로 읽습니다.
 subs=re.findall(r'로그: (\S+\.log)',_ANSI.sub('',text))
 if subs:
  try:
   project=worker_project_dir(wid).rstrip('/')+'/'
   path=subs[-1]
   if path.startswith(project):
    rel=path[len(project):]
    # 로그는 계속 커지므로 파일 '끝부분'만 Range 요청으로 읽습니다(텍스트 미리보기는 앞 256KB만 돌려줌).
    resp=worker_client(wid).get('/worker/outputs/file',params={'root':'project','path':rel},headers={'Authorization':'Bearer '+token(wid),'Range':'bytes=-80000'},timeout=15)
    resp.raise_for_status()
    tail=resp.content.decode('utf-8',errors='replace')
    if resp.status_code==206 and '\n' in tail:tail=tail.split('\n',1)[1]  # 잘린 첫 줄은 버림
    slines,sbars=clean_log(tail,250)
    for bar in sbars:  # 이름 없는 tqdm 막대는 세부 로그 파일 이름으로 표시 (예: 19_mano)
     if bar['label']=='진행':bar['label']=Path(rel).stem+' · 프레임';bar['unit']='프레임'
    out['sub']={'path':rel,'log':slines,'bars':sbars}
  except (httpx.HTTPError,HTTPException,KeyError,ValueError):pass   # 세부 로그만 생략(본 로그는 그대로 보여 줌)
 return out

# 검수·결과 화면 프록시가 Worker로 보내는 연결(주소마다 하나, 계속 재사용). 요청마다 새로 만들면 SSL 설정을
# 다시 읽느라 이벤트 루프가 1번에 약 13ms씩 멈춰, 검수 화면 사진(프레임마다 여러 장)이 몰릴 때 화면 전체가 느려졌습니다.
_async_clients={}
WAND_PROXY_TIMEOUT=int(os.environ.get('KAIST_WAND_WAIT','240'))+180
def worker_async_client(remote):
 client=_async_clients.get(remote)
 if client is None:
  client=_async_clients[remote]=httpx.AsyncClient(base_url=remote,trust_env=False,timeout=120,cookies=no_cookie_jar(),
                                                  limits=httpx.Limits(max_connections=64,max_keepalive_connections=16,keepalive_expiry=4))
 return client

@app.api_route('/kaist-review/{path:path}',methods=['GET','POST'])
async def review_proxy(path:str,req:Request):
 guard(req,nonce=False)
 if path=='dags/kaist_revising_gpu_4090_a/queue':
  items=await asyncio.to_thread(all_review_items)
  return {'reviews':[x for x in items if not x.get('unavailable') and access.allowed(req,x['episode'])],'unavailable_workers':[x['worker_id'] for x in items if x.get('unavailable')]}
 match_worker=re.search(r'/episodes/(ep_[A-Za-z0-9_]+)(?:/|$)',path)
 session_episode=match_worker.group(1) if match_worker else req.query_params.get('episode_id','')
 if session_episode:access.require(req,session_episode)
 wid=access.execution_worker(session_episode) if session_episode else DEFAULT_WORKER
 pc=worker(wid);remote=pc['url']
 if access.user(req)['role']!='admin':
  match=re.search(r'/episodes/(ep_[A-Za-z0-9_]+)(?:/|$)',path)
  if match:access.require(req,match.group(1))
  elif path not in ('','dags/kaist_revising_gpu_4090_a/queue'):raise HTTPException(403,'허용되지 않은 검수 경로입니다.')
 # Keep original review CSRF check, operator identity and permission checks upstream.
 headers={'Authorization':'Bearer '+token(wid),'Origin':remote,'Host':urlsplit(remote).netloc}
 for k in ['cookie','content-type','x-csrf-token','range']:
  if req.headers.get(k):headers[k]=req.headers[k]
 client=worker_async_client(remote)
 target='/kaist-review/'+path.replace('kaist_revising_gpu_4090_a',pc['review_dag'],1)
 # 마법봉은 GPU 메모리가 빌 때까지 Worker에서 최대 KAIST_WAND_WAIT(기본 240초) 기다린 뒤 모델을 올립니다. 120초에 끊으면
 # Worker는 계속 준비하는데 화면에는 오류만 보이므로, 마법봉 요청만 더 오래 기다립니다.
 extra={'timeout':httpx.Timeout(120,read=WAND_PROXY_TIMEOUT)} if re.search(r'/episodes/ep_[A-Za-z0-9_]+/wand(/|$)',path) else {}
 upstream=client.build_request(req.method,target,params=req.query_params,headers=headers,content=await req.body(),**extra)
 r=await client.send(upstream,stream=True)
 if req.method=='POST' and r.status_code<400 and not path.endswith('/wand/warm'):  # 모델 준비만 하는 요청은 검수 변경이 아님
  def record_change():
   with review_queue_lock(wid):
    invalidate_review_queue(wid)
   access.audit(req,'review '+path)
  await asyncio.to_thread(record_change)
  gate=re.search(r'/episodes/(ep_[A-Za-z0-9_]+)/(tracking/)?decision$',path)
  if gate:
   try:approve=json.loads(await req.body()).get('decision')=='approve'
   except ValueError:approve=False
   if approve:
    stage='tracking_approved' if gate.group(2) else 'mask_approved'
    mark_approved(gate.group(1),stage)
    async def nudge():
     try:
      runs=await asyncio.to_thread(nudge_gate,wid,gate.group(1),stage)
      print('review approved → gate re-check',gate.group(1),stage,runs,flush=True)
     except Exception as e:print('gate nudge failed (sensor will retry):',e,flush=True)
    # 승인 응답은 지연 없이 돌려주고, Airflow 쪽 처리는 바로 이어서 백그라운드로 합니다.
    asyncio.get_running_loop().create_task(nudge())
 if access.user(req)['role']!='admin' and (path.endswith('/queue') or path==''):
  body=await r.aread();headers_out={k:v for k,v in r.headers.items() if k.lower() in ('set-cookie',)}
  await r.aclose()
  if r.status_code!=200:return Response(body,status_code=r.status_code,media_type=r.headers.get('content-type'))
  if path.endswith('/queue'):
   d=json.loads(body);d['reviews']=[x for x in d['reviews'] if access.allowed(req,x['episode'])];return Response(json.dumps(d),media_type='application/json',headers=headers_out)
  match=re.search(r"const token='([^']+)'",body.decode())
  return HTMLResponse("<script>const token='"+(match.group(1) if match else '')+"'</script>",headers=headers_out)
 response_headers={k:v for k,v in r.headers.items() if k.lower() in ('content-type','content-length','content-encoding','vary','content-range','accept-ranges','set-cookie','cache-control','content-security-policy')}
 async def close():await r.aclose()
 return StreamingResponse(r.aiter_raw(),status_code=r.status_code,headers=response_headers,background=BackgroundTask(close))



_preview_cache={}
_seed_cache={}
SEED_SYNC_TOL_S=.025   # 전처리 기본값(preparation_contract SETTINGS sync_tol_ms 25)과 같게. 새 CSV는 자체 기준(15ms)을 씁니다.
def seed_frames(folder,episode,fps):
 """기준 프레임(테스트 옵션) 슬라이더용: 전처리와 같은 동기화 매핑(sync_mapping.source_mapping)을 RAW 타임스탬프로 계산해
 처리 프레임(앞뒤 자르기 전)마다 카메라 1~4의 RAW 프레임 번호를 돌려줍니다. Worker가 SAM3 때 같은 번호로 처리 프레임을 찾습니다."""
 try:fps=int(fps)
 except ValueError:fps=0
 if fps not in (15,30):raise HTTPException(400,"처리 fps는 15 또는 30입니다.")
 got=_seed_cache.get((episode,fps))
 if got:return got
 try:import sync_mapping
 except ImportError:raise HTTPException(503,"UI에 동기화 계산 코드(sync_mapping.py)가 없습니다. UI 업데이트가 필요합니다.")
 try:mapping=sync_mapping.source_mapping(folder,['cam_1','cam_2','cam_3','cam_4'],SEED_SYNC_TOL_S,fps)
 except (OSError,ValueError,KeyError) as e:raise HTTPException(422,"RAW 타임스탬프로 동기화 프레임을 계산하지 못했습니다: "+str(e)[:200])
 rows=[[int(v) for v in r] for r in mapping['raw_indices']]
 if not rows:raise HTTPException(422,"동기화된 프레임이 없습니다.")
 out={'episode':episode,'fps':fps,'frames':rows}
 if len(_seed_cache)>=100:_seed_cache.pop(next(iter(_seed_cache)),None)
 _seed_cache[(episode,fps)]=out
 return out

def seed_raw_value(value):
 """기준 프레임(테스트 옵션) 검사: 카메라 1~4의 RAW 프레임 번호 4개. None이면 첫 프레임 기준(기존)."""
 if value is None:return None
 if not isinstance(value,list) or len(value)!=4 or any(isinstance(v,bool) or not isinstance(v,int) or not 0<=v<1000000 for v in value):
  raise HTTPException(400,'기준 프레임 형식이 잘못되었습니다. 화면을 새로고침하세요.')
 return value

def nas_preview(action, params, raw):
 episode=params.get("episode", "")
 if not re.fullmatch(r"ep_[A-Za-z0-9_]+", episode):
  raise HTTPException(400, "에피소드 이름을 확인하세요.")
 folder=Path(raw)/episode
 if folder.is_symlink() or not folder.is_dir():
  raise HTTPException(404, "NAS에 해당 RAW 에피소드가 없습니다.")
 if action=="preview-info":
  return dict(episode=episode,cameras=[1,2,3,4],source="raw",label="NAS RAW RGB",frames=None)
 if action=="seed-frames":
  return seed_frames(folder,episode,params.get("fps","15"))
 try:
  cam=int(params["cam"])
  position=float(params.get("position","0.5"))
  # 기준 프레임(테스트 옵션): RAW 영상의 프레임 번호(디코딩 순서, 전처리가 읽는 번호와 같음)로 정확히 뽑습니다.
  raw_idx=int(params["raw_idx"]) if params.get("raw_idx") not in (None,"") else None
 except (KeyError,ValueError):
  raise HTTPException(400, "카메라와 프레임 위치를 확인하세요.")
 if cam not in (1,2,3,4) or not 0<=position<=1 or (raw_idx is not None and not 0<=raw_idx<1000000):
  raise HTTPException(400, "카메라와 프레임 위치를 확인하세요.")
 video=folder/f"cam_{cam}.mp4"
 if video.is_symlink() or not video.is_file():
  raise HTTPException(404, "NAS에서 해당 카메라 영상을 찾을 수 없습니다.")
 try:
  key=(episode,cam,position) if raw_idx is None else (episode,cam,'raw',raw_idx)
  cached=_preview_cache.get(key)
  if cached:return Response(cached,media_type="image/jpeg",headers={"Cache-Control":"private, max-age=3600"})
  if raw_idx is not None:
   jpeg=subprocess.check_output(["ffmpeg","-nostdin","-v","error","-i",str(video),"-vf",f"select=eq(n\\,{raw_idx}),scale=848:-2","-frames:v","1","-f","image2pipe","-vcodec","mjpeg","pipe:1"],timeout=25)
  else:
   if position==0:timestamp=0.0   # 첫 프레임은 영상 길이를 물을 필요가 없음
   else:
    duration=float(subprocess.check_output(["ffprobe","-v","error","-show_entries","format=duration","-of","csv=p=0",str(video)],timeout=15))
    timestamp=max(0,min(duration-.1,duration*position))
   jpeg=subprocess.check_output(["ffmpeg","-nostdin","-v","error","-ss",str(timestamp),"-i",str(video),"-frames:v","1","-vf","scale=848:-2","-f","image2pipe","-vcodec","mjpeg","pipe:1"],timeout=25)
 except FileNotFoundError:
  raise HTTPException(503, "NAS UI에 영상 디코더가 설치되지 않았습니다.")
 except (subprocess.SubprocessError,ValueError):
  raise HTTPException(422, "NAS RAW 영상에서 사진을 추출할 수 없습니다.")
 if not jpeg:
  raise HTTPException(422, "해당 시점에 읽을 수 있는 프레임이 없습니다.")
 # RAW 영상은 바뀌지 않으므로 같은 사진은 다시 뽑지 않습니다(최근 200장).
 if len(_preview_cache)>=200:_preview_cache.pop(next(iter(_preview_cache)),None)
 _preview_cache[key]=jpeg
 return Response(jpeg,media_type="image/jpeg",headers={"Cache-Control":"private, max-age=3600"})

@app.get('/api/outputs/{action}')
async def output_proxy(action:str,req:Request):
 guard(req)
 raw=os.environ.get('KAIST_NAS_RAW_ROOT')
 if raw and action in ('preview','preview-info','seed-frames'):
  return await asyncio.to_thread(nas_preview,action,req.query_params,raw)
 wid=selected_worker(req);remote=worker(wid)['url']
 if access.user(req)['role']!='admin':
  return await asyncio.to_thread(operator_output,action,req)   # 동기 함수(NAS·Worker 대기): 다른 요청을 막지 않게 별도 스레드에서
 if action not in ('catalog','list','text','file','preview-info','preview','roots','picker'):raise HTTPException(404)
 headers={'Authorization':'Bearer '+token(wid)}
 if req.headers.get('range'):headers['Range']=req.headers['range']
 client=worker_async_client(remote)
 upstream=client.build_request('GET','/worker/outputs/'+action,params=req.query_params,headers=headers,timeout=90)
 r=await client.send(upstream,stream=True)
 forwarded={k:v for k,v in r.headers.items() if k.lower() in ('content-type','content-length','content-encoding','vary','content-range','accept-ranges','content-disposition','x-content-type-options','cache-control','x-frame-index')}
 async def close():await r.aclose()
 return StreamingResponse(r.aiter_raw(),status_code=r.status_code,headers=forwarded,background=BackgroundTask(close))


def operator_output(action,req):
 wid=selected_worker(req);remote=worker(wid)['url']
 if action in ('preview','preview-info'):
  if req.query_params.get('episode','') not in raw_worker_info(wid)['episodes']:raise HTTPException(404,'RAW 목록에 없는 에피소드입니다.')
 else:
  if req.query_params.get('root','project')!='project':raise HTTPException(403,'배정된 파이프라인 결과만 조회할 수 있습니다.')
  if action=='roots':return {'selected':'project','roots':[{'id':'project','label':'내 작업 결과','path':'배정된 에피소드','available':True}]}
  if action not in ('catalog','list','text','file'):raise HTTPException(403,'관리자 전용 기능입니다.')
  catalog=call('GET','/worker/outputs/catalog',params={'root':'project'},worker_id=wid)
  catalog['groups']=[dict(g,episodes=[e for e in g['episodes'] if access.allowed(req,e['episode']) and access.execution_worker(e['episode'])==wid]) for g in catalog['groups']]
  catalog['groups']=[g for g in catalog['groups'] if g['episodes']];catalog.pop('roots',None)
  if action=='catalog':return catalog
  path=req.query_params.get('path','')
  prefixes=[f['path'] for g in catalog['groups'] for e in g['episodes'] for f in e['folders'] if f['root']=='project']
  if '..' in Path(path).parts or Path(path).is_absolute():raise HTTPException(403,'허용되지 않은 경로입니다.')
  if not any(path==p or path.startswith(p+'/') for p in prefixes):
   if action=='list' and (not path or any(p.startswith(path+'/') for p in prefixes)):return {'root':'project','path':path,'entries':[],'total':0,'truncated':False}
   raise HTTPException(403,'본인의 결과 폴더만 조회할 수 있습니다.')
 # Preserve range and binary responses, using the same trusted Worker endpoint.
 headers={'Authorization':'Bearer '+token(wid)}
 if req.headers.get('range'):headers['Range']=req.headers['range']
 r=worker_client(wid).get('/worker/outputs/'+action,params=req.query_params,headers=headers,timeout=90)
 return Response(r.content,status_code=r.status_code,headers={k:v for k,v in r.headers.items() if k.lower() in ('content-type','content-range','accept-ranges','content-disposition','x-frame-index')})

@app.get('/assets/outputs.js')
def output_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'outputs.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})


@app.get('/assets/reviews.js')
def review_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'reviews.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})


@app.get('/assets/uploads.js')
def uploads_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'uploads.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})

@app.get('/assets/episode-actions.js')
def episode_actions_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'episode-actions.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})


@app.get('/assets/mask-editor.js')
def mask_editor_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'mask-editor.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})


class OutputFolderRegistration(BaseModel):
 path:str=Field(min_length=1,max_length=4096)
 label:str=Field(default='',max_length=80)
class OutputFolderSelection(BaseModel):
 root:str

@app.post('/api/output-roots')
def output_folder_register(data:OutputFolderRegistration,req:Request):
 guard(req);access.admin(req)
 try:return call('POST','/worker/outputs/roots',json=data.model_dump(),worker_id=selected_worker(req))
 except httpx.HTTPStatusError as e:
  detail=e.response.json().get('detail','폴더를 등록하지 못했습니다.')
  raise HTTPException(e.response.status_code,detail)

@app.post('/api/output-roots/select')
def output_folder_select(data:OutputFolderSelection,req:Request):
 guard(req);access.admin(req)
 try:return call('POST','/worker/outputs/roots/select',json=data.model_dump(),worker_id=selected_worker(req))
 except httpx.HTTPStatusError as e:raise HTTPException(e.response.status_code,e.response.json().get('detail','폴더 선택 실패'))

@app.get('/api/intake')
def intake_list(req:Request):
 guard(req)
 records=[r for r in intake.rows() if access.allowed(req,r["episode"])]
 for r in records:
  r['execution_state']=None;r['stage']=None
  if r['run_id']:
   try:
    base=f"/api/v2/dags/{r['dag_id']}/dagRuns/"+quote(r['run_id'],safe='')
    run=local_api('GET',base);r['execution_state']=run['state']
    tasks=local_api('GET',base+'/taskInstances')['task_instances']
    active=next((t for t in tasks if t['state'] in ('running','up_for_reschedule','failed')),None)
    if active:r['stage']=active['task_id']
   except Exception:r['execution_state']='unavailable'
 return {'configured':bool(os.environ.get('KAIST_NAS_RAW_ROOT')),'episodes':records}

# NAS 검사는 여러 분 걸릴 수 있으므로 브라우저의 프록시 연결과 분리합니다.
_intake_job = {'running':False,'error':''}
_intake_job_lock = threading.Lock()

def _run_intake_scan():
 try:
  intake.scan()
 except Exception as error:
  with _intake_job_lock:_intake_job['error']=str(error)
 finally:
  with _intake_job_lock:_intake_job['running']=False

@app.get('/api/intake/scan-status')
def intake_scan_status(req:Request):
 guard(req);access.admin(req)
 with _intake_job_lock:return dict(_intake_job)

@app.post('/api/intake/scan')
def intake_scan(req:Request,include_manual:bool=True,background:bool=False):
 guard(req);access.admin(req)
 if background and include_manual:
  with _intake_job_lock:
   if not _intake_job['running']:
    _intake_job.update(running=True,error='')
    threading.Thread(target=_run_intake_scan,daemon=True).start()
   return dict(_intake_job)
 try:return intake.scan(include_manual)
 except ValueError as e:raise HTTPException(400,str(e))

class Assignment(BaseModel):
 episode:str=Field(pattern=r'^ep_[A-Za-z0-9_]+$')
 operator:str=Field(min_length=1,max_length=80)
 worker:str='gpu_4090_a'

@app.post('/api/intake/assign')
def intake_assign(data:Assignment,req:Request):
 guard(req);access.admin(req)
 try:intake.assign(data.episode,data.operator,data.worker)
 except ValueError as e:raise HTTPException(409,str(e))
 return {'ok':True}

@app.get('/assets/intake.js')
def intake_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'intake.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})

@app.get('/assets/session.js')
def session_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'session.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})

@app.get('/api/raw-episodes')
def raw_episodes(req:Request):
 guard(req);marks=[('start',time.time())];mark=lambda name:marks.append((name,time.time()))
 episodes=raw_worker_info(selected_worker(req))['episodes'];owners=access.owners();user=access.user(req);latest={};mark('worker')
 for wid,mode,dag in active_dags():
  # 실행 전체를 봅니다(최근 100개만 보면, 밀려난 완료 RAW가 '진행 중'으로 세어져 자동 배정이 멈춤).
  runs=airflow_runs(dag);gone=redo_superseded()
  for r in runs:
   if r['dag_run_id'] in gone:continue  # 다시 검수로 대체된 실행은 이 RAW의 진행으로 치지 않습니다.
   ep=r.get('conf',{}).get('raw_episode_id') or r.get('conf',{}).get('episode_id');stamp=r.get('logical_date') or r.get('queued_at') or ''
   if ep in episodes and (ep not in latest or stamp>latest[ep][0]):latest[ep]=(stamp,dag,r,mode)
 mark('airflow');deferred=deferred_runs()
 # 내 작업 현황에서 '목록에서 삭제'한 실행이 그 RAW의 마지막 실행이고 실패(강제 종료 포함)로 끝났으면, RAW 목록에서도 내립니다:
 # 내 작업 고정 칸·큐 부하에서 빠지고 '제외·삭제한 항목 보기'에서만 보입니다. 다시 실행하거나 삭제를 되돌리면 원래대로 돌아옵니다.
 with access.db() as c:hidden_jobs={r['key'] for r in c.execute("SELECT key FROM ui_hidden WHERE scope='jobs'")}
 dropped={ep for ep,(_,dag,r,_m) in latest.items() if r['state']=='failed' and json.dumps([dag,r['dag_run_id']],separators=(',',':'),ensure_ascii=False) in hidden_jobs} if hidden_jobs else set()
 # 3D 복원 대기 목록에서 제거해 데이터를 삭제한 실행이 마지막 실행인 RAW도 같은 방식으로 내립니다.
 gone=mano_purged();dropped|={ep for ep,(_,dag,r,_m) in latest.items() if r['dag_run_id'] in gone}
 batch_states=batch_history() if any((v[3]=='day' or v[2]['dag_run_id'] in deferred) and v[2]['state']=='success' for v in latest.values()) else {}
 labels={'prepare_raw':'RAW 전처리','sam_settings_ready':'분할 설정 확인','sam3':'SAM3','mask_approved':'마스크 검수','preflight':'추적 사전 검사','track':'추적','tracking_approved':'추적 검수','prepare_reconstruction':'복원 준비','reconstruct':'3D 복원','hands':'MANO 피팅','validate':'결과 검사','publish':'최종 저장'}
 # 3D 복원까지 끝난 RAW(낮 실행 성공 → MANO 대기/완료, 또는 전체 파이프라인 성공)는 배정 부하에서 빠집니다.
 done={ep for ep,(_,_,r,mode) in latest.items() if r['state']=='success' and mode!='raw'}
 # 다른 PC(NAS 관제 기록)에서 이미 시작한 RAW는 이 PC에서 배정·표시하지 않습니다(이 PC에 담당·실행 기록이 있으면 유지).
 # 다른 PC가 선점(NAS control/claims)했거나 이미 시작한 RAW도 같습니다(배정만 하고 시작 전인 것 포함).
 # 그런 RAW는 날짜별 칸에 '다른 PC 담당'으로 조회만 할 수 있게 따로 붙입니다(배정·실행·제외 불가).
 started_other={};elsewhere={}
 try:
  if fleet.available():
   started_other=nas_view('started',fleet.started_elsewhere)
   elsewhere={ep:pc for ep,pc in nas_view('claims',fleet.raw_claims).items() if pc!=fleet.PC_ID}
   for ep,pc in nas_view('distributed',fleet.raw_distributed).items():  # 연속 모드로 다른 PC에 분배한 RAW
    if pc!=fleet.PC_ID:elsewhere.setdefault(ep,pc)
   for ep,pc in started_other.items():elsewhere.setdefault(ep,pc)
 except Exception:started_other,elsewhere={},{}
 mark('nas');queued=[ep for ep in episodes if raw_in_queue(ep,owners,latest)]
 episodes=[ep for ep in queued if ep not in elsewhere or owners.get(ep) or ep in latest]
 others=[ep for ep in queued if ep not in set(episodes)]
 # '내 작업에서 제외'한 RAW: 이 PC 기록은 NAS에도 남기고(예전 제외분 포함), 어느 PC든 제외한 RAW는 아무에게도 배정하지 않습니다.
 # 제외한 본인(제외 취소용)·관리자·이미 이 PC에서 담당/실행한 RAW가 아니면 목록에도 보이지 않습니다.
 local_excl=access.excluded_any(selected_worker(req))
 # 제외 표시는 기억해 둔 값이 아니라 NAS에서 바로 읽습니다: 배정을 막는 근거라서, 다른 PC가 방금 제외한 RAW가
 # 잠깐이라도 이 PC에 배정되면 안 됩니다(선점과 달리 배정 시점에 다시 확인하는 장치가 없음). 파일 수가 적어 부담이 작습니다.
 excluded_by={ep:pc.upper() for ep,pc in global_excluded().items()}
 for ep,op in local_excl.items():
  if ep not in excluded_by:fleet.raw_exclude(ep);forget('nas:excluded');excluded_by[ep]=op
 excluded=access.excluded_raw(user['name'],selected_worker(req))
 def hidden(ep):
  return user['role']!='admin' and ep in excluded_by and ep not in excluded and owners.get(ep)!=user['name'] and ep not in latest
 assigned,team=access.rebalance(selected_worker(req),episodes,done|dropped,set(latest),claim=fleet.raw_claim,release=fleet.raw_release,blocked=set(excluded_by),targets=queue_target_view,hold=cont_waiting_eps());mark('assign')
 episodes=[ep for ep in episodes if not hidden(ep)]
 others=[ep for ep in others if not hidden(ep)]
 out=[]
 dist=my_distributed(view=True);contq=cont_waiting_eps()  # SAM3 연속 모드
 rq=run_queue_view()  # 실행 대기열(동시 실행 한도가 차 있을 때 넣은 실행)
 for ep in episodes:
  owner=owners.get(ep);row=raw_row(ep,owner,user)
  # 다른 작업자의 담당·진행 단계도 모두 보여 줍니다(실행·수정은 본인 것만).
  row.update(operator=owner,assigned_to=None if owner else assigned.get(ep),done=ep in done)
  row['excluded_from_mine']=user['role']!='admin' and ep in excluded
  if ep in dropped:row['run_hidden']=True
  row['can_exclude']=user['role']=='operator' and ep not in excluded and ((owner==user['name'] and ep not in done) or (not owner and assigned.get(ep)==user['name']))
  if user['role']!='admin':row['can_run']=ep not in excluded and (owner==user['name'] or (not owner and (assigned.get(ep)==user['name'] or ep in dist)))
  progress='실행 전' if not owner else '실행 기록 확인 필요'
  if not owner and ep not in latest:progress=('배정됨 · 실행 전' if assigned.get(ep) else '제외됨 · '+excluded_by[ep] if ep in excluded_by else '미배정 · 대기')
  if not owner and ep not in latest and ep in contq:progress='연속 모드 · 실행 대기'
  elif not owner and ep not in latest and ep in dist:progress='연속 모드 분배 · 포인트 전'
  if ep in rq['launches'] and ep not in latest:progress='실행 대기열 · '+str(rq['launches'][ep]['position'])+'번째'
  gate=None  # 작업자가 지금 처리할 단계(화면에서 누르면 그 작업 화면으로 이동): mask·tracking 검수, sam 설정, batch 일괄 실행
  if ep in latest:
   _,dag,r,mode=latest[ep]
   if (mode=='day' or r['dag_run_id'] in deferred) and r['state']=='success':
    progress,ready=mano_progress(r,batch_states)
    if ready:gate='batch'
   elif r['state']=='success':progress='RAW 전처리 완료' if mode=='raw' else '전체 완료'
   else:
    tasks=run_tasks_view(dag,r['dag_run_id'])
    active=next((t for t in tasks if t['state']=='failed'),None) or next((t for t in tasks if t['state'] in ('running','up_for_reschedule','up_for_retry')),None)
    gate_ep=(r.get('conf') or {}).get('episode_id') or ep
    if active and state_is_gate(active) and just_approved(gate_ep,active['task_id']):
     progress=labels[active['task_id']]+' · 승인 완료 · 다음 단계 준비 중'
    elif active:
     label=labels.get(active['task_id'],active['task_id']);state=active['state']
     progress=label+(' · 실패' if state=='failed' else ' · 재시도 대기' if state=='up_for_retry' else ' · 승인 대기' if active['task_id'] in ('mask_approved','tracking_approved') else ' · 진행 중')
     if state not in ('failed','up_for_retry'):
      gate={'mask_approved':'mask','tracking_approved':'tracking'}.get(active['task_id'])
      if active['task_id']=='sam_settings_ready' and not (r.get('conf') or {}).get('sam_settings_confirmed'):gate='sam'
    elif r['state']=='failed':progress='실패'
    else:
     # 앞 단계가 끝나고 다음 단계가 아직 시작 전(Airflow가 예약하는 몇 초): '실행 대기'로 보이면 처음부터 다시 기다리는 줄 압니다.
     done_ids={t['task_id'] for t in tasks if t['state'] in ('success','skipped')}
     nxt=next((k for k in labels if k not in done_ids and any(t['task_id']==k for t in tasks)),None)
     if nxt and done_ids and nxt in ('mask_approved','tracking_approved') and just_approved(gate_ep,nxt):progress=labels[nxt]+' · 승인 완료 · 다음 단계 준비 중'
     elif nxt and done_ids:progress=labels[nxt]+' · 시작 준비 중'
     else:progress='실행 대기'
    q=rq['retries'].get(r['dag_run_id'])
    if q and r['state']=='failed':progress=labels.get(q['stage'],q['stage'])+' · 다시 실행 대기열 '+str(q['position'])+'번째';gate=None
   # 검수·설정은 담당자 본인(또는 관리자)만 할 수 있으므로 그때만 바로가기를 줍니다. 검수 화면은 실행의 에피소드 이름으로 엽니다.
   if gate and (user['role']=='admin' or owner==user['name']):row.update(gate=gate,gate_episode=(r.get('conf') or {}).get('episode_id') or ep)
  out.append(dict(row,progress=progress))
 for ep in others:
  pc=elsewhere[ep];ran=started_other.get(ep)==pc
  out.append({'episode':ep,'operator':None,'assigned_to':None,'can_run':False,'done':False,'excluded_from_mine':False,'can_exclude':False,
              'elsewhere':pc.upper(),'elsewhere_started':ran,'progress':'다른 PC에서 실행' if ran else '제외됨 · '+excluded_by[ep] if ep in excluded_by else '다른 PC 배정 · 실행 전'})
 mine=queue_target_info(user['name'],view=True);mark('rows')
 if marks[-1][1]-marks[0][1]>=SLOW_REQUEST_S:print('slow raw-episodes: '+', '.join(f'{b[0]} {b[1]-a[1]:.1f}s' for a,b in zip(marks,marks[1:])),flush=True)
 return {'episodes':out,'team':{'total_users':team['total'],'operators':team['operators'],'admins':team['admins'],
         'target':team['targets'].get(user['name'],mine['target']),'targets':team['targets'],'default_target':access.ASSIGN_TARGET,
         'my_queue':mine,'load':team['load'],'me':user['name'],'role':user['role']}}

# ---- 작업자별 RAW 큐 크기(각자 설정): NAS control/queue_targets/<이름>.json, NAS를 못 쓰면 이 PC UI DB ----
def queue_db():
 c=access.db()
 c.execute('CREATE TABLE IF NOT EXISTS queue_targets (name TEXT PRIMARY KEY,target INTEGER NOT NULL,at REAL)')
 return c

def queue_target_of(name):
 """작업자가 정한 큐 크기(정한 적 없으면 None → 기본 access.ASSIGN_TARGET). 배정할 때마다 NAS에서 읽습니다."""
 if fleet.available():return fleet.queue_target_get(name)
 with queue_db() as c:r=c.execute('SELECT target FROM queue_targets WHERE name=?',(name,)).fetchone()
 return r[0] if r else None

def queue_target_view(name):
 """화면 표시·배정용: 기억해 둔 큐 크기(이 PC에서 바꾸면 바로 새로 읽음)."""
 if not fleet.available():return queue_target_of(name)
 try:return nas_view('queue:'+name,lambda:{'v':fleet.queue_target_get(name)})['v']
 except OSError:return None

def queue_target_info(name,view=False):
 v=queue_target_view(name) if view else queue_target_of(name)
 return {'target':access.ASSIGN_TARGET if v is None else v,'custom':v is not None,'nas':fleet.available(),'min':fleet.QUEUE_MIN,'max':fleet.QUEUE_MAX}

class QueueTarget(BaseModel):
 target:int=Field(ge=0,le=30)

@app.post('/api/queue-target')
def set_queue_target(data:QueueTarget,req:Request):
 """내 RAW 큐 크기를 정합니다. NAS에 바로 저장되어 모든 PC 화면이 다음 새로고침부터 같은 값을 씁니다.
 줄이면 시작 전 배정 중 늦은 촬영부터 풀리고, 늘리면 남은 RAW에서 바로 채웁니다(실행을 시작한 RAW는 그대로)."""
 guard(req);u=access.user(req)
 if not fleet.QUEUE_NAME.fullmatch(u['name']):raise HTTPException(400,'PC1~PC6 이름으로 로그인한 작업자만 정할 수 있습니다.')
 if fleet.available():
  try:fleet.queue_target_set(u['name'],data.target,u.get('label') or u['name']);forget('nas:queue:'+u['name'])
  except (OSError,ValueError) as e:raise HTTPException(503,'NAS에 저장하지 못했습니다: '+str(e)[:200])
 else:
  with queue_db() as c:c.execute('INSERT OR REPLACE INTO queue_targets VALUES(?,?,?)',(u['name'],data.target,time.time()))
 access.audit(req,f'queue-target {data.target}')
 return queue_target_info(u['name'])

@app.get('/api/queue-targets')
def list_queue_targets(req:Request):
 """관리자: 작업자별 큐 크기(NAS 기록)"""
 guard(req);access.admin(req)
 return {'default':access.ASSIGN_TARGET,'nas':fleet.available(),'targets':fleet.queue_targets() if fleet.available() else {}}

class RawExclusion(BaseModel):
 episode:str=Field(pattern=r'^ep_[A-Za-z0-9_]+$')
 worker_id:str=DEFAULT_WORKER
 excluded:bool=True

@app.post('/api/raw-episodes/exclude')
def exclude_raw_episode(data:RawExclusion,req:Request):
 guard(req)
 person=access.user(req)
 if person['role']!='operator':raise HTTPException(403,'작업자 본인의 내 작업에서 사용할 수 있습니다.')
 worker(data.worker_id)
 with lock:
  if data.excluded:
   owner=access.owners().get(data.episode)
   with access.db() as c:
    assigned=c.execute('SELECT operator,worker_id FROM raw_assignments WHERE episode=?',(data.episode,)).fetchone()
    versions={r['episode'] for r in c.execute('SELECT episode FROM execution_versions WHERE raw_episode=?',(data.episode,))}
   if owner!=person['name'] and not (not owner and assigned and assigned['operator']==person['name'] and assigned['worker_id']==data.worker_id):
    if data.episode not in access.excluded_raw(person['name'],data.worker_id):raise HTTPException(403,'본인의 내 작업 항목만 제외할 수 있습니다.')
   def matches(conf):
    return (conf.get('raw_episode_id') or conf.get('episode_id'))==data.episode or conf.get('episode_id') in versions
   if any(matches(r.get('conf') or {}) for _,_,r in active_runs()) or any(matches(s.get('conf') or {}) for _,s in active_batch_sources()):
    raise HTTPException(409,'대기·실행 중인 작업이 있습니다. 내 작업 현황에서 먼저 강제 종료한 뒤 제외하세요.')
  access.exclude_raw(person['name'],data.worker_id,data.episode,data.excluded)
  # 다른 PC에도 배정·표시하지 않도록 NAS에 제외 표시를 남깁니다(제외 취소 시 이 PC가 남긴 표시만 지움).
  try:
   if data.excluded:fleet.raw_exclude(data.episode)
   elif not access.excluded_any(data.worker_id).get(data.episode):fleet.raw_unexclude(data.episode)
  except Exception:pass
  forget('nas:excluded','nas:taken')
 return {'ok':True,'excluded':data.excluded}

def global_excluded(view=False):
 """NAS에 기록된, 어느 PC에서든 '내 작업에서 제외'한 RAW → 제외한 PC. view=True: 화면 표시용(기억해 둔 값)."""
 try:
  if not fleet.available():return {}
  return nas_view('excluded',fleet.raw_excluded) if view else fleet.raw_excluded()
 except Exception:return {}

# 추적 결과가 지금 승인된 마스크와 맞지 않을 때(마스크를 고쳐 다시 승인했거나 아직 승인 전) 추적 검수에 나오는 사유.
STALE_TRACKING_REASONS=('추적 입력이 현재 승인본과 다릅니다','승인된 마스크가 없습니다','승인 이후 초안이 바뀌었습니다')

def tracking_input_stale(wid,ep):
 """추적 검수 항목이 '마스크가 바뀌어 추적을 다시 해야 함'을 알리면 True."""
 for x in all_review_items(wid):
  if x.get('episode')==ep and x.get('stage')=='tracking' and not x.get('unavailable'):
   return not x.get('ready',True) and any(r in str(x.get('reason','')) for r in STALE_TRACKING_REASONS)
 return False

# 10_reconstruct.verify_outputs: 3D 결과를 만든 뒤 kaist-full 코드(align.py 등)·입력·설정이 바뀌면 MANO 이후 단계가 이 문구로 멈춥니다.
STALE_3D_REASON='3D 입력/코드/설정 계약 변경'
AFTER_3D_STAGES=('hands','validate','publish')

def reconstruction_stale(wid,stage,run_id,conf):
 """실패한 MANO·검사·저장 단계의 마지막 시도 로그가 '3D 계약 변경'이면 True(3D 복원부터 다시 해야 함)."""
 from direct_worker import request_for
 try:log=call('POST','/worker/log',json=request_for(stage,run_id,conf),worker_id=wid,timeout=15).get('log','')
 except Exception:return False
 return STALE_3D_REASON in log.rsplit('WORKER stage=',1)[-1]

class RetryJob(BaseModel):
 dag_id:str
 run_id:str=Field(min_length=1,max_length=250)
 stage:str

@app.post('/api/jobs/retry')
def retry_job(data:RetryJob,req:Request):
 guard(req)
 # 이미 대기열에 있는 실행을 다시 누르면 오류 대신 지금 순서를 알려 줍니다.
 q=run_queue_view()['retries'].get(data.run_id)
 if q:return {'queued':True,'already':True,'id':q['id'],'position':q['position'],'raw_episode':q['episode'],'kind':'retry'}
 try:return _retry_job(data,req)
 except RunLimitFull as e:return run_queue_added(run_queue_add(data,req,e.detail,kind='retry',episode=e.episode,worker_id=dag_worker(data.dag_id)),e)

def _retry_job(data,req,from_queue=None):
 guard(req)
 order=['prepare_raw','sam_settings_ready','sam3','mask_approved','preflight','track','tracking_approved','prepare_reconstruction','reconstruct','hands','validate','publish']
 wid=dag_worker(data.dag_id)
 if data.dag_id not in [d for w,m,d in active_dags()] or data.stage not in order:raise HTTPException(400,'재시도할 단계를 확인하세요.')
 if data.run_id in redo_superseded(fresh=True):raise HTTPException(409,'다시 검수로 대체된 실행입니다. 이 RAW는 공용 대기열에서 새로 시작하세요.')
 with lock:
  reset_busy(data.run_id)
  base=f'/api/v2/dags/{data.dag_id}/dagRuns/'+quote(data.run_id,safe='')
  run=local_api('GET',base);conf=run.get('conf',{});ep=conf.get('episode_id','')
  owner=access.owners().get(ep) or conf.get('operator_id')
  if not owner or owner!=access.user(req)['name']:raise HTTPException(403,'이 에피소드를 실행한 작업자만 재시도할 수 있습니다.')
  if run['state']!='failed':raise HTTPException(409,'실패한 실행만 재시도할 수 있습니다.')
  if ep in run_queue_waiting_eps(exclude=from_queue):raise HTTPException(409,'실행 대기열에 이미 들어 있는 에피소드입니다. 자리가 나면 자동으로 다시 실행합니다.')
  running_here=0;limit_full=False  # MANO 일괄 실행은 세지 않습니다.
  for other_wid,_,dag in active_dags():
   recent=local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'limit':100,'order_by':'-logical_date'})['dag_runs']
   for other in recent:
    if other['dag_run_id']==data.run_id and dag==data.dag_id:continue
    if other_wid==wid and other['state'] in ('running','queued'):
     if not run_holds_slot(dag,other,ignore_sam=after_sam(data.stage)):continue  # 설정·승인 대기는 세지 않음, SAM3 뒤 단계 재시도면 SAM3 단계 실행도 세지 않음
     running_here+=1
     if other.get('conf',{}).get('episode_id')==ep:raise HTTPException(409,'같은 에피소드가 실행 중입니다. 완료 후 재시도하세요.')
     if running_here>=MAX_PARALLEL_RUNS:limit_full=True   # 나머지 검사를 마친 뒤 알림 → /api/jobs/retry가 실행 대기열에 넣음
    if other.get('conf',{}).get('episode_id')==ep and (other.get('logical_date') or '')>(run.get('logical_date') or ''):raise HTTPException(409,'더 최근에 실행한 에피소드입니다. 최신 실행을 확인하세요.')
  tasks=local_api('GET',base+'/taskInstances')['task_instances']
  failed=sorted((t for t in tasks if t['state']=='failed'),key=lambda t:order.index(t['task_id']))
  if not failed or failed[0]['task_id']!=data.stage:raise HTTPException(409,'현재 실패 단계가 변경됐습니다. 새로고침하세요.')
  if limit_full:
   e=RunLimitFull(409,f'이 PC에서 이미 {MAX_PARALLEL_RUNS}개 작업이 실행 중입니다.');e.episode=ep;raise e
  # 새치기 막기: 이 PC의 실행 대기열에 기다리는 작업이 있으면 그 뒤에 줄을 섭니다(_launch와 같음).
  if from_queue is None and (n_ahead:=run_queue_waiting_on(wid)):
   e=RunLimitFull(409,f'이 PC의 실행 대기열에 먼저 기다리는 작업이 {n_ahead}개 있습니다.');e.episode=ep;e.ahead=True;raise e
  start=data.stage
  # 추적 뒤 단계(3D 복원 등)가 실패했는데 추적 입력이 예전 마스크 기준이면, 실패 단계만 다시 해도 같은 오류가 반복됩니다.
  # 마스크 승인 확인 단계부터 다시 돌려 새 마스크로 추적·추적 검수·3D 복원을 이어서 진행합니다.
  if order.index(data.stage)>order.index('track') and tracking_input_stale(wid,ep):start='mask_approved'
  # 3D 결과 뒤 단계가 '3D 계약 변경'(파이프라인 업데이트로 kaist-full 코드가 바뀜 등)으로 실패했으면 같은 오류가 반복되므로
  # 3D 복원부터 다시 돌립니다. 3D 복원은 --auto-new-attempt로 기존 결과를 99_history에 보관하고 새로 만듭니다.
  elif data.stage in AFTER_3D_STAGES and reconstruction_stale(wid,data.stage,data.run_id,conf):start='reconstruct'
  targets=[t for t in tasks if order.index(t['task_id'])>=order.index(start)]
  rewound={t['task_id'] for t in targets if order.index(t['task_id'])<order.index(data.stage)}
  if any(t['state'] in (('running','queued','up_for_reschedule') if t['task_id'] in rewound else ('success','running','queued','up_for_reschedule')) for t in targets):raise HTTPException(409,'후속 단계에 완료 또는 실행 중인 작업이 있어 재시도를 중단했습니다.')
  payload={'dag_run_id':data.run_id,'task_ids':[t['task_id'] for t in targets],'only_failed':False,'reset_dag_runs':True,'include_upstream':False,'include_downstream':False,'prevent_running_task':True,'note':'UI retry by '+access.user(req)['name']}
  local_api('POST',f'/api/v2/dags/{data.dag_id}/clearTaskInstances',json={**payload,'dry_run':True})
  from direct_worker import request_for
  for task in targets:
   request=request_for(task['task_id'],data.run_id,conf)
   # Airflow만 실패로 표시되고 워커 작업은 계속 돌거나 이미 끝난 경우(예: 센서 'state mismatch')에는
   # 워커 작업을 건드리지 않고 Airflow 태스크만 다시 연결합니다. 센서가 진행 중인 작업을 이어서 확인합니다.
   # 'waiting'(검수 승인 대기)도 실패가 아니므로 같습니다. 다시 연결된 센서가 승인 여부를 다시 확인합니다.
   state=call('POST','/worker/jobs/status',json=request,worker_id=wid,timeout=15).get('state')
   if task['task_id'] in rewound:
    # 앞 단계 다시 실행: 끝난 워커 작업(성공 포함)을 시작 전으로 되돌립니다. 승인 대기 중이면 그대로 다시 연결합니다.
    if state in ('running','queued','waiting'):continue
    action='rewind'
   elif state in ('running','queued','success','waiting'):continue
   else:action='retry'
   try:call('POST','/worker/jobs/'+action,json=request,worker_id=wid)
   except httpx.HTTPStatusError as e:
    # 워커가 거부한 실제 사유를 보여 줍니다(일반 '서버 연결 실패' 문구 대신).
    try:detail=str(e.response.json().get('detail',''))
    except ValueError:detail=e.response.text
    raise HTTPException(409,f"{task['task_id']} 단계 재시도를 GPU PC가 거부했습니다: "+(detail.strip().splitlines()[-1][-300:] if detail.strip() else str(e.response.status_code))) from e
  local_api('POST',f'/api/v2/dags/{data.dag_id}/clearTaskInstances',json={**payload,'dry_run':False})
  access.audit(req,'retry '+data.run_id+' '+start)
  return {'ok':True,'stage':start,'requested_stage':data.stage}


# ---- 단계 초기화 · 다시 실행: 완료(또는 실패)한 실행의 한 단계부터 결과를 보관하고 다시 실행합니다 ----
# 원본 단계 스크립트는 기존 결과를 이어서 쓰므로 Worker(stage_reset.py)가 그 단계부터의 결과를 99_history/reset으로 옮기고
# 작업 상태를 되돌린 뒤, 이 서버가 Airflow 단계를 다시 실행합니다. 검수 확인 단계는 앞 결과 단계의 초기화로 함께 다시 열립니다.
RESET_START={'prepare_raw':'prepare_raw','sam_settings_ready':'sam3','sam3':'sam3','preflight':'preflight','track':'preflight',
             'prepare_reconstruction':'prepare_reconstruction','reconstruct':'prepare_reconstruction','hands':'hands','validate':'validate','publish':'publish'}
RESET_STARTS=('prepare_raw','sam3','preflight','prepare_reconstruction','hands','validate','publish')
RESETS={}  # run_id → {'state':'running'|'success'|'failed','stage','message','at'} (최근 초기화 진행 상황 · 작업 현황 표시용)

def resettable_stages(tasks):
 """완료된 단계 목록에서 초기화를 시작할 수 있는 단계: 그 단계가 끝났거나 실패했고, 앞 단계가 모두 완료된 경우."""
 by={t['task']:t.get('state') for t in tasks}
 out=[]
 for start in RESET_STARTS:
  if by.get(start) not in ('success','failed'):continue
  if all(by[t]=='success' for t in by if JOB_STAGES.index(t)<JOB_STAGES.index(start)):out.append(start)
 return out

def reset_busy(run_id):
 if RESETS.get(run_id,{}).get('state')=='running':raise HTTPException(409,'이 실행은 단계 초기화 중입니다. 끝난 뒤 다시 시도하세요.')

class ResetJob(BaseModel):
 dag_id:str
 run_id:str=Field(min_length=1,max_length=250)
 stage:str
 until_3d:bool=True  # 전체 파이프라인: 3D 복원까지만 다시 하고 MANO 대기로 둡니다(MANO는 일괄 실행에서).

@app.post('/api/jobs/reset')
def reset_job(data:ResetJob,req:Request):
 guard(req);update_block()
 return start_reset(data,req)

def start_reset(data,req=None,who=None):
 """단계 초기화 본체. req가 없으면 시스템 요청(업데이트 뒤 3D 복원 다시 등): 소유자 확인·감사 기록 대신 who로 남깁니다."""
 start=RESET_START.get(data.stage)
 wid=dag_worker(data.dag_id)
 if not start or data.dag_id not in [d for w,m,d in active_dags()]:raise HTTPException(400,'초기화할 단계를 확인하세요.')
 if data.run_id in redo_superseded(fresh=True):raise HTTPException(409,'다시 검수로 대체된 실행입니다. 이 RAW는 공용 대기열에서 새로 시작하세요.')
 if data.run_id in mano_purged(fresh=True):raise HTTPException(409,'대기 목록에서 제거해 작업 데이터를 삭제한 실행입니다. 다시 하려면 RAW 제외를 풀고 처음부터 실행하세요.')
 with lock:
  reset_busy(data.run_id)
  base=f'/api/v2/dags/{data.dag_id}/dagRuns/'+quote(data.run_id,safe='')
  run=local_api('GET',base);conf=run.get('conf',{});ep=conf.get('episode_id','')
  if req is not None:require_owner(req,conf)
  if run['state'] not in ('success','failed'):raise HTTPException(409,'완료되었거나 실패한 실행만 초기화할 수 있습니다. 진행 중이면 먼저 강제 종료하세요.')
  if active_batch_sources(run_id=data.run_id):raise HTTPException(409,'MANO 일괄 실행에 들어 있는 실행입니다. 일괄 실행이 끝나거나 제거한 뒤 초기화하세요.')
  tasks=[{'task':t['task_id'],'state':t['state']} for t in local_api('GET',base+'/taskInstances')['task_instances']]
  airflow_ids={t['task'] for t in tasks}
  mode=next((m for w,m,d in active_dags() if d==data.dag_id),None)
  was_deferred=data.run_id in deferred_runs()
  until_3d=data.until_3d and mode=='pipeline' and wid==DEFAULT_WORKER
  if start in MANO_STAGES and (start not in airflow_ids or was_deferred):
   # 낮 실행·'3D까지만' 초기화한 실행: MANO 단계는 Worker 작업 상태로 확인합니다.
   tasks=[t for t in tasks if t['task'] not in MANO_STAGES]
   for stage in MANO_STAGES:
    tasks.append({'task':stage,'state':{'success':'success','failed':'failed','interrupted':'failed'}.get(call('POST','/worker/jobs/status',json=request_for(stage,data.run_id,conf),worker_id=wid,timeout=15).get('state'))})
  if start not in resettable_stages(tasks):raise HTTPException(409,'이 단계는 아직 끝나지 않았거나 앞 단계가 완료되지 않아 초기화할 수 없습니다. 새로고침하세요.')
  rerun=[t for t in airflow_ids if JOB_STAGES.index(t)>=JOB_STAGES.index(start)]
  # 3D까지만: Airflow의 MANO 단계는 다시 실행하지 않고 skipped로 둡니다 → 실행이 3D 복원 뒤 성공으로 끝나 MANO 대기가 됩니다.
  skip=[t for t in MANO_STAGES if t in airflow_ids] if until_3d else []
  rerun=[t for t in rerun if t not in skip]
  defer=True if until_3d else (False if was_deferred else None)
  if rerun:
   # 다시 실행하면 이 실행이 동시 실행 자리를 차지합니다(MANO 일괄 실행·검수 대기는 세지 않음).
   running=[(w,d,r) for w,d,r in active_runs() if w==wid and run_holds_slot(d,r,ignore_sam=after_sam(start))]
   if any((r.get('conf') or {}).get('episode_id')==ep for w,d,r in active_runs()):raise HTTPException(409,'같은 에피소드가 실행 중입니다.')
   if len(running)>=MAX_PARALLEL_RUNS:raise HTTPException(409,f'이 PC에서 이미 {MAX_PARALLEL_RUNS}개 작업이 실행 중입니다. 하나가 끝난 뒤 초기화하세요.')
  payload={'episode':ep,'run_id':data.run_id,'start':start}
  st=worker_action('reset',payload,wid)
  if st.get('state')=='failed':raise HTTPException(409,'초기화 실패: '+str(st.get('error','')))
  RESETS[data.run_id]={'state':'running','stage':start,'message':'결과 보관 중','at':time.time()}
  if req is not None:access.audit(req,'reset '+data.run_id+' '+start)
 spawn_reset(data.dag_id,wid,data.run_id,payload,sorted(rerun,key=JOB_STAGES.index),access.user(req)['name'] if req is not None else who,skip,defer)
 return {'ok':True,'stage':start,'requested_stage':data.stage,'airflow':bool(rerun),'until_3d':until_3d}

def spawn_reset(*args):
 threading.Thread(target=_finish_reset,args=args,name='kaist-reset',daemon=True).start()

def skip_tasks(dag_id,run_id,tasks,note):
 """Airflow 단계를 skipped로 바꿉니다. 뒤 단계부터 바꿔야 Airflow가 '뒤의 실패 단계 다시 시작'(set_task_instance_state)을 하지 않습니다."""
 base=f'/api/v2/dags/{dag_id}/dagRuns/'+quote(run_id,safe='')
 current={t['task_id']:t['state'] for t in run_tasks(dag_id,run_id)}
 for t in sorted(tasks,key=JOB_STAGES.index,reverse=True):
  if current.get(t)=='skipped':continue
  local_api('PATCH',base+'/taskInstances/'+quote(t,safe=''),json={'new_state':'skipped','note':note})

def _finish_reset(dag_id,wid,run_id,payload,rerun,who,skip=(),defer=None):
 """Worker 초기화(NAS 되돌리기·결과 보관·작업 되돌리기)가 끝나면 Airflow 단계를 다시 실행합니다."""
 entry=RESETS[run_id]
 try:
  deadline=time.monotonic()+6*3600
  while True:
   st=worker_action('reset-status',payload,wid)
   if st.get('state')!='running':break
   if time.monotonic()>deadline:raise RuntimeError('초기화가 6시간 안에 끝나지 않았습니다.')
   time.sleep(3)
  if st.get('state')!='success':raise RuntimeError(st.get('error') or '초기화 실패')
  with lock:
   base=f'/api/v2/dags/{dag_id}/dagRuns/'+quote(run_id,safe='')
   if (rerun or skip) and local_api('GET',base)['state'] not in ('success','failed'):raise RuntimeError('초기화 중 실행 상태가 바뀌어 다시 실행하지 않았습니다. 새로고침 후 확인하세요.')
   if skip:skip_tasks(dag_id,run_id,skip,'UI reset (3D까지만 · MANO 대기) by '+who)
   if defer is not None:set_deferred(dag_id,run_id,defer)
   # MANO 단계만 초기화(다시 실행할 Airflow 단계 없음): 실패로 끝났던 실행도 3D 복원까지는 끝났으므로 성공 → MANO 대기
   if skip and not rerun and local_api('GET',base)['state']=='failed':
    local_api('PATCH',base,json={'state':'success','note':'UI reset → MANO 대기 by '+who})
   if rerun:
    body={'dag_run_id':run_id,'task_ids':rerun,'only_failed':False,'reset_dag_runs':True,'include_upstream':False,
          'include_downstream':False,'prevent_running_task':True,'note':'UI reset by '+who}
    local_api('POST',f'/api/v2/dags/{dag_id}/clearTaskInstances',json={**body,'dry_run':True})
    local_api('POST',f'/api/v2/dags/{dag_id}/clearTaskInstances',json={**body,'dry_run':False})
  MANO_DONE.discard(run_id);finished_tasks.cache_clear()
  msg='다시 실행 시작'+(' · 3D 복원까지 하고 MANO 대기로 둡니다' if skip else '') if rerun else 'MANO 대기로 되돌림'
  entry.update(state='success',message=msg,archive=st.get('archive'),at=time.time())
 except Exception as e:
  entry.update(state='failed',message=str(getattr(e,'detail',None) or e)[-400:],at=time.time())


# ---- 목록 항목 관리: NAS에 올리기 · 강제 종료 · 목록에서 삭제(숨김) ----
ACTIVE_TI=('running','queued','scheduled','up_for_reschedule','up_for_retry','deferred','restarting')

def local_runner(wid):
 """Worker가 아직 새 동작(stop/sync)을 모르는 경우(재시작 전), 같은 PC의 runner.py를 직접 실행합니다."""
 if wid!=DEFAULT_WORKER:return None
 tf=worker(wid).get('token_file')
 path=Path(tf).with_name('runner.py') if tf else None
 return path if path and path.is_file() else None

def worker_action(action,payload,wid):
 try:return call('POST','/worker/jobs/'+action,json=payload,worker_id=wid,timeout=60)
 except httpx.HTTPStatusError as e:
  if e.response.status_code!=404:
   try:detail=e.response.json().get('detail','')
   except ValueError:detail=e.response.text
   raise HTTPException(409,'GPU PC 처리 실패: '+str(detail).strip().splitlines()[-1][-300:] if str(detail).strip() else 'GPU PC 처리 실패') from e
  runner=local_runner(wid)
  if not runner:raise HTTPException(503,'GPU PC Worker를 업데이트(재시작)한 뒤 사용할 수 있습니다.') from e
 r=subprocess.run(['/usr/bin/python3',str(runner),action],input=json.dumps(payload).encode(),capture_output=True,timeout=60)
 if r.returncode:raise HTTPException(409,'GPU PC 처리 실패: '+(r.stderr.decode(errors='replace').strip().splitlines() or [''])[-1][-300:])
 return json.loads(r.stdout)

# ---- ⟲ 처음부터 다시 (RAW로 되돌리기): 실패한 실행의 작업 데이터를 지우고 RAW를 처음 상태로 돌립니다 ----
# 같은 설정으로는 계속 실패하는 실행(예: 2026-12-03 SAM 물체 포인트 문제)을 작업자가 UI에서 처음부터 다시 하게 합니다.
#  1) Worker purge: 이 PC 작업 폴더와 NAS 작업 사본의 이 에피소드만 지웁니다(RAW 원본·NAS 최종 결과는 유지, '⊘ 제거'와 같은 본체).
#  2) 삭제가 끝나면 다시 검수 표시(NAS control/redo): 이 RAW의 예전 실행은 모든 PC에서 '대체됨'이 됩니다.
#  3) 담당은 풀리지만, 시작 전 배정으로 원래 담당 작업자에게 다시 줍니다(포인트를 고쳐 다시 할 사람).
# '⊘ 제거'와 달리 RAW를 제외하지 않습니다. 삭제가 실패하면 RAW로 되돌리지 않습니다(남은 데이터로 다시 시작하지 않게).
RAW_REDOS={}  # run_id → {'state':'running'|'success'|'failed','message','at','calfix'} (작업 상세 표시용)
RAW_REDO_POLL=2.0
RAW_REDO_TIMEOUT=1800

def raw_redo_allowed(state,mode,owner,user,superseded,progress):
 """작업 현황에 '⟲ 처음부터 다시' 버튼을 낼지: 실패(강제 종료 포함)한 실행, 담당 작업자 또는 관리자, 아직 되돌리지 않은 것."""
 if mode=='test' or state!='failed' or superseded:return False
 if progress and progress.get('state') in ('running','success'):return False
 return user['role']=='admin' or owner==user['name']

def calfix_pending(raw):
 """보정값 교체본(NAS control/calfix_*/fixes/<RAW>)이 있는 RAW: 다시 실행하면 마스크 승인 뒤 교체본을 다시 적용해야 합니다."""
 try:return any((d/'fixes'/raw).is_dir() for d in fleet.CONTROL.glob('calfix_*'))
 except OSError:return False

class RawRedo(BaseModel):
 dag_id:str
 run_id:str=Field(min_length=1,max_length=250)

def raw_redo_finish(run_id,ep,raw,owner,wid,who):
 """Worker 삭제가 끝나기를 기다렸다가 RAW를 되돌립니다(백그라운드)."""
 rec=RAW_REDOS[run_id]
 try:
  deadline=time.monotonic()+RAW_REDO_TIMEOUT
  while True:
   st=worker_action('purge-status',{'episode':ep},wid)
   if st.get('state')=='success':break
   if st.get('state')!='running':raise RuntimeError('작업 데이터 삭제 실패: '+str(st.get('error') or st.get('state')))
   if time.monotonic()>deadline:raise RuntimeError('작업 데이터 삭제가 30분 안에 끝나지 않았습니다.')
   time.sleep(RAW_REDO_POLL)
  fleet.raw_redo_mark(raw,who,'⟲ 처음부터 다시 (작업 현황 '+run_id+')')
  fleet_redo_apply()
  if owner:
   with access._assign_lock:
    with access.db() as c:c.execute('INSERT OR REPLACE INTO raw_assignments VALUES(?,?,?,?)',(raw,owner,wid,time.time()))
   try:fleet.raw_claim(raw)
   except Exception:pass
  forget('nas:claims','nas:taken','nas:started')
  rec.update(state='success',message=f'작업 데이터 {(st.get("bytes") or 0)/1e9:.2f} GB 삭제 · RAW 목록으로 되돌림'+(f' · {owner}에게 다시 배정' if owner else ''),at=time.time())
 except Exception as e:
  rec.update(state='failed',message=str(getattr(e,'detail',e))[-300:],at=time.time())
  print('처음부터 다시 실패:',run_id,rec['message'],flush=True)

@app.post('/api/jobs/raw-redo')
def raw_redo(data:RawRedo,req:Request):
 guard(req)
 if not fleet.available():raise HTTPException(503,'NAS가 연결되어 있어야 RAW로 되돌릴 수 있습니다(모든 PC에 반영).')
 user=access.user(req)
 with lock:
  entry=next(((w,m) for w,m,d in active_dags() if d==data.dag_id),None)
  if not entry:raise HTTPException(400,'실행 종류를 확인하세요.')
  wid,mode=entry
  if data.run_id in redo_superseded(fresh=True):raise HTTPException(409,'이미 RAW로 되돌린 실행입니다. 목록을 새로고침하세요.')
  if RAW_REDOS.get(data.run_id,{}).get('state')=='running':raise HTTPException(409,'이 실행은 RAW로 되돌리는 중입니다.')
  try:run=local_api('GET',f'/api/v2/dags/{data.dag_id}/dagRuns/'+quote(data.run_id,safe=''))
  except (httpx.HTTPStatusError,StopIteration):raise HTTPException(404,'실행을 찾지 못했습니다. 목록을 새로고침하세요.')
  conf=run.get('conf') or {};ep=conf.get('episode_id','');raw=conf.get('raw_episode_id') or ep
  owner=owner_of(conf)
  if user['role']!='admin' and owner!=user['name']:raise HTTPException(403,'본인 담당 실행만 RAW로 되돌릴 수 있습니다.')
  if run['state']!='failed':raise HTTPException(409,'실패했거나 강제 종료된 실행만 RAW로 되돌릴 수 있습니다.')
  reset_busy(data.run_id)
  if active_runs(ep) or active_batch_sources(episode=ep):raise HTTPException(409,'이 에피소드의 대기·실행 중인 작업이 있습니다. 먼저 강제 종료하세요.')
  rq=run_queue_view()
  if data.run_id in rq['retries'] or raw in rq['launches']:raise HTTPException(409,'실행 대기열에 들어 있습니다. 대기열에서 뺀 뒤 다시 시도하세요.')
  # 이 RAW의 더 최근 실행이 있으면 거절합니다: 다시 검수 표시는 표시 전에 시작한 실행을 모두 대체하기 때문입니다.
  mine=run_started_at(run);gone=redo_superseded()
  for _w,_m,dag in active_dags():
   for r in airflow_runs(dag):
    c=r.get('conf') or {}
    if r['dag_run_id']!=data.run_id and r['dag_run_id'] not in gone and (c.get('raw_episode_id') or c.get('episode_id'))==raw and run_started_at(r)>=mine:
     raise HTTPException(409,'이 RAW의 더 최근 실행('+r['dag_run_id']+')이 있습니다. 그 실행에서 진행하세요.')
  # Worker가 실행 중인 단계·업로드·초기화를 다시 확인한 뒤 삭제를 시작합니다. 거절되면 아무것도 바꾸지 않습니다.
  worker_action('purge',{'episode':ep},wid)
  who=user['name']
  RAW_REDOS[data.run_id]={'state':'running','message':'작업 데이터 삭제 중','at':time.time(),'calfix':calfix_pending(raw)}
  access.audit(req,'raw-redo '+ep+' '+data.run_id)
 threading.Thread(target=raw_redo_finish,args=(data.run_id,ep,raw,owner,wid,who),daemon=True).start()
 return {'ok':True,'episode':ep,'raw':raw,'assigned_to':owner,'calfix':RAW_REDOS[data.run_id]['calfix']}

def owner_of(conf):
 # 담당자 DB(이전된 담당자 포함)를 Airflow 실행 기록보다 먼저 봅니다.
 return access.owners().get(conf.get('episode_id','')) or conf.get('operator_id')

def require_owner(req,conf):
 user=access.user(req)
 if user['role']!='admin' and owner_of(conf)!=user['name']:raise HTTPException(403,'본인이 실행한 작업만 관리할 수 있습니다.')

def active_runs(episode=None,dag_id=None,run_id=None):
 """대기·실행 중인 파이프라인 실행 (worker_id, dag, run). 동시 실행 수를 차지하는 실행들입니다."""
 found=[]
 for wid,_,dag in active_dags():
  if dag_id and dag!=dag_id:continue
  for r in local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'limit':100,'order_by':'-logical_date','state':['queued','running']})['dag_runs']:
   if r['state'] not in ('queued','running'):continue
   if run_id and r['dag_run_id']!=run_id:continue
   if episode and (r.get('conf') or {}).get('episode_id')!=episode:continue
   found.append((wid,dag,r))
 return found

def active_batch_sources(episode=None,run_id=None):
 out=[]
 for b in airflow_runs(BATCH_DAG,state=['queued','running']):
  if b['state'] not in ('queued','running'):continue
  for src in b['conf'].get('sources',[]):
   if (episode and src['conf'].get('episode_id')!=episode) or (run_id and src['run_id']!=run_id):continue
   out.append((b,src))
 return out

def fail_airflow_run(dag,run_id,note):
 """대기·실행 중인 단계를 failed로 바꾼 뒤 실행 전체를 failed로 끝냅니다(동시 실행 자리 반환).
 단계를 먼저 failed로 두므로 나중에 '실패 단계 다시 실행'으로 이어서 실행할 수 있습니다."""
 base=f'/api/v2/dags/{dag}/dagRuns/'+quote(run_id,safe='')
 failed=[]
 for t in run_tasks(dag,run_id):
  if t['state'] in ACTIVE_TI:
   try:local_api('PATCH',base+'/taskInstances/'+quote(t['task_id'],safe=''),json={'new_state':'failed','note':note});failed.append(t['task_id'])
   except httpx.HTTPError as e:print('task fail patch:',dag,run_id,t['task_id'],e,flush=True)
 if local_api('GET',base)['state'] in ('queued','running'):
  local_api('PATCH',base,json={'state':'failed','note':note})
 return failed

class StopRequest(BaseModel):
 episode:str=Field(pattern=r'^ep_[A-Za-z0-9_]+$')
 dag_id:str=Field(default='',max_length=250)
 run_id:str=Field(default='',max_length=250)

@app.post('/api/episodes/stop')
def stop_episode(data:StopRequest,req:Request):
 guard(req);access.require(req,data.episode)
 who=access.user(req)['name'];note='UI 강제 종료: '+who
 with lock:
  targets=active_runs(data.episode,data.dag_id or None,data.run_id or None)
  batch=active_batch_sources(data.episode,data.run_id or None)
  if data.run_id and not targets and not batch:
   raise HTTPException(409,'이 실행은 이미 끝났거나 대기·실행 중이 아닙니다.')
  if not targets and not batch:raise HTTPException(409,'이 에피소드에 대기·실행 중인 작업이 없습니다.')
  for _,_,r in targets:require_owner(req,r.get('conf') or {})
  for _,src in batch:require_owner(req,src['conf'])
  runs=[];stages=[]
  for wid,dag,r in targets:
   fail_airflow_run(dag,r['dag_run_id'],note)
   res=worker_action('stop',{'episode':data.episode,'run_id':r['dag_run_id']},wid)
   runs.append(r['dag_run_id']);stages+=res.get('stopped',[])
  # 3D 복원 일괄 실행 안의 이 에피소드: 진행 중인 단계(3D 복원 준비·3D 복원·MANO)를 끝내고, 일괄 실행은 다음 에피소드로 넘어갑니다.
  for b,src in batch:
   res=worker_action('stop',{'episode':data.episode,'run_id':src['run_id'],'stages':list(MANO_ALL_STAGES)},DEFAULT_WORKER)
   stages+=res.get('stopped',[])
   # 아직 시작 전인 MANO 단계도 건너뛰게 '강제 종료' 기록을 남깁니다(일괄 실행이 다음 에피소드로 진행).
   if not res.get('stopped'):
    skip=request_for('hands',src['run_id'],src['conf'])
    if call('POST','/worker/jobs/status',json=skip)['state']=='not_started':
     worker_action('skip',skip,DEFAULT_WORKER)
   runs.append(b['dag_run_id']+' (MANO 일괄)')
  access.audit(req,'force-stop '+data.episode+' '+','.join(runs))
  for wid in {t[0] for t in targets}:invalidate_review_queue(wid)
  return {'ok':True,'runs':runs,'stages':stages}

class EpisodeRef(BaseModel):
 episode:str=Field(pattern=r'^ep_[A-Za-z0-9_]+$')

@app.post('/api/episodes/upload')
def upload_episode(data:EpisodeRef,req:Request):
 guard(req);access.require(req,data.episode)
 st=worker_action('sync',{'episode':data.episode},access.execution_worker(data.episode))
 access.audit(req,'nas-upload '+data.episode)
 return st

@app.get('/api/episodes/upload-status')
def upload_status(req:Request,episode:str):
 guard(req)
 if not re.fullmatch(r'ep_[A-Za-z0-9_]+',episode):raise HTTPException(400,'에피소드 이름을 확인하세요.')
 access.require(req,episode)
 return worker_action('sync-status',{'episode':episode},access.execution_worker(episode))

# ---- NAS 업로드 현황(작업 현황 화면 'NAS 업로드' · 사이드바): 이 PC Worker의 업로드 기록 jobs/_nas_sync/<ep>/{status.json,sync.log} ----
# 업로드는 한 번에 하나씩이라(runner.sync_run의 upload.lock) 기록이 running이어도 대부분은 순서 대기입니다 → 로그로 구분합니다.
# 진행률 = NAS work/<pc>에 올라간 크기 / 로컬 작업 폴더 크기(파일 크기 합). 속도는 최근 2분의 증가량.
UPLOAD_DONE_HOURS=24      # 끝난 업로드를 목록에 남겨 두는 시간
UPLOAD_FAILED_DAYS=3
UPLOAD_NAS_SCAN=20        # 올리는 중인 에피소드의 NAS 크기를 다시 재는 간격(초)
UPLOAD_LOCAL_SCAN=600     # 로컬 작업 폴더 크기를 다시 재는 간격(초)
_upload_lock=threading.Lock()
_upload_local={}          # episode → (잰 시각, 바이트)
_upload_nas={}            # episode → [(시각, 바이트), …] 최근 표본

def _tree_bytes(path):
 total=0;stack=[str(path)]
 while stack:
  try:
   with os.scandir(stack.pop()) as it:
    for e in it:
     try:
      if e.is_symlink():continue
      if e.is_dir(follow_symlinks=False):stack.append(e.path)
      else:total+=e.stat(follow_symlinks=False).st_size
     except OSError:continue
  except OSError:continue
 return total

def _episode_bytes(root,ep):
 """작업 폴더 root 아래 이 에피소드의 폴더들(<단계>/<ep>, <단계>/<상태>/<ep>) 크기 합. sync_work가 올리는 범위와 같습니다."""
 root=Path(root);total=0
 for pattern in ('*/'+ep,'*/*/'+ep):
  try:dirs=[d for d in root.glob(pattern) if d.is_dir() and not d.is_symlink()]
  except OSError:dirs=[]
  total+=sum(_tree_bytes(d) for d in dirs)
 return total

# 폴더 크기는 파일이 많으면(특히 NAS) 몇 분씩 걸립니다. 요청 안에서 재면 그동안 /api/uploads가 모두 멈추므로(최대 312초)
# 뒤에서 재고, 화면에는 마지막으로 잰 값을 보여 줍니다. NAS와 로컬은 서로 기다리지 않게 따로 잽니다.
_upload_scan={'local':ThreadPoolExecutor(1,'kaist-upload-local'),'nas':ThreadPoolExecutor(1,'kaist-upload-nas')}
_upload_scanning=set()    # 재는 중이거나 순서를 기다리는 (종류, episode). _upload_lock 안에서만 바꿉니다

def _upload_measure(kind,ep,root,store):
 """root 아래 ep의 크기를 뒤에서 재서 store(잰 시각, 바이트)에 넘깁니다. 이미 재는 중이면 그대로 둡니다. _upload_lock 안에서 부릅니다."""
 key=(kind,ep)
 if key in _upload_scanning:return
 def scan():
  size=None
  try:size=_episode_bytes(root,ep)
  except Exception as e:print('업로드 크기 확인 실패:',ep,e,flush=True)
  finally:
   with _upload_lock:
    _upload_scanning.discard(key)
    if size is not None:store(time.monotonic(),size)
 _upload_scanning.add(key);_upload_scan[kind].submit(scan)

def _upload_local_bytes(ep):
 """로컬 작업 폴더 크기. 아직 재지 못했으면 None."""
 hit=_upload_local.get(ep)
 if WORK_DIR and (not hit or time.monotonic()-hit[0]>=UPLOAD_LOCAL_SCAN):
  _upload_measure('local',ep,WORK_DIR,lambda at,size:_upload_local.__setitem__(ep,(at,size)))
 return hit[1] if hit else None

def _upload_nas_progress(ep):
 """(NAS에 올라간 바이트, 초당 바이트). 아직 재지 못했으면 None. 다 잰 뒤 UPLOAD_NAS_SCAN초가 지나야 다시 잽니다."""
 samples=_upload_nas.setdefault(ep,[])
 def store(at,size):
  samples.append((at,size))
  while len(samples)>2 and at-samples[1][0]>=120:samples.pop(0)
 if not samples or time.monotonic()-samples[-1][0]>=UPLOAD_NAS_SCAN:
  _upload_measure('nas',ep,Path(os.environ.get('NAS_MOUNT','/mnt/kaist-data'))/'work'/fleet.PC_ID,store)
 if not samples:return None,None
 (t0,b0),(t1,b1)=samples[0],samples[-1]
 return b1,((b1-b0)/(t1-t0) if t1-t0>=UPLOAD_NAS_SCAN*0.9 and b1>=b0 else None)

def _upload_log_state(d):
 """sync.log의 마지막 시도 기록 → (올리는 중인지, 차례가 온 시각 문구, 속도 제한 문구)."""
 try:
  with (d/'sync.log').open('rb') as f:
   f.seek(max(0,(d/'sync.log').stat().st_size-6000));text=f.read().decode('utf-8','replace')
 except OSError:return False,None,None
 last=text.rsplit('NAS 업로드 시작:',1)[-1]
 waiting='기다립니다' in last and '업로드 차례:' not in last
 turn=next((l.rsplit(' ',2)[-2]+' '+l.rsplit(' ',2)[-1] for l in reversed(last.splitlines()) if l.startswith('업로드 차례:')),None)
 limit=next((l.split(' (설정',1)[0].replace('업로드 ','',1) for l in reversed(last.splitlines()) if l.startswith('업로드 속도 제한') or l.startswith('업로드 시간대')),None)
 if limit and '→' in limit:limit=limit.rsplit('→',1)[-1].strip()
 return not waiting,turn,limit

@app.get('/api/uploads')
def uploads(req:Request):
 guard(req);user=access.user(req)
 root=worker_jobs_dir()
 sync=root/'_nas_sync' if root else None
 if not sync or not sync.is_dir():return {'available':False,'items':[],'summary':{}}
 owners=access.owners();now=time.time();items=[]
 native=not os.environ.get('KAIST_WORKER_JOBS_DIR')   # 컨테이너에서는 Worker 프로세스가 보이지 않아 생존 확인을 하지 않습니다
 with _upload_lock:
  try:dirs=sorted(d for d in sync.iterdir() if d.is_dir())
  except OSError:dirs=[]
  for d in dirs:
   try:
    mtime=(d/'status.json').stat().st_mtime
    if now-mtime>UPLOAD_FAILED_DAYS*86400:continue
    st=json.loads((d/'status.json').read_text())
   except (OSError,ValueError):continue
   ep=st.get('episode') or d.name
   if user['role']!='admin' and owners.get(ep)!=user['name']:continue
   item={'episode':ep,'operator':owners.get(ep) or '—','started':st.get('started'),'auto':bool(st.get('auto')),'tries':st.get('tries',1)}
   if st.get('state')=='running':
    alive=True
    if native and now-(st.get('started') or 0)>20:
     try:alive=b'sync-run' in (Path('/proc')/str(st.get('pid'))/'cmdline').read_bytes()
     except OSError:alive=False
    if not alive:
     item.update(state='failed',error='업로드 프로세스가 중단되었습니다. 다시 올려 주세요.',finished=mtime)
    else:
     active,turn,limit=_upload_log_state(d)
     item.update(state='uploading' if active else 'waiting',total=_upload_local_bytes(ep))
     if active:
      done,speed=_upload_nas_progress(ep)
      item.update(done=min(done,item['total']) if item['total'] and done is not None else done,speed=speed,turn=turn,limit=limit)
   elif st.get('state')=='success':
    if now-(st.get('finished') or mtime)>UPLOAD_DONE_HOURS*3600:continue
    item.update(state='success',finished=st.get('finished'),total=st.get('bytes'),local_deleted=bool(st.get('local_deleted')))
   else:
    item.update(state='failed',finished=st.get('finished'),error=str(st.get('error') or '')[-300:])
   items.append(item)
  live={i['episode'] for i in items if i['state']=='uploading'}
  for ep in [e for e in _upload_nas if e not in live]:_upload_nas.pop(ep,None)
 order={'uploading':0,'waiting':1,'failed':2,'success':3}
 items.sort(key=lambda i:(order[i['state']],-(i.get('finished') or 0) if i['state'] in ('success','failed') else 0,i['episode']))
 active=[i for i in items if i['state']=='uploading'];waiting=[i for i in items if i['state']=='waiting']
 remaining=sum(max(0,(i.get('total') or 0)-(i.get('done') or 0)) for i in active)+sum(i.get('total') or 0 for i in waiting)
 speed=next((i['speed'] for i in active if i.get('speed')),None)
 t=time.localtime(now);midnight=time.mktime((t.tm_year,t.tm_mon,t.tm_mday,0,0,0,0,0,-1))
 for i in active:
  if i.get('speed') and i.get('total') and i.get('done') is not None:i['eta']=max(0,i['total']-i['done'])/i['speed']
 return {'available':True,'items':items,'summary':{'uploading':len(active),'waiting':len(waiting),
  'failed':sum(i['state']=='failed' for i in items),'done_today':sum(i['state']=='success' and (i.get('finished') or 0)>=midnight for i in items),
  'remaining':remaining,'speed':speed,'eta':remaining/speed if speed and remaining else None}}

HIDE_SCOPES=('jobs','outputs','review')
class HideRequest(BaseModel):
 scope:str
 key:str=Field(min_length=1,max_length=600)
 episode:str=Field(pattern=r'^ep_[A-Za-z0-9_]+$')
 hidden:bool=True

@app.get('/api/hidden')
def hidden_list(req:Request,scope:str):
 guard(req)
 if scope not in HIDE_SCOPES:raise HTTPException(400,'목록 종류를 확인하세요.')
 with access.db() as c:rows=c.execute('SELECT key,episode FROM ui_hidden WHERE scope=?',(scope,)).fetchall()
 return {'keys':[r['key'] for r in rows if access.allowed(req,r['episode'])]}

@app.post('/api/hidden')
def hidden_set(data:HideRequest,req:Request):
 guard(req)
 if data.scope not in HIDE_SCOPES:raise HTTPException(400,'목록 종류를 확인하세요.')
 access.require(req,data.episode)
 if data.hidden:
  if data.scope=='jobs':
   try:dag,run=json.loads(data.key)
   except (ValueError,TypeError):raise HTTPException(400,'항목을 확인하세요.')
   busy=active_runs(dag_id=dag,run_id=run) or active_batch_sources(run_id=run)
  else:busy=active_runs(data.episode) or active_batch_sources(data.episode)
  if busy:raise HTTPException(409,'대기·실행 중인 작업이 있습니다. 먼저 강제 종료한 뒤 목록에서 삭제하세요.')
 with access.db() as c:
  if data.hidden:c.execute('INSERT OR REPLACE INTO ui_hidden VALUES(?,?,?,?,?)',(data.scope,data.key,data.episode,access.user(req)['name'],time.time()))
  else:c.execute('DELETE FROM ui_hidden WHERE scope=? AND key=?',(data.scope,data.key))
 access.audit(req,('hide ' if data.hidden else 'unhide ')+data.scope+' '+data.key)
 return {'ok':True}

# ---- MANO 일괄 실행 진행 로그 ----
MANO_LABELS=dict(BATCH_LABELS)  # 3D 복원 일괄 실행 단계 표시
MANO_ALL_STAGES=REDO_STAGES+MANO_STAGES  # 강제 종료·대기열 제거 대상(3D 복원 다시 포함)

def mano_source_state(src,redo=False,active=True):
 """일괄 실행 안 한 에피소드의 단계 상태(3D 복원 준비 → 3D 복원 → MANO 피팅 → 결과 검사 → 최종 저장).
 처음 시작 전인 단계에서 멈춰 그 뒤는 묻지 않고, 끝난 에피소드는 다시 묻지 않습니다."""
 if src['run_id'] in MANO_DONE:return {s:{'state':'success'} for s in BATCH_STAGES}
 states={}
 for stage in BATCH_STAGES:
  st=job_status_view(stage,src['run_id'],src['conf'],active=active,timeout=15)
  states[stage]=st
  if st['state']=='not_started':
   for rest in BATCH_STAGES[BATCH_STAGES.index(stage)+1:]:states[rest]={'state':'not_started'}
   break
 if states['publish']['state']=='success':MANO_DONE.add(src['run_id'])
 return states

_mano_state_cache={}
def mano_source_state_view(src,redo,active):
 """표시용. 끝난 일괄 실행의 에피소드 상태는 30~45초 기억합니다(3초마다 에피소드 수만큼 Worker에 다시 묻지 않게)."""
 if active:return mano_source_state(src,redo)
 key=(src['run_id'],redo);hit=_mano_state_cache.get(key);now=time.monotonic()
 if hit and now<hit[0]:return hit[1]
 states=mano_source_state(src,redo,active=False)
 if len(_mano_state_cache)>2000:_mano_state_cache.clear()
 _mano_state_cache[key]=(now+30*(1+(hash(src['run_id'])%50)/100),states)
 return states

def mano_line(n,total,episode,states,waiting=''):
 head=f'[{n}/{total}] {episode}'
 if states['publish']['state']=='success':return head+'  ✔ 전체 완료'
 for stage in states:
  st=states[stage];label=MANO_LABELS[stage]
  if st['state'] in ('failed','interrupted'):return head+'  ✖ '+label+(' · 강제 종료(건너뜀)' if st.get('stopped_by_user') else ' · 실패(건너뜀)')
  if st['state'] in ('running','queued'):
   p=st.get('progress') or {}
   extra=f" · {p.get('label')} {p.get('done')}/{p.get('total')} {p.get('unit','')} ({p.get('percent')}%)" if p.get('total') else (' · '+p['label'] if p.get('label') else '')
   return head+'  ▶ '+label+(' · GPU 대기' if st['state']=='queued' else ' · 진행 중')+extra
  if st['state']=='not_started':
   done=[MANO_LABELS[s] for s in BATCH_STAGES if states[s]['state']=='success']
   return head+('  · '+label+' 대기 ('+', '.join(done)+' 완료)' if done else '  · '+(waiting or '대기'))
 return head

@app.get('/api/pc1/mano/status')
def mano_status(req:Request,run_id:str=''):
 guard(req)
 batches=[]
 for b in airflow_runs(BATCH_DAG):
  sources=[s for s in b['conf'].get('sources',[]) if access.allowed(req,s['conf'].get('episode_id',''))]
  if sources:batches.append((b,sources))
  if len(batches)>=10:break
 out={'batches':[{'run_id':b['dag_run_id'],'state':b['state'],'start':b.get('start_date') or b.get('queued_at'),'end':b.get('end_date'),'count':len(srcs)} for b,srcs in batches],'selected':None}
 pick=next(((b,srcs) for b,srcs in batches if b['dag_run_id']==run_id),batches[0] if batches else None)
 if not pick:return out
 b,sources=pick;lines=[];done_lines=[];fails={};current=None;total=len(b['conf'].get('sources',[]));redo=bool(b['conf'].get('redo_3d'))
 removed={r for _,r in mano_removed(b['dag_run_id'])};queue=[]
 for n,src in enumerate(b['conf'].get('sources',[]),1):
  if src not in sources:continue
  if src['run_id'] in removed:
   lines.append(f'[{n}/{total}] {src["conf"].get("episode_id")}  ⊘ 대기열에서 제거됨 (일괄 실행 대기로 돌아감)');continue
  active=b['state'] in ('queued','running')
  try:states=mano_source_state_view(src,redo,active)
  except (httpx.HTTPError,OSError,ValueError):lines.append(f'[{n}/{total}] {src["conf"].get("episode_id")}  ? GPU PC 연결 확인 필요');continue
  if states['publish']['state']=='success':done_lines.append(len(lines))  # 화면의 '완료 항목 지우기'가 숨길 줄
  text=mano_line(n,total,src['conf'].get('episode_id'),states,'대기' if active else f'대기 · 시작 안 함 (평일 오전 {MANO_CUTOFF_HOUR}시 이후 또는 중단) → 목록에서 다시 선택')
  if text.endswith('실패(건너뜀)'):
   key=next((fail_key(stage,st) for stage,st in states.items() if st['state'] in ('failed','interrupted')),None)
   reason=fail_reason_of({'dag_run_id':src['run_id'],'conf':src['conf']},key)
   if reason:fails[len(lines)]={'run_id':src['run_id'],**fail_summary(reason)}   # 화면에서 이 줄을 누르면 이유가 펼쳐집니다
  lines.append(text)
  if active and states['publish']['state']!='success':queue.append({'n':n,'episode':src['conf'].get('episode_id'),'run_id':src['run_id'],
   'running':any(st['state'] in ('running','queued') for st in states.values())})
  for stage in states:
   s=states[stage]['state']
   if s in ('running','queued') or (current is None and s in ('failed','interrupted')):
    if s in ('running','queued') or current is None:current=(src,stage,n)
 when=lambda v:datetime.fromisoformat(v.replace('Z','+00:00')).astimezone().strftime('%m-%d %H:%M:%S') if v else '—'
 state_label={'queued':'실행 대기','running':'진행 중','success':'완료','failed':'실패·중단'}.get(b['state'],b['state'])
 cut=mano_cutoff(b.get('start_date') or b.get('queued_at'))
 days='월화수목금토일'
 head=[f"3D 복원 일괄 실행 {b['dag_run_id']} · {state_label}",f"시작 {when(b.get('start_date') or b.get('queued_at'))}"+(f" · 종료 {when(b.get('end_date'))}" if b.get('end_date') else ''),
       f"새 에피소드 시작 마감: {cut:%m-%d}({days[cut.weekday()]}) {cut:%H:%M} · 이후에는 진행 중인 에피소드까지만 끝내고 나머지는 대기"]
 head.append('에피소드마다 3D 복원 준비 → 3D 복원 → MANO 피팅 → 결과 검사 → 최종 저장 (이미 끝난 단계는 건너뜀)')
 if redo:head.append('업데이트 전 코드로 만든 3D 결과도 3D 복원부터 다시 함')
 head.append('')
 sel={'run_id':b['dag_run_id'],'state':b['state'],'summary':head+lines,'done_lines':[len(head)+i for i in done_lines],'fails':{len(head)+i:f for i,f in fails.items()},'current':None,'queue':queue,
      'can_stop':b['state'] in ('queued','running') and (access.user(req)['role']=='admin' or len(sources)==total)}
 if current:
  src,stage,n=current
  try:log=stage_log(DEFAULT_WORKER,stage,src['run_id'],src['conf'])
  except (httpx.HTTPError,HTTPException,OSError,ValueError) as e:log={'state':'unavailable','log':['로그를 불러오지 못했습니다: '+str(getattr(e,'detail',e))[:200]],'bars':[],'sub':None}
  sel['current']={'episode':src['conf'].get('episode_id'),'stage':stage,'label':MANO_LABELS[stage],'index':n,**log}
 out['selected']=sel
 return out

class ManoRemove(BaseModel):
 run_id:str=Field(min_length=1,max_length=250)        # MANO 일괄 실행
 source_run_id:str=Field(min_length=1,max_length=250) # 제거할 에피소드의 실행

@app.post('/api/pc1/mano/remove')
def mano_remove(data:ManoRemove,req:Request):
 """일괄 실행 대기열에서 에피소드 하나를 바로 뺍니다. 진행 중인 MANO 단계는 종료하고, 시작 전 단계는 건너뜀으로
 기록해 일괄 실행이 다음 에피소드로 넘어가게 합니다. 이 에피소드는 곧바로 'MANO 대기'로 돌아갑니다(다시 선택·이관 가능)."""
 guard(req)
 with lock:
  b=local_api('GET',f'/api/v2/dags/{BATCH_DAG}/dagRuns/'+quote(data.run_id,safe=''))
  if b['state'] not in ('queued','running'):raise HTTPException(409,'이미 끝난 일괄 실행입니다.')
  src=next((x for x in b['conf'].get('sources',[]) if x['run_id']==data.source_run_id),None)
  if not src:raise HTTPException(404,'이 일괄 실행에 없는 에피소드입니다.')
  ep=src['conf'].get('episode_id','');access.require(req,ep)
  if (data.run_id,data.source_run_id) in mano_removed(data.run_id):return {'ok':True,'episode':ep,'stopped':[],'already':True}
  forget_status_view();states=mano_source_state(src)   # 판단용: 기억해 둔 표시용 상태 대신 Worker에 바로 물음
  if states['publish']['state']=='success':raise HTTPException(409,'이미 MANO까지 끝난 에피소드입니다.')
  # 3D 복원 다시 준비(결과 보관·작업 되돌리기) 중에 빼면, 준비가 끝나며 건너뜀 표시까지 되돌려 일괄 실행이 이어서 진행합니다.
  if b['conf'].get('redo_3d') and worker_action('reset-status',{'episode':ep,'run_id':src['run_id'],'start':REDO_START},DEFAULT_WORKER).get('state')=='running':
   raise HTTPException(409,'3D 복원 다시 준비(이전 결과 보관) 중입니다. 잠시 뒤 다시 제거하세요.')
  res=worker_action('stop',{'episode':ep,'run_id':src['run_id'],'stages':list(MANO_ALL_STAGES)},DEFAULT_WORKER)
  # 아직 시작 전인 다음 MANO 단계는 '사용자 강제 종료'로 기록 → 일괄 실행이 이 에피소드를 건너뜁니다.
  if not res.get('stopped'):
   for stage in MANO_STAGES:
    st=call('POST','/worker/jobs/status',json=request_for(stage,src['run_id'],src['conf']))
    if st['state']=='success':continue
    if st['state']=='not_started':worker_action('skip',request_for(stage,src['run_id'],src['conf']),DEFAULT_WORKER)
    break
  with mano_removed_db() as c:c.execute('INSERT OR REPLACE INTO mano_removed VALUES(?,?,?,?,?)',(data.run_id,data.source_run_id,ep,access.user(req)['name'],time.time()))
  access.audit(req,'mano-remove '+ep+' from '+data.run_id)
  return {'ok':True,'episode':ep,'stopped':res.get('stopped',[])}

class ManoStop(BaseModel):
 run_id:str=Field(min_length=1,max_length=250)

@app.post('/api/pc1/mano/stop')
def mano_stop(data:ManoStop,req:Request):
 guard(req)
 with lock:
  b=local_api('GET',f'/api/v2/dags/{BATCH_DAG}/dagRuns/'+quote(data.run_id,safe=''))
  if b['state'] not in ('queued','running'):raise HTTPException(409,'이미 끝난 일괄 실행입니다.')
  sources=b['conf'].get('sources',[])
  for src in sources:access.require(req,src['conf'].get('episode_id',''))
  fail_airflow_run(BATCH_DAG,data.run_id,'UI 강제 종료: '+access.user(req)['name'])
  stopped=[]
  for src in sources:
   res=worker_action('stop',{'episode':src['conf']['episode_id'],'run_id':src['run_id'],'stages':list(MANO_ALL_STAGES)},DEFAULT_WORKER)
   stopped+=[src['conf']['episode_id']+' '+s for s in res.get('stopped',[])]
  access.audit(req,'force-stop mano '+data.run_id)
  return {'ok':True,'stopped':stopped}


# ================= NAS 관제 · 원격 실행 (관리자) =================
# 각 PC의 UI가 20초마다 자기 상태를 NAS control/status/<pc>.sqlite 에 쓰고, 자기 수신함(control/inbox/<pc>)의
# 원격 명령을 처리합니다. 관리자는 어느 PC의 UI에서든 전체 PC를 보고 명령을 보냅니다(관리자 확인 후 실행).
#  - run_raw     : 대상 PC가 새 RAW를 자기 PC에서 처음부터 실행 (실행자 = 대상 PC 이름 → NAS results/<대상 pc>)
#  - mano_export : 원본 PC가 'MANO 대기' 에피소드를 NAS work/<원본 pc>에 검증 업로드 → 대상 PC에 mano_import 전달
#  - mano_import : 대상 PC가 NAS에서 가져와(adopt) MANO 피팅 · 결과 검사 · 최종 저장(results/<대상 pc>)까지 실행
#  - mano_release: 원본 PC의 이관 표시를 풀어 다시 'MANO 대기'로 (대상 PC에서 실패했을 때)
import fleet
from starlette.requests import Request as _StarletteRequest
FLEET_INTERVAL=20
TRANSFER_STAGES=('adopt','hands','validate','publish')
_fleet_stop=threading.Event()
_fleet_lock=threading.Lock()
_published_cache=[0,[]]

def fleet_db():
 c=access.db()
 if access.schema_pending('fleet'):  # 테이블 확인은 처음 한 번만(mano_transfer_of가 대기 목록의 줄마다 부름)
  c.execute('CREATE TABLE IF NOT EXISTS fleet_tasks (id TEXT PRIMARY KEY,type TEXT,payload TEXT,state TEXT,step TEXT,message TEXT,created REAL,updated REAL)')
  # 다른 PC로 이관한(또는 이관 중인) MANO 대기 실행. 여기에 있으면 이 PC의 MANO 대기·일괄 실행에서 빠집니다.
  c.execute('CREATE TABLE IF NOT EXISTS mano_transfers (run_id TEXT PRIMARY KEY,episode TEXT,target TEXT,state TEXT,task_id TEXT,at REAL)')
  access.schema_done('fleet')
 return c

def mano_transfer_of(run_id):
 with fleet_db() as c:r=c.execute('SELECT target,state FROM mano_transfers WHERE run_id=?',(run_id,)).fetchone()
 return dict(r) if r else None

_mano_progress_base=mano_progress
# 일괄 실행 진행 표시는 에피소드마다 Worker 상태를 단계별로 물어봅니다(에피소드당 최대 5번). 작업 현황은 5초마다 수십 개를 그리므로
# 잠깐 기억해 둡니다: 일괄 실행 중인 에피소드는 MANO_PROGRESS_TTL[0]초, 멈춰 있는 에피소드는 [1]초(만료가 한꺼번에 몰리지 않게 조금씩 다르게).
# 일괄 실행을 새로 시작하면(history 상태가 바뀜) 바로 다시 확인합니다.
MANO_PROGRESS_TTL=(8,45)
_mano_progress_cache={}
def mano_progress(run,history,fresh=False):
 run_id=run['dag_run_id']
 t=mano_transfer_of(run_id)
 if t:return ('다른 PC로 이관 중 → '+t['target'] if t['state']=='exporting' else '이관됨 → '+t['target']+' (MANO는 그 PC에서 실행)'),False
 state=history.get(run_id);now=time.monotonic();hit=_mano_progress_cache.get(run_id)
 if hit and not fresh and hit[0]==state and now<hit[1]:return hit[2]
 if fresh:forget_status_view()   # 판단용(제거·이관): Worker에 바로 물음
 out=_mano_progress_base(run,history)
 if state:
  ttl=MANO_PROGRESS_TTL[0 if state in ('running','queued') else 1]
  _mano_progress_cache[run_id]=(state,now+ttl*(1+(hash(run_id)%50)/100),out)
 return out

def task_update(task_id,**fields):
 fields['updated']=time.time()
 with fleet_db() as c:c.execute('UPDATE fleet_tasks SET '+','.join(k+'=?' for k in fields)+' WHERE id=?',(*fields.values(),task_id))

def internal_request(token_value):
 host=sorted(ALLOWED_HOSTS)[0]
 return _StarletteRequest({'type':'http','method':'POST','path':'/api/run','query_string':b'','scheme':'http','server':('127.0.0.1',0),
  'headers':[(b'host',host.encode()),(b'origin',('http://'+host).encode()),(b'x-platform-csrf',CSRF.encode()),(b'cookie',(access.SESSION_COOKIE+'='+token_value).encode())]})

def fleet_run_raw(task,p):
 ep=p['episode']
 where=fleet.raw_taken_elsewhere().get(ep)
 if where:raise RuntimeError(f'이 RAW는 이미 {where.upper()}에서 작업 중입니다.')
 # 이 PC 이름(PC1~PC6)의 관리자 세션으로 일반 실행과 같은 검사를 거쳐 시작합니다. 결과는 results/<이 pc>.
 tok=access.login(fleet.PC_ID.upper(),'admin')
 try:
  res=launch(Launch(mode='pipeline',worker_id=DEFAULT_WORKER,episode_id=ep,sam_prompt=p['sam_prompt'],confirmed=True,preview_episode=ep),internal_request(tok))
 finally:
  with access.db() as c:c.execute('DELETE FROM ui_sessions WHERE token=?',(tok,))
 if res.get('queued'):
  task_update(task['id'],state='done',message=f"실행 대기열 {res['position']}번째에 넣음(자리가 나면 자동 시작): {ep}");return
 task_update(task['id'],state='done',message=f"실행 시작: {res['episode']} ({res['run_id']}) · 분할 대상 {p['sam_prompt']}")

def fleet_mano_export(task,p):
 try:_fleet_mano_export(task,p)
 except Exception:
  # 업로드 시작·확인이나 대상 PC로 보내기가 실패하면 이 작업은 '실패'로 끝나므로 '이관 중' 표시도 풉니다.
  # 남겨 두면 이 에피소드가 계속 '이관 중'이라 여기서 MANO를 돌릴 수도, 다시 이관할 수도 없습니다(이미 보낸 것은 state='sent'라 그대로).
  with fleet_db() as c:c.execute("DELETE FROM mano_transfers WHERE run_id=? AND task_id=? AND state='exporting'",(p['run_id'],task['id']))
  raise

def _fleet_mano_export(task,p):
 run_id,ep,target=p['run_id'],p['episode'],p['target_pc']
 if not task['step']:
  run=local_api('GET',f'/api/v2/dags/{mano_dag(run_id)}/dagRuns/'+quote(run_id,safe=''))
  if run['conf'].get('episode_id')!=ep or run['state']!='success':raise RuntimeError('복원이 끝난 실행이 아닙니다.')
  label,ready=mano_progress(run,batch_history(),fresh=True)
  if not ready:raise RuntimeError('MANO 대기 상태가 아닙니다: '+label)
  if not recon_done(run):raise RuntimeError('3D 복원 전(3D 복원 대기)이라 이관할 수 없습니다. 이 PC에서 3D 복원 일괄 실행을 하거나, 3D 복원까지 끝난 뒤 이관하세요.')
  with fleet_db() as c:c.execute('INSERT INTO mano_transfers VALUES(?,?,?,?,?,?)',(run_id,ep,target,'exporting',task['id'],time.time()))
  worker_action('sync',{'episode':ep},DEFAULT_WORKER)
  task_update(task['id'],state='running',step='syncing',message='NAS work/'+fleet.PC_ID+' 에 작업 폴더 업로드 중')
  return
 st=worker_action('sync-status',{'episode':ep},DEFAULT_WORKER)
 if st['state']=='running':return
 if st['state']!='success':
  raise RuntimeError('NAS 업로드 실패: '+str(st.get('error') or st['state']))
 run=local_api('GET',f'/api/v2/dags/{mano_dag(run_id)}/dagRuns/'+quote(run_id,safe=''))
 conf=run['conf']
 fleet.send(target,{'type':'mano_import','episode':ep,'source_pc':fleet.PC_ID,'source_run_id':run_id,
  'source_key':hashlib.sha256(run_id.encode()).hexdigest()[:24],'sam_prompt':conf.get('sam_prompt',''),
  'raw_episode':conf.get('raw_episode_id'),'requested_by':p.get('requested_by'),'target_pc':target})
 with fleet_db() as c:c.execute("UPDATE mano_transfers SET state='sent' WHERE run_id=?",(run_id,))
 task_update(task['id'],state='done',step='sent',message=f'NAS 업로드 완료 → {target}에 MANO 실행 요청')

def transfer_request(p,stage):
 req={'stage':stage,'episode':p['episode'],'run_id':'transfer__'+p['source_pc']+'__'+p['source_run_id'],
      'sam_prompt':p.get('sam_prompt',''),'sam_scene':'2d','sam_confirmed':False}
 if stage=='adopt':req.update(transfer_from=p['source_pc'],transfer_key=p['source_key'])
 if stage=='publish':req['result_pc']=fleet.PC_ID
 return req

def fleet_mano_import(task,p):
 labels={'adopt':'NAS에서 가져오기','hands':'MANO 피팅','validate':'결과 검사','publish':'최종 저장'}
 i=int(task['step'] or 0)
 if i==0 and task['state']=='received':
  with access.db() as c:c.execute('INSERT OR IGNORE INTO episode_owners VALUES(?,?)',(p['episode'],fleet.PC_ID.upper()))
 stage=TRANSFER_STAGES[i];req=transfer_request(p,stage)
 st=worker_action('status',req,DEFAULT_WORKER)
 if st['state']=='not_started':
  st=worker_action('start',req,DEFAULT_WORKER)
 if st['state'] in ('queued','running','not_started'):
  task_update(task['id'],state='running',step=str(i),message=f'{labels[stage]} 진행 중 ({i+1}/{len(TRANSFER_STAGES)})');return
 if st['state']=='success':
  if i+1<len(TRANSFER_STAGES):
   task_update(task['id'],state='running',step=str(i+1),message=f'{labels[stage]} 완료');return
  task_update(task['id'],state='done',step=str(i),message=f"전체 완료 · NAS results/{fleet.PC_ID}/{p.get('sam_prompt') or '미지정'}/{p['episode']}");return
 try:log=call('POST','/worker/log',json=req)['log'][-800:]
 except Exception:log=''
 raise RuntimeError(f'{labels[stage]} 실패 ({st["state"]}). '+log.strip().splitlines()[-1][-300:] if log.strip() else f'{labels[stage]} 실패 ({st["state"]})')

def fleet_mano_release(task,p):
 with fleet_db() as c:n=c.execute('DELETE FROM mano_transfers WHERE run_id=?',(p['run_id'],)).rowcount
 task_update(task['id'],state='done',message='이관 표시 해제 · 다시 MANO 대기' if n else '이관 기록이 없습니다.')

def fleet_raw_reset(task,p):
 """이 PC의 시작 전 RAW 배정을 풉니다. episode가 있으면 그 RAW만(PC 간 겹침 정리), 없으면 대기열 전체 초기화
 (배정 + '내 작업에서 제외' 기록). 실행을 시작한 RAW(담당·실행 기록)·결과 파일은 건드리지 않습니다."""
 ep=p.get('episode') or None
 if ep and not fleet.RAW_NAME.fullmatch(ep):raise RuntimeError('RAW 이름이 잘못되었습니다.')
 own=access.owners()
 with access._assign_lock:
  with access.db() as c:
   rows=[r[0] for r in (c.execute('SELECT episode FROM raw_assignments WHERE episode=?',(ep,)) if ep else c.execute('SELECT episode FROM raw_assignments'))]
   unmark=[] if ep else [r[0] for r in c.execute('SELECT DISTINCT episode FROM raw_exclusions')]
   c.execute('DELETE FROM raw_assignments WHERE episode=?',(ep,)) if ep else c.execute('DELETE FROM raw_assignments')
   excl=0 if ep else c.execute('DELETE FROM raw_exclusions').rowcount
   c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),str(p.get('requested_by')),'raw-reset '+(ep or 'all')))
  for e in rows:
   if not own.get(e):fleet.raw_release(e)
  for e in unmark:fleet.raw_unexclude(e)  # 이 PC가 NAS에 남긴 제외 표시도 풉니다.
  # SAM3 연속 모드: 이 PC에 분배된 시작 전 RAW와 실행 전 대기열 항목도 풉니다.
  dist=[e for e in my_distributed() if (not ep or e==ep) and not own.get(e)]
  for e in dist:fleet.raw_undistribute(e,fleet.PC_ID)
  forget('nas:excluded','nas:distributed','nas:taken','nas:claims')
  with cont_db() as c:
   ncont=c.execute("UPDATE sam_queue SET state='cancelled' WHERE state IN ('waiting','failed')"+(' AND raw_episode=?' if ep else ''),(ep,) if ep else ()).rowcount
  # 겹침 정리: 남기는 PC가 따로 있으면 이 PC의 선점도 풉니다(이 PC가 실행한 RAW는 제외).
  if ep and not own.get(ep):fleet.raw_release(ep)
 msg=(f'{ep} 시작 전 배정 해제' if ep else f'대기열 초기화: 시작 전 배정 {len(rows)}개 · 제외 기록 {excl}개 해제')+(' (배정 없음)' if not rows and not dist else '')
 if dist or ncont:msg+=f' · 연속 모드 분배 {len(dist)}개 · 대기열 {ncont}개 해제'
 task_update(task['id'],state='done',message=msg)

def fleet_reconstruct_redo(task,p):
 """이전 updater가 보낸 자동 재복원 요청은 종료합니다. 재복원은 사용자가 직접 선택합니다."""
 task_update(task['id'],state='cancelled',
             message='자동 3D 재복원 중지 · 추가 실행 없음 · 이미 시작한 작업은 계속 진행합니다. 필요하면 작업 목록에서 직접 재실행하세요.')

FLEET_HANDLERS={'reconstruct_redo':fleet_reconstruct_redo,'raw_reset':fleet_raw_reset,'run_raw':fleet_run_raw,'mano_export':fleet_mano_export,'mano_import':fleet_mano_import,'mano_release':fleet_mano_release}

def fleet_process():
 for cmd in fleet.claim():
  if cmd.get('type') not in FLEET_HANDLERS or not re.fullmatch(r'[A-Za-z0-9_]+',str(cmd.get('id',''))):continue
  with fleet_db() as c:c.execute('INSERT OR IGNORE INTO fleet_tasks VALUES(?,?,?,?,?,?,?,?)',(cmd['id'],cmd['type'],json.dumps(cmd,ensure_ascii=False),'received','','수신',time.time(),time.time()))
 with fleet_db() as c:tasks=[dict(r) for r in c.execute("SELECT * FROM fleet_tasks WHERE state IN ('received','running') ORDER BY created")]
 for task in tasks:
  p=json.loads(task['payload'])
  try:FLEET_HANDLERS[task['type']](task,p)  # run_raw의 launch()는 실행 잠금(lock)을 스스로 잡습니다.
  except HTTPException as e:task_update(task['id'],state='failed',message=str(e.detail)[-400:])
  except Exception as e:task_update(task['id'],state='failed',message=str(e)[-400:])

def published_rows():
 if time.monotonic()-_published_cache[0]<300:return _published_cache[1]
 rows=[];base=Path(os.environ.get('NAS_MOUNT','/mnt/kaist-data'))/'results'/fleet.PC_ID
 try:
  for d in base.iterdir() if base.is_dir() else []:
   if not d.is_dir() or d.name.startswith('.'):continue
   if d.name.startswith('ep_'):eps=[('(이전 형식)',d)]
   else:eps=[(d.name,e) for e in d.iterdir() if e.is_dir() and e.name.startswith('ep_')]
   for target,e in eps:
    for k in e.iterdir():
     if k.is_dir() and not k.name.startswith('.'):rows.append({'sam_target':target,'episode':e.name,'run_key':k.name,'at':k.stat().st_mtime})
 except OSError:pass
 _published_cache[:]=[time.monotonic(),rows];return rows

# ---- 단계별 작업 시간 기록: 이 PC Worker의 jobs/<id>/{request,status}.json (재시도 이전 시도는 attempts/) ----
JOB_LOG_DAYS=int(os.environ.get('KAIST_JOB_LOG_DAYS','14'))
_job_cache=[0,[]]

def worker_jobs_dir():
 d=os.environ.get('KAIST_WORKER_JOBS_DIR')
 if d:return Path(d)
 tf=worker(DEFAULT_WORKER).get('token_file')
 return Path(tf).with_name('jobs') if tf else None

def job_records(operators=None):
 """[{run_id,episode,stage,state,operator,sam_prompt,created,started,finished,attempt}] 최근 JOB_LOG_DAYS일.
 attempt=0 현재(마지막) 시도, 1 이상 = 재시도로 보관된 이전 시도."""
 if time.monotonic()-_job_cache[0]<30:rows=_job_cache[1]
 else:
  rows=[];root=worker_jobs_dir();since=time.time()-JOB_LOG_DAYS*86400
  try:dirs=[d for d in root.iterdir() if d.is_dir() and not d.name.startswith('_')] if root and root.is_dir() else []
  except OSError:dirs=[]
  for d in dirs:
   try:
    if (d/'status.json').stat().st_mtime<since:continue
    req=json.loads((d/'request.json').read_text())
    tries=[json.loads((d/'status.json').read_text())]
    if (d/'attempts').is_dir():
     tries+=sorted((json.loads((a/'status.json').read_text()) for a in (d/'attempts').iterdir() if (a/'status.json').is_file()),key=lambda x:x.get('started') or 0,reverse=True)
   except (OSError,ValueError):continue
   for i,st in enumerate(tries):
    if not st.get('started'):continue
    rows.append({'run_id':req.get('run_id'),'episode':req.get('episode'),'stage':req.get('stage'),'state':st.get('state'),'operator':None,
                 'sam_prompt':req.get('sam_prompt'),'created':st.get('created'),'started':st.get('started'),'finished':st.get('finished'),'attempt':i})
  _job_cache[:]=[time.monotonic(),rows]
 owners=access.owners();operators=operators or {}
 return [dict(r,operator=owners.get(r['episode']) or operators.get(r['run_id'])) for r in rows]

# ---- 처리 단계별 프레임 수(관리자 'RAW 프레임' 탭): 이 PC 작업 폴더(GPU_PROJECT_DIR)의 단계 기록 ----
# 동기화(4대 카메라 시각 맞춤) → 전처리(앞뒤 자르기 후) → SAM3 마스크. 그 뒤 추적·3D 복원·MANO는 전처리 프레임 전체를 그대로 씁니다
# (추적은 metadata.json frame_num 전체, MANO 검증은 모든 프레임이 있어야 통과). 작업 폴더가 정리돼도 남도록 UI DB에 기록해 둡니다.
WORK_DIR=os.environ.get('KAIST_WORK_DIR') or os.environ.get('GPU_PROJECT_DIR') or ''
FRAME_SCAN_SECONDS=60
_frame_scan=[0.0]

def _read_json(p):
 try:return json.loads(p.read_text())
 except (OSError,ValueError):return None

def _int(v):return v if isinstance(v,int) and not isinstance(v,bool) and v>=0 else None

def stage_frames(root,ep):
 """{synced,prepared,masks,object_frames,fps} 중 작업 폴더에서 확인된 값만. fps=처리 fps(전처리 기록, 15 또는 30)."""
 out={}
 trim=_read_json(root/'03_prepared'/ep/'trim.json') or {}
 prep=_read_json(root/'03_prepared'/ep/'preparation.json') or {}
 try:out['fps']=int(prep['contract']['settings']['fps'])
 except (KeyError,TypeError,ValueError):pass
 if _int(trim.get('before')) is not None:out['synced']=trim['before']
 if _int(prep.get('frames')) is not None:out['prepared']=prep['frames']
 elif _int(trim.get('after')) is not None:out['prepared']=trim['after']
 for bucket in ('approved','pending',''):
  m=root/'04_masks'/bucket/ep
  val=_read_json(m/'mask_validation.json')
  if not val or _int(val.get('frames')) is None:continue
  out['masks']=val['frames']
  tracks=((_read_json(m/'state.json') or {}).get('object_tracks') or {}).values()
  seen=[t['nonempty_frames'] for t in tracks if isinstance(t,dict) and _int(t.get('nonempty_frames')) is not None]
  if seen:out['object_frames']=min(seen)   # 물체 마스크가 비어 있지 않은 프레임(카메라 중 가장 적은 값)
  break
 return out

def frames_db():
 c=access.db()
 if access.schema_pending('episode_frames'):
  c.execute('CREATE TABLE IF NOT EXISTS episode_frames (episode TEXT PRIMARY KEY,raw_episode TEXT,synced INTEGER,prepared INTEGER,masks INTEGER,object_frames INTEGER,at REAL)')
  if 'fps' not in {r[1] for r in c.execute('PRAGMA table_info(episode_frames)')}:
   try:c.execute('ALTER TABLE episode_frames ADD COLUMN fps INTEGER')   # 처리 fps. 없으면(이전 기록) 30
   except sqlite3.OperationalError:pass
  access.schema_done('episode_frames')
 return c

def episode_frame_rows(job_eps=()):
 """이 PC 실행(출력 에피소드)별 단계 프레임 수. FRAME_SCAN_SECONDS마다 작업 폴더를 다시 읽어 DB를 갱신합니다."""
 root=Path(WORK_DIR) if WORK_DIR else None
 if root and root.is_dir() and time.monotonic()-_frame_scan[0]>=FRAME_SCAN_SECONDS:
  _frame_scan[0]=time.monotonic()
  with access.db() as c:runs=dict(c.execute('SELECT episode,raw_episode FROM execution_versions').fetchall())
  for ep in set(job_eps):runs.setdefault(ep,None)
  try:
   for d in (root/'03_prepared').iterdir():runs.setdefault(d.name,None)   # 실행 기록보다 오래된 작업 폴더
  except OSError:pass
  with frames_db() as c:
   for ep,raw in runs.items():
    if not ep or not re.fullmatch(r'ep_[A-Za-z0-9_]+',ep):continue
    f=stage_frames(root,ep)
    if not set(f)-{'fps'}:continue
    # 값이 없어진 단계(작업 폴더 정리)는 이전 기록을 유지합니다.
    c.execute('INSERT INTO episode_frames(episode,raw_episode,synced,prepared,masks,object_frames,at,fps) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(episode) DO UPDATE SET raw_episode=COALESCE(excluded.raw_episode,raw_episode),'
              'synced=COALESCE(excluded.synced,synced),prepared=COALESCE(excluded.prepared,prepared),masks=COALESCE(excluded.masks,masks),'
              'object_frames=COALESCE(excluded.object_frames,object_frames),at=excluded.at,fps=COALESCE(excluded.fps,fps)',
              (ep,raw,f.get('synced'),f.get('prepared'),f.get('masks'),f.get('object_frames'),time.time(),f.get('fps')))
 with frames_db() as c:
  return [dict(r) for r in c.execute('SELECT * FROM episode_frames')]

def update_busy():
 """repro/update_stack.py가 서비스 재시작 전에 확인: 실행 중인 Airflow 태스크 수 · MANO 일괄 실행 여부."""
 try:
  tis=local_api('GET','/api/v2/dags/~/dagRuns/~/taskInstances',params={'state':['running','queued'],'limit':1})['total_entries']
  batch=any(r['state'] in ('queued','running') for r in airflow_runs(BATCH_DAG))
  return {'running_tis':tis,'batch':batch}
 except Exception as e:return {'error':str(e)[-200:]}

def fleet_snapshot():
 snap={'meta':{'host':os.uname().nodename,'label':worker(DEFAULT_WORKER).get('label'),'gpu_error':None,'ui_url':fleet.ui_url(ALLOWED_HOSTS),'update_busy':update_busy()}}
 try:
  try:g=call('GET','/worker/gpu',worker_id=DEFAULT_WORKER)
  except (httpx.HTTPError,OSError,ValueError):g=local_gpu_status()
  snap['gpu']=[{'idx':x.get('index'),'name':x.get('name'),'uuid':x.get('uuid'),'used_mb':x.get('used_mb'),'total_mb':x.get('total_mb'),'util':x.get('util'),'processes':len(x.get('processes') or [])} for x in g['gpus'] if not g.get('worker_gpu_uuid') or x.get('uuid')==g['worker_gpu_uuid']]
 except Exception as e:snap['meta']['gpu_error']=str(e)[-200:]
 runs=[];started=set(access.owners());gone=redo_superseded()
 for wid,mode,dag in active_dags():
  if wid!=DEFAULT_WORKER:continue
  for r in airflow_runs(dag):
   conf=r.get('conf') or {};raw=conf.get('raw_episode_id') or conf.get('episode_id')
   if raw and r['dag_run_id'] not in gone:started.add(raw)  # 다시 검수로 대체된 실행은 '이 PC가 시작한 RAW'가 아님
   stage=None
   if r['state'] in ('queued','running'):
    try:stage=next((t['task_id'] for t in run_tasks(dag,r['dag_run_id']) if t['state'] in ('running','up_for_reschedule','up_for_retry','failed')),None)
    except Exception:pass
   runs.append({'run_id':r['dag_run_id'],'dag':dag,'mode':mode,'episode':conf.get('episode_id'),'raw_episode':raw,'operator':conf.get('operator_id'),
                'sam_prompt':conf.get('sam_prompt'),'state':r['state'],'stage':stage,'started':r.get('start_date') or r.get('queued_at'),'ended':r.get('end_date')})
 snap['runs']=runs;snap['raw_started']=sorted(e for e in started if e and re.fullmatch(r'ep_\d{8}_\d{6}',e))
 history=batch_history();waiting=[];excluded=mano_excluded()
 for r in mano_ready_runs():
  if r['dag_run_id'] in excluded:continue  # 대기 목록에서 제거한 것은 다른 PC 이관 대상에도 넣지 않습니다.
  label,ready=mano_progress(r,history);conf=r['conf']
  if ready:waiting.append({'run_id':r['dag_run_id'],'episode':conf['episode_id'],'raw_episode':conf.get('raw_episode_id'),'operator':conf.get('operator_id'),'sam_prompt':conf.get('sam_prompt'),'status':label})
 snap['mano_waiting']=waiting
 snap['published']=published_rows()
 with fleet_db() as c:tasks=[dict(r) for r in c.execute('SELECT * FROM fleet_tasks ORDER BY updated DESC LIMIT 100')]
 cmds=[]
 for t in tasks:
  p=json.loads(t['payload'])
  cmds.append({'id':t['id'],'type':t['type'],'episode':p.get('episode'),'run_id':p.get('source_run_id') or p.get('run_id'),'source_pc':p.get('source_pc') or (fleet.PC_ID if t['type'] in ('mano_export','mano_release') else None),
               'target_pc':p.get('target_pc') or fleet.PC_ID,'state':t['state'],'step':t['step'],'message':t['message'],'requested_by':p.get('requested_by'),'created':t['created'],'updated':t['updated']})
 snap['commands']=cmds
 snap['assignments']=[{'episode':ep,'operator':op} for ep,op in access.assignments().items()]
 try:snap['jobs']=job_records({r['run_id']:r['operator'] for r in runs if r.get('operator')})
 except Exception as e:print('작업 시간 기록 읽기 실패:',e,flush=True)
 try:snap['frames']=episode_frame_rows({j['episode'] for j in snap.get('jobs') or [] if j.get('episode')})
 except Exception as e:print('단계별 프레임 수 읽기 실패:',e,flush=True)
 return snap

def reconcile_raw_claims(snap):
 """NAS RAW 선점을 이 PC 상태와 맞춥니다.
 - 이 PC의 담당·실행 RAW는 선점(없으면 채움). 배정만 된 RAW를 다른 PC가 먼저 선점했으면 이 PC 배정을 회수.
 - 이 PC가 선점했지만 배정·담당·실행이 모두 없으면 해제(다른 PC가 가져갈 수 있게)."""
 with access._assign_lock:
  started=set(snap.get('raw_started') or []);mine=started|{e for e in access.owners() if fleet.RAW_NAME.fullmatch(e)}
  mine|=my_distributed()|cont_waiting_eps()  # SAM3 연속 모드: 분배받은 RAW·대기열 RAW는 배정 행이 없어도 선점 유지
  mine|=run_queue_waiting_eps()  # 실행 대기열의 새 실행 RAW도 시작 전까지 선점 유지
  claims=fleet.raw_claims()   # 한 번만 읽고, 아직 이 PC 선점이 아닌 RAW만 NAS에 선점을 씁니다(매번 전부 다시 쓰지 않음)
  for ep in mine:
   if claims.get(ep)!=fleet.PC_ID:fleet.raw_claim(ep)
  assigned=access.assignments()
  for ep in list(assigned):
   if not fleet.raw_claim(ep):
    with access.db() as c:c.execute('DELETE FROM raw_assignments WHERE episode=?',(ep,))
    del assigned[ep]
  for ep,pc in claims.items():
   if pc==fleet.PC_ID and ep not in mine and ep not in assigned:fleet.raw_release(ep)

# ---- 강제 업데이트: updater가 빌드를 마치고 stop.json을 쓰면, 이 PC의 진행 중인 작업을 모두 강제 종료합니다 ----
def stop_for_update(note):
 """MANO 일괄 실행·파이프라인 실행(검수·설정 입력 대기는 유지)·그 밖의 GPU 작업(이관 MANO·다시 실행 등)을 강제 종료합니다.
 Airflow 단계는 failed로 두므로 업데이트 뒤 '실패 단계 다시 실행'으로 이어서 할 수 있습니다. → {'stopped':[...],'errors':[...]}"""
 stopped,errors=[],[]
 def attempt(label,fn):
  try:return fn()
  except Exception as e:errors.append(f'{label}: '+str(getattr(e,'detail',None) or e)[-200:])
 with lock:
  for b in attempt('MANO 일괄 실행 조회',lambda:list(airflow_runs(BATCH_DAG,state=['queued','running']))) or []:
   if b['state'] not in ('queued','running'):continue
   attempt('MANO 일괄 실행 '+b['dag_run_id'],lambda:fail_airflow_run(BATCH_DAG,b['dag_run_id'],note))
   for src in b['conf'].get('sources',[]):
    res=attempt(src['conf'].get('episode_id',''),lambda:worker_action('stop',{'episode':src['conf']['episode_id'],'run_id':src['run_id'],'stages':list(MANO_ALL_STAGES)},DEFAULT_WORKER)) or {}
    stopped+=[src['conf']['episode_id']+' '+x for x in res.get('stopped',[])]
   stopped.append('MANO 일괄 실행 '+b['dag_run_id'])
  for wid,dag,r in attempt('실행 조회',active_runs) or []:
   if run_waiting(dag,r):continue        # 검수·설정 입력 대기: 계산 중이 아니므로 그대로 두고 업데이트 뒤 새 코드로 이어갑니다
   ep=(r.get('conf') or {}).get('episode_id','')
   attempt(ep+' 실행',lambda:fail_airflow_run(dag,r['dag_run_id'],note))
   res=attempt(ep+' GPU 작업',lambda:worker_action('stop',{'episode':ep,'run_id':r['dag_run_id']},wid)) or {}
   stopped.append(ep+(' ('+', '.join(res['stopped'])+')' if res.get('stopped') else ''))
   invalidate_review_queue(wid)
  # 남은 GPU 작업(다른 PC에서 이관 받은 MANO, 목록에서 다시 실행한 단계 등): Worker의 대기·실행 중 작업 전체
  for wid in {w for w,_,_ in active_dags()}:
   res=attempt(wid+' 남은 GPU 작업',lambda:worker_action('stop-all',{},wid)) or {}
   stopped+=res.get('stopped',[])
   if res.get('left'):errors.append('종료되지 않은 GPU 작업: '+', '.join(res['left']))
 return {'stopped':list(dict.fromkeys(stopped)),'errors':errors}

def force_update_stop():
 try:req=fleet.force_stop_order()
 except Exception as e:print('강제 업데이트 확인 실패:',e,flush=True);return
 if not req:return
 who=req.get('forced_by') or req.get('requested_by') or '관리자'
 print('강제 업데이트: 진행 중인 작업을 강제 종료합니다 · 요청',who,flush=True)
 result=stop_for_update('관리자 강제 업데이트: '+who)
 with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),who,'force-update stop '+','.join(result['stopped'])[:900]))
 fleet.force_stop_done(req['id'],result)
 print('강제 업데이트: 종료',len(result['stopped']),'개 · 오류',result['errors'],flush=True)

def fleet_tick():
 with _fleet_lock:
  force_update_stop()
  fleet_process()
  try:fleet_redo_apply()
  except Exception as e:print('다시 검수 반영 실패:',e,flush=True)
  snap=fleet_snapshot()
  try:reconcile_raw_claims(snap)
  except Exception as e:print('RAW 선점 정리 실패:',e,flush=True)
  fleet.publish_status(snap)

def fleet_loop():
 import logging
 log=logging.getLogger('kaist.fleet');wait=2
 while not _fleet_stop.wait(wait):
  wait=FLEET_INTERVAL
  try:fleet_tick()
  except Exception as e:log.warning('NAS 관제 갱신 실패: %s',e)

if os.environ.get('KAIST_AIRFLOW_API_URL') and os.environ.get('KAIST_FLEET','on')!='off' and re.fullmatch(r'pc[1-6]',fleet.PC_ID):
 _base_lifespan=lifespan
 @asynccontextmanager
 async def _fleet_lifespan(app):
  th=threading.Thread(target=fleet_loop,name='kaist-fleet',daemon=True);th.start()
  try:
   async with _base_lifespan(app):yield
  finally:_fleet_stop.set()
 app.router.lifespan_context=_fleet_lifespan

def fleet_view(pc):
 st=dict(pc)
 runs=st.get('runs') or [];today=datetime.now().strftime('%Y-%m-%d')
 st['stats']={'runs':len(runs),'running':st.get('busy_runs',0),'failed':sum(r['state']=='failed' for r in runs),
  'success':sum(r['state']=='success' for r in runs),'mano_waiting':len(st.get('mano_waiting') or []),
  'published':len(st.get('published') or []),'published_today':sum(datetime.fromtimestamp(p['at']).strftime('%Y-%m-%d')==today for p in st.get('published') or [])}
 st['active_runs']=[r for r in runs if r['state'] in ('queued','running')]
 st.pop('runs',None);st.pop('raw_started',None);st.pop('jobs',None)
 return st

def free_raws(started):
 """어느 PC에서도 선점·시작하지 않은 RAW(촬영일 RAW_QUEUE_START 이후)."""
 try:raws=raw_worker_info(DEFAULT_WORKER)['episodes']
 except Exception:raws=[]
 own=access.owners()
 return [e for e in raws if re.match(r'ep_(\d{8})_',e) and re.match(r'ep_(\d{8})_',e).group(1)>=RAW_QUEUE_START and e not in started and not own.get(e)]

@app.get('/api/fleet')
def fleet_status(req:Request):
 guard(req);access.admin(req)
 if not fleet.available():raise HTTPException(503,'NAS 관제 폴더를 사용할 수 없습니다: '+str(fleet.CONTROL))
 pcs=fleet.read_all();started=dict(fleet.raw_claims())
 for p in pcs:
  for e in p.get('raw_started') or []:started.setdefault(e,p['pc'])
 raw_free=free_raws(started)
 mano=[dict(m,pc=p['pc']) for p in pcs for m in p.get('mano_waiting') or []]
 commands=sorted((c for p in pcs for c in p.get('commands') or []),key=lambda c:-(c.get('updated') or 0))[:60]
 overlaps=fleet.overlaps(pcs)
 return {'me':fleet.PC_ID,'control':str(fleet.CONTROL),'overlaps':overlaps,'pcs':[fleet_view(p) for p in pcs],'raw_free':raw_free,'mano_waiting':mano,'commands':commands,
         'idle_rule':{'util_below':fleet.IDLE_UTIL,'free_mb_at_least':fleet.IDLE_FREE_MB,'stale_seconds':fleet.STALE_SECONDS}}

@app.get('/api/fleet/pcs')
def fleet_pcs(req:Request):
 """관리자 PC 전환 메뉴용: PC별 연결 여부만 가볍게."""
 guard(req);access.admin(req)
 here=fleet.MACHINE_PC or fleet.PC_ID
 if not fleet.available():return {'me':here,'pcs':[{'pc':here,'online':True}]}
 return {'me':here,'pcs':[{'pc':p['pc'],'online':bool(p.get('online')) or p['pc']==here} for p in fleet.read_all()]}

@app.get('/api/fleet/open')
def fleet_open(req:Request,pc:str=''):
 """관리자 원격 관리: 다른 PC 화면을 관리자로 바로 엽니다(그 PC의 사이트 비밀번호·로그인 없이).
 NAS 1회용 넘김 토큰(60초)을 만들어 대상 PC의 /sso로 보냅니다. 이전 버전 PC도 받을 수 있게 세션 이름은 대상 PC 이름입니다."""
 guard(req);admin=access.admin(req)
 pc=pc.strip().lower()
 if pc not in fleet.PCS:raise HTTPException(400,'PC 이름이 잘못되었습니다.')
 if pc==fleet.MACHINE_PC or not fleet.MACHINE_PC and pc==fleet.PC_ID:return RedirectResponse('/#dashboard',status_code=303)
 if not fleet.available():raise HTTPException(503,'NAS 관제 폴더를 사용할 수 없어 다른 PC로 연결할 수 없습니다.')
 st=fleet.read_pc(pc);url=((st or {}).get('meta') or {}).get('ui_url')
 if not st or not st.get('online') or not url:
  return HTMLResponse(f'<meta charset="utf-8"><p>{pc.upper()} 화면에 연결할 수 없습니다. {pc.upper()}의 UI가 켜져 있고 NAS에 연결되어 있는지 확인하세요.</p>',status_code=409)
 token_value=fleet.handoff_create(pc,pc.upper(),'admin')
 with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),admin.get('label') or admin['name'],'admin-open '+fleet.PC_ID+'->'+pc))
 return RedirectResponse(url.rstrip('/')+'/sso?t='+quote(token_value),status_code=303)

@app.get('/api/fleet/report')
def fleet_report(req:Request):
 """관리자 통합 관리: PC1~PC6 상태 파일을 모아 단계별 작업 시간 기록·결과 저장·진행 상황을 한 번에 돌려줍니다.
 날짜별 집계는 화면(브라우저 시간대)에서 합니다. NAS를 못 쓰면 이 PC 기록만 보여줍니다."""
 guard(req);access.admin(req)
 if fleet.available():pcs=fleet.read_all()
 else:
  snap=fleet_snapshot();pcs=[dict(snap,pc=fleet.PC_ID,online=True,age=0,local_only=True)]
 started=dict(fleet.raw_claims()) if fleet.available() else {}
 out={'me':fleet.PC_ID,'nas':fleet.available(),'days':JOB_LOG_DAYS,'pcs':[],'jobs':[],'published':[],'runs':[],'mano_waiting':[],'frames':[]}
 for p in pcs:
  for e in p.get('raw_started') or []:started.setdefault(e,p['pc'])
  g=(p.get('gpu') or [None])[0]
  out['pcs'].append({'pc':p['pc'],'online':bool(p.get('online')),'missing':bool(p.get('missing')),'error':p.get('error'),'age':p.get('age'),
   'updated_at':(p.get('meta') or {}).get('updated_at'),'ui_url':(p.get('meta') or {}).get('ui_url'),'has_jobs':bool(p.get('has_jobs') or p.get('local_only')),
   'gpu':g,'assignments':len(p.get('assignments') or []),'queue_target':queue_target_of(p['pc'].upper()) if fleet.available() else None,'default_queue':access.ASSIGN_TARGET,'idle':bool(p.get('idle')),'update':fleet.update_info(p['pc']) if fleet.available() else None})
  for k in ('jobs','published','runs','mano_waiting','frames'):
   out[k]+=[dict(r,pc=p['pc']) for r in p.get(k) or []]
 out['raw_free']=len(free_raws(started))
 out['stage_names']=JOB_STAGES+['adopt']
 raws=raw_frames()
 out['raws']=None if raws is None else [dict(r,pc=started.get(r['episode'])) for r in raws]  # None = NAS RAW 폴더를 아직 읽는 중
 return out

# ---- RAW 프레임 수(관리자 통합 관리 'RAW 프레임' 탭): NAS RAW 폴더의 rgbd_episode.json(capture.frameCounts) ----
RAW_FRAME_NAME=re.compile(r'ep_(\d{8})_(\d{6})')
RAW_FRAME_RESCAN=60      # 초. NAS 폴더 목록은 이 간격으로만 다시 훑고, 바뀐 RAW 폴더만 다시 읽습니다.
_raw_frames_cache=[0.0,None];_raw_frame_rows={}

def _iso_epoch(v):
 try:return datetime.fromisoformat(str(v).replace('Z','+00:00')).timestamp()
 except (TypeError,ValueError):return None

def raw_frame_info(d):
 """RAW 하나의 카메라별 프레임 수. 촬영 앱 기록(rgbd_episode.json)에 없으면 cam_N_timestamps.csv 줄 수(머리글 제외)로 셉니다."""
 meta={}
 try:meta=json.loads((d/'rgbd_episode.json').read_text())
 except (OSError,ValueError):pass
 cap=meta.get('capture') or {};obj=meta.get('object') or {}
 counts={str(k):int(v) for k,v in (cap.get('frameCounts') or {}).items() if isinstance(v,(int,float)) and not isinstance(v,bool)};source='meta'
 if not counts:
  source='csv'
  for f in d.glob('cam_*_timestamps.csv'):
   try:
    with f.open('rb') as fh:counts[f.name[:-len('_timestamps.csv')]]=max(sum(1 for line in fh if line.strip())-1,0)
   except OSError:pass
 cams=[str(c) for c in cap.get('cameras') or []] or sorted(counts,key=lambda c:int(re.sub(r'\D','',c) or 0))
 for c in counts:
  if c not in cams:cams.append(c)
 m=RAW_FRAME_NAME.fullmatch(d.name)
 at=datetime.strptime(m.group(1)+m.group(2),'%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()  # 폴더 이름 시각은 UTC
 start,stop=_iso_epoch(cap.get('startedAt')),_iso_epoch(cap.get('stoppedAt'))
 return {'episode':d.name,'at':at,'object':obj.get('name') or obj.get('label') or obj.get('prompt') or (meta.get('task') or {}).get('taskName'),
         'interaction':obj.get('interaction'),'cameras':cams,'frames':{c:counts.get(c) for c in cams},'failed':[str(x) for x in cap.get('failed') or []],
         'duration':stop-start if start and stop and stop>=start else None,'source':source if counts else None,
         'actor':str(meta.get('actor') or '').strip() or None}  # 촬영한 사람(촬영 앱 12-04부터): 손 형상 actor 자동 지정 규칙에 씀

_raw_frames_lock=threading.Lock()

def raw_frames():
 """마지막으로 읽은 목록을 바로 돌려주고, 오래됐으면 뒤에서 다시 읽습니다(NFS 첫 읽기는 수십 초 걸릴 수 있음).
 아직 한 번도 못 읽었으면 None."""
 if time.monotonic()-_raw_frames_cache[0]>=RAW_FRAME_RESCAN and _raw_frames_lock.acquire(blocking=False):
  def run():
   try:_raw_frames_scan()
   except Exception as e:print('RAW 프레임 수 읽기 실패:',e,flush=True);_raw_frames_cache[0]=time.monotonic()
   finally:_raw_frames_lock.release()
  threading.Thread(target=run,name='kaist-raw-frames',daemon=True).start()
 return _raw_frames_cache[1]

def _raw_frames_scan():
 root=Path(os.environ.get('KAIST_NAS_RAW_ROOT') or Path(os.environ.get('NAS_MOUNT','/mnt/kaist-data'))/'rgbd_raw')
 rows=[]
 try:dirs=[d for d in root.iterdir() if RAW_FRAME_NAME.fullmatch(d.name)] if root.is_dir() else []
 except OSError:dirs=[]
 for d in dirs:
  try:
   if not d.is_dir():continue
   key=d.stat().st_mtime_ns
  except OSError:continue
  hit=_raw_frame_rows.get(d.name)
  if not hit or hit[0]!=key:hit=_raw_frame_rows[d.name]=(key,raw_frame_info(d))
  rows.append(hit[1])
 rows.sort(key=lambda r:r['at'],reverse=True)
 _raw_frames_cache[:]=[time.monotonic(),rows]
 # 손 형상 actor 규칙(NAS hand_profiles/settings.json): 맞는 RAW는 올라오자마자 NAS에 지정 → 모든 PC Worker가 손 단계에서 씀
 try:hand_shape.assign_by_actor(rows,fleet.PC_ID)
 except Exception as e:print('손 형상 actor 자동 지정 실패:',e,flush=True)

def _hand_actor_loop():
 # actor 규칙이 있을 때만 화면을 아무도 안 봐도 RAW 목록을 주기적으로 훑습니다(바뀐 RAW 폴더만 다시 읽음).
 while True:
  time.sleep(RAW_FRAME_RESCAN)
  try:
   if hand_shape.actor_rules():raw_frames()
  except Exception as e:print('손 형상 actor 확인 실패:',e,flush=True)
threading.Thread(target=_hand_actor_loop,name='kaist-hand-actor',daemon=True).start()

class FleetUpdate(BaseModel):
 pcs:list[str]=Field(min_length=1,max_length=6)
 action:str=Field(pattern=r'^(request|force|cancel)$')  # force: 진행 중인 작업을 강제 종료하고 업데이트(걸린 요청도 강제로 전환)

@app.post('/api/fleet/update')
def fleet_update(data:FleetUpdate,req:Request):
 """GitHub 업데이트 요청/취소. 각 PC의 호스트 타이머(repro/update_stack.py)가 쉬는 시점에 받아 반영합니다."""
 guard(req);admin=access.admin(req)
 if not fleet.available():raise HTTPException(409,'NAS에 연결되어 있지 않아 업데이트를 요청할 수 없습니다.')
 pcs=[pc for pc in dict.fromkeys(data.pcs) if pc in fleet.PCS]
 if not pcs:raise HTTPException(400,'PC를 고르세요.')
 by=admin['name']+'@'+fleet.PC_ID;done=[]
 for pc in pcs:
  if data.action=='request':fleet.update_request(pc,by);done.append(pc)
  elif data.action=='force':fleet.update_force(pc,by);done.append(pc)
  elif fleet.update_cancel(pc):done.append(pc)
 with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),admin['name'],f"fleet update {data.action} {','.join(done)}"))
 return {'ok':True,'pcs':done}

@app.get('/api/fleet/updates')
def fleet_updates(req:Request):
 """업데이트 진행 상황만 가볍게(대시보드가 업데이트 중 5초마다 조회). NAS control/update/<pc>/*.json"""
 guard(req);access.admin(req)
 if not fleet.available():return {'nas':False,'pcs':[]}
 return {'nas':True,'now':time.time(),'pcs':[dict(pc=pc,**fleet.update_info(pc)) for pc in fleet.PCS]}

class FleetDispatch(BaseModel):
 type:str=Field(pattern=r'^(run_raw|mano_transfer|mano_release|queue_reset|resolve_overlaps)$')
 target_pc:str=Field(default='',pattern=r'^(pc[1-6])?$')
 source_pc:str=Field(default='',pattern=r'^(pc[1-6])?$')
 episode:str=Field(default='',pattern=r'^(ep_[A-Za-z0-9_]+)?$')
 run_id:str=Field(default='',max_length=250)
 sam_prompt:str=Field(default='',max_length=200)

@app.post('/api/fleet/dispatch')
def fleet_dispatch(data:FleetDispatch,req:Request):
 guard(req);admin=access.admin(req)
 pcs={p['pc']:p for p in fleet.read_all()}
 by=admin['name']+'@'+fleet.PC_ID
 if data.type=='queue_reset':
  # PC 하나의 작업자 대기열 초기화(시작 전 배정·제외 기록). 실행 기록·결과는 그대로.
  if not data.target_pc:raise HTTPException(400,'초기화할 PC를 고르세요.')
  cmd=fleet.send(data.target_pc,{'type':'raw_reset','target_pc':data.target_pc,'requested_by':by})
  with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),admin['name'],f"fleet queue_reset {data.target_pc} {cmd['id']}"))
  return {'id':cmd['id'],'sent_to':data.target_pc}
 if data.type=='resolve_overlaps':
  # PC 간 겹치는 RAW마다 남길 PC 하나만 두고, 나머지 PC의 시작 전 배정을 풉니다(양쪽 실행은 수동 확인).
  sent=[];manual=[]
  for o in fleet.overlaps(list(pcs.values())):
   if data.episode and o['episode']!=data.episode:continue
   if o['manual'] or not o['keep']:manual.append(o['episode']);continue
   if o['claim']!=o['keep']:
    # 남기는 PC로 선점을 옮깁니다(선점이 비었거나 풀릴 PC가 갖고 있을 때).
    try:
     if o['claim']:os.unlink(fleet.CONTROL/'claims'/o['episode'])
     os.symlink(o['keep'],fleet.CONTROL/'claims'/o['episode'])
    except OSError:pass
   for pc in o['release']:
    fleet.send(pc,{'type':'raw_reset','episode':o['episode'],'target_pc':pc,'requested_by':by});sent.append(pc+':'+o['episode'])
  with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),admin['name'],'fleet resolve_overlaps '+','.join(sent)))
  return {'sent':sent,'manual':manual,'sent_to':', '.join(sorted({x.split(':')[0] for x in sent})) or '없음'}
 if not data.episode:raise HTTPException(400,'에피소드를 고르세요.')
 if data.type=='run_raw':
  if not data.target_pc or not data.sam_prompt.strip():raise HTTPException(400,'대상 PC와 SAM3 분할 대상을 입력하세요.')
  if not pcs[data.target_pc].get('online'):raise HTTPException(409,data.target_pc+'가 연결되어 있지 않습니다.')
  where=fleet.raw_owner(data.episode) or next((p for p,s in pcs.items() if data.episode in (s.get('raw_started') or [])),None)
  if where and where!=data.target_pc:raise HTTPException(409,f'이 RAW는 이미 {where.upper()}에서 작업 중입니다.')
  cmd=fleet.send(data.target_pc,{'type':'run_raw','episode':data.episode,'sam_prompt':data.sam_prompt.strip(),'target_pc':data.target_pc,'requested_by':by})
 elif data.type=='mano_transfer':
  if not data.source_pc or not data.target_pc or data.source_pc==data.target_pc:raise HTTPException(400,'원본 PC와 대상 PC를 다르게 고르세요.')
  if not pcs[data.target_pc].get('online') or not pcs[data.source_pc].get('online'):raise HTTPException(409,'원본·대상 PC가 모두 연결되어 있어야 합니다.')
  if not any(m['run_id']==data.run_id and m['episode']==data.episode for m in pcs[data.source_pc].get('mano_waiting') or []):raise HTTPException(409,'원본 PC의 MANO 대기 목록에 없습니다. 새로고침하세요.')
  cmd=fleet.send(data.source_pc,{'type':'mano_export','episode':data.episode,'run_id':data.run_id,'source_pc':data.source_pc,'target_pc':data.target_pc,'requested_by':by})
 else:
  if not data.source_pc or not data.run_id:raise HTTPException(400,'원본 PC와 실행을 확인하세요.')
  cmd=fleet.send(data.source_pc,{'type':'mano_release','episode':data.episode,'run_id':data.run_id,'source_pc':data.source_pc,'requested_by':by})
 with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),admin['name'],f"fleet {data.type} {data.episode} {data.source_pc}->{data.target_pc} {cmd['id']}"))
 return {'id':cmd['id'],'sent_to':data.target_pc if data.type=='run_raw' else data.source_pc}

@app.get('/assets/dashboard.js')
def dashboard_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'dashboard.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})

@app.get('/assets/fleet.js')
def fleet_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'fleet.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})


# ================= RAW 전처리 일괄 실행 → SAM3 설정 대기 → 분할 대상 입력 후 이어서 실행 =================
class BatchPrep(BaseModel):
 worker_id:str=DEFAULT_WORKER
 episodes:list[str]=Field(min_length=1,max_length=30)
 defer_mano:bool=False
 target_fps:int=15

@app.post('/api/run/batch-prep')
def batch_prep(data:BatchPrep,req:Request):
 """선택한 RAW마다 실행을 시작하되 분할 대상 없이 시작해, RAW 전처리 후 'SAM3 설정 대기'에서 멈추게 합니다."""
 guard(req)
 started=[];failed=[]
 for ep in dict.fromkeys(data.episodes):
  if not re.fullmatch(r'ep_[A-Za-z0-9_]+',ep):failed.append({'episode':ep,'error':'에피소드 이름이 잘못되었습니다.'});continue
  try:
   r=launch(Launch(worker_id=data.worker_id,mode='pipeline',episode_id=ep,prep=True,defer_mano=data.defer_mano,target_fps=data.target_fps),req)
   if r.get('queued'):failed.append({'episode':ep,'error':f"이미 실행 대기열 {r['position']}번째에 있습니다. 대기열에서 뺀 뒤 다시 시도하세요."});continue
   started.append({'raw':ep,'episode':r['episode'],'run_id':r['run_id'],'dag_id':r['dag_id']})
  except HTTPException as e:failed.append({'episode':ep,'error':str(e.detail)})
 access.audit(req,'batch-prep '+','.join(x['raw'] for x in started))
 return {'started':started,'failed':failed}

@app.get('/api/run/sam-waiting')
def sam_waiting(req:Request,worker_id:str=DEFAULT_WORKER):
 """내 실행 중 RAW 전처리가 끝나 'SAM3 설정 대기'인 것"""
 guard(req);out=[]
 for wid,mode,dag in active_dags():
  if wid!=worker_id or mode=='raw':continue
  for r in local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'limit':100,'order_by':'-logical_date','state':['running','queued']})['dag_runs']:
   conf=r.get('conf') or {};ep=conf.get('episode_id','')
   if conf.get('sam_settings_confirmed') or not access.allowed(req,ep):continue
   try:stage,state=current_stage(dag,r['dag_run_id'])
   except Exception:continue
   if stage!='sam_settings_ready':continue
   prepared=None
   try:prepared=call('POST','/worker/jobs/status',json=request_for('prepare_raw',r['dag_run_id'],conf),worker_id=wid,timeout=15).get('state')=='success'
   except Exception:pass
   out.append({'dag_id':dag,'run_id':r['dag_run_id'],'episode':ep,'raw_episode':conf.get('raw_episode_id') or ep,
               'operator':conf.get('operator_id'),'state':state,'prepared':prepared,'queued_at':r.get('queued_at')})
 return {'runs':out}

class SamSettings(BaseModel):
 dag_id:str
 run_id:str=Field(min_length=1,max_length=250)
 sam_prompt:str=Field(min_length=1,max_length=200)

@app.post('/api/run/sam-settings')
def save_sam_settings(data:SamSettings,req:Request):
 """'SAM3 설정 대기' 실행에 분할 대상을 저장하고 바로 다음 확인을 깨워 SAM3를 이어서 시작합니다."""
 guard(req)
 wid=dag_worker(data.dag_id)
 if data.dag_id not in [d for w,m,d in active_dags()]:raise HTTPException(400,'실행을 확인하세요.')
 run=local_api('GET',f'/api/v2/dags/{data.dag_id}/dagRuns/'+quote(data.run_id,safe=''));conf=run.get('conf') or {};ep=conf.get('episode_id','')
 owner=access.owners().get(ep) or conf.get('operator_id')
 if access.user(req)['role']!='admin' and owner!=access.user(req)['name']:raise HTTPException(403,'본인 실행만 설정할 수 있습니다.')
 if run['state'] not in ('running','queued'):raise HTTPException(409,'진행 중인 실행이 아닙니다.')
 stage,_=current_stage(data.dag_id,data.run_id)
 if stage!='sam_settings_ready':raise HTTPException(409,'SAM3 설정 대기 단계가 아닙니다. 새로고침하세요.')
 if call('POST','/worker/jobs/status',json=request_for('prepare_raw',data.run_id,conf),worker_id=wid,timeout=15).get('state')!='success':
  raise HTTPException(409,'RAW 전처리가 아직 끝나지 않았습니다. 끝난 뒤 입력하세요.')
 res=worker_action('sam-settings',{'episode':ep,'prompt':data.sam_prompt.strip()},wid)
 try:nudge_gate(wid,ep,'sam_settings_ready')
 except Exception as e:print('SAM3 설정 대기 깨우기 실패:',e,flush=True)
 access.audit(req,'sam-settings '+ep+' '+data.sam_prompt.strip())
 return {'ok':True,'episode':ep,'settings':res.get('settings')}

# ==== SAM3 연속 모드 ====
# 작업자가 분배·배정받은 RAW마다 첫 프레임 4장(카메라 1~4)에 포인트(카메라당 최대 20개)와 분할 대상 텍스트를 넣고 '완료'하면
# 대기열(sam_queue)에 쌓이고, 아래 스레드가 완료한 순서대로 실행합니다. 한 개를 앞서 준비합니다: 앞 실행이 SAM3 단계에 들어가면
# 다음 실행의 RAW 전처리를 시작해, 앞 SAM3가 GPU 자리를 돌려주는 즉시(SAM3 후 CPU 자동 정리 시작 시점) 다음 SAM3가 이어서 돕니다.
# RAW 전처리~SAM3 구간에 있는 실행은 최대 CONT_AHEAD개(SAM3 1개 + 준비 1개)이고, 전처리·설정 단계는 한 번에 1개만 둡니다.
# (12-04 측정: 앞 SAM3가 끝난 뒤에야 다음 RAW 전처리(약 35초)를 시작해 SAM3 사이에 매번 약 50초씩 GPU가 쉬었음)
# PC당 동시 실행 한도(MAX_PARALLEL_RUNS)는 적용하지 않습니다. SAM3 뒤는 일반 실행과 같습니다(마스크 검수 대기).
# 분배: 관리자가 남은 RAW 전체를 고른 PC(=작업자, PC 이름으로 로그인)에 균등 분배 → NAS control/distributed + claims.
CONT_BUSY_STAGES=('prepare_raw','sam_settings_ready','sam3')
CONT_PRE_SAM_STAGES=('prepare_raw','sam_settings_ready')
CONT_AHEAD=2   # RAW 전처리~SAM3 구간에 동시에 둘 연속 모드 실행 수(1 = 예전처럼 하나씩)
CONT_TICK_SECONDS=10
_cont_lock=threading.Lock();_cont_stop=threading.Event()

def cont_db():
 c=access.db()
 c.execute('CREATE TABLE IF NOT EXISTS sam_queue (id INTEGER PRIMARY KEY AUTOINCREMENT,raw_episode TEXT NOT NULL,operator TEXT NOT NULL,worker_id TEXT NOT NULL,'
           'sam_prompt TEXT NOT NULL,points TEXT NOT NULL,defer_mano INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL,state TEXT NOT NULL,'
           'run_id TEXT,dag_id TEXT,episode TEXT,error TEXT,started REAL)')
 # 처리 fps(15/30). 이 열이 생기기 전에 넣어 둔 대기 항목은 기본값 15로 실행됩니다.
 columns={r[1] for r in c.execute('PRAGMA table_info(sam_queue)')}
 if 'target_fps' not in columns:
  try:c.execute('ALTER TABLE sam_queue ADD COLUMN target_fps INTEGER NOT NULL DEFAULT 15')
  except sqlite3.OperationalError:pass   # 다른 스레드가 방금 추가함
 # 손 포인트(JSON, 없으면 NULL = 손은 텍스트 방식).
 if 'hand_points' not in columns:
  try:c.execute('ALTER TABLE sam_queue ADD COLUMN hand_points TEXT')
  except sqlite3.OperationalError:pass
 # 기준 프레임(테스트 옵션, JSON [c1,c2,c3,c4] RAW 번호, 없으면 NULL = 첫 프레임 기준).
 if 'seed_raw' not in columns:
  try:c.execute('ALTER TABLE sam_queue ADD COLUMN seed_raw TEXT')
  except sqlite3.OperationalError:pass
 # 할당되지 않은 RAW(건너뛰기로 고른, 아무에게도 배정·분배되지 않은 RAW)로 넣은 항목이면 1.
 if 'free' not in columns:
  try:c.execute('ALTER TABLE sam_queue ADD COLUMN free INTEGER NOT NULL DEFAULT 0')
  except sqlite3.OperationalError:pass
 return c

def my_distributed(view=False):
 """이 PC에 분배된 RAW. view=True: 화면 표시용(기억해 둔 값)."""
 try:return {ep for ep,pc in (nas_view('distributed',fleet.raw_distributed) if view else fleet.raw_distributed()).items() if pc==fleet.PC_ID} if fleet.available() else set()
 except Exception:return set()

def cont_waiting_eps():
 with cont_db() as c:return {r[0] for r in c.execute("SELECT raw_episode FROM sam_queue WHERE state='waiting'")}

def raw_startable(req,ep,wid):
 """자동 배정·담당(access.selectable) 또는 이 PC에 연속 모드로 분배된 RAW"""
 if access.selectable(req,ep,wid):return True
 u=access.user(req)
 return ep in my_distributed() and ep not in access.excluded_raw(u['name'],wid) and access.owners().get(ep) in (None,u['name'])

def cont_free_eps(me,wid,raws,view=True):
 """SAM3 연속 모드 '건너뛰기'로 고를 수 있는 할당되지 않은 RAW: 이 PC의 RAW 중 담당(실행)·자동 배정·분배가 없고,
 다른 PC가 선점·시작하지 않았고, 누구도 '내 작업에서 제외'하지 않았고, 대기열에 없는 RAW(오래된 촬영부터)."""
 own=access.owners();assigned=access.assignments();started=set(own)
 try:
  if fleet.available():
   dist=set((nas_view('distributed',fleet.raw_distributed) if view else fleet.raw_distributed()))
   others=nas_view('taken',fleet.raw_taken_elsewhere) if view else fleet.raw_taken_elsewhere()
  else:dist,others=set(),{}
 except OSError:return []
 blocked=set(global_excluded(view))|set(access.excluded_any(wid))|access.excluded_raw(me,wid)
 busy=cont_waiting_eps()|run_queue_waiting_eps()
 with cont_db() as c:busy|={r[0] for r in c.execute("SELECT raw_episode FROM sam_queue WHERE state='failed'")}
 return sorted((ep for ep in raws if raw_in_queue(ep,own) and ep not in started and ep not in assigned and ep not in dist
                and ep not in others and ep not in blocked and ep not in busy),key=access.capture_key)

def raw_object(ep,cache=None):
 """RAW 촬영 기록(rgbd_episode.json)의 물체 이름 → SAM3 분할 대상 기본값"""
 rows=cache if cache is not None else {r['episode']:r for r in (raw_frames() or [])}
 if ep in rows:return rows[ep].get('object')
 root=Path(os.environ.get('KAIST_NAS_RAW_ROOT') or Path(os.environ.get('NAS_MOUNT','/mnt/kaist-data'))/'rgbd_raw')
 try:meta=json.loads((root/ep/'rgbd_episode.json').read_text())
 except (OSError,ValueError):return None
 obj=meta.get('object') or {}
 return obj.get('name') or obj.get('label') or obj.get('prompt') or (meta.get('task') or {}).get('taskName')

def cont_settle(c):
 """연속 모드로 시작한 실행(state='started')을 확인해, 연속 모드가 맡은 구간(RAW 전처리~SAM3)이 끝났거나 실행이 끝난 것은
 'done'으로 바꿔 대기열 목록에서 내립니다(이후 진행은 작업 현황·검수 목록에서 봅니다).
 반환: 다음 실행을 지금 시작하면 안 되면 True. 그 구간 실행이 CONT_AHEAD개 이상이거나, 전처리·설정 단계(SAM3 전)에 실행이 있거나,
 상태를 확인할 수 없는 실행이 있으면(→ 기다림) True."""
 busy=False;done=[];inside=0
 for r in c.execute("SELECT id,run_id,dag_id,started FROM sam_queue WHERE state='started'").fetchall():
  if (r['started'] or 0)<time.time()-2*86400:done.append(r['id']);continue   # 오래된 기록은 조회 없이 정리
  try:
   run=local_api('GET',f"/api/v2/dags/{r['dag_id']}/dagRuns/"+quote(r['run_id'],safe=''))
   if run['state'] not in ('queued','running'):done.append(r['id']);continue
   stage,state=current_stage(r['dag_id'],r['run_id'])
  except Exception:busy=True;continue
  if stage in CONT_BUSY_STAGES and state not in ('failed','upstream_failed'):
   inside+=1
   if stage in CONT_PRE_SAM_STAGES:busy=True   # 준비 중인 실행이 이미 있음: 한 번에 하나만 앞서 준비
  else:done.append(r['id'])
 if done:c.executemany("UPDATE sam_queue SET state='done' WHERE id=? AND state='started'",[(i,) for i in done])
 return busy or inside>=CONT_AHEAD

def cont_fail(row_id,msg):
 with cont_db() as c:c.execute("UPDATE sam_queue SET state='failed',error=? WHERE id=?",(str(msg)[:500],row_id))

def cont_tick():
 if not _cont_lock.acquire(blocking=False):return
 try:
  with cont_db() as c:
   busy=cont_settle(c)   # 대기 항목이 없어도 끝난 실행은 목록에서 내립니다.
   nxt=c.execute("SELECT * FROM sam_queue WHERE state='waiting' AND worker_id=? ORDER BY created,id LIMIT 1",(DEFAULT_WORKER,)).fetchone()
   if not nxt or busy:return
  try:update_block()
  except HTTPException:return   # 업데이트 대기 중: 끝나면 이어서 시작
  ep,op=nxt['raw_episode'],nxt['operator']
  own=access.owners().get(ep)
  if own:return cont_fail(nxt['id'],f'이미 실행을 시작한 RAW입니다({own}). 같은 RAW를 두 번 실행하지 않습니다.')
  if fleet.available():
   held=access.assignments().get(ep)
   # 할당되지 않은 RAW로 넣은 항목: 그 사이 다른 작업자에게 배정되지 않았으면 그대로 시작합니다(대기 중에는 자동 배정에서 빠짐).
   free_ok=bool(nxt['free']) and held in (None,op)
   if not (own==op or ep in my_distributed() or held==op or free_ok):return cont_fail(nxt['id'],'분배·배정이 회수된 RAW입니다.')
   where=fleet.raw_taken_elsewhere().get(ep)
   if where:return cont_fail(nxt['id'],f'이 RAW는 {where.upper()}에서 작업 중입니다.')
  # 포인트를 찍은 작업자 이름의 관리자 세션으로 일반 실행과 같은 검사를 거쳐 시작합니다(동시 실행 한도만 제외).
  tok=access.login(op,'admin')
  try:
   res=_launch(Launch(mode='pipeline',worker_id=nxt['worker_id'],episode_id=ep,sam_prompt=nxt['sam_prompt'],confirmed=True,preview_episode=ep,
                      defer_mano=bool(nxt['defer_mano']),sam_object_mode='point_track',sam_object_points=json.loads(nxt['points']),
                      **({'sam_hand_mode':'point_track','sam_hand_points':json.loads(nxt['hand_points'])} if nxt['hand_points'] else {}),
                      **({'sam_seed_raw':json.loads(nxt['seed_raw'])} if nxt['seed_raw'] else {}),
                      target_fps=nxt['target_fps']),
               internal_request(tok),bypass_limit=True)
  except HTTPException as e:
   if e.status_code==503:return
   return cont_fail(nxt['id'],e.detail)
  except Exception as e:
   print('연속 모드 실행 시작 실패(다음 확인 때 다시 시도):',e,flush=True);return
  finally:
   with access.db() as c:c.execute('DELETE FROM ui_sessions WHERE token=?',(tok,))
  with cont_db() as c:
   c.execute("UPDATE sam_queue SET state='started',run_id=?,dag_id=?,episode=?,started=?,error=NULL WHERE id=?",(res['run_id'],res['dag_id'],res['episode'],time.time(),nxt['id']))
   c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),op,f"continuous start {ep} {res['run_id']}"))
 finally:_cont_lock.release()

def cont_kick():threading.Thread(target=cont_tick,name='kaist-cont-kick',daemon=True).start()

def cont_loop():
 while not _cont_stop.wait(CONT_TICK_SECONDS):
  try:cont_tick()
  except Exception as e:print('연속 모드 대기열 확인 실패:',e,flush=True)
  try:run_queue_tick()
  except Exception as e:print('실행 대기열 확인 실패:',e,flush=True)

@app.get('/api/continuous')
def cont_status(req:Request):
 guard(req);u=access.user(req);wid=selected_worker(req)
 if wid!=DEFAULT_WORKER:return {'available':False}
 me=u['name'];own=access.owners();assigned=access.assignments();dist=my_distributed(view=True);excluded=access.excluded_raw(me,wid)
 with cont_db() as c:
  rows=[dict(r) for r in c.execute("SELECT id,raw_episode,operator,sam_prompt,state,run_id,dag_id,episode,error,created,started,target_fps FROM sam_queue "
                                  "WHERE worker_id=? AND state IN ('waiting','failed','started') ORDER BY created,id",(wid,))]
  # 목록에는 대기·시작 실패·RAW 전처리~SAM3 진행 중인 것만 둡니다. SAM3까지 끝난 실행(state='done')은 개수만 셉니다.
  started_today=c.execute("SELECT COUNT(*) FROM sam_queue WHERE worker_id=? AND state IN ('started','done') AND started>?",(wid,time.time()-86400)).fetchone()[0]
 active={r['raw_episode'] for r in rows if r['state'] in ('waiting','failed')}
 try:raws=set(raw_worker_info(wid)['episodes'])
 except Exception:raws=None
 # 화면 표시용이라 기억해 둔 NAS 기록을 씁니다(실제 시작할 때는 cont_tick이 NAS를 직접 확인).
 try:others=nas_view('taken',fleet.raw_taken_elsewhere) if fleet.available() else {}
 except OSError:others={}
 cand=dist|{ep for ep,op in assigned.items() if op==me}
 todo=sorted(ep for ep in cand if not own.get(ep) and ep not in active and ep not in excluded and ep not in others and (raws is None or ep in raws))
 free=cont_free_eps(me,wid,raws) if raws is not None else []
 cache={r['episode']:r for r in (raw_frames() or [])}
 n=0;shown=0
 for r in rows:
  if r['state']=='waiting':n+=1;r['position']=n
  r['mine']=r['operator']==me or u['role']=='admin'
 # 진행 중인 실행에 현재 단계를 붙입니다(최근 8개까지 · Airflow 조회 수 제한).
 for r in reversed(rows):
  if r['state']!='started' or shown>=8:continue
  shown+=1
  try:
   run=local_api('GET',f"/api/v2/dags/{r['dag_id']}/dagRuns/"+quote(r['run_id'],safe=''))
   if run['state']=='success':r['stage']='완료'
   elif run['state']=='failed':r['stage']='실패 · 작업 현황 확인'
   else:
    stage,state=current_stage(r['dag_id'],r['run_id'])
    r['stage']=(JOB_STAGE_LABELS.get(stage,stage or '실행 대기'))+(' · 검수 대기' if stage in WAIT_STAGES[1:] else ' · 실패' if state=='failed' else '')
  except Exception:r['stage']=None
 return {'available':True,'me':me,'todo':[{'episode':ep,'object':raw_object(ep,cache) if i<1 or ep in cache else None} for i,ep in enumerate(todo)],
         'free':[{'episode':ep,'object':cache[ep].get('object') if ep in cache else None} for ep in free],
         'queue':rows,'started_today':started_today,'distributed':len(dist),'busy_stages':list(CONT_BUSY_STAGES)}

JOB_STAGE_LABELS={'prepare_raw':'RAW 전처리','sam_settings_ready':'분할 설정 확인','sam3':'SAM3','mask_approved':'마스크 검수','preflight':'추적 사전 검사','track':'추적',
                  'tracking_approved':'추적 검수','prepare_reconstruction':'복원 준비','reconstruct':'3D 복원','hands':'MANO 피팅','validate':'결과 검사','publish':'최종 저장'}

@app.get('/api/continuous/object')
def cont_object(req:Request,episode:str):
 guard(req)
 if not re.fullmatch(r'ep_[A-Za-z0-9_]+',episode):raise HTTPException(400,'에피소드 이름이 잘못되었습니다.')
 return {'episode':episode,'object':raw_object(episode)}

class ContSubmit(BaseModel):
 episode:str=Field(pattern=r'^ep_[A-Za-z0-9_]+$')
 sam_prompt:str=Field(min_length=1,max_length=200)
 points:dict
 hand_points:dict|None=None  # 손 포인트 방식일 때만(없으면 손은 텍스트 방식)
 seed_raw:list|None=None  # 기준 프레임(테스트 옵션): 카메라 1~4 RAW 프레임 번호. None=첫 프레임
 defer_mano:bool=False
 target_fps:int=15
 hand_profile:str|None=Field(default=None,max_length=64)  # 손 형상(β): 프로필 ID, ''=에피소드마다 β 보정, None=자동

@app.post('/api/continuous/submit')
def cont_submit(data:ContSubmit,req:Request):
 guard(req);u=access.user(req);wid=DEFAULT_WORKER;ep=data.episode
 points=object_points(data.points)
 seed=seed_raw_value(data.seed_raw)
 hands=hand_points(Launch(mode='pipeline',sam_object_mode='point_track',sam_hand_mode='point_track',sam_hand_points=data.hand_points)) if data.hand_points else None
 if data.target_fps not in (15,30):raise HTTPException(400,'처리 fps는 15 또는 30만 선택할 수 있습니다.')
 if data.defer_mano and wid!=DEFAULT_WORKER:raise HTTPException(400,'MANO 나중에 실행은 이 PC에서만 선택할 수 있습니다.')
 hand_choice=hand_profile_choice(ep,data.hand_profile)
 if access.owners().get(ep):raise HTTPException(409,'이미 실행을 시작한 RAW입니다.')
 free=False
 if not raw_startable(req,ep,wid):
  # 건너뛰기로 고른 할당되지 않은 RAW(지금도 아무에게도 배정·분배되지 않았으면 허용)
  try:raws=set(raw_worker_info(wid)['episodes'])
  except HTTPException:raws=set()
  if ep not in cont_free_eps(u['name'],wid,[ep] if ep in raws else [],view=False):
   raise HTTPException(403,'나에게 분배·배정된 RAW도, 할당되지 않은 RAW도 아닙니다(그 사이 다른 작업자에게 배정됐을 수 있습니다). 목록을 새로고침하세요.')
  free=True
 if fleet.available():
  where=fleet.raw_taken_elsewhere().get(ep)
  if where:raise HTTPException(409,f'이 RAW는 {where.upper()}에서 작업 중입니다.')
  if not fleet.raw_claim(ep):raise HTTPException(409,'다른 PC가 먼저 가져간 RAW입니다.')
 if hand_choice is not None:
  # 손 형상 선택은 대기열에 넣을 때 바로 RAW 지정(NAS)에 남깁니다. Worker가 손 단계에서 읽습니다.
  try:hand_shape.apply_choice(ep,hand_choice,u['name'])
  except (hand_shape.UserError,OSError) as e:raise HTTPException(409,'손 형상 지정 실패: '+str(e))
 with cont_db() as c:
  c.execute('BEGIN IMMEDIATE')
  if c.execute("SELECT 1 FROM sam_queue WHERE raw_episode=? AND state IN ('waiting','failed')",(ep,)).fetchone():raise HTTPException(409,'이미 연속 모드 대기열에 있는 RAW입니다.')
  c.execute("INSERT INTO sam_queue(raw_episode,operator,worker_id,sam_prompt,points,defer_mano,created,state,target_fps,hand_points,seed_raw,free) VALUES(?,?,?,?,?,?,?,'waiting',?,?,?,?)",
            (ep,u['name'],wid,data.sam_prompt.strip(),json.dumps(points),int(data.defer_mano),time.time(),data.target_fps,json.dumps(hands) if hands else None,
             json.dumps(seed) if seed else None,int(free)))
 access.audit(req,'continuous submit '+ep+(' (unassigned)' if free else '')+' '+data.sam_prompt.strip())
 cont_kick()
 return {'ok':True}

class ContItem(BaseModel):
 id:int

def _cont_row(req,row_id,states):
 u=access.user(req)
 with cont_db() as c:r=c.execute('SELECT * FROM sam_queue WHERE id=?',(row_id,)).fetchone()
 if not r or r['state'] not in states:raise HTTPException(409,'대기열 상태가 바뀌었습니다. 새로고침하세요.')
 if u['role']!='admin' and r['operator']!=u['name']:raise HTTPException(403,'본인 항목만 바꿀 수 있습니다.')
 return r

@app.post('/api/continuous/cancel')
def cont_cancel(data:ContItem,req:Request):
 """실행 전(대기·실패) 항목을 빼면 그 RAW는 다시 '포인트 찍기'로 돌아갑니다."""
 guard(req)
 with _cont_lock:
  r=_cont_row(req,data.id,('waiting','failed'))
  with cont_db() as c:c.execute("UPDATE sam_queue SET state='cancelled' WHERE id=?",(r['id'],))
 access.audit(req,'continuous cancel '+r['raw_episode'])
 return {'ok':True,'episode':r['raw_episode']}

@app.post('/api/continuous/retry')
def cont_retry(data:ContItem,req:Request):
 guard(req)
 r=_cont_row(req,data.id,('failed',))
 with cont_db() as c:c.execute("UPDATE sam_queue SET state='waiting',error=NULL,created=? WHERE id=?",(time.time(),r['id']))
 access.audit(req,'continuous retry '+r['raw_episode']);cont_kick()
 return {'ok':True}

# ---- 관리자: 남은 RAW 균등 분배 ----
def cont_started_all(pcs):
 return set(access.owners())|{e for p in pcs for e in (p.get('raw_started') or [])}

def cont_pool(started,dist,date='',view=False):
 """어느 PC도 선점·시작·제외·분배하지 않은 RAW(촬영일 RAW_QUEUE_START 이후, date='YYYY-MM-DD'면 그날 촬영만)"""
 try:raws=raw_worker_info(DEFAULT_WORKER)['episodes']
 except Exception as e:raise HTTPException(503,'RAW 목록을 불러오지 못했습니다.') from e
 claims=nas_view('claims',fleet.raw_claims) if view else fleet.raw_claims();excl=global_excluded(view=view);day=date.replace('-','')
 out=[]
 for ep in raws:
  m=re.match(r'ep_(\d{8})_',ep)
  if not m or m.group(1)<RAW_QUEUE_START or (day and m.group(1)!=day):continue
  if ep in started or ep in claims or ep in excl or ep in dist:continue
  out.append(ep)
 return sorted(out)

@app.get('/api/continuous/distribution')
def cont_distribution(req:Request):
 guard(req);access.admin(req)
 if not fleet.available():return {'available':False}
 # 관리자 분배 현황(조회): 기억해 둔 NAS 기록. 실제 분배(POST)는 NAS를 직접 읽습니다.
 try:pcs=nas_view('pcs',fleet.read_all);dist=nas_view('distributed',fleet.raw_distributed)
 except OSError as e:raise HTTPException(503,'NAS 관제 기록을 아직 읽고 있습니다. 잠시 뒤 다시 열어 주세요.') from e
 started=cont_started_all(pcs)
 per={p['pc']:{'pc':p['pc'],'online':bool(p.get('online')),'waiting':0,'started':0} for p in pcs}
 for ep,pc in dist.items():
  if pc in per:per[pc]['started' if ep in started else 'waiting']+=1
 pool=cont_pool(started,dist,view=True);dates={}
 for ep in pool:d=ep[3:7]+'-'+ep[7:9]+'-'+ep[9:11];dates[d]=dates.get(d,0)+1
 return {'available':True,'pcs':list(per.values()),'pool':len(pool),'dates':dict(sorted(dates.items(),reverse=True))}

class ContDistribute(BaseModel):
 pcs:list[str]=Field(min_length=1,max_length=6)
 date:str=Field(default='',pattern=r'^(\d{4}-\d{2}-\d{2})?$')

@app.post('/api/continuous/distribute')
def cont_distribute(data:ContDistribute,req:Request):
 """남은 RAW를 고른 PC들에 오래된 촬영부터 하나씩, 시작 전 분배가 가장 적은 PC에 줍니다(PC별 개수가 같아지도록)."""
 guard(req);admin=access.admin(req)
 if not fleet.available():raise HTTPException(503,'NAS 관제를 사용할 수 없어 분배할 수 없습니다.')
 targets=[pc for pc in fleet.PCS if pc in set(data.pcs)]
 if not targets:raise HTTPException(400,'분배할 PC를 고르세요.')
 with _cont_lock:
  pcs=fleet.read_all();dist=fleet.raw_distributed();started=cont_started_all(pcs)
  load={pc:0 for pc in targets}
  for ep,pc in dist.items():
   if pc in load and ep not in started:load[pc]+=1
  given={pc:[] for pc in targets}
  for ep in cont_pool(started,dist,data.date):
   pc=min(targets,key=lambda p:(load[p],targets.index(p)))
   if fleet.raw_distribute(ep,pc):load[pc]+=1;given[pc].append(ep);forget('nas:distributed','nas:taken','nas:claims')
 with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),admin['name'],'continuous distribute '+json.dumps({p:len(v) for p,v in given.items()})))
 return {'given':{p:len(v) for p,v in given.items()},'total':sum(len(v) for v in given.values()),'load':load}

class ContRecall(BaseModel):
 pc:str=Field(pattern=r'^pc[1-6]$')

@app.post('/api/continuous/recall')
def cont_recall(data:ContRecall,req:Request):
 """PC 하나에 분배한 RAW 중 아직 시작하지 않은 것을 회수합니다(그 PC 대기열에 있던 항목은 시작 때 '회수됨'으로 실패 처리)."""
 guard(req);admin=access.admin(req)
 if not fleet.available():raise HTTPException(503,'NAS 관제를 사용할 수 없습니다.')
 started=cont_started_all(fleet.read_all());n=0
 for ep,pc in fleet.raw_distributed().items():
  if pc==data.pc and ep not in started:fleet.raw_undistribute(ep,pc);n+=1;forget('nas:distributed','nas:taken','nas:claims')
 with access.db() as c:c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),admin['name'],f'continuous recall {data.pc} {n}'))
 return {'recalled':n}

@app.get('/assets/continuous.js')
def continuous_script(req:Request):
 guard(req)
 return FileResponse(Path(__file__).parent/'continuous.js',media_type='application/javascript',headers={'Cache-Control':'no-store'})

# ---- 완료된 에피소드 3D 시각화(/viz): MANO 손 메시 · 물체 3D 추적점 · RGB ----
import viz
viz.install(app,guard,access)

# ---- 보정값(캘) 이상 알림(cal-check.js): RAW 전처리 점검이 NAS에 남긴 보고 ----
import cal_check
cal_check.install(app,guard,access)

# ---- MANO beta: 사람별 손 형상(MANO 베타) 측정 도구 · RAW별 프로필 지정. 기본 꺼짐(KAIST_HAND_PROFILE_UI=1로 켬) ----
hand_shape.setup(app,guard,access,CSRF)

@app.get('/api/hand-profile-marks')
def hand_profile_marks(req:Request):
 """RAW 목록·작업 현황의 '✋ 손 형상' 표시용. MANO beta 화면을 끈 PC에서도 씁니다(읽기 전용)."""
 guard(req)
 return {**hand_shape.profile_marks(fleet.PC_ID),'default':hand_profile_default()}

# ==== 실행 대기열 ====
# '파이프라인 실행'을 눌렀는데 그 PC의 동시 실행(MAX_PARALLEL_RUNS개)이 모두 차 있으면 거절하지 않고 여기에 넣습니다.
# 모든 검사를 통과한 요청만 들어오며, 자리가 나면(설정·검수 대기로 넘어가거나 실행이 끝나면) 넣은 순서대로 하나씩
# 같은 작업자 이름으로 일반 실행과 똑같이 다시 검사해 시작합니다. 시작 때 검사에 걸리면 '시작 실패'로 남깁니다.
_runq_lock=threading.Lock()

def run_queue_db():
 c=access.db()
 c.execute('CREATE TABLE IF NOT EXISTS run_queue (id INTEGER PRIMARY KEY AUTOINCREMENT,raw_episode TEXT NOT NULL,operator TEXT NOT NULL,role TEXT NOT NULL,'
           'worker_id TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL,state TEXT NOT NULL,run_id TEXT,error TEXT)')
 # kind: launch(새 실행, payload=Launch) 또는 retry(실패 단계 다시 실행, payload=RetryJob)
 cols={r[1] for r in c.execute('PRAGMA table_info(run_queue)')}
 if 'kind' not in cols:
  try:c.execute("ALTER TABLE run_queue ADD COLUMN kind TEXT NOT NULL DEFAULT 'launch'")
  except sqlite3.OperationalError:pass
 # reserved=1: 새 실행을 넣을 때 이 대기열이 담당자(episode_owners)를 잡아 둠 → 로그아웃·큐 크기 변경으로 자동 배정이 풀려도 순서가 오면 시작
 if 'reserved' not in cols:
  try:c.execute("ALTER TABLE run_queue ADD COLUMN reserved INTEGER NOT NULL DEFAULT 0")
  except sqlite3.OperationalError:pass
 return c

def run_queue_waiting_eps(exclude=None):
 with run_queue_db() as c:return {r[0] for r in c.execute("SELECT raw_episode FROM run_queue WHERE state='waiting' AND id IS NOT ?",(exclude,))}

def run_queue_waiting_on(wid):
 """그 PC의 실행 대기열에서 기다리는 항목 수. 0이 아니면 새로 누른 실행·다시 실행도 대기열 뒤에 넣습니다(새치기 막기)."""
 with run_queue_db() as c:return c.execute("SELECT COUNT(*) FROM run_queue WHERE state='waiting' AND worker_id=?",(wid,)).fetchone()[0]

def run_queue_added(res,e):
 """대기열에 넣은 뒤: 먼저 기다리는 작업 때문에 넣은 것이면(ahead) 표시하고, 자리가 있으면 바로 시작하도록 확인을 돌립니다."""
 if getattr(e,'ahead',False):res['ahead']=True
 run_queue_kick();return res

def run_queue_view():
 """화면 표시용: 대기 중인 항목을 PC별 순서와 함께. launches={RAW: 정보}, retries={run_id: 정보}, items=[정보...]"""
 with run_queue_db() as c:rows=c.execute("SELECT id,raw_episode,operator,worker_id,payload,created,kind FROM run_queue WHERE state='waiting' ORDER BY id").fetchall()
 pos={};launches={};retries={};items=[]
 for r in rows:
  pos[r['worker_id']]=pos.get(r['worker_id'],0)+1
  p=json.loads(r['payload'])
  info={'id':r['id'],'episode':r['raw_episode'],'operator':r['operator'],'worker_id':r['worker_id'],'kind':r['kind'],'position':pos[r['worker_id']],
        'created':r['created'],'stage':p.get('stage'),'run_id':p.get('run_id') if r['kind']=='retry' else None}
  items.append(info)
  if r['kind']=='retry':retries[p.get('run_id')]=info
  else:launches[r['raw_episode']]=info
 return {'launches':launches,'retries':retries,'items':items}

def run_queue_release(row):
 """대기열에서 뺀 새 실행: 넣을 때 잡아 둔 담당자를, 실제 실행 기록이 없을 때만 풉니다(자동 배정으로 돌아감)."""
 if row['kind']!='launch' or not row['reserved']:return
 with access.db() as c:
  if not c.execute('SELECT 1 FROM execution_versions WHERE raw_episode=?',(row['raw_episode'],)).fetchone():
   c.execute('DELETE FROM episode_owners WHERE episode=? AND operator=?',(row['raw_episode'],row['operator']))

def run_queue_add(data,req,reason,kind='launch',episode=None,worker_id=None):
 """kind=launch: 새 실행(raw_episode=RAW 이름). kind=retry: 실패 단계 다시 실행(raw_episode=작업 에피소드 이름)."""
 u=access.user(req)
 payload=data.model_dump() if hasattr(data,'model_dump') else data.dict()
 ep=episode or data.episode_id;wid=worker_id or data.worker_id
 with run_queue_db() as c:
  c.execute('BEGIN IMMEDIATE')
  if c.execute("SELECT 1 FROM run_queue WHERE state='waiting' AND raw_episode=?",(ep,)).fetchone():
   raise HTTPException(409,'실행 대기열에 이미 들어 있는 에피소드입니다. 자리가 나면 자동으로 시작합니다.')
  reserved=0
  if kind=='launch':
   old=c.execute('SELECT operator FROM episode_owners WHERE episode=?',(ep,)).fetchone()
   if old and old[0]!=u['name']:raise HTTPException(409,'다른 작업자가 먼저 실행했습니다.')
   if not old:c.execute('INSERT INTO episode_owners VALUES(?,?)',(ep,u['name']));reserved=1
  cur=c.execute("INSERT INTO run_queue (raw_episode,operator,role,worker_id,payload,created,state,kind,reserved) VALUES(?,?,?,?,?,?,'waiting',?,?)",
                (ep,u['name'],u['role'],wid,json.dumps(payload),time.time(),kind,reserved))
  qid=cur.lastrowid
  pos=c.execute("SELECT COUNT(*) FROM run_queue WHERE state='waiting' AND worker_id=? AND id<=?",(wid,qid)).fetchone()[0]
 access.audit(req,f'run queue add {kind} {ep} #{qid}')
 return {'queued':True,'id':qid,'position':pos,'raw_episode':ep,'kind':kind,'reason':reason}

def run_queue_running(wid,ignore_sam=False):
 """그 PC에서 동시 실행 자리를 차지하는 실행 수(_launch·_retry_job의 계산과 같음: 설정·검수 대기는 세지 않음,
 ignore_sam이면 SAM3 단계 실행도 세지 않음)"""
 n=0
 for w,_,dag in active_dags():
  if w!=wid:continue
  for row in local_api('GET',f'/api/v2/dags/{dag}/dagRuns',params={'limit':100,'order_by':'-logical_date','state':['queued','running']})['dag_runs']:
   if row['state'] in ('queued','running') and run_holds_slot(dag,row,ignore_sam):n+=1
 return n

def run_queue_tick():
 """기다리는 항목을 PC별로 넣은 순서대로 확인해, 시작할 수 있는 것을 시작합니다. 새로 누른 실행도 기다리는 항목이 있으면
 대기열 뒤에 들어오므로(run_queue_waiting_on) 대기열 작업과 일반 실행은 누른 순서대로 시작합니다.
 앞 항목이 SAM3 단계 실행 때문에 못 시작해도, 그 실행을 세지 않는 SAM3 뒤 단계 다시 실행은 기다리지 않고 시작합니다(run_holds_slot)."""
 if not _runq_lock.acquire(blocking=False):return
 try:
  with run_queue_db() as c:
   rows=c.execute("SELECT * FROM run_queue WHERE state='waiting' ORDER BY id").fetchall()
  counts={}   # (PC, SAM3 단계 실행을 세지 않는지) → 동시 실행 수. 하나 시작하면 그 PC는 다시 셉니다.
  for row in rows:
   # SAM3 뒤 단계 다시 실행(추적 등)은 SAM3 단계 실행을 세지 않습니다(run_holds_slot).
   ign=row['kind']=='retry' and after_sam(json.loads(row['payload']).get('stage'))
   key=(row['worker_id'],ign)
   try:
    if key not in counts:counts[key]=run_queue_running(row['worker_id'],ignore_sam=ign)
   except Exception as e:
    print('실행 대기열: 실행 수 확인 실패(다음에 다시):',e,flush=True);counts[key]=MAX_PARALLEL_RUNS
   if counts[key]>=MAX_PARALLEL_RUNS:continue
   tok=access.login(row['operator'],row['role'])
   try:
    if row['kind']=='retry':res=_retry_job(RetryJob(**json.loads(row['payload'])),internal_request(tok),from_queue=row['id']);res['run_id']=json.loads(row['payload'])['run_id']
    else:res=_launch(Launch(**json.loads(row['payload'])),internal_request(tok),from_queue=row['id'])
   except RunLimitFull:counts[key]=MAX_PARALLEL_RUNS;continue   # 그 사이 자리가 다시 찼음
   except HTTPException as e:
    if e.status_code==503:continue           # 업데이트 대기 중: 끝나면 이어서
    with run_queue_db() as c:c.execute("UPDATE run_queue SET state='failed',error=? WHERE id=?",(str(e.detail)[:500],row['id']))
    continue
   except Exception as e:
    print('실행 대기열 시작 실패(다음 확인 때 다시 시도):',e,flush=True);continue
   finally:
    with access.db() as c:c.execute('DELETE FROM ui_sessions WHERE token=?',(tok,))
   with run_queue_db() as c:
    c.execute("UPDATE run_queue SET state='started',run_id=?,error=NULL WHERE id=?",(res['run_id'],row['id']))
    c.execute('INSERT INTO ui_audit VALUES(?,?,?)',(time.time(),row['operator'],f"run queue start {row['kind']} {row['raw_episode']} {res['run_id']}"))
   for k in [k for k in counts if k[0]==row['worker_id']]:del counts[k]
 finally:_runq_lock.release()

@contextmanager
def run_queue_busy():
 """대기열에서 실행을 시작하는 중이면 잠시만 기다립니다(그 사이 같은 항목을 빼거나 다시 넣지 않도록)."""
 if not _runq_lock.acquire(timeout=10):raise HTTPException(409,'지금 대기열에서 실행을 시작하는 중입니다. 잠시 뒤 다시 시도하세요.')
 try:yield
 finally:_runq_lock.release()

def run_queue_kick():threading.Thread(target=run_queue_tick,name='kaist-runq-kick',daemon=True).start()

@app.get('/api/run/queue')
def run_queue_list(req:Request):
 guard(req);u=access.user(req);wid=selected_worker(req)
 with run_queue_db() as c:
  rows=[dict(r) for r in c.execute("SELECT id,raw_episode,operator,worker_id,payload,created,state,error,kind FROM run_queue WHERE worker_id=? AND state IN ('waiting','failed') ORDER BY id",(wid,))]
 pos=0;out=[]
 for r in rows:
  p=json.loads(r.pop('payload'))
  if r['state']=='waiting':pos+=1;r['position']=pos
  r.update(sam_prompt=p.get('sam_prompt',''),target_fps=p.get('target_fps'),stage=p.get('stage'),mine=u['role']=='admin' or r['operator']==u['name'])
  out.append(r)
 return {'queue':out,'max_parallel':MAX_PARALLEL_RUNS}

def _run_queue_row(req,row_id,states):
 u=access.user(req)
 with run_queue_db() as c:r=c.execute('SELECT * FROM run_queue WHERE id=?',(row_id,)).fetchone()
 if not r or r['state'] not in states:raise HTTPException(409,'대기열 상태가 바뀌었습니다. 새로고침하세요.')
 if u['role']!='admin' and r['operator']!=u['name']:raise HTTPException(403,'본인 항목만 바꿀 수 있습니다.')
 return r

@app.post('/api/run/queue/cancel')
def run_queue_cancel(data:ContItem,req:Request):
 guard(req)
 with run_queue_busy():
  r=_run_queue_row(req,data.id,('waiting','failed'))
  with run_queue_db() as c:c.execute("UPDATE run_queue SET state='cancelled' WHERE id=?",(r['id'],))
  run_queue_release(r)
 access.audit(req,'run queue cancel '+r['raw_episode'])
 return {'ok':True,'episode':r['raw_episode']}

@app.post('/api/run/queue/retry')
def run_queue_retry(data:ContItem,req:Request):
 """시작 실패 항목을 대기열 맨 뒤에 다시 넣습니다(새 id → 순서상 맨 뒤)."""
 guard(req)
 with run_queue_busy():
  r=_run_queue_row(req,data.id,('failed',))
  with run_queue_db() as c:
   if c.execute("SELECT 1 FROM run_queue WHERE state='waiting' AND raw_episode=?",(r['raw_episode'],)).fetchone():raise HTTPException(409,'같은 RAW가 이미 대기 중입니다.')
   c.execute("UPDATE run_queue SET state='cancelled' WHERE id=?",(r['id'],))
   c.execute("INSERT INTO run_queue (raw_episode,operator,role,worker_id,payload,created,state,kind,reserved) VALUES(?,?,?,?,?,?,'waiting',?,?)",
             (r['raw_episode'],r['operator'],r['role'],r['worker_id'],r['payload'],time.time(),r['kind'],r['reserved']))
 access.audit(req,'run queue retry '+r['raw_episode']);run_queue_kick()
 return {'ok':True}
