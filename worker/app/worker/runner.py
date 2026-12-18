"""Durable worker jobs. No Airflow daemon/import is required on the GPU PC."""
import fcntl,hashlib,json,os,re,subprocess,sys,time,traceback,uuid
from pathlib import Path
ROOT=Path(__file__).resolve().parent
JOBS=ROOT/'jobs'
CONFIG=ROOT.parent/'config/gpu_4090_a.json'
ADAPTER=ROOT.parent/'dags/kaist_runtime.py'
# GPU를 쓰지 않는 단계: 검수·설정 확인, 결과 검사(파일 해시), 최종 저장·이관 받기(NAS 복사).
# GPU 슬롯을 잡지 않으므로 SAM3·추적·3D 복원·MANO가 도는 동안에도 바로 실행됩니다.
# preflight는 GPU 이름·모델 파일만 1초쯤 확인합니다. GPU 자리를 기다리면 에피소드마다 줄을 두 번 서게 되어(최대 61분 대기) 자리 없이 실행합니다.
NO_GPU_STAGES={'adopt','sam_settings_ready','mask_approved','preflight','tracking_approved','validate','publish'}
# RAW 전처리(복사·QC·동기화·준비: cv2·numpy만, GPU 안 씀)는 GPU 슬롯 대신 CPU 자리(gpu_slots.acquire_cpu, 기본 2개)를 씁니다.
# 예전에는 GPU 슬롯을 잡아 추적·SAM3가 두 자리를 다 쓰는 동안 기다렸습니다(12-04 측정: 연속 모드 다음 RAW 전처리가 2~3분 대기).
CPU_SLOT_STAGES={'prepare_raw'}
STAGES={'adopt','prepare_raw','sam_settings_ready','sam3','mask_approved','preflight','track','tracking_approved','prepare_reconstruction','reconstruct','hands','validate','publish'}
OVERLAP_DROP={'object':0,'hand':1}  # 겹침 정리: 지울 마스크 번호(0=물체, 1=손)
def overlap_auto(req):
 """SAM3가 끝난 직후(작업 성공 기록 전) 손·물체 겹침을 정리합니다. 실패해도 SAM3 결과는 그대로 두고 로그만 남깁니다."""
 drop=OVERLAP_DROP[req['sam_overlap_clean']]
 print('SAM3 후 겹침 자동 정리: '+('물체' if drop==0 else '손')+' 마스크에서 겹친 부분을 지웁니다.',flush=True)
 try:
  cfg=json.loads(CONFIG.read_text())
  r=subprocess.run([cfg['control_python'],str(ROOT/'mask_editor.py'),'overlap_auto','--config',str(CONFIG),'--episode',req['episode'],'--obj',str(drop)],
                   capture_output=True,text=True,timeout=1800)
  if r.returncode:print('겹침 자동 정리 실패(SAM3 결과는 그대로, 검수 화면의 겹침 정리로 다시 할 수 있습니다): '+r.stderr.strip()[-800:],flush=True);return
  v=json.loads(r.stdout)
  if v.get('skipped'):print('겹침 자동 정리 건너뜀: '+v['skipped'],flush=True)
  else:print(f"겹침 자동 정리 완료: {v['frames']}개 프레임 · 마스크 {v['changed']}장 · {v['removed_px']}px 지움",flush=True)
 except Exception as e:print('겹침 자동 정리 실패(SAM3 결과는 그대로): '+repr(e),flush=True)
def _cpu_auto(req,action,name,desc,args=()):
 """SAM3가 끝난 직후(작업 성공 기록 전) CPU 마스크 다듬기(mask_editor.py <action>)를 돌립니다. 실패해도 SAM3 결과는 그대로 두고 로그만 남깁니다."""
 print(f'SAM3 후 {name}: {desc}',flush=True)
 try:
  cfg=json.loads(CONFIG.read_text())
  r=subprocess.run([cfg['control_python'],str(ROOT/'mask_editor.py'),action,'--config',str(CONFIG),'--episode',req['episode'],*args],
                   capture_output=True,text=True,timeout=1800)
  if r.returncode:print(f'{name} 실패(SAM3 결과는 그대로, 검수 화면에서 다시 할 수 있습니다): '+r.stderr.strip()[-800:],flush=True);return
  v=json.loads(r.stdout)
  if v.get('skipped'):print(f'{name} 건너뜀: '+v['skipped'],flush=True)
  else:print(f"{name} 완료: 마스크 {v['changed']}장({v['frames']}개 프레임) · 카메라별 "+' · '.join(f'{i+1}번 {n}장' for i,n in enumerate(v['per_cam'])),flush=True)
 except Exception as e:print(f'{name} 실패(SAM3 결과는 그대로): '+repr(e),flush=True)
def wrist_auto(req):_cpu_auto(req,'wrist_auto','손목 경계 자동 정리','손 마스크의 손목 경계를 팔 축에 수직인 직선으로 맞춥니다.')
def gap_auto(req):_cpu_auto(req,'gap_auto','손가락 사이 빈틈 자동 채우기','손·물체 사이 비어 있는 곳 중 물체 색인 픽셀을 물체 마스크로 채웁니다.')
SHADOW_DARK_DEFAULT=30  # shadow_cut.DARK_DEFAULT·platform_app의 기본값과 같아야 합니다(UI는 기본값이면 sam_shadow_dark를 보내지 않음).
def shadow_auto(req):
 dark=req.get('sam_shadow_dark',SHADOW_DARK_DEFAULT)  # 정수(카메라 4대 공통) 또는 카메라별 4개 목록
 text=','.join(map(str,dark)) if isinstance(dark,list) else str(dark)
 label=('카메라별 '+' · '.join(f'{i+1}번 {d}%' for i,d in enumerate(dark))) if isinstance(dark,list) else f'{dark}%'
 _cpu_auto(req,'shadow_auto','바닥 그림자 자동 지우기',f'손가락 사이로 보이는 그림자 진 책상을 손 마스크에서 뺍니다(기준 피부 밝기의 {label}).',('--dark',text))
