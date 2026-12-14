"""Separate draft, immutable approval snapshots, and fail-closed downstream access."""
import json,shutil,datetime,uuid,fcntl,os
from pathlib import Path
from contextlib import contextmanager
from PIL import Image
from resume_steps import snapshot
from sam_settings import save
from stage_refs import source,inputs
from mask_paths import episode_root,resolve_input,relocate

@contextmanager
def lock(project):
 with (project/'99_history/pipeline.lock').open('a') as f:
  try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:raise ValueError('추론 또는 다른 작업이 실행 중입니다. 완료 후 검수하세요.')
  yield

def root(project,ep):
 return episode_root(project,ep)

# 양손 에피소드: 손 마스크(1)는 두 손 합집합 그대로 두고, 초안에 손별 라벨 층 hand_sides/<cam>/<side>/<frame>.png를 따로 둡니다.
# 처음에는 SAM 손별 추적(hand_track/<cam>/sides/<side>)으로 채우고, 검수 화면의 오른손/왼손 브러시가 고칩니다.
# 라벨은 손 마스크를 빈틈없이 나눕니다(손 픽셀은 항상 오른손 또는 왼손, '미지정' 없음): 손 마스크나 라벨을 쓸 때마다
# partition_sides가 라벨을 손 마스크 안으로 자르고, 어느 손 라벨도 없는 손 픽셀은 그 프레임에서 가장 가까운 손 라벨로 붙입니다.
# MANO 손 단계는 승인본의 이 라벨로 손을 나눕니다. 한 손 에피소드에는 만들지 않습니다.
HAND_SIDES=('right','left')

def _binary(path,size):
 from PIL import Image
 if not path.is_file():return Image.new('L',size,0)
 with Image.open(path) as im:m=im.convert('L').point(lambda v:255 if v else 0)
 return m if m.size==size else m.resize(size,Image.NEAREST)

def partition(hand,right,left,seeds=None):
 """손 마스크를 (오른손, 왼손)으로 빈틈없이 나눕니다. 겹치면 오른손. 라벨 없는 손 픽셀은 가장 가까운 라벨 손(같으면 오른손).
 이 프레임에 라벨이 하나도 없으면 seeds(SAM 손별 추적) 기준, 그것도 없으면 모두 오른손."""
 from PIL import Image,ImageChops,ImageFilter
 r=ImageChops.darker(hand,right);l=ImageChops.subtract(ImageChops.darker(hand,left),r)
 rest=ImageChops.subtract(ImageChops.subtract(hand,r),l)
 if not rest.getbbox():return r,l
 gr,gl=r,l
 if not gr.getbbox() and not gl.getbbox():
  gr,gl=seeds if seeds and (seeds[0].getbbox() or seeds[1].getbbox()) else (hand,Image.new('L',hand.size,0))
 while rest.getbbox():
  nr=ImageChops.darker(rest,gr);nl=ImageChops.subtract(ImageChops.darker(rest,gl),nr)
  r=ImageChops.lighter(r,nr);l=ImageChops.lighter(l,nl);rest=ImageChops.subtract(ImageChops.subtract(rest,nr),nl)
  if not rest.getbbox():break
  gr,gl=gr.filter(ImageFilter.MaxFilter(5)),gl.filter(ImageFilter.MaxFilter(5))
 return r,l

def partition_sides(d,draft,cam,frame,size):
 """이 카메라·프레임의 손별 라벨을 손 마스크의 빈틈없는 나눔으로 고쳐 씁니다(바뀐 라벨만)."""
 base=draft/'hand_sides'/str(cam)
 if not base.is_dir():return
 hand=_binary(draft/f'mask/{cam}/1/{frame}.png',size)
 old={s:_binary(base/s/f'{frame}.png',size) for s in HAND_SIDES}
 track=d/'hand_track'/str(cam)/'sides'
 seeds=(_binary(track/'right'/f'{frame}.png',size),_binary(track/'left'/f'{frame}.png',size))
 new=dict(zip(HAND_SIDES,partition(hand,old['right'],old['left'],seeds)))
 for s,m in new.items():
  if m.tobytes()!=old[s].tobytes() or not (base/s/f'{frame}.png').is_file():
   path=base/s/f'{frame}.png';path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_suffix('.tmp');m.save(temp,format='PNG');temp.replace(path)

def partition_all(d,draft):
 meta=json.loads((source(d)/'metadata.json').read_text())
 for c in range(4):
  for f in range(meta['frame_num']):partition_sides(d,draft,c,f,tuple(meta['WH']))
def two_hands(d):
 tracks=d/'hand_track'
 return all((tracks/str(c)/'sides'/s).is_dir() for c in range(4) for s in HAND_SIDES)

