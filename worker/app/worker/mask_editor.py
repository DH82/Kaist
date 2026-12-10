"""Browser mask editing adapter; all actual writes use native mask_review.write_mask."""
import argparse,base64,hashlib,io,json,sys,time,uuid
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from PIL import Image
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT.parent/'review'))
from review_backend import context,fingerprint,episode_lock

def sha(data):return hashlib.sha256(data).hexdigest()
def idle(episode):
 computing={'prepare_raw','sam3','preflight','track','prepare_reconstruction','reconstruct','hands','validate','publish'}
 for job in (ROOT/'jobs').glob('*'):
  if not (job/'request.json').exists() or not (job/'status.json').exists():continue
  req=json.loads((job/'request.json').read_text());status=json.loads((job/'status.json').read_text())
  if req.get('episode')==episode and req.get('stage') in computing and status.get('state') in ('queued','running','interrupted'):
   raise ValueError('이 에피소드의 계산이 진행 중이거나 상태 확인이 필요합니다. 완료 후 마스크를 수정하세요.')
def target(review,project,ep,cam,obj,frame,checked=False):
 """checked=True: 같은 episode_lock 안에서 이미 한 번 target(checked=False)으로 초안·입력 확인(prepare_draft)을 마쳤을 때 씁니다.
 prepare_draft는 부를 때마다 SAM3 원본 마스크 1,200개를 모두 해시해 확인하므로, 수백 장을 저장할 때 파일마다 부르면
 그 확인만 1분 넘게 걸립니다(12-04 측정: 손목 정리 556장 저장에 81초). 잠금을 쥐고 있는 동안은 원본이 바뀌지 않으므로
 처음 한 번만 확인하고, 이후에는 경로만 계산합니다(승인 해제로 폴더가 옮겨질 수 있어 root는 매번 계산)."""
 if any(type(v) is not int for v in (cam,obj,frame)):raise ValueError('Invalid mask coordinates')
 if checked:d=review.root(project,ep);draft=d/'review/draft'
 else:draft=review.prepare_draft(project,ep);d=review.root(project,ep)
 meta=json.loads((review.source(d)/'metadata.json').read_text())
 if cam not in range(4) or obj not in (0,1) or frame not in range(meta['frame_num']):raise ValueError('Invalid mask coordinates')
 p=draft/f'mask/{cam}/{obj}/{frame}.png'
 # SAM3가 물체를 찾지 못한 프레임은 마스크 파일이 없습니다(승인 시 '누락'으로 기록). 빈 마스크에서 새로 만들 수 있게 허용하고,
 # 심볼릭 링크 등 독립 파일이 아닌 경우만 거부합니다.
 if p.is_symlink() or (p.exists() and not p.is_file()):raise ValueError('편집할 독립 마스크 파일이 없습니다.')
 return d,draft,p,meta
MISSING='missing'  # 파일이 없는 마스크의 기준값 (file_sha256 자리)

def frame_data(review,project,ep,cam,obj,frame):
 with episode_lock(project,ep):
  d,draft,p,meta=target(review,project,ep,cam,obj,frame)
  out=io.BytesIO()
  if p.exists():
   raw=p.read_bytes();file_sha=sha(raw)
   with Image.open(io.BytesIO(raw)) as image:
    if image.size!=tuple(meta['WH']):raise ValueError('Wrong mask dimensions')
    image.convert('L').point(lambda v:255 if v else 0).save(out,format='PNG')
  else:
   file_sha=MISSING;Image.new('L',tuple(meta['WH']),0).save(out,format='PNG')
  return {'missing':file_sha==MISSING,'episode':ep,'cam':cam,'obj':obj,'frame':frame,'width':meta['WH'][0],'height':meta['WH'][1],
          'basis':fingerprint(review,draft),'file_sha256':file_sha,'mask_png':base64.b64encode(out.getvalue()).decode(),
          'approval':review.approval_summary(project,ep),'sam_prompt':sam_prompt(review,d)}

def sam_prompt(review,d):
 # 이 에피소드 SAM3 실행에 쓴 물체 이름(마법봉 기본값)
 try:return str(json.loads((review.source(d)/'sam3_settings.json').read_text())['settings'].get('prompt') or '')
 except (OSError,ValueError,KeyError,TypeError):return ''

def wand_source(review,project,ep,cam,frame):
 # 마법봉 입력: 검수 중인 프레임의 원본 RGB 경로. 계산 중인 에피소드는 거부합니다.
 with episode_lock(project,ep):
  idle(ep)
  d,draft,p,meta=target(review,project,ep,cam,0,frame)
  rgb=review.source(d)/f'color/{cam}/{frame}.png'
  if not rgb.is_file():raise ValueError('원본 RGB 프레임이 없습니다.')
  return {'rgb':str(rgb),'width':meta['WH'][0],'height':meta['WH'][1]}