FILL_MIN_PX=64   # 빈 마스크 기준(추적 자동 QC의 minimum_mask_pixels와 같음)
FILL_GAP=10      # 이어 붙이기: 이 프레임 수 안의 이웃 마스크만 기준으로 씁니다.
def sam_env(cfg):
 """sam-env 실행 환경(worker_service의 마법봉과 같은 방식)."""
 import shlex
 scripts=Path(cfg['scripts_dir'])
 root=Path(json.loads((scripts/'runtime.local.json').read_text())['pipeline_root'])
 env=os.environ.copy()
 for line in (root/'kaist-full/config.env').read_text().splitlines():
  if line and not line.startswith('#'):
   k,v=line.split('=',1);env[k]=' '.join(shlex.split(v))
 env.update(PYTHONUNBUFFERED='1',PYTORCH_ALLOC_CONF='expandable_segments:True',HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1')
 return env,root/'kaist-full/PhysTwin'
def _pre_matches(src):
 """sam_combo가 미리 계산한 채우기(에피소드 폴더 empty_fill_pre)가 지금 검수 초안과 같은 마스크로 계산됐는지.
 카메라·대상별 프레임 픽셀 수(fill_source의 areas)가 모두 같고 채울 대상 목록이 같아야 씁니다."""
 pre=src.get('pre')
 if not pre:return None
 try:rec=json.loads((Path(pre)/'record.json').read_text())
 except (OSError,ValueError):return None
 if not rec.get('ok') or int(rec.get('min_px',0))!=FILL_MIN_PX or int(rec.get('gap',0))!=FILL_GAP:return None
 if any(rec['areas'].get(f"{j['cam']}_{j['obj']}")!=j['areas'] for j in src['jobs']):return None
 if sorted((j['cam'],j['obj']) for j in rec['jobs'] if j.get('empty'))!=sorted((j['cam'],j['obj']) for j in src['jobs']):return None
 return rec
def empty_fill_auto(req,gpu=None):
 """SAM3가 끝난 직후(작업 성공 기록 전) 빈 손·물체 마스크를 이웃 프레임 마스크를 따라 채웁니다(빈 마스크 이어 붙이기).
 손·물체 포인트 실행은 sam_combo가 SAM3 프로세스 안에서 미리 계산해 둔 결과(empty_fill_pre)를 저장만 합니다.
 그 외에는 SAM3 작업이 쥔 GPU 자리에서 마법봉 서버로 계산합니다. 자리를 이미 돌려줬으면 gpu()로 잠깐 다시 잡습니다.
 실패해도 SAM3 결과는 그대로 두고 로그만 남깁니다."""
 import shutil,contextlib
 print('SAM3 후 빈 마스크 자동 채우기: 이웃 프레임 마스크를 따라 빈 손·물체 마스크를 채웁니다.',flush=True)
 out=ROOT/'empty_fill'/(req['episode']+'_'+uuid.uuid4().hex[:8]);src={}
 try:
  cfg=json.loads(CONFIG.read_text())
  r=subprocess.run([cfg['control_python'],str(ROOT/'mask_editor.py'),'fill_source','--config',str(CONFIG),'--episode',req['episode']],
                   capture_output=True,text=True,timeout=900)
  if r.returncode:print('빈 마스크 자동 채우기 실패(대상 조회): '+r.stderr.strip()[-800:],flush=True);return
  src=json.loads(r.stdout)
  if src.get('skipped'):print('빈 마스크 자동 채우기 건너뜀: '+src['skipped'],flush=True);return
  if not src['jobs']:print('빈 마스크 자동 채우기: 채울 프레임이 없습니다.',flush=True);return
  empty=sum(sum(1 for a in j['areas'] if a<FILL_MIN_PX) for j in src['jobs'])
  print(f'빈 마스크 자동 채우기: 카메라·대상 {len(src["jobs"])}곳 · 빈 프레임 {empty}개 검사',flush=True)
  rec=_pre_matches(src)
  if rec is not None:
   print('빈 마스크 자동 채우기: SAM3 계산 때 같은 모델로 미리 찾아 둔 결과를 저장합니다(SAM3 다시 띄우지 않음).',flush=True)
   out=Path(src['pre']);resp=rec
  else:
   if src.get('pre'):print('빈 마스크 자동 채우기: 미리 계산한 결과가 지금 마스크와 달라 다시 계산합니다.',flush=True)
   env,cwd=sam_env(cfg)
   fill={'type':'fill','jobs':src['jobs'],'out':str(out),'min_px':FILL_MIN_PX,'gap':FILL_GAP}
   with (gpu() if gpu else contextlib.nullcontext()),(ROOT/'sam_fill.log').open('ab') as log:
    p=subprocess.run([env['KP_PY_SAM3'],str(ROOT/'sam_wand_server.py')],input=json.dumps(fill)+'\n',cwd=cwd,env=env,
                     stdout=subprocess.PIPE,stderr=log,text=True,timeout=3600)
   lines=[l for l in p.stdout.splitlines() if l.strip().startswith('{')]
   resp=json.loads(lines[-1]) if len(lines)>=2 else {'ok':False,'error':'SAM3 응답 없음 (worker/sam_fill.log 확인)'}
  if not resp.get('ok'):print('빈 마스크 자동 채우기 실패(SAM3 결과는 그대로): '+str(resp.get('error'))[:500],flush=True);return
  a=subprocess.run([cfg['control_python'],str(ROOT/'mask_editor.py'),'apply_fill','--config',str(CONFIG),'--episode',req['episode']],
                   input=json.dumps({'out':str(out),'min_px':FILL_MIN_PX}),capture_output=True,text=True,timeout=1800)
  if a.returncode:print('빈 마스크 자동 채우기 실패(저장): '+a.stderr.strip()[-800:],flush=True);return
  v=json.loads(a.stdout);left=sum(j['not_found']+j['no_anchor'] for j in resp['jobs'])
  print(f"빈 마스크 자동 채우기 완료: 빈 프레임 {empty}개 중 {v['saved']}개 저장(손 {v.get('hand',0)} · 물체 {v.get('object',0)}) · 못 채움 {left}개(검출 없음·이웃 마스크 없음)",flush=True)
 except Exception as e:print('빈 마스크 자동 채우기 실패(SAM3 결과는 그대로): '+repr(e),flush=True)
 finally:
  shutil.rmtree(out,ignore_errors=True)
  if src.get('pre'):shutil.rmtree(src['pre'],ignore_errors=True)  # 미리 계산한 결과는 한 번만 씁니다
def write(path,data):
 tmp=path.with_name(path.name+'.'+uuid.uuid4().hex+'.tmp');tmp.write_text(json.dumps(data,indent=2));os.replace(tmp,path)
def folder(req):
 if req.get('stage') not in STAGES:raise ValueError('Unknown stage')
 if not re.fullmatch('ep_[A-Za-z0-9_]+',req.get('episode','')):raise ValueError('Invalid episode')
 if not isinstance(req.get('run_id'),str) or not 1<=len(req['run_id'])<=250:raise ValueError('Invalid run')
 if len(req.get('sam_prompt',''))>200 or req.get('sam_scene','2d')!='2d':raise ValueError('Invalid SAM settings')
 # Optional object mode; absent keys keep the original request (and job folder) unchanged.
 # bbox_track은 sam_object_bboxes, point_track은 sam_object_points만 함께 와야 합니다.
 mode=req.get('sam_object_mode');need={'bbox_track':'sam_object_bboxes','point_track':'sam_object_points'}
 if ('sam_object_mode' in req and mode not in need) or any((k in req)!=(mode==m) for m,k in need.items()):raise ValueError('Invalid SAM object mode')
 # adopt(MANO 이관 받기)만 transfer_from(pc1~6)·transfer_key(원본 실행 키)를 함께 받습니다.
 if (req['stage']=='adopt')!=('transfer_from' in req) or ('transfer_from' in req)!=('transfer_key' in req):raise ValueError('Invalid transfer request')
 if 'transfer_from' in req and (not re.fullmatch('pc[1-6]',str(req['transfer_from'])) or not re.fullmatch('[0-9a-f]{24}',str(req['transfer_key']))):raise ValueError('Invalid transfer source')
 if 'result_pc' in req and (req['stage']!='publish' or not re.fullmatch('pc[1-6]',str(req['result_pc']))):raise ValueError('Invalid result PC')
 # 처리 fps: 15fps 실행만 target_fps=15를 함께 보냅니다. 키가 없으면 30fps(기존 요청·작업 폴더 그대로).
 if 'target_fps' in req and req['target_fps']!=15:raise ValueError('Invalid target fps')
 if 'sam_object_bboxes' in req and len(json.dumps(req['sam_object_bboxes']))>1000:raise ValueError('Invalid SAM object bbox')
 if 'sam_object_points' in req and len(json.dumps(req['sam_object_points']))>6000:raise ValueError('Invalid SAM object points')
 # 손 포인트 방식(선택): sam_hand_mode='point_track'와 sam_hand_points가 함께, 물체 bbox/포인트 추적일 때만 옵니다.
 if ('sam_hand_mode' in req)!=('sam_hand_points' in req) or ('sam_hand_mode' in req and (req['sam_hand_mode']!='point_track' or mode not in need)):raise ValueError('Invalid SAM hand mode')
 if 'sam_hand_points' in req and len(json.dumps(req['sam_hand_points']))>6000:raise ValueError('Invalid SAM hand points')
 # 기준 프레임(테스트 옵션): 물체 포인트 추적일 때만, 카메라 4대의 RAW 프레임 번호 [c1,c2,c3,c4]로 옵니다. 없으면 첫 프레임 기준(기존 요청 그대로).
 if 'sam_seed_raw' in req and (mode!='point_track' or not isinstance(req['sam_seed_raw'],list) or len(req['sam_seed_raw'])!=4 or any(isinstance(v,bool) or not isinstance(v,int) or not 0<=v<1000000 for v in req['sam_seed_raw'])):raise ValueError('Invalid SAM seed frame')
 # SAM3 후 겹침 자동 정리(선택, 이 PC 설정): sam3 단계에만 'object'(물체에서 지우기) 또는 'hand'(손에서 지우기)로 옵니다.
 if 'sam_overlap_clean' in req and (req['stage']!='sam3' or req['sam_overlap_clean'] not in OVERLAP_DROP):raise ValueError('Invalid overlap clean option')
 # SAM3 버전(이 PC 설정): 이전 버전을 골랐을 때만 sam3 단계에 true로 옵니다. 없으면 새 버전(메모리 절약, dags/sam_slim.py).
 if 'sam_stock' in req and (req['stage']!='sam3' or req['sam_stock'] is not True):raise ValueError('Invalid SAM3 version option')
 # SAM3 후 빈 마스크 자동 채우기(이 PC 설정, 기본 켬): sam3 단계에만 true로 옵니다.
 if 'sam_empty_fill' in req and (req['stage']!='sam3' or req['sam_empty_fill'] is not True):raise ValueError('Invalid empty fill option')
 # SAM3 후 손목 경계 자동 정리(이 PC 설정, 기본 켬): sam3 단계에만 true로 옵니다.
 if 'sam_wrist_clean' in req and (req['stage']!='sam3' or req['sam_wrist_clean'] is not True):raise ValueError('Invalid wrist clean option')
 # SAM3 후 손가락 사이 빈틈 자동 채우기(이 PC 설정, 기본 켬): sam3 단계에만 true로 옵니다.
 if 'sam_gap_fill' in req and (req['stage']!='sam3' or req['sam_gap_fill'] is not True):raise ValueError('Invalid gap fill option')
 # SAM3 후 바닥 그림자 자동 지우기(이 PC 설정, 기본 켬): sam3 단계에만 true로 옵니다.
 if 'sam_shadow_cut' in req and (req['stage']!='sam3' or req['sam_shadow_cut'] is not True):raise ValueError('Invalid shadow cut option')
 # 그림자 지우기 기준(이 PC 설정, 피부 밝기 대비 %): 기본값(30)이 아닐 때만 그림자 자동이 켜진 sam3 단계에 옵니다.
 if 'sam_shadow_dark' in req:
  v=req['sam_shadow_dark'];vals=v if isinstance(v,list) and len(v)==4 else [v]
  if req.get('sam_shadow_cut') is not True or any(isinstance(x,bool) or not isinstance(x,int) or not 0<=x<=100 for x in vals):raise ValueError('Invalid shadow cut level')
 return JOBS/hashlib.sha256((req['run_id']+'\0'+req['episode']+'\0'+req['stage']).encode()).hexdigest()[:32]
def status(p):
 st=json.loads((p/'status.json').read_text()) if (p/'status.json').exists() else {'state':'not_started'}
 if st['state'] in ('queued','running') and time.time()-st.get('created',time.time())>20:
  pid=st.get('pid')
  if not pid and (p/'pid').exists():pid=int((p/'pid').read_text())
  # Inspect the exact command to avoid treating a reused PID as this job.
  try:alive=bool(pid and str(p).encode() in (Path('/proc')/str(pid)/'cmdline').read_bytes())
  except (OSError,ValueError):alive=False
  if not alive:
   st={**st,'state':'interrupted','error':'Worker process disappeared; inspect log before retrying'};write(p/'status.json',st)
 # 마법봉 양보(preempt)가 도중에 끊겼으면(시간 초과·재시작) 'preempting'에 영원히 남지 않게 마무리합니다.
 # 정상 양보는 _kill_tree(최대 약 11초) 안에 끝납니다. 프로세스가 아직 살아 있으면 다시 '실행 중'으로, 없으면 시작 전으로 되돌려 이어서 실행합니다.
 if st['state']=='preempting' and time.time()-((st.get('progress') or {}).get('updated') or 0)>PREEMPT_STALE:
  pid=st.get('pid')
  if not pid and (p/'pid').exists():pid=int((p/'pid').read_text())
  try:alive=bool(pid and str(p).encode() in (Path('/proc')/str(pid)/'cmdline').read_bytes())
  except (OSError,ValueError):alive=False
  if alive:st={**st,'state':'running'}
  else:st={'state':'not_started','stage':st.get('stage'),'retry_prepared':time.time(),'preempted_by_wand':True,'queued_at':st.get('queued_at') or st.get('created'),'log':str(p/'job.log'),
           'progress':{'label':PREEMPT_MARK,'updated':time.time()}}
  write(p/'status.json',st)
 return st
def start(req):
 JOBS.mkdir(parents=True,exist_ok=True);p=folder(req);p.mkdir(exist_ok=True)
 with (p/'launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  if (p/'request.json').exists() and json.loads((p/'request.json').read_text())!=req:raise ValueError('Request changed for existing job')
  st=status(p)
  # Waiting is an unsatisfied review condition (exit 75), not an approval.
  if st['state'] not in ('not_started','waiting'):return st
  now=time.time()
  # queued_at: 기다리는 줄에서의 순서(gpu_slots.Line). 마법봉에 양보하고 다시 시작하는 작업은 원래 순서를 지킵니다.
  since=(st.get('queued_at') if st.get('preempted_by_wand') else None) or now
  write(p/'request.json',req);write(p/'status.json',{'state':'queued','stage':req['stage'],'created':now,'queued_at':since,'log':str(p/'job.log')})
  with (p/'job.log').open('ab') as log:
   proc=subprocess.Popen(['/usr/bin/python3',str(__file__),'run',str(p)],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
  (p/'pid').write_text(str(proc.pid))
 return status(p)
def retry(req):
 """Reset a terminal failure only; retain the previous log/status for diagnosis."""
 import shutil
 p=folder(req)
 if not p.exists():return {'state':'not_started'}
 with (p/'launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  if json.loads((p/'request.json').read_text())!=req:raise ValueError('Retry request differs from original')
  st=status(p)
  if st['state']=='not_started':return st
  if st['state'] not in ('failed','interrupted'):raise ValueError('Only failed/interrupted jobs can be retried')
  archive=p/'attempts'/uuid.uuid4().hex;archive.mkdir(parents=True)
  for name in ('request.json','status.json','job.log','pid'):
   if (p/name).exists():shutil.copy2(p/name,archive/name)
  # The existing log is append-only; the archive preserves the exact failed attempt.
  ready={'state':'not_started','stage':req['stage'],'retry_prepared':time.time(),'previous_attempt':str(archive),'log':str(p/'job.log')}
  write(p/'status.json',ready)
  return ready

def rewind(req):
 """앞 단계 다시 실행(UI 재시도가 마스크 재승인으로 바뀐 추적 입력을 감지한 경우): 끝난 작업(성공 포함)을 시작 전으로 되돌립니다.
 실행·대기 중인 작업은 건드리지 않고, 이전 기록은 retry와 같이 attempts/에 보관합니다."""
 import shutil
 p=folder(req)
 if not p.exists():return {'state':'not_started'}
 with (p/'launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  if json.loads((p/'request.json').read_text())!=req:raise ValueError('Retry request differs from original')
  st=status(p)
  if st['state']=='not_started':return st
  if st['state'] in ('queued','running'):raise ValueError('Running jobs cannot be rewound')
  archive=p/'attempts'/uuid.uuid4().hex;archive.mkdir(parents=True)
  for name in ('request.json','status.json','job.log','pid'):
   if (p/name).exists():shutil.copy2(p/name,archive/name)
  ready={'state':'not_started','stage':req['stage'],'retry_prepared':time.time(),'rewound_from':st['state'],'previous_attempt':str(archive),'log':str(p/'job.log')}
  write(p/'status.json',ready)
  return ready

def run(p):
 req=json.loads((p/'request.json').read_text());initial=status(p)
 try:
  # GPU 슬롯(기본 2개) 중 빈 곳을 기다렸다가 잡습니다. 3번째 작업부터는 queued로 대기하며, 먼저 온 순서대로 시작합니다(gpu_slots.Line).
  # GPU를 쓰지 않는 단계(NO_GPU_STAGES)는 슬롯 없이 바로 실행합니다(gpu_slot=None).
  import contextlib
  # SAM3는 RTX 4090에서 한 번에 1개만 실행합니다(gpu_slots.acquire_sam). 순서를 GPU 슬롯보다 먼저 잡으므로
  # 기다리는 SAM3가 슬롯을 차지하지 않고, 다른 단계는 남은 슬롯에서 SAM3와 함께 실행됩니다.
  sam_lock=sam_run=None;since=initial.get('queued_at') or initial.get('created')
  if req['stage'] in NO_GPU_STAGES:lock,slot=None,None
  elif req['stage'] in CPU_SLOT_STAGES:
   from gpu_slots import Line,acquire_cpu
   with Line(ROOT/'gpu_4090_a.lock','cpu',since,req['stage']) as line:
    line.wait();lock,slot=acquire_cpu(ROOT/'gpu_4090_a.lock'),None
  else:
   from gpu_slots import Line,acquire,acquire_sam,mark_sam_queued,mark_sam_running,mark_track_queued
   if req['stage']=='sam3':
    try:uuid=json.loads(CONFIG.read_text()).get('gpu_uuid')
    except (OSError,ValueError):uuid=None
    # 기다리는 동안 'SAM3 대기' 표시를 켜 둡니다 → 추적·3D 단계가 마지막 GPU 자리를 SAM3에 양보(gpu_slots.acquire 설명)
    queued=mark_sam_queued(ROOT/'gpu_4090_a.lock')
    try:
     with Line(ROOT/'gpu_4090_a.lock','sam',since,'sam3') as line:
      line.wait()
      sam_lock=acquire_sam(ROOT/'gpu_4090_a.lock',uuid,waiting=lambda:print('다른 SAM3 작업이 끝나기를 기다립니다(이 GPU는 SAM3를 한 번에 1개만 실행).',flush=True))
      lock,slot=acquire(ROOT/'gpu_4090_a.lock',stage='sam3')
      sam_run=mark_sam_running(ROOT/'gpu_4090_a.lock')
    finally:
     if queued:queued.close()
   else:
    # 추적 우선 모드: 추적이 기다리는 동안 '추적 대기' 표시를 켜 다른 GPU 단계가 빈 자리를 추적에 넘기게 합니다(gpu_slots.acquire).
    track_q=mark_track_queued(ROOT/'gpu_4090_a.lock') if req['stage']=='track' else None
    try:
     with Line(ROOT/'gpu_4090_a.lock','gpu',since,req['stage']) as line:
      line.wait();lock,slot=acquire(ROOT/'gpu_4090_a.lock',yield_to_sam=True,stage=req['stage'])
    finally:
     if track_q:track_q.close()
  with sam_lock or contextlib.nullcontext(),lock or contextlib.nullcontext(),sam_run or contextlib.nullcontext():
   write(p/'status.json',{**initial,'state':'running','started':time.time(),'pid':os.getpid(),'gpu_slot':slot})
   cmd=['/usr/bin/python3',str(ADAPTER),req['stage'],req['episode'],req['run_id'],'--config',str(CONFIG),'--sam-prompt',req.get('sam_prompt',''),'--sam-scene',req.get('sam_scene','2d')]
   if req.get('raw_episode'):cmd.extend(['--raw-episode',req['raw_episode']])
   if req.get('result_pc'):cmd.extend(['--result-pc',req['result_pc']])
   if req.get('transfer_from'):cmd.extend(['--transfer-from',req['transfer_from'],'--transfer-key',req['transfer_key']])
   if req.get('sam_confirmed',False):cmd.append('--sam-confirmed')
   if req.get('target_fps'):cmd.extend(['--fps',str(req['target_fps'])])
   # 최종 저장: NAS results 저장까지만 이 작업에서 하고, 작업 폴더 전체 미러링(수 GB)은 끝난 뒤 백그라운드 업로드로 넘깁니다.
   if req['stage']=='publish':cmd.append('--defer-work-sync')
   if req.get('sam_object_mode')=='point_track':cmd.extend(['--object-mode','point_track','--object-points',json.dumps(req['sam_object_points'])])
   elif req.get('sam_object_mode'):cmd.extend(['--object-mode',req['sam_object_mode'],'--object-bboxes',json.dumps(req['sam_object_bboxes'])])
   if req.get('sam_hand_mode')=='point_track':cmd.extend(['--hand-points',json.dumps(req['sam_hand_points'])])
   if req.get('sam_seed_raw'):cmd.extend(['--seed-raw',json.dumps(req['sam_seed_raw'])])
   print('WORKER stage='+req['stage']+' episode='+req['episode']+' run='+req['run_id']+' gpu_slot='+('-' if slot is None else str(slot)),flush=True)
   sys.path.insert(0,str(ADAPTER.parent))
   from pipeline_progress import parse
   env=os.environ.copy();env['PYTHONUNBUFFERED']='1'
   fds=tuple(f.fileno() for f in (lock,sam_lock) if f)
   # 어댑터가 GPU 계산을 끝내면(손·물체 포인트 실행) KAIST_GPU_RELEASE를 출력하고 넘겨받은 fd를 닫습니다 → 여기서도 닫아 자리를 돌려줌.
   env['KAIST_LOCK_FDS']=','.join(map(str,fds))
   env['KAIST_SAM_SLIM']='0' if req.get('sam_stock') else '1'
   if req['stage']=='sam3':print('SAM3 버전: '+('이전 버전' if req.get('sam_stock') else '새 버전(GPU 메모리 절약)'),flush=True)
   if req['stage']=='sam3' and req.get('sam_empty_fill'):env['KAIST_SAM_EMPTY_FILL']='1'  # SAM3 프로세스 안에서 채우기도 계산
   else:env.pop('KAIST_SAM_EMPTY_FILL',None)
   nonlocal_state={'released':False}
   def give_back(label):
    nonlocal_state['released']=True
    for f in (lock,sam_lock,sam_run):
     if f:f.close()
    write(p/'status.json',{**status(p),'gpu_slot':None,'progress':{'label':label,'updated':time.time()}})
   with subprocess.Popen(cmd,pass_fds=fds,env=env,stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT,text=True,errors='replace',bufsize=1) as proc:
    last_update=0;previous=None
    for line in proc.stdout:
     if line.strip()=='KAIST_GPU_RELEASE' and req['stage']=='sam3':
      if not nonlocal_state['released']:
       give_back('SAM3 계산 끝 · 결과 설치·마스크 변환(CPU, GPU 반납)')
       print('SAM3 GPU 계산이 끝나 GPU 자리를 돌려줬습니다(결과 설치·마스크 변환·자동 정리는 CPU로 이어서 함, 다음 SAM3 바로 시작 가능).',flush=True)
      continue
     print(line,end='',flush=True)
     progress=parse(line)
     if progress is not None:
      now=time.time()
      key=(progress['label'],progress.get('total'))
      if key!=previous or now-last_update>=1 or progress.get('done')==progress.get('total'):
       write(p/'status.json',{**status(p),'progress':{**progress,'updated':now}})
       if progress.get('total') is not None:
        print(f"[진행] {req['stage']} · {progress['label']} · {progress['done']} / {progress['total']} {progress['unit']} ({progress['percent']}%)",flush=True)
       last_update=now;previous=key
    result=proc
    proc.wait()
   # 순서: 빈 마스크 채우기 → 바닥 그림자 지우기 → 손목 경계 정리 → 손가락 사이 빈틈 채우기 → 겹침 정리
   # (손목을 먼저 잘라야 잘린 팔뚝 옆 빈틈이 생기고, 빈틈은 물체로만 채우므로 마지막 겹침 정리와 충돌하지 않습니다).
   if req['stage']=='sam3' and result.returncode==0 and req.get('sam_empty_fill'):
    def regain():
     # 자리를 이미 돌려준 뒤 미리 계산한 채우기를 쓸 수 없을 때만: 다른 SAM3와 같은 순서로 잠깐 다시 잡습니다.
     from gpu_slots import acquire,acquire_sam,mark_sam_queued
     try:uuid_=json.loads(CONFIG.read_text()).get('gpu_uuid')
     except (OSError,ValueError):uuid_=None
     q_=mark_sam_queued(ROOT/'gpu_4090_a.lock')
     try:
      s_=acquire_sam(ROOT/'gpu_4090_a.lock',uuid_,waiting=lambda:print('빈 마스크 채우기: 다른 SAM3가 끝나기를 기다립니다.',flush=True))
      l_,_=acquire(ROOT/'gpu_4090_a.lock',stage='sam3')
     finally:
      if q_:q_.close()
     stack=contextlib.ExitStack()
     for f in (l_,s_):
      if f:stack.enter_context(f)
     return stack
    empty_fill_auto(req,gpu=regain if nonlocal_state['released'] else None)
   if req['stage']=='sam3' and result.returncode==0 and not nonlocal_state['released'] and any(req.get(k) for k in ('sam_wrist_clean','sam_gap_fill','sam_overlap_clean','sam_shadow_cut')):
    # 아래 정리들은 CPU만 씁니다. GPU 자리·SAM3 자리를 여기서 돌려줘 다음 SAM3가 바로 시작하게 합니다
    # (12-04 측정: 자리를 쥔 채 정리하면 SAM3 한 건마다 약 90초씩 다음 SAM3가 기다렸음). 성공 기록은 정리가 끝난 뒤라
    # 검수 화면은 지금처럼 정리된 마스크로 열립니다. 잠금은 열린 파일에 붙어 있어 닫으면 바로 풀립니다(SAM3 프로세스는 이미 끝남).
    give_back('SAM3 후 자동 정리(CPU, GPU 반납)')
    print('SAM3 후 자동 정리는 CPU만 쓰므로 GPU 자리를 돌려줬습니다(다음 SAM3가 바로 시작할 수 있음).',flush=True)
   # 손 윤곽을 먼저 확정(그림자)한 뒤 윤곽 모양을 쓰는 손목 정리·손 경계까지 물체를 채우는 빈틈 채우기, 마지막에 겹침 정리.
   if req['stage']=='sam3' and result.returncode==0 and req.get('sam_shadow_cut'):shadow_auto(req)
   if req['stage']=='sam3' and result.returncode==0 and req.get('sam_wrist_clean'):wrist_auto(req)
   if req['stage']=='sam3' and result.returncode==0 and req.get('sam_gap_fill'):gap_auto(req)
   if req['stage']=='sam3' and result.returncode==0 and req.get('sam_overlap_clean'):overlap_auto(req)
   write(p/'status.json',{**status(p),'state':{0:'success',75:'waiting'}.get(result.returncode,'failed'),'returncode':result.returncode,'finished':time.time()})
   if req['stage']=='publish' and result.returncode==0:
    # 최종 결과는 이미 NAS results에 검증 저장됐습니다. 작업 폴더 미러링·로컬 정리는 별도 프로세스가 이어서 합니다(상태: jobs/_nas_sync/<ep>).
    try:
     sync_start({'episode':req['episode']},auto=True)
     print('작업 폴더 NAS 업로드를 백그라운드로 시작했습니다(끝나면 로컬 작업 파일 정리). 상태: '+str(SYNC/req['episode']/'sync.log'),flush=True)
    except Exception as e:print('작업 폴더 NAS 업로드를 시작하지 못했습니다. 목록의 NAS 올리기로 다시 올려 주세요:',e,flush=True)
 except Exception:
  traceback.print_exc();write(p/'status.json',{**status(p),'state':'failed','finished':time.time(),'error':'Worker execution failed; inspect job.log'})

# ---- 강제 종료 (UI "강제 종료": 동시 실행 자리를 비우기 위해 이 실행의 Worker 작업을 끝냅니다) ----
STAGE_ORDER=['prepare_raw','sam_settings_ready','sam3','mask_approved','preflight','track','tracking_approved','prepare_reconstruction','reconstruct','hands','validate','publish']
STOP_MARK='사용자가 강제 종료했습니다.'
def _check_ids(req):
 if not re.fullmatch('ep_[A-Za-z0-9_]+',req.get('episode','')):raise ValueError('Invalid episode')
 if not isinstance(req.get('run_id'),str) or not 1<=len(req['run_id'])<=250:raise ValueError('Invalid run')
def _job_dir(run_id,episode,stage):
 return JOBS/hashlib.sha256((run_id+'\0'+episode+'\0'+stage).encode()).hexdigest()[:32]
def _children():
 kids={}
 for d in Path('/proc').iterdir():
  if not d.name.isdigit():continue
  try:ppid=int((d/'stat').read_text().rsplit(')',1)[1].split()[1])
  except (OSError,ValueError,IndexError):continue
  kids.setdefault(ppid,[]).append(int(d.name))
 return kids
def _tree(pid):
 kids=_children();out=[pid];i=0
 while i<len(out):out.extend(kids.get(out[i],[]));i+=1
 return out
def _alive(pid):
 try:
  # 좀비(Z)는 이미 끝난 프로세스로 봅니다.
  return (Path('/proc')/str(pid)/'stat').read_text().rsplit(')',1)[1].split()[0]!='Z'
 except (OSError,IndexError):return False
def _kill_tree(pid,wait=8.0):
 import signal
 procs=_tree(pid)
 for sig in (signal.SIGTERM,signal.SIGKILL):
  for q in procs:
   try:os.kill(q,sig)
   except ProcessLookupError:pass
  deadline=time.time()+(wait if sig==signal.SIGTERM else 3)
  while time.time()<deadline and any(_alive(q) for q in procs):time.sleep(0.2)
  if not any(_alive(q) for q in procs):return True
  procs=[q for q in procs if _alive(q)]+[c for q in procs for c in _tree(q)[1:]]
 return not any(_alive(q) for q in procs)
def stop(req):
 """이 실행(run_id)·에피소드의 대기/실행 중 단계를 프로세스 트리째 종료하고 interrupted로 기록합니다.
 interrupted는 기존 '실패 단계 다시 실행'으로 이어서 실행할 수 있습니다."""
 _check_ids(req);stopped=[];stages=req.get('stages') or STAGE_ORDER
 if any(s not in STAGES for s in stages):raise ValueError('Unknown stage')
 for stage in stages:
  p=_job_dir(req['run_id'],req['episode'],stage)
  if not (p/'status.json').exists():continue
  with (p/'launch.lock').open('a') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX)
   st=status(p)
   if st['state'] not in ('queued','running'):continue
   pid=st.get('pid')
   if not pid and (p/'pid').exists():pid=int((p/'pid').read_text())
   try:mine=bool(pid and str(p).encode() in (Path('/proc')/str(pid)/'cmdline').read_bytes())
   except OSError:mine=False
   done=_kill_tree(int(pid)) if mine else True
   if not done:raise RuntimeError('프로세스를 종료하지 못했습니다: '+stage)
   write(p/'status.json',{**status(p),'state':'interrupted','error':STOP_MARK,'stopped_by_user':True,'finished':time.time()})
   with (p/'job.log').open('a') as log:log.write('\n[강제 종료] '+time.strftime('%Y-%m-%d %H:%M:%S')+' '+STOP_MARK+'\n')
   stopped.append(stage)
 return {'stopped':stopped}

# ---- 마법봉 우선 (검수 화면 마법봉이 GPU 메모리가 모자랄 때 worker_service가 부름) ----
PREEMPT_STALE=90  # 이 시간(초)이 지나도 'preempting'이면 양보가 도중에 끊긴 것으로 봅니다
PREEMPT_MARK='마법봉에 GPU를 양보하려고 멈췄습니다. 마법봉을 다 쓰면 이어서 실행합니다(끝난 구간은 건너뜀).'
def preempt(req):
 """GPU를 쥐고 실행 중인 작업 중 가장 늦게 시작한 것(잃는 계산이 가장 적은 것) 하나를 프로세스 트리째 끝내고
 시작 전(not_started)으로 되돌립니다. 이전 기록은 retry처럼 attempts/에 보관합니다. 단계 결과 폴더는 그대로 두므로
 OOM 등으로 끊긴 뒤 다시 실행할 때처럼 단계 스크립트가 _resume 기록으로 끝난 구간을 건너뛰고 이어서 합니다. Airflow(direct_worker.poll·MANO 일괄)는
 다음 확인 때 jobs/start로 다시 시작하고, 마법봉이 GPU를 쓰는 동안은 gpu_slots가 그 작업을 기다리게 합니다.
 req.stages가 있으면 그 단계만 고릅니다(RTX 5090에서 SAM 자리가 모자랄 때 sam3만). GPU를 이미 돌려준 작업(gpu_slot=None)은 건너뜁니다."""
 import shutil
 only=set(req.get('stages') or [])
 if any(s not in STAGES for s in only):raise ValueError('Unknown stage')
 found=[]
 for p in JOBS.iterdir() if JOBS.is_dir() else []:
  if not p.is_dir() or p.name.startswith('_') or not (p/'status.json').exists():continue
  st=status(p)
  if st['state']!='running' or st.get('gpu_slot') is None or (only and st.get('stage') not in only):continue
  found.append((st.get('started',0),p))
 for _,p in sorted(found,key=lambda x:x[0],reverse=True):
  with (p/'launch.lock').open('a') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX)
   st=status(p)
   if st['state']!='running' or st.get('gpu_slot') is None:continue
   pid=st.get('pid')
   if not pid and (p/'pid').exists():pid=int((p/'pid').read_text())
   try:mine=bool(pid and str(p).encode() in (Path('/proc')/str(pid)/'cmdline').read_bytes())
   except (OSError,ValueError):mine=False
   if not mine:continue
   # 끝내는 동안 status()가 'interrupted'(실패)로 적지 않도록 먼저 'preempting'으로 바꿉니다(Airflow는 대기로 봅니다).
   write(p/'status.json',{**st,'state':'preempting','progress':{'label':'마법봉에 GPU를 양보하는 중','updated':time.time()}})
   if not _kill_tree(int(pid)):
    write(p/'status.json',{**st,'state':'interrupted','error':'마법봉 양보 중 프로세스를 종료하지 못했습니다.','finished':time.time()})
    raise RuntimeError('프로세스를 종료하지 못했습니다: '+st.get('stage',''))
   with (p/'job.log').open('a') as log:log.write('\n[마법봉 우선] '+time.strftime('%Y-%m-%d %H:%M:%S')+' '+PREEMPT_MARK+'\n')
   archive=p/'attempts'/uuid.uuid4().hex;archive.mkdir(parents=True)
   for name in ('request.json','status.json','job.log','pid'):
    if (p/name).exists():shutil.copy2(p/name,archive/name)
   write(p/'status.json',{'state':'not_started','stage':st.get('stage'),'retry_prepared':time.time(),'preempted_by_wand':True,'queued_at':st.get('queued_at') or st.get('created'),
                          'previous_attempt':str(archive),'log':str(p/'job.log'),'progress':{'label':PREEMPT_MARK,'updated':time.time()}})
   r=json.loads((p/'request.json').read_text())
   return {'preempted':{'stage':st.get('stage'),'episode':r.get('episode'),'run_id':r.get('run_id')}}
 return {'preempted':None}

GATE_STAGES=('sam_settings_ready','mask_approved','tracking_approved')  # 검수·설정 확인(몇 초): 강제 업데이트도 건드리지 않습니다
def stop_all(req):
 """강제 업데이트: 이 Worker의 대기·실행 중인 단계 작업을 모두 종료하고 '사용자 강제 종료'(interrupted)로 기록합니다.
 모든 프로세스에 한꺼번에 SIGTERM → 8초 → SIGKILL 하므로 작업 수와 관계없이 약 11초 안에 끝납니다.
 단계 초기화(_reset)·NAS 업로드(_nas_sync)는 재시작이 끊습니다(다시 하면 이어서/처음부터 안전하게 진행)."""
 import signal
 found=[]
 for p in JOBS.iterdir() if JOBS.is_dir() else []:
  if not p.is_dir() or p.name.startswith('_') or not (p/'status.json').exists():continue
  st=status(p)
  if st['state'] not in ('queued','running') or st.get('stage') in GATE_STAGES:continue
  pid=st.get('pid')
  if not pid and (p/'pid').exists():pid=int((p/'pid').read_text())
  try:mine=bool(pid and str(p).encode() in (Path('/proc')/str(pid)/'cmdline').read_bytes())
  except (OSError,ValueError):mine=False
  found.append((p,_tree(int(pid)) if mine else []))
 procs=[q for _,tree in found for q in tree]
 for sig,wait in ((signal.SIGTERM,8),(signal.SIGKILL,3)):
  for q in procs:
   try:os.kill(q,sig)
   except ProcessLookupError:pass
  deadline=time.time()+wait
  while time.time()<deadline and any(_alive(q) for q in procs):time.sleep(0.2)
  procs=[q for q in procs if _alive(q)]
  if not procs:break
 stopped=[];left=[]
 for p,tree in found:
  req_=json.loads((p/'request.json').read_text()) if (p/'request.json').exists() else {}
  name=f"{req_.get('episode',p.name)} {req_.get('stage','')}".strip()
  if any(_alive(q) for q in tree):left.append(name);continue
  with (p/'launch.lock').open('a') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX)
   write(p/'status.json',{**status(p),'state':'interrupted','error':STOP_MARK+' (강제 업데이트)','stopped_by_user':True,'finished':time.time()})
  with (p/'job.log').open('a') as log:log.write('\n[강제 종료] '+time.strftime('%Y-%m-%d %H:%M:%S')+' 관리자 강제 업데이트\n')
  stopped.append(name)
 return {'stopped':stopped,'left':left}

def skip(req):
 """아직 시작 전인 단계를 '사용자 강제 종료'로 기록합니다(MANO 일괄 실행이 이 에피소드를 건너뜀).
 기존 다시 실행(retry)으로 되돌릴 수 있도록 request.json도 같은 형식으로 남깁니다."""
 JOBS.mkdir(parents=True,exist_ok=True);p=folder(req);p.mkdir(exist_ok=True)
 with (p/'launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  if (p/'request.json').exists() and json.loads((p/'request.json').read_text())!=req:raise ValueError('Request changed for existing job')
  st=status(p)
  if st['state']!='not_started':return st
  write(p/'request.json',req)
  st={'state':'interrupted','stage':req['stage'],'created':time.time(),'finished':time.time(),'error':STOP_MARK,'stopped_by_user':True,'log':str(p/'job.log')}
  write(p/'status.json',st)
  with (p/'job.log').open('a') as log:log.write('[강제 종료] '+time.strftime('%Y-%m-%d %H:%M:%S')+' 시작 전 단계를 건너뜁니다.\n')
  return st

# ---- NAS 업로드 (UI "NAS에 올리기": 지금 작업 폴더의 에피소드를 NAS work/<pc>에 미러링) ----
SYNC=JOBS/'_nas_sync'
def _sync_dir(req):
 if not re.fullmatch('ep_[A-Za-z0-9_]+',req.get('episode','')):raise ValueError('Invalid episode')
 return SYNC/req['episode']
def sync_status(req):
 d=_sync_dir(req)
 if not (d/'status.json').exists():return {'state':'not_started','episode':req['episode']}
 st=json.loads((d/'status.json').read_text())
 if st['state']=='running':
  pid=st.get('pid')
  try:alive=bool(pid and b'sync-run' in (Path('/proc')/str(pid)/'cmdline').read_bytes())
  except OSError:alive=False
  if not alive and time.time()-st.get('started',0)>20:
   st={**st,'state':'failed','error':'업로드 프로세스가 중단되었습니다. 다시 올려 주세요.'};write(d/'status.json',st)
 return st
SYNC_AUTO_TRIES=3  # 최종 저장 뒤 자동 업로드가 실패·중단됐을 때 다시 시도하는 최대 횟수
def sync_start(req,auto=False,tries=1):
 """auto=True: 최종 저장(publish)이 끝난 뒤 자동으로 시작한 업로드. 실패·중단되면 다음 자동 업로드가 시작될 때 다시 시도합니다."""
 d=_sync_dir(req);d.mkdir(parents=True,exist_ok=True)
 with (d/'launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  st=sync_status(req)
  if st['state']=='running':return st
  base={'state':'running','episode':req['episode'],'started':time.time(),**({'auto':True,'tries':tries} if auto else {})}
  write(d/'status.json',base)
  with (d/'sync.log').open('ab') as log:
   proc=subprocess.Popen(['/usr/bin/python3',str(__file__),'sync-run',req['episode']],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
  write(d/'status.json',{**base,'pid':proc.pid})
 return sync_status(req)
def _sync_resume_auto(skip):
 """실패·중단된 자동 업로드(최종 저장은 끝났지만 작업 폴더가 로컬에 남은 에피소드)를 다시 시작합니다."""
 for d in sorted(SYNC.iterdir()) if SYNC.is_dir() else []:
  if d.name==skip or not (d/'status.json').is_file():continue
  try:
   st=sync_status({'episode':d.name})
   if st.get('auto') and st['state']=='failed' and st.get('tries',1)<SYNC_AUTO_TRIES:
    sync_start({'episode':d.name},auto=True,tries=st.get('tries',1)+1)
    print('이전에 끝내지 못한 자동 업로드를 다시 시작:',d.name,flush=True)
  except (OSError,ValueError) as e:print('자동 업로드 다시 시작 건너뜀:',d.name,e,flush=True)
def _active_jobs():
 """실행 중(queued/running)인 단계 작업들의 {'episode','state'}. 업로드 후 로컬 삭제 전 확인용."""
 for p in JOBS.iterdir() if JOBS.is_dir() else []:
  if p.name.startswith('_') or not (p/'request.json').is_file():continue
  try:
   if json.loads((p/'status.json').read_text()).get('state') not in ('queued','running'):continue
   yield {'episode':json.loads((p/'request.json').read_text()).get('episode'),'state':status(p)['state']}
  except (OSError,ValueError):continue
def sync_run(episode):
 d=_sync_dir({'episode':episode});first=json.loads((d/'status.json').read_text());started=first.get('started',time.time())
 keep={k:first[k] for k in ('auto','tries') if k in first}
 print('NAS 업로드 시작:',episode,time.strftime('%Y-%m-%d %H:%M:%S'),flush=True)
 try:
  sys.path.insert(0,str(ADAPTER.parent))
  import sync_work
  cfg=json.loads(CONFIG.read_text())
  if keep.get('auto'):_sync_resume_auto(episode)
  # 업로드는 한 번에 하나씩: 여러 에피소드가 동시에 올리면 NAS 회선을 나눠 쓸 뿐 빨라지지 않습니다. 기다리는 동안에도 상태는 running입니다.
  queue=(SYNC/'upload.lock').open('a')
  try:fcntl.flock(queue,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:
   print('다른 에피소드 업로드가 끝나기를 기다립니다.',flush=True);fcntl.flock(queue,fcntl.LOCK_EX)
   print('업로드 차례:',episode,time.strftime('%Y-%m-%d %H:%M:%S'),flush=True)
  # 낮 시간대 업로드 속도 제한(이 PC에 config/nas_upload_limit.json이 있을 때만). 형식은 sync_work.upload_limit 참고.
  try:limit=json.loads((CONFIG.parent/'nas_upload_limit.json').read_text())
  except (OSError,ValueError):limit=None
  rec=sync_work.sync_episode(cfg,episode,lambda m:print(m,flush=True),**({'limit':limit} if isinstance(limit,dict) else {}))
  # 최종 저장까지 끝난 에피소드면 업로드 후 로컬 사본을 지웁니다(진행 중인 단계 작업이 있으면 유지).
  deleted=[]
  if any(s.get('state') in ('queued','running') and s.get('episode')==episode for s in _active_jobs()):
   print('로컬 작업 파일 유지:',episode,'— 이 에피소드의 단계 작업이 실행 중입니다.',flush=True)
  else:
   try:deleted=sync_work.purge_local(cfg,episode,rec,lambda m:print(m,flush=True))
   except Exception as e:print('로컬 작업 파일 삭제 건너뜀:',e,flush=True)
  write(d/'status.json',{**keep,'state':'success','episode':episode,'started':started,'pid':os.getpid(),'finished':time.time(),
                         'bytes':rec.get('bytes'),'paths':rec.get('paths'),'destination':rec.get('destination'),'local_deleted':deleted})
 except Exception as e:
  traceback.print_exc()
  write(d/'status.json',{**keep,'state':'failed','episode':episode,'started':started,'pid':os.getpid(),'finished':time.time(),'error':str(e)[-600:]})

# ---- 단계 초기화 (UI '단계 초기화 · 다시 실행'): 끝난 실행의 한 단계부터 결과를 보관하고 작업을 시작 전으로 되돌립니다 ----
# NAS에서 작업 폴더를 되돌려 받을 수 있어(수 GB) 업로드처럼 별도 프로세스로 실행하고 reset-status로 확인합니다.
# 결과 보관 규칙은 dags/stage_reset.py, Airflow 단계 재실행은 UI가 이 작업이 끝난 뒤 요청합니다.
RESET=JOBS/'_reset'
RESET_STARTS=('prepare_raw','sam3','preflight','prepare_reconstruction','hands','validate','publish')
def _reset_dir(req):
 _check_ids(req)
 return RESET/hashlib.sha256((req['run_id']+'\0'+req['episode']).encode()).hexdigest()[:32]
def reset_status(req):
 d=_reset_dir(req)
 if not (d/'status.json').exists():return {'state':'not_started','episode':req['episode']}
 st=json.loads((d/'status.json').read_text())
 if st['state']=='running':
  pid=st.get('pid')
  try:alive=bool(pid and b'reset-run' in (Path('/proc')/str(pid)/'cmdline').read_bytes())
  except OSError:alive=False
  if not alive and time.time()-st.get('started',0)>20:
   st={**st,'state':'failed','error':'초기화 프로세스가 중단되었습니다. 로그를 확인하고 다시 시도하세요.'};write(d/'status.json',st)
 return st
def _run_stages(req):
 return STAGE_ORDER[STAGE_ORDER.index(req['start']):]
def reset_start(req):
 if req.get('start') not in RESET_STARTS:raise ValueError('초기화할 수 없는 단계입니다.')
 d=_reset_dir(req);d.mkdir(parents=True,exist_ok=True)
 with (d/'launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  st=reset_status(req)
  if st['state']=='running':return st
  for stage in _run_stages(req):
   p=_job_dir(req['run_id'],req['episode'],stage)
   if p.exists() and status(p)['state'] in ('queued','running'):raise ValueError(stage+' 단계가 실행 중입니다. 끝나거나 강제 종료한 뒤 초기화하세요.')
  clean={'episode':req['episode'],'run_id':req['run_id'],'start':req['start']}
  # MANO 재피팅(원격 명령 mano_refit): 3D 결과는 그대로 두고 MANO 피팅부터만 지금 코드로 다시 고정합니다(stage_reset.refit_pin).
  if req.get('refit') is True:
   if req['start']!='hands':raise ValueError('MANO 재피팅은 MANO 피팅부터만 할 수 있습니다.')
   clean['refit']=True
  write(d/'request.json',clean);write(d/'status.json',{'state':'running',**clean,'started':time.time()})
  with (d/'reset.log').open('ab') as log:
   proc=subprocess.Popen(['/usr/bin/python3',str(__file__),'reset-run',str(d)],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
  write(d/'status.json',{'state':'running',**clean,'started':time.time(),'pid':proc.pid})
 return reset_status(req)
def drift(req):
 """이 실행의 고정 기록(identity.json)이 지금 코드와 다른지 확인합니다(읽기만). MANO 일괄 실행이 업데이트 전 대기열을 고릅니다."""
 _check_ids(req)
 sys.path.insert(0,str(ADAPTER.parent))
 import stage_reset
 return stage_reset.drift_report(json.loads(CONFIG.read_text()),req['episode'],req['run_id'])
def reset_run(d):
 import contextlib,shutil
 req=json.loads((d/'request.json').read_text());started=json.loads((d/'status.json').read_text()).get('started',time.time())
 base={**req,'started':started,'pid':os.getpid()}
 print('단계 초기화 시작:',req['episode'],req['start'],'부터',time.strftime('%Y-%m-%d %H:%M:%S'),flush=True)
 try:
  sys.path.insert(0,str(ADAPTER.parent))
  import stage_reset
  cfg=json.loads(CONFIG.read_text())
  # NAS에서 되돌려 받기는 잠금 없이 먼저 합니다(오래 걸림). 결과 이동·작업 되돌리기는 단계 작업 시작 잠금을 모두 잡고 합니다.
  stage_reset.sync_work.restore_local(cfg,req['episode'],lambda m:print(m,flush=True),skip_pcd=req.get('refit') is True)   # 재피팅은 3D 점군을 받지 않음
  with contextlib.ExitStack() as stack:
   jobs=[]
   for stage in _run_stages(req):
    p=_job_dir(req['run_id'],req['episode'],stage)
    if not p.exists():continue
    fcntl.flock(stack.enter_context((p/'launch.lock').open('a')),fcntl.LOCK_EX)
    st=status(p)
    if st['state'] in ('queued','running'):raise RuntimeError(stage+' 단계가 실행 중이라 초기화를 중단했습니다(변경 없음).')
    jobs.append((p,stage,st))
   locks=Path(cfg['project_dir'])/'99_history/locks';locks.mkdir(parents=True,exist_ok=True)
   ep_lock=stack.enter_context((locks/f"{req['episode']}.lock").open('a'))
   fcntl.flock(ep_lock,fcntl.LOCK_EX)  # 같은 에피소드의 검수 저장이 끝날 때까지 기다립니다.
   record=stage_reset.reset_outputs(cfg,req['episode'],req['run_id'],req['start'],lambda m:print(m,flush=True),refit=req.get('refit') is True)
   rewound=[]
   for p,stage,st in jobs:
    if st['state']=='not_started':continue
    archive=p/'attempts'/uuid.uuid4().hex;archive.mkdir(parents=True)
    for name in ('request.json','status.json','job.log','pid'):
     if (p/name).exists():shutil.copy2(p/name,archive/name)
    (p/'pid').unlink(missing_ok=True)
    write(p/'status.json',{'state':'not_started','stage':stage,'retry_prepared':time.time(),'reset_from':req['start'],'rewound_from':st['state'],'previous_attempt':str(archive),'log':str(p/'job.log')})
    rewound.append(stage)
  print('작업 상태 되돌림:',', '.join(rewound) or '없음',flush=True)
  write(d/'status.json',{**base,'state':'success','finished':time.time(),'rewound':rewound,'archive':record['archive'],
                         'moved':record['moved'],'restored':record['restored_from_nas'],'published_result':record['published_result'],'repinned':record['repinned']})
 except Exception as e:
  traceback.print_exc()
  write(d/'status.json',{**base,'state':'failed','finished':time.time(),'error':str(e)[-600:]})

# ---- SAM3 분할 대상 저장 (UI 'SAM3 설정 대기' → 이어서 실행) ----
# RAW 전처리만 하고 sam_settings_ready에서 기다리는 실행에, 파이프라인의 sam_local_setup.approve_only로
# 03_prepared/<ep>/sam3_settings.json 을 저장합니다. 다음 확인 때 sam_settings_ready가 통과하고 SAM3가 시작됩니다.
# ---- 에피소드 작업 데이터 삭제 (UI 3D 복원 일괄 실행 대기 목록의 '⊘ 제거') ----
# 이 PC 작업 폴더와 NAS 작업 사본의 이 에피소드만 바로 지웁니다(RAW 원본·NAS 최종 결과는 그대로, dags/episode_purge.py).
# NAS 삭제가 오래 걸릴 수 있어 업로드처럼 별도 프로세스로 실행하고 purge-status로 확인합니다.
PURGE=JOBS/'_purge'
def _purge_dir(req):
 if not re.fullmatch('ep_[A-Za-z0-9_]+',req.get('episode','')):raise ValueError('Invalid episode')
 return PURGE/req['episode']
def purge_status(req):
 d=_purge_dir(req)
 if not (d/'status.json').exists():return {'state':'not_started','episode':req['episode']}
 st=json.loads((d/'status.json').read_text())
 if st['state']=='running':
  pid=st.get('pid')
  try:alive=bool(pid and b'purge-run' in (Path('/proc')/str(pid)/'cmdline').read_bytes())
  except OSError:alive=False
  if not alive and time.time()-st.get('started',0)>20:
   st={**st,'state':'failed','error':'삭제 프로세스가 중단되었습니다. 다시 시도하세요.'};write(d/'status.json',st)
 return st
def purge_start(req):
 d=_purge_dir(req);ep=req['episode'];d.mkdir(parents=True,exist_ok=True)
 with (d/'launch.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX)
  st=purge_status(req)
  if st['state']=='running':return st
  if any(s.get('episode')==ep and s.get('state') in ('queued','running') for s in _active_jobs()):raise ValueError('이 에피소드의 단계 작업이 실행 중입니다. 끝나거나 강제 종료한 뒤 제거하세요.')
  if sync_status({'episode':ep})['state']=='running':raise ValueError('이 에피소드를 NAS에 올리는 중입니다. 업로드가 끝난 뒤 제거하세요.')
  for p in RESET.iterdir() if RESET.is_dir() else []:
   try:
    if json.loads((p/'status.json').read_text()).get('state')=='running' and json.loads((p/'request.json').read_text()).get('episode')==ep:raise ValueError('이 에피소드는 단계 초기화 중입니다. 끝난 뒤 제거하세요.')
   except (OSError,json.JSONDecodeError):continue
  base={'state':'running','episode':ep,'started':time.time()}
  write(d/'status.json',base)
  with (d/'purge.log').open('ab') as log:
   proc=subprocess.Popen(['/usr/bin/python3',str(__file__),'purge-run',ep],stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
  write(d/'status.json',{**base,'pid':proc.pid})
 return purge_status(req)
def purge_run(episode):
 d=_purge_dir({'episode':episode});started=json.loads((d/'status.json').read_text()).get('started',time.time())
 print('작업 데이터 삭제 시작:',episode,time.strftime('%Y-%m-%d %H:%M:%S'),flush=True)
 try:
  sys.path.insert(0,str(ADAPTER.parent))
  import episode_purge
  rec=episode_purge.purge(json.loads(CONFIG.read_text()),episode,lambda m:print(m,flush=True))
  write(d/'status.json',{'state':'success','episode':episode,'started':started,'pid':os.getpid(),'finished':time.time(),'bytes':rec['bytes'],'paths':len(rec['removed']),'nas':rec['nas']})
 except Exception as e:
  traceback.print_exc()
  write(d/'status.json',{'state':'failed','episode':episode,'started':started,'pid':os.getpid(),'finished':time.time(),'error':str(e)[-600:]})

def sam_settings(req):
 ep=req.get('episode','');prompt=str(req.get('prompt') or '').strip()
 if not re.fullmatch('ep_[A-Za-z0-9_]+',ep):raise ValueError('Invalid episode')
 if not 1<=len(prompt)<=200:raise ValueError('SAM3 분할 대상을 1~200자로 입력하세요.')
 cfg=json.loads(CONFIG.read_text());scripts=Path(cfg['scripts_dir'])
 if not (Path(cfg['project_dir'])/'03_prepared'/ep).is_dir():raise ValueError('RAW 전처리가 아직 끝나지 않았습니다: '+ep)
 sys.path.insert(0,str(scripts))
 import importlib.util
 spec=importlib.util.spec_from_file_location('sam_local_setup',scripts/'sam_local_setup.py');mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
 settings=mod.approve_only(Path(cfg['project_dir']),ep,prompt,'2d')
 return {'ok':True,'episode':ep,'settings':settings}

if __name__=='__main__':
 if sys.argv[1]=='run':run(Path(sys.argv[2]))
 elif sys.argv[1]=='sync-run':sync_run(sys.argv[2])
 elif sys.argv[1]=='reset-run':reset_run(Path(sys.argv[2]))
 elif sys.argv[1]=='purge-run':purge_run(sys.argv[2])
 else:
  req=json.load(sys.stdin);action=sys.argv[1]
  if action=='stop':print(json.dumps(stop(req)))
  elif action=='skip':print(json.dumps(skip(req)))
  elif action=='sync':print(json.dumps(sync_start(req)))
  elif action=='sync-status':print(json.dumps(sync_status(req)))
  elif action=='sam-settings':print(json.dumps(sam_settings(req),ensure_ascii=False))
  elif action=='reset':print(json.dumps(reset_start(req),ensure_ascii=False))
  elif action=='reset-status':print(json.dumps(reset_status(req),ensure_ascii=False))
  elif action=='drift':print(json.dumps(drift(req),ensure_ascii=False))
  elif action=='stop-all':print(json.dumps(stop_all(req),ensure_ascii=False))
  elif action=='preempt':print(json.dumps(preempt(req),ensure_ascii=False))
  elif action=='purge':print(json.dumps(purge_start(req),ensure_ascii=False))
  elif action=='purge-status':print(json.dumps(purge_status(req),ensure_ascii=False))
  else:
   p=folder(req)
   print(json.dumps(start(req) if action=='start' else retry(req) if action=='retry' else rewind(req) if action=='rewind' else status(p)))