def ensure_sides(d,draft):
 """양손 에피소드 초안에 손별 라벨 층이 없으면 SAM 손별 추적으로 만듭니다(이 기능 이전에 만든 초안 포함). 손 마스크는 바꾸지 않습니다."""
 if (draft/'hand_sides').exists() or not two_hands(d):return
 temp=draft/('.hand_sides-'+uuid.uuid4().hex)
 try:
  for c in range(4):
   for s in HAND_SIDES:shutil.copytree(d/'hand_track'/str(c)/'sides'/s,temp/str(c)/s,symlinks=False)
  temp.rename(draft/'hand_sides');partition_all(d,draft)
 except BaseException:
  shutil.rmtree(temp,ignore_errors=True)
  raise

def side_images(project,ep,cam,frame):
 """초안의 이 카메라·프레임 손별 라벨 경로 {side: Path}. 양손 초안이 아니면 None."""
 base=root(project,ep)/'review/draft/hand_sides'
 return {s:base/str(cam)/s/f'{frame}.png' for s in HAND_SIDES} if base.is_dir() else None

def write_sides(project,ep,cam,frame,images):
 """손별 라벨 저장(images = {side: 이진 Image}). 손 마스크와 같이 승인을 해제하고 수정 이력에 남깁니다."""
 d=root(project,ep);meta=json.loads((source(d)/'metadata.json').read_text())
 if cam not in range(4) or frame not in range(meta['frame_num']) or not images or set(images)-set(HAND_SIDES):raise ValueError('Invalid mask coordinates')
 if side_images(project,ep,cam,frame) is None:raise ValueError('손별 라벨이 없는 에피소드입니다.')
 if any(im.size!=tuple(meta['WH']) for im in images.values()):raise ValueError('Wrong mask dimensions')
 d=revoke(d,'draft edited');draft=d/'review/draft'
 for s,image in images.items():
  path=draft/f'hand_sides/{cam}/{s}/{frame}.png';path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_suffix('.tmp')
  image.convert('L').point(lambda v:255 if v else 0).save(temp,format='PNG');temp.replace(path)
 partition_sides(d,draft,cam,frame,tuple(meta['WH']))
 events=json.loads((draft/'edits.json').read_text());events['events'].append({'camera':cam,'object':'hand_sides','sides':sorted(images),'frame':frame,'time':datetime.datetime.now().astimezone().isoformat()});save(draft/'edits.json',events)

def prepare_draft(project,ep):
 d=root(project,ep);prepared=source(d);review=d/'review';draft=review/'draft'
 state=json.loads((d/'state.json').read_text())
 if state.get('status')!='mask_review_pending':raise ValueError('SAM3 완료 후 검수할 수 있습니다')
 if draft.exists():
  require_basis(d,draft);ensure_sides(d,draft);return draft
 seed=d/'roi_candidate/mask'
 if not seed.is_dir():raise ValueError('ROI 후보 마스크 없음')
 review.mkdir(exist_ok=True);temp=review/('.draft-'+uuid.uuid4().hex);temp.mkdir()
 try:
  shutil.copytree(seed,temp/'mask',symlinks=False)
  basis={'source_mask':snapshot([seed],d),'prepared':snapshot([prepared/'metadata.json',prepared/'preparation.json'],prepared)}
  save(temp/'basis.json',basis);save(temp/'edits.json',{'events':[]});ensure_sides(d,temp);temp.rename(draft)
 except BaseException:
  if temp.exists():shutil.rmtree(temp)
  raise
 return draft

def require_basis(d,draft):
 basis=json.loads((draft/'basis.json').read_text());prepared=source(d)
 if basis['source_mask']!=snapshot([d/'roi_candidate/mask'],d) or basis['prepared']!=snapshot([prepared/'metadata.json',prepared/'preparation.json'],prepared):raise ValueError('입력 또는 추론 결과가 변경됐습니다. 기존 초안을 자동 혼용하지 않습니다.')

def revoke(d,reason):
 project,d=resolve_input(d)
 pointer=d/'review/approved.json'
 (d/'review').mkdir(exist_ok=True)
 save(d/'review'/('decision-'+uuid.uuid4().hex+'.json'),{'decision':'approval_invalidated_or_held','reason':reason,'time':datetime.datetime.now().astimezone().isoformat()})
 if pointer.exists():
  old=json.loads(pointer.read_text());old.update(revoked_at=datetime.datetime.now().astimezone().isoformat(),reason=reason)
  save(d/'review'/('revoked-'+uuid.uuid4().hex+'.json'),old);pointer.unlink()
 return relocate(project,d.name,'pending')