def track_source(review,project,ep,cam,frame):
 # 추적 일괄 교체 입력: 이 카메라의 원본 RGB 폴더·프레임 수. 계산 중인 에피소드는 거부합니다.
 with episode_lock(project,ep):
  idle(ep)
  d,draft,p,meta=target(review,project,ep,cam,0,frame)
  color=review.source(d)/f'color/{cam}'
  if not (color/f'{frame}.png').is_file():raise ValueError('원본 RGB 프레임이 없습니다.')
  return {'color_dir':str(color),'frames':int(meta['frame_num']),'fps':meta.get('fps',30),'width':meta['WH'][0],'height':meta['WH'][1]}

def apply_track(review,project,ep,data,operator):
 """추적 일괄 교체: 구간 [from,to]의 이 카메라·대상 마스크를 추적 결과(dir/<프레임>.png, 없으면 빈 마스크)로 바꿉니다.
 기존 마스크가 있어도 교체합니다. 바뀐 프레임의 이전 파일은 edit_history/<event>/before/ 에 보관하고 이력 한 건으로 남깁니다."""
 if not str(operator).strip():raise ValueError('검수자 정보가 필요합니다.')
 cam,obj,a,b=data.get('cam'),data.get('obj'),data.get('from'),data.get('to')
 src=Path(str(data.get('dir') or ''))
 if not src.is_dir() or src.resolve().parent!=(ROOT/'wand_tracks').resolve():raise ValueError('추적 결과 폴더가 잘못되었습니다.')
 with episode_lock(project,ep):
  idle(ep)
  d,draft,p,meta=target(review,project,ep,cam,obj,a)
  target(review,project,ep,cam,obj,b)
  if a>b:raise ValueError('구간이 잘못되었습니다.')
  W,H=meta['WH'];event=uuid.uuid4().hex;history=None;changed=[];same=0;emptied=[]
  for f in range(a,b+1):
   d=review.root(project,ep);path=d/f'review/draft/mask/{cam}/{obj}/{f}.png'
   if path.is_symlink() or (path.exists() and not path.is_file()):raise ValueError('편집할 독립 마스크 파일이 없습니다: 프레임 '+str(f+1))
   new_file=src/f'{f}.png'
   if new_file.exists():
    with Image.open(new_file) as im:
     if im.size!=(W,H):raise ValueError('추적 마스크 크기가 원본과 다릅니다.')
     mask=im.convert('L').point(lambda v:255 if v else 0)
   else:
    mask=Image.new('L',(W,H),0)
   before=path.read_bytes() if path.exists() else None
   if before is None:
    unchanged=not mask.getbbox()
   else:
    with Image.open(io.BytesIO(before)) as old:unchanged=old.convert('L').point(lambda v:255 if v else 0).tobytes()==mask.tobytes()
   if unchanged:same+=1;continue
   if history is None:history=d/'review/edit_history'/event;(history/'before').mkdir(parents=True)
   if before is not None:(history/'before'/f'{f}.png').write_bytes(before)
   review.write_mask(project,ep,cam,obj,f,mask);changed.append(f)
   if not mask.getbbox():emptied.append(f)
  if history is not None:
   d=review.root(project,ep);history=d/'review/edit_history'/event
   audit={'event':event,'kind':'track_replace','episode':ep,'camera':cam,'object':obj,'frames':[a,b],'start_frame':data.get('start'),
          'points':data.get('points'),'text':data.get('text'),'changed_frames':changed,'emptied_frames':emptied,'unchanged':same,
          'operator':str(operator).strip(),'time':datetime.now(ZoneInfo('Asia/Seoul')).isoformat(),'status':'saved'}
   (history/'edit.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False))
  return {'changed':len(changed),'unchanged':same,'emptied':len(emptied),'approval':review.approval_summary(project,ep)}

def decode_mask(data,expected_size):
 value=data.get('mask_png','')
 if not isinstance(value,str) or len(value)>2500000:raise ValueError('마스크 파일 크기가 너무 큽니다.')
 try:raw=base64.b64decode(value,validate=True)
 except Exception:raise ValueError('Invalid mask encoding')
 with Image.open(io.BytesIO(raw)) as im:
  if im.format!='PNG' or im.size!=tuple(expected_size):raise ValueError('원본과 같은 해상도의 PNG 마스크가 필요합니다.')
  im.load()
  if 'A' in im.getbands() and im.getchannel('A').getextrema()!=(255,255):raise ValueError('불투명한 이진 마스크가 필요합니다.')
  mask=im.convert('L');colors=mask.getcolors(3)
  if colors is None or any(v not in (0,255) for count,v in colors):raise ValueError('마스크는 배경 0과 영역 255로 저장해야 합니다.')
  return mask.copy()

def write_one(review,project,ep,cam,obj,frame,file_sha,mask,operator):
 # 호출하는 쪽에서 episode_lock과 idle()을 잡은 상태여야 합니다. 저장할 때마다 승인 해제로 폴더가 바뀔 수 있어 대상을 매번 다시 찾습니다.
 d,draft,p,meta=target(review,project,ep,cam,obj,frame)
 before=p.read_bytes() if p.exists() else None
 if file_sha!=(sha(before) if before is not None else MISSING):raise ValueError('마스크 파일이 변경됐습니다. 다시 불러오세요.')
 if mask.size!=tuple(meta['WH']):raise ValueError('원본과 같은 해상도의 PNG 마스크가 필요합니다.')
 if before is None:
  unchanged=not mask.getbbox()  # 없던 마스크에 아무것도 칠하지 않음
 else:
  with Image.open(io.BytesIO(before)) as old:unchanged=old.convert('L').tobytes()==mask.tobytes()
 if unchanged:
  return {'changed':False,'cam':cam,'obj':obj,'frame':frame,'message':'변경된 픽셀이 없어 기존 승인 상태를 유지했습니다.'}
 event=uuid.uuid4().hex;history=d/'review/edit_history'/event;history.mkdir(parents=True)
 if before is not None:(history/'before.png').write_bytes(before)
 audit={'event':event,'episode':ep,'camera':cam,'object':obj,'frame':frame,'operator':str(operator).strip(),
        'time':datetime.now(ZoneInfo('Asia/Seoul')).isoformat(),'before_sha256':sha(before) if before is not None else MISSING,'status':'prepared'}
 (history/'edit.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False))
 review.write_mask(project,ep,cam,obj,frame,mask)
 d=review.root(project,ep);saved=d/f'review/draft/mask/{cam}/{obj}/{frame}.png'
 history=d/'review/edit_history'/event
 audit.update(status='saved',after_sha256=sha(saved.read_bytes()))
 (history/'edit.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False))
 return {'changed':True,'episode':ep,'cam':cam,'obj':obj,'frame':frame,
         'message':'수정 초안을 저장했습니다. 기존 승인은 해제됐으며 다시 검수·승인해야 합니다. 후속 추적·복원 결과도 새 승인본 기준으로 다시 실행해야 합니다.'}

def save_frame(review,project,ep,data,operator):
 if not str(operator).strip():raise ValueError('검수자 정보가 필요합니다.')
 with episode_lock(project,ep):
  idle(ep)
  cam,obj,frame=data.get('cam'),data.get('obj'),data.get('frame')
  d,draft,p,meta=target(review,project,ep,cam,obj,frame)
  if not data.get('basis') or data['basis']!=fingerprint(review,draft):raise ValueError('편집 중 다른 수정이 저장됐습니다. 다시 불러온 뒤 수정하세요.')
  result=write_one(review,project,ep,cam,obj,frame,data.get('file_sha256'),decode_mask(data,meta['WH']),operator)
  result['approval']=review.approval_summary(project,ep)
  return result

def save_many(review,project,ep,data,operator):
 # 한 프레임의 여러 카메라 수정을 요청 한 번으로 저장합니다(화면에서 카메라마다 조회+저장을 왕복하지 않도록).
 # 마스크마다 불러올 때의 file_sha256이 지금 파일과 같아야 하며, 하나라도 다르면 아무것도 쓰지 않습니다.
 if not str(operator).strip():raise ValueError('검수자 정보가 필요합니다.')
 items=data.get('masks')
 if not isinstance(items,list) or not 1<=len(items)<=8 or any(not isinstance(x,dict) for x in items):raise ValueError('Invalid mask request')
 with episode_lock(project,ep):
  idle(ep);ready=[];seen=set()
  for x in items:
   cam,obj,frame=x.get('cam'),x.get('obj'),x.get('frame')
   d,draft,p,meta=target(review,project,ep,cam,obj,frame)
   if (cam,obj,frame) in seen:raise ValueError('Invalid mask request')
   seen.add((cam,obj,frame))
   before=p.read_bytes() if p.exists() else None
   if x.get('file_sha256')!=(sha(before) if before is not None else MISSING):raise ValueError(f'카메라 {cam+1} 마스크가 다른 곳에서 변경됐습니다. 수정을 버리고 다시 불러오세요.')
   ready.append((cam,obj,frame,x.get('file_sha256'),decode_mask(x,meta['WH'])))
  results=[write_one(review,project,ep,*item,operator) for item in ready]
  d=review.root(project,ep)
  return {'results':results,'changed':any(r['changed'] for r in results),'basis':fingerprint(review,d/'review/draft'),'approval':review.approval_summary(project,ep)}

def mask_areas(review,project,ep,data):
 # 프레임 구간의 마스크 픽셀 수를 한 번에 돌려줍니다(-1 = 파일 없음). '빈 마스크 찾기'·'빈 마스크 일괄 적용'이 프레임마다 PNG를 받지 않도록 합니다.
 obj,a,b=data.get('obj'),data.get('from'),data.get('to');cams=data.get('cams',[0,1,2,3])
 if any(type(v) is not int for v in (obj,a,b)) or not isinstance(cams,list) or not cams or any(type(c) is not int for c in cams) or a>b:raise ValueError('Invalid mask coordinates')
 with episode_lock(project,ep):
  d,draft,p,meta=target(review,project,ep,cams[0],obj,a)
  if b not in range(meta['frame_num']) or any(cam not in range(4) for cam in cams):raise ValueError('Invalid mask coordinates')
 def area(path):
  if not path.is_file():return -1
  with Image.open(path) as im:return sum(im.convert('L').histogram()[1:])
 return {'obj':obj,'from':a,'to':b,'areas':{str(cam):[area(draft/f'mask/{cam}/{obj}/{f}.png') for f in range(a,b+1)] for cam in cams}}

# ---- 손·물체 겹침 정리 ----
# 같은 카메라·프레임에서 손(1)과 물체(0) 마스크가 함께 칠한 픽셀을 한쪽(drop)에서 지웁니다.
# 한쪽 파일이 없거나 비어 있으면 겹침이 없습니다. 바뀐 파일의 이전 내용은 edit_history/<event>/before/<cam>_<frame>.png 에 보관합니다.
OBJ_NAME={0:'물체',1:'손'}
def _binary(path):
 if not path.is_file():return None
 with Image.open(path) as im:return im.convert('L').point(lambda v:255 if v else 0)
def _overlap(draft,cam,f):
 from PIL import ImageChops
 obj,hand=_binary(draft/f'mask/{cam}/0/{f}.png'),_binary(draft/f'mask/{cam}/1/{f}.png')
 if obj is None or hand is None:return None,0
 both=ImageChops.darker(obj,hand);px=both.histogram()[255]
 return (both if px else None),px
def _overlap_range(review,project,ep,data):
 a,b=data.get('from'),data.get('to')
 if any(type(v) is not int for v in (a,b)) or a>b:raise ValueError('Invalid mask coordinates')
 d,draft,p,meta=target(review,project,ep,0,0,a)
 target(review,project,ep,0,0,b)
 return d,draft,meta,a,b
def overlap_scan(review,project,ep,data):
 # 구간의 카메라·프레임별 겹침 픽셀 수(겹친 곳만). 저장하지 않습니다.
 with episode_lock(project,ep):
  d,draft,meta,a,b=_overlap_range(review,project,ep,data);frames=[];total=0
  for f in range(a,b+1):
   cams=[{'cam':cam,'px':px} for cam in range(4) for _,px in [_overlap(draft,cam,f)] if px]
   if cams:frames.append({'frame':f,'cams':cams});total+=sum(c['px'] for c in cams)
  return {'from':a,'to':b,'frames':frames,'total_px':total}
def overlap_clean(review,project,ep,data,operator,auto=False):
 """겹침 정리: drop(0=물체에서 지우기, 1=손에서 지우기) 마스크에서 겹친 픽셀을 0으로 만들어 저장합니다.
 auto=True는 Worker가 SAM3 직후 호출하는 경우로, 자기 SAM3 작업이 아직 running이라 idle() 검사를 건너뜁니다."""
 if not str(operator).strip():raise ValueError('검수자 정보가 필요합니다.')
 drop=data.get('drop')
 if drop not in (0,1):raise ValueError('지울 마스크(손/물체)를 선택하세요.')
 from PIL import ImageChops
 with episode_lock(project,ep):
  if not auto:idle(ep)
  d,draft,meta,a,b=_overlap_range(review,project,ep,data)
  event=uuid.uuid4().hex;history=None;changed=[];total=0
  for f in range(a,b+1):
   for cam in range(4):
    d=review.root(project,ep);draft=d/'review/draft'
    both,px=_overlap(draft,cam,f)
    if not px:continue
    path=draft/f'mask/{cam}/{drop}/{f}.png'
    if path.is_symlink() or not path.is_file():raise ValueError('편집할 독립 마스크 파일이 없습니다: 카메라 '+str(cam+1)+' 프레임 '+str(f+1))
    before=path.read_bytes()
    with Image.open(io.BytesIO(before)) as old:mask=ImageChops.subtract(old.convert('L').point(lambda v:255 if v else 0),both)
    if history is None:history=d/'review/edit_history'/event;(history/'before').mkdir(parents=True)
    (history/'before'/f'{cam}_{f}.png').write_bytes(before)
    review.write_mask(project,ep,cam,drop,f,mask);changed.append([cam,f,px]);total+=px
  if history is not None:
   d=review.root(project,ep);history=d/'review/edit_history'/event
   audit={'event':event,'kind':'overlap_clean','episode':ep,'object':drop,'frames':[a,b],'changed':changed,'removed_px':total,'auto':auto,
          'operator':str(operator).strip(),'time':datetime.now(ZoneInfo('Asia/Seoul')).isoformat(),'status':'saved'}
   (history/'edit.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False))
  return {'drop':drop,'changed':len(changed),'frames':len({f for _,f,_ in changed}),'removed_px':total,'approval':review.approval_summary(project,ep)}
def overlap_auto(review,project,ep,drop):
 # SAM3 직후 자동 정리(전체 프레임). 마스크 검수 대기 상태가 아니면(예: 이미 승인됨) 아무것도 하지 않습니다.
 d=review.root(project,ep)
 state=json.loads((d/'state.json').read_text())
 if state.get('status')!='mask_review_pending':return {'skipped':'status '+str(state.get('status'))}
 if (d/'review/approved.json').exists():return {'skipped':'이미 승인됨'}
 meta=json.loads((review.source(d)/'metadata.json').read_text())
 return overlap_clean(review,project,ep,{'drop':drop,'from':0,'to':meta['frame_num']-1},'자동(SAM3 후 겹침 정리)',auto=True)

# ---- 손목 경계 정리 ----
# 손 마스크(1)의 들쭉날쭉한 손목 경계를 팔 축에 수직인 직선으로 자르고 앞뒤 프레임과 위치·기울기를 맞춥니다(wrist_cut.py).
# 계산은 cv2·numpy가 있는 sam-env python에서 하고(control python에는 없음), 저장은 여기서 mask_review.write_mask로 합니다.
# 손목이 안 보이거나 판단이 애매한 프레임은 그대로 둡니다. 이전 파일은 edit_history/<event>/before/<cam>_<frame>.png (kind wrist_clean).
def _sam_python(config):
 import shlex
 cfg=json.loads(Path(config).read_text())
 root=Path(json.loads((Path(cfg['scripts_dir'])/'runtime.local.json').read_text())['pipeline_root'])
 for line in (root/'kaist-full/config.env').read_text().splitlines():
  if line.startswith('KP_PY_SAM3='):return ' '.join(shlex.split(line.split('=',1)[1]))
 raise ValueError('sam-env python을 찾지 못했습니다 (config.env KP_PY_SAM3).')
REFINE_PROGRESS=ROOT/'refine_progress'
def _refine_note(ep,data):
 """검수 화면이 1초마다 읽는 진행 상황(worker_service GET .../refine-progress). data=None이면 지웁니다."""
 path=REFINE_PROGRESS/f'{ep}.json'
 try:
  if data is None:path.unlink(missing_ok=True);return
  REFINE_PROGRESS.mkdir(exist_ok=True)
  tmp=path.with_name(path.name+'.'+uuid.uuid4().hex[:6]+'.tmp');tmp.write_text(json.dumps({**data,'updated':time.time()},ensure_ascii=False));tmp.replace(path)
 except OSError:pass   # 진행 표시는 부가 기능: 실패해도 작업은 계속
def _cpu_refine(review,project,ep,data,operator,config,auto,kind,script,obj,job_of,extra=None):
 """CPU 마스크 다듬기 공통: script(wrist_cut.py/gap_fill.py/shadow_cut.py)를 sam-env python으로 돌려 out/<cam>_<frame>.png를 받고,
 obj 마스크로 저장합니다(edit_history kind). job_of(cam,draft,src)는 카메라별 입력 폴더를 돌려줍니다.
 extra: 스크립트 요청에 더할 설정(예: 그림자 기준 dark). 수정 이력 edit.json의 params에도 남깁니다."""
 if not str(operator).strip():raise ValueError('검수자 정보가 필요합니다.')
 import re,shutil,subprocess
 with episode_lock(project,ep):
  if not auto:idle(ep)
  d,draft,meta,a,b=_overlap_range(review,project,ep,data)
  src=review.source(d)
  jobs=[{'cam':cam,'from':a,'to':b,**job_of(cam,draft,src)} for cam in range(4)]
  out=ROOT/kind/(ep+'_'+uuid.uuid4().hex[:8])
  out.parent.mkdir(exist_ok=True)
  changed=[];started=time.time()
  def note(phase,percent,text):_refine_note(ep,{'kind':kind,'phase':phase,'percent':round(percent,1),'text':text,'started':started,'from':a,'to':b})
  note('compute',0,'계산 준비 중')
  try:
   import tempfile
   res={}
   with tempfile.TemporaryFile(mode='w+') as err:
    proc=subprocess.Popen([_sam_python(config),str(ROOT/script)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=err,text=True)
    proc.stdin.write(json.dumps({**(extra or {}),'jobs':jobs,'out':str(out)}));proc.stdin.close()
    last=0;fracs=[0.0]*4
    for line in proc.stdout:  # 스크립트가 10프레임마다 {"p":{"cam","frac"}}, 카메라마다 {"job"}, 끝에 {"ok"}를 씁니다
     if time.time()-started>900:proc.kill();raise ValueError(script+' 계산 시간 초과(15분)')
     try:msg=json.loads(line)
     except ValueError:continue
     if 'p' in msg:  # 카메라 4대를 동시에 계산하므로 카메라별 진행률을 모아 평균으로 보여 줍니다
      fracs[msg['p']['cam']]=msg['p']['frac']
      if time.time()-last>0.5:
       last=time.time();done=sum(fracs)/4
       note('compute',80*done,f'계산 중 · 카메라 4대 동시 · {round(done*100)}%')
     elif 'job' in msg:fracs[msg['job']['cam']]=1.0
     elif 'ok' in msg:res=msg
    proc.wait();err.seek(0);errtext=err.read()
   if proc.returncode or not res.get('ok'):raise ValueError(script+' 계산 실패: '+errtext.strip()[-600:])
   files=sorted((m for m in (re.fullmatch(r'([0-3])_(\d+)\.png',p.name) for p in out.glob('*.png')) if m),key=lambda m:(int(m[1]),int(m[2])))
   targets=[]
   for m in files:  # 저장 전에 모두 확인(중간에 멈춰 일부만 저장되지 않게)
    cam,f=int(m[1]),int(m[2])
    _,_,path,_=target(review,project,ep,cam,obj,f,checked=True)
    if not path.is_file():continue  # 그 사이 지워진 마스크는 건드리지 않습니다
    targets.append((cam,f,out/m[0]))
   event=uuid.uuid4().hex;history=None
   note('save',80,f'저장 중 · 0/{len(targets)}장')
   for i,(cam,f,new) in enumerate(targets):
    if i%10==0:note('save',80+20*i/max(1,len(targets)),f'저장 중 · {i}/{len(targets)}장')
    _,_,path,_=target(review,project,ep,cam,obj,f,checked=True)  # 첫 저장에서 승인 해제로 폴더가 옮겨질 수 있어 매번 계산
    before=path.read_bytes()
    with Image.open(new) as im:mask=im.convert('L').point(lambda v:255 if v else 0)
    d=review.root(project,ep);history=d/'review/edit_history'/event;(history/'before').mkdir(parents=True,exist_ok=True)
    (history/'before'/f'{cam}_{f}.png').write_bytes(before)
    review.write_mask(project,ep,cam,obj,f,mask);changed.append([cam,f])
   if history is not None:
    d=review.root(project,ep);history=d/'review/edit_history'/event
    audit={'event':event,'kind':kind,'episode':ep,'object':obj,'frames':[a,b],'changed':changed,'auto':auto,'stats':res['jobs'],'params':extra or {},
           'operator':str(operator).strip(),'time':datetime.now(ZoneInfo('Asia/Seoul')).isoformat(),'status':'saved'}
    (history/'edit.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False))
  finally:
   shutil.rmtree(out,ignore_errors=True)
   _refine_note(ep,None)
  per=[0,0,0,0]
  for cam,_ in changed:per[cam]+=1
  return {'changed':len(changed),'frames':len({f for _,f in changed}),'per_cam':per,'from':a,'to':b,'stats':res['jobs'],
          'approval':review.approval_summary(project,ep)}
def wrist_clean(review,project,ep,data,operator,config,auto=False):
 return _cpu_refine(review,project,ep,data,operator,config,auto,'wrist_clean','wrist_cut.py',1,
                    lambda cam,draft,src:{'mask_dir':str(draft/f'mask/{cam}/1'),'color_dir':str(src/f'color/{cam}')})
# ---- 손가락 사이 빈틈 채우기 ----
# 손·물체 사이에 끼어 둘 다 비어 있는 픽셀(손 윤곽의 틈·손가락 사이) 가운데 색이 주변 물체에 가장 가까운 곳만 물체(0)로 칠합니다(gap_fill.py).
# 손 마스크는 바뀌지 않습니다. 이전 파일은 edit_history/<event>/before/<cam>_<frame>.png (kind gap_fill).
def gap_fill(review,project,ep,data,operator,config,auto=False):
 return _cpu_refine(review,project,ep,data,operator,config,auto,'gap_fill','gap_fill.py',0,
                    lambda cam,draft,src:{'hand_dir':str(draft/f'mask/{cam}/1'),'object_dir':str(draft/f'mask/{cam}/0'),'color_dir':str(src/f'color/{cam}')})
# ---- 바닥 그림자 지우기 ----
# 책상 위에서 물건을 집을 때 엄지·검지 사이(손가락 사이)로 보이는 그림자 진 책상을 SAM3가 손으로 잡은 곳을 손 마스크(1)에서 뺍니다(shadow_cut.py).
# 물체 마스크는 바뀌지 않습니다. 이전 파일은 edit_history/<event>/before/<cam>_<frame>.png (kind shadow_cut).
# 지우는 기준 dark(피부 밝기 대비 %, 30~70, 기본 55): 낮출수록 더 어두운 곳만 지웁니다(덜 지움). 검수 화면은 요청 dark로, 자동은 --dark로 받습니다.
SHADOW_DARK_DEFAULT,SHADOW_DARK_MIN,SHADOW_DARK_MAX=55,30,70
# 카메라마다 다르게: 정수 하나(4대 공통) 또는 [cam0,cam1,cam2,cam3] 목록. 항상 카메라 4대 목록으로 돌려줍니다.
def shadow_dark(v):
 if v is None:return [SHADOW_DARK_DEFAULT]*4
 vals=v if isinstance(v,list) else [v]*4
 if len(vals)!=4 or any(isinstance(x,bool) or not isinstance(x,int) or not SHADOW_DARK_MIN<=x<=SHADOW_DARK_MAX for x in vals):
  raise ValueError(f'그림자 지우기 기준은 {SHADOW_DARK_MIN}~{SHADOW_DARK_MAX} 사이 정수(%)여야 합니다(카메라별이면 4개).')
 return list(vals)
def shadow_cut(review,project,ep,data,operator,config,auto=False):
 darks=shadow_dark(data.get('dark'))
 return {**_cpu_refine(review,project,ep,data,operator,config,auto,'shadow_cut','shadow_cut.py',1,
                    lambda cam,draft,src:{'hand_dir':str(draft/f'mask/{cam}/1'),'object_dir':str(draft/f'mask/{cam}/0'),'color_dir':str(src/f'color/{cam}')},
                    extra={'darks':darks}),'darks':darks}
def _auto_range(review,project,ep):
 # SAM3 직후 자동 정리(전체 프레임). 마스크 검수 대기 상태가 아니면(예: 이미 승인됨) None.
 d=review.root(project,ep)
 state=json.loads((d/'state.json').read_text())
 if state.get('status')!='mask_review_pending':return 'status '+str(state.get('status'))
 if (d/'review/approved.json').exists():return '이미 승인됨'
 meta=json.loads((review.source(d)/'metadata.json').read_text())
 return {'from':0,'to':meta['frame_num']-1}
def gap_auto(review,project,ep,config):
 rng=_auto_range(review,project,ep)
 if isinstance(rng,str):return {'skipped':rng}
 return gap_fill(review,project,ep,rng,'자동(SAM3 후 손가락 사이 빈틈 채우기)',config,auto=True)
def shadow_preview(review,project,ep,data,config):
 """검수 화면 그림자 기준 슬라이더 미리보기(저장 안 함): 이 프레임의 카메라 4대에 대해 '픽셀이 처음 지워지는 기준(%)' 지도를 돌려줍니다.
 저장된 손 마스크 기준입니다(화면에서 고치고 아직 저장하지 않은 내용은 반영되지 않음)."""
 import subprocess
 frame=data.get('frame')
 if type(frame) is not int:raise ValueError('Invalid mask coordinates')
 with episode_lock(project,ep):
  d,draft,_,meta=target(review,project,ep,0,1,frame)
  src=review.source(d)
  items=[{'cam':cam,'hand':str(draft/f'mask/{cam}/1/{frame}.png'),'object':str(draft/f'mask/{cam}/0/{frame}.png'),'color':str(src/f'color/{cam}/{frame}.png')} for cam in range(4)]
 r=subprocess.run([_sam_python(config),str(ROOT/'shadow_cut.py')],input=json.dumps({'preview':items}),capture_output=True,text=True,timeout=120)
 if r.returncode:raise ValueError('그림자 미리보기 계산 실패: '+r.stderr.strip()[-600:])
 v=json.loads(r.stdout.strip().splitlines()[-1])
 return {'frame':frame,'maps':v['maps'],'min':v['min'],'max':v['max']}
def shadow_auto(review,project,ep,config,dark=None):
 rng=_auto_range(review,project,ep)
 if isinstance(rng,str):return {'skipped':rng}
 return shadow_cut(review,project,ep,{**rng,'dark':dark},'자동(SAM3 후 바닥 그림자 지우기)',config,auto=True)
def wrist_auto(review,project,ep,config):
 rng=_auto_range(review,project,ep)
 if isinstance(rng,str):return {'skipped':rng}
 return wrist_clean(review,project,ep,rng,'자동(SAM3 후 손목 경계 정리)',config,auto=True)

# ---- SAM3 후 빈 마스크 자동 채우기(이어 붙이기) ----
# fill_source: 채울 대상(카메라·대상별 프레임 픽셀 수와 폴더 경로)을 sam_wand_server.py fill 요청 형식으로 돌려줍니다.
# apply_fill: fill 결과(out/<cam>_<obj>_<frame>.png)를 여전히 비어 있는 프레임에만 저장하고, 이전 파일은 edit_history에 보관합니다.
FILL_HAND_TEXT='hand'
def fill_source(review,project,ep,min_px=64):
 d=review.root(project,ep)
 state=json.loads((d/'state.json').read_text())
 if state.get('status')!='mask_review_pending':return {'skipped':'status '+str(state.get('status'))}
 if (d/'review/approved.json').exists():return {'skipped':'이미 승인됨'}
 with episode_lock(project,ep):
  draft=review.prepare_draft(project,ep);d=review.root(project,ep)
  meta=json.loads((review.source(d)/'metadata.json').read_text());n=meta['frame_num']
  names={1:FILL_HAND_TEXT,0:sam_prompt(review,d).strip()}
  def area(path):
   if not path.is_file():return -1
   with Image.open(path) as im:return sum(im.convert('L').histogram()[1:])
  jobs=[]
  for obj in (1,0):
   if not names[obj]:continue  # 물체 이름이 없는 실행(예: bbox/포인트 추적만)은 물체를 채우지 않습니다.
   for cam in range(4):
    areas=[area(draft/f'mask/{cam}/{obj}/{f}.png') for f in range(n)]
    if not any(a<min_px for a in areas) or not any(a>=min_px for a in areas):continue
    jobs.append({'cam':cam,'obj':obj,'text':names[obj],'frames':n,'areas':areas,'mask_dir':str(draft/f'mask/{cam}/{obj}'),
                 'other_dir':str(draft/f'mask/{cam}/{1-obj}'),'color_dir':str(review.source(d)/f'color/{cam}')})
  # sam_combo(손·물체 포인트 실행)가 SAM3 프로세스 안에서 미리 계산한 채우기 결과. runner가 같은 마스크인지 확인하고 씁니다.
  pre=d/'empty_fill_pre'
  return {'jobs':jobs,'frames':n,**({'pre':str(pre)} if (pre/'record.json').is_file() else {})}
def apply_fill(review,project,ep,data):
 out=Path(data['out']);min_px=int(data.get('min_px',64))
 import re
 files=sorted((m for m in (re.fullmatch(r'([0-3])_([01])_(\d+)\.png',p.name) for p in out.glob('*.png')) if m),key=lambda m:(int(m[1]),int(m[2]),int(m[3])))
 if not files:return {'saved':0,'skipped':0}
 with episode_lock(project,ep):
  d=review.root(project,ep)
  if json.loads((d/'state.json').read_text()).get('status')!='mask_review_pending' or (d/'review/approved.json').exists():return {'saved':0,'skipped':len(files),'reason':'검수 대기 상태가 아님'}
  event=uuid.uuid4().hex;history=None;saved=[];skipped=0;checked=False
  for m in files:
   cam,obj,f=int(m[1]),int(m[2]),int(m[3])
   d,draft,path,meta=target(review,project,ep,cam,obj,f,checked=checked);checked=True  # 입력 확인은 처음 한 번만
   before=None
   if path.exists():
    before=path.read_bytes()
    with Image.open(io.BytesIO(before)) as im:
     if sum(im.convert('L').histogram()[1:])>=min_px:skipped+=1;continue  # 그 사이 채워짐
   with Image.open(out/m[0]) as im:mask=im.convert('L').point(lambda v:255 if v else 0)
   history=d/'review/edit_history'/event;(history/'before').mkdir(parents=True,exist_ok=True)  # 저장 중 폴더가 옮겨져도 따라가도록 매번 계산
   if before is not None:(history/'before'/f'{cam}_{obj}_{f}.png').write_bytes(before)
   review.write_mask(project,ep,cam,obj,f,mask);saved.append([cam,obj,f])
  if history is not None:
   d=review.root(project,ep);history=d/'review/edit_history'/event
   audit={'event':event,'kind':'empty_fill','episode':ep,'changed':saved,'auto':True,'operator':'자동(SAM3 후 빈 마스크 채우기)',
          'time':datetime.now(ZoneInfo('Asia/Seoul')).isoformat(),'status':'saved'}
   (history/'edit.json').write_text(json.dumps(audit,indent=2,ensure_ascii=False))
  return {'saved':len(saved),'skipped':skipped,'hand':sum(1 for _,o,_ in saved if o==1),'object':sum(1 for _,o,_ in saved if o==0)}

if __name__=='__main__':
 parser=argparse.ArgumentParser();parser.add_argument('action',choices=['frame','save','wand_source','track_source','apply_track','overlap_auto','fill_source','apply_fill','wrist_auto','gap_auto','shadow_auto']);parser.add_argument('--config',required=True);parser.add_argument('--episode',required=True)
 parser.add_argument('--cam',type=int);parser.add_argument('--obj',type=int);parser.add_argument('--frame',type=int);parser.add_argument('--dark');args=parser.parse_args()
 try:
  review,project,ep=context(args.config,args.episode)
  if args.action=='frame':value=frame_data(review,project,ep,args.cam,args.obj,args.frame)
  elif args.action=='wand_source':value=wand_source(review,project,ep,args.cam,args.frame)
  elif args.action=='track_source':value=track_source(review,project,ep,args.cam,args.frame)
  elif args.action=='apply_track':
   payload=json.load(sys.stdin);value=apply_track(review,project,ep,payload,payload.get('operator',''))
  elif args.action=='overlap_auto':value=overlap_auto(review,project,ep,args.obj)
  elif args.action=='fill_source':value=fill_source(review,project,ep)
  elif args.action=='apply_fill':value=apply_fill(review,project,ep,json.load(sys.stdin))
  elif args.action=='wrist_auto':value=wrist_auto(review,project,ep,args.config)
  elif args.action=='gap_auto':value=gap_auto(review,project,ep,args.config)
  elif args.action=='shadow_auto':value=shadow_auto(review,project,ep,args.config,None if args.dark is None else [int(x) for x in args.dark.split(',')] if ',' in args.dark else int(args.dark))
  else:
   # 저장 요청(POST /edit)의 op로 묶음 저장·픽셀 수 조회를 구분합니다(워커 서비스 경로를 늘리지 않습니다).
   payload=json.load(sys.stdin);op=payload.get('op') if isinstance(payload,dict) else None
   if op=='areas':value=mask_areas(review,project,ep,payload)
   elif op=='save_many':value=save_many(review,project,ep,payload,payload.get('operator',''))
   elif op=='overlap_scan':value=overlap_scan(review,project,ep,payload)
   elif op=='overlap_clean':value=overlap_clean(review,project,ep,payload,payload.get('operator',''))
   elif op=='wrist_clean':value=wrist_clean(review,project,ep,payload,payload.get('operator',''),args.config)
   elif op=='gap_fill':value=gap_fill(review,project,ep,payload,payload.get('operator',''),args.config)
   elif op=='shadow_cut':value=shadow_cut(review,project,ep,payload,payload.get('operator',''),args.config)
   elif op=='shadow_preview':value=shadow_preview(review,project,ep,payload,args.config)
   else:value=save_frame(review,project,ep,payload,payload.get('operator',''))
  print(json.dumps(value,ensure_ascii=False))
 except Exception as e:print(str(e),file=sys.stderr);sys.exit(1)