def write_mask(project,ep,cam,obj,frame,image):
 d=root(project,ep);draft=d/'review/draft';meta=json.loads((source(d)/'metadata.json').read_text())
 if cam not in range(4) or obj not in (0,1) or frame not in range(meta['frame_num']):raise ValueError('Invalid mask coordinates')
 if image.size!=tuple(meta['WH']):raise ValueError('Wrong mask dimensions')
 d=revoke(d,'draft edited');draft=d/'review/draft'
 path=draft/f'mask/{cam}/{obj}/{frame}.png';path.parent.mkdir(parents=True,exist_ok=True);temp=path.with_suffix('.tmp');image.convert('L').point(lambda v:255 if v else 0).save(temp,format='PNG');temp.replace(path)
 if obj==1:partition_sides(d,draft,cam,frame,tuple(meta['WH']))  # 양손: 손 마스크가 바뀌면 라벨도 빈틈없이 다시 나눔
 events=json.loads((draft/'edits.json').read_text());events['events'].append({'camera':cam,'object':obj,'frame':frame,'time':datetime.datetime.now().astimezone().isoformat()});save(draft/'edits.json',events)

def approve(project,ep,operator,checked,note):
 if not operator.strip() or checked!=[True]*4:raise ValueError('작업자와 4개 카메라 검수 완료 확인이 필요합니다')
 d=root(project,ep);draft=prepare_draft(project,ep);meta=json.loads((source(d)/'metadata.json').read_text());empty=[]
 for c in range(4):
  for o in range(2):
   for f in range(meta['frame_num']):
    path=draft/f'mask/{c}/{o}/{f}.png'
    if not path.exists():empty.append([c,o,f,'missing']);continue
    if path.is_symlink():raise ValueError('Draft masks must be independent files')
    with Image.open(path) as im:
     im.load()
     if im.size!=tuple(meta['WH']):raise ValueError('Mask dimensions invalid')
     if not im.convert('L').getbbox():empty.append([c,o,f,'empty'])
 if empty and not note.strip():raise ValueError(f'누락·빈 마스크 {len(empty)}건이 있습니다. 승인 사유를 기록하세요.')
 version=datetime.datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+uuid.uuid4().hex[:6];dest=d/'review/approved'/version;dest.parent.mkdir(exist_ok=True)
 temp=dest.with_name('.'+version);shutil.copytree(draft,temp);record={'schema_version':2,'episode':ep,'reviewer':{'name':operator.strip()},'status':'approved','operator':operator.strip(),'note':note,'checked_cameras':checked,'approved_at':datetime.datetime.now().astimezone().isoformat(),'exceptions':empty,'files':snapshot([temp/'mask'],temp),'basis':json.loads((draft/'basis.json').read_text())}
 if (temp/'hand_sides').is_dir():record['hand_sides']=snapshot([temp/'hand_sides'],temp)
 save(temp/'approval.json',record);temp.rename(dest)
 for f in dest.rglob('*'):
  if f.is_file():f.chmod(0o444)
 save(d/'review/approved.json',{'version':version})
 d=relocate(project,ep,'approved');return d/'review/approved'/version

def approved(project,ep):
 d=root(project,ep);pointer=d/'review/approved.json'
 if not pointer.exists():raise ValueError('승인된 마스크가 없습니다. 06_mask_review.py에서 검수·승인하세요.')
 version=json.loads(pointer.read_text())['version']
 if Path(version).name!=version:raise ValueError('Invalid approval version')
 dest=d/'review/approved'/version;r=json.loads((dest/'approval.json').read_text());require_basis(d,d/'review/draft')
 if r.get('status')!='approved' or r['files']!=snapshot([dest/'mask'],dest):raise ValueError('Approved masks changed')
 if r['files']!=snapshot([d/'review/draft/mask'],d/'review/draft'):raise ValueError('승인 이후 초안이 바뀌었습니다. 다시 승인하세요.')
 if 'hand_sides' in r:
  if r['hand_sides']!=snapshot([dest/'hand_sides'],dest):raise ValueError('Approved masks changed')
  if r['hand_sides']!=snapshot([d/'review/draft/hand_sides'],d/'review/draft'):raise ValueError('승인 이후 손별 라벨이 바뀌었습니다. 다시 승인하세요.')
 return dest

def require_tracking_approval(out):
 from tracking_paths import resolve_input
 project,out=resolve_input(out);version=approved(project,out.name);record=json.loads((out/'approval_source.json').read_text())
 if record['version']!=version.name or (out/'mask').resolve()!=(version/'mask').resolve():raise ValueError('추적 입력이 현재 승인본과 다릅니다. 다시 준비하세요.')
 return version/'mask'


def approval_summary(project,ep):
 """Read the current approval only after validating it against the draft."""
 d=root(project,ep)
 if not (d/'review/approved.json').exists():
  history=d/'review/approved'
  return {'status':'needs_approval' if history.exists() and any(history.iterdir()) else 'pending'}
 try:
  dest=approved(project,ep)
  record=json.loads((dest/'approval.json').read_text())
  return {'status':'approved','name':record.get('reviewer',{}).get('name',record['operator']),
          'approved_at':record['approved_at'],'version':dest.name}
 except (OSError,ValueError,KeyError,TypeError) as ex:
  return {'status':'needs_approval','reason':str(ex)}
