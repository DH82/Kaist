#!/usr/bin/env python3
"""Completed reconstruction -> HandQuery multi-view 2D -> temporal MANO fit -> native review.
No inference starts with --check. Existing source data is never modified.

2026-12-11: 오른손 한 손 피팅은 HandQuery(arXiv 2611.36369) 방식입니다. 카메라 4대 영상에서 MANO 정점 778개의 2D 위치를 추정하고
(18), 시간 평활을 넣어 MANO를 맞춘 뒤 예전(v7)과 같은 파일 형식으로 저장합니다(19). HaMBA·MediaPipe는 쓰지 않습니다.
결과 파일(hand_v1/hand_reg*.pkl, integrity.json, review/…) 이름·형식은 그대로이고, 중간 결과는 hands/handquery/에 둡니다.
2026-12-14: 왼손·양손(--hand-side left|both)도 HandQuery입니다. 작업자가 SAM 손 포인트를 손마다(오른손/왼손) 찍은 에피소드는
SAM이 손별 추적 마스크(04_masks/<ep>/hand_track/<cam>/sides/<side>/)를 남기고, 마스크 검수가 그것을 손별 라벨(hand_sides)로
옮겨 오른손/왼손 브러시로 고칩니다. 여기서 승인된 손 마스크(두 손 합집합)를 승인본의 손별 라벨 기준으로 손별로 나눠 손마다 추정·피팅합니다. 왼손은 운영 형식(오른손 MANO + x 반전, hand_reg_cidx 키 0)으로 바꿔 저장합니다.
오른손 한 손 실행의 설정·계약·결과는 바뀌지 않습니다. 예전 v7 경로(run_v7)는 이미 만든 결과의 검증에만 남아 있습니다.
"""
import argparse,importlib,json,os,shutil,subprocess,sys,time
from pathlib import Path
import pipeline
from mask_review import lock
from stage_refs import source,link
from resume_steps import digest,snapshot,step,preserve
from sam_settings import save
from live_log import Display
import hand_profile
recon=importlib.import_module('10_reconstruct');HERE=Path(__file__).resolve().parent

def resolve_side(root,episode,requested,previous=None):
 if requested:return requested,'operator argument'
 if previous:return previous['side'],previous.get('side_source','saved run setting')
 config=root/'episodes.all.json'
 record=json.loads(config.read_text()).get(episode,{}) if config.exists() else {}
 if record.get('num_hands')==1 and record.get('hand_side')=='right' and record.get('hand_identity_source'):
  return 'right',record['hand_identity_source']
 raise ValueError('손 설정이 필요합니다: --hand-side right, left 또는 both.')

def resolve_profile(root,episode,requested,previous=None):
 """사람별 형상 프로필 (경로, {'id','sha256'}) 또는 (None, None). 우선순위: 명령 인자 → 이전 실행 설정 → episodes.all.json의 hand_profile."""
 ref=requested
 if ref is None and previous is not None:
  ref=(previous.get('shape_profile') or {}).get('id')
  if ref is None:return None,None  # 프로필 없이 시작한 실행은 재개해도 그대로 둡니다.
 if ref is None:
  config=root/'episodes.all.json'
  ref=(json.loads(config.read_text()).get(episode,{}) if config.exists() else {}).get('hand_profile')
 if not ref:return None,None
 path=hand_profile.resolve(ref,root)
 profile,sha=hand_profile.load(path)
 return path,{'id':profile['profile_id'],'sha256':sha}

def fit_settings(side,side_source,profile=None):
 if side not in ('right','both'):raise ValueError('Unsupported hand side')
 # v7(2026-11-26): 손가락이 영상을 따라가도록 손가락 시간축 가중치 5e5 → 500, 전체 화면에서 못 찾은 MediaPipe 손은
 # 손 마스크 주변을 잘라 다시 검출(mp_crop), MediaPipe 관절을 ±4프레임 평활(mp_smooth). v6 결과는 새 시도로 다시 피팅합니다.
 settings={'algorithm':'mano-geometric-shared-shape-v7','rotation_representation':'6D_to_SO3','side':side,'side_source':side_source,'iterations':1500,'temp_weight':500000,'hamba_weight':.01,'seed':1027,'num_cams':4,'w_mask':1.0,'w_mask_cover':1.0,'cover_max_px':40.0,'wrist_weight':0.1,'staged_fit':True,'w_silhouette':0.0,'silhouette_size':64,'silhouette_every':10,'pose_temp_weight':500,'w_pose_prior':25.0,'shared_shape':True,'shape_frames':'','shape_frame_count':12,'shape_iters':3000,'shape_lr':1e-3,'shape_prior_weight':1.0,'shape_max_delta':1.0,'camera_init_iters':300,'fit_shape':False,'fit_shape_lr':2e-3,'fit_shape_max_delta':0.0,'fit_shape_temporal_weight':1.0,'robust_joint_delta':5.0,'mp_crop':True,'mp_smooth':4}
 if profile:
  # 형상만 프로필로 고정하고 나머지 피팅 설정은 그대로입니다. 프로필 없는 실행의 설정 값은 바꾸지 않습니다.
  settings.update(algorithm=hand_profile.ALGORITHM,shared_shape=False,shape_profile={'id':profile['id'],'sha256':profile['sha256']})
 return settings

def hand_mask_inputs(case):
 # Approved tracking masks carry PNGs; their semantic ID metadata lives upstream.
 from mask_paths import episode_root
 mask=case/'mask'
 approved=episode_root(case.parent.parent,case.name)/'mask'
 infos={c:(mask/f'mask_info_{c}.json' if (mask/f'mask_info_{c}.json').is_file() else approved/f'mask_info_{c}.json') for c in range(4)}
 for c,info in infos.items():
  if not info.is_file():raise ValueError('SAM3 hand mask metadata missing: '+str(info))
  labels=json.loads(info.read_text())
  ids=[str(k) for k,v in labels.items() if isinstance(v,str) and 'hand' in v.lower()]
  if not ids:raise ValueError('SAM3 hand mask ID missing: '+str(info))
  for mid in ids:
   if not (mask/str(c)/mid).is_dir():raise ValueError('SAM3 hand mask folder missing: '+str(mask/str(c)/mid))
 return mask,infos

def hand_mask_contract(case):
 mask,infos=hand_mask_inputs(case)
 return {'images':snapshot([mask],case),'labels':{str(c):digest(p) for c,p in infos.items()}}

def make_hand_contract(case,prepared,mono,settings):
 codepaths=[mono/'data_process/data_process_hands.py',mono/'data_process/Hamba/script_hand_recon.py',HERE/'hand_stage_worker.py',HERE/'18_fit_hands.py',HERE/'mano_integrity.py',mono/'data_process/models/mano_wrapper.py']
 modelpaths=[mono/'data/mano_faces.pkl',mono/'data_process/Hamba/ckpts/hamba/checkpoints/hamba.ckpt',mono/'data_process/Hamba/_DATA/data/mano',mono/'data_process/Hamba/_DATA/vitpose_ckpts/vitpose+_huge/wholebody.pth']
 return {'settings':settings,'hand_masks':hand_mask_contract(case),'inputs':snapshot([prepared/'color',prepared/'metadata.json',prepared/'calibrate.pkl',prepared/'source_frames.json'],prepared),'code':{str(p):digest(p) for p in codepaths},'models':snapshot(modelpaths,mono),'tracking_approval':json.loads((case/'tracking_approval.json').read_text())['decision_id']}

def verify_hand_contract(out,prepared,mono,root=None):
 settings=json.loads((out/'settings.json').read_text())
 if settings.get('algorithm')==HQ_ALGORITHM:
  if settings!=hq_settings(settings['side_source'],settings['side']):raise ValueError('손 복원 설정/알고리즘 변경: 새 시도로 재실행하세요.')
  current=make_hq_contract(out.parent,prepared,mono,root,settings)
  if json.loads((out/'_resume/contract.json').read_text())!=current:raise ValueError('손 복원 입력/코드/모델/설정 변경: 기존 결과를 보존하고 --new-attempt로 재실행하세요.')
  return current
 expected=fit_settings(settings['side'],settings['side_source'],settings.get('shape_profile'))
 if settings!=expected:raise ValueError('손 복원 설정/알고리즘 변경: 새 시도로 재실행하세요.')
 current=make_hand_contract(out.parent,prepared,mono,settings)
 saved=json.loads((out/'_resume/contract.json').read_text())
 if saved!=current:raise ValueError('손 복원 입력/코드/모델/설정 변경: 기존 결과를 보존하고 --new-attempt로 재실행하세요.')
 return current

HAND_WH=(848,480)  # data_process_hands.py의 RES와 같아야 합니다.

def resized_view(case,prepared,mask,infos,wh):
 """640×480 등 HAND_WH가 아닌 에피소드를 HAND_WH로 늘린 런타임 입력 사본.
 원본(03_prepared, 승인 마스크)은 읽기만 합니다. 색상은 쌍선형, 마스크는 최근접 보간(0/255 유지).
 픽셀 좌표가 u'=(u+0.5)·sx-0.5, v'=(v+0.5)·sy-0.5로 옮겨지므로 K도 fx·sx, cx'=(cx+0.5)·sx-0.5로 보정합니다.
 """
 import hashlib
 from PIL import Image
 W,H=HAND_WH;sx,sy=W/wh[0],H/wh[1]
 src={'color':prepared/'color','mask':mask,'metadata':prepared/'metadata.json'}
 key=hashlib.sha256(json.dumps({'from':list(wh),'to':[W,H],'color':snapshot([prepared/'color'],prepared),'mask':snapshot([mask],mask.parent),
  'metadata':digest(prepared/'metadata.json'),'infos':{str(c):digest(p) for c,p in infos.items()}},sort_keys=True).encode()).hexdigest()
 marker=case/'resize.json'
 if marker.exists() and json.loads(marker.read_text()).get('key')==key:return
 # 기존 링크·사본(이전 해상도 방식 포함)을 비우고 다시 만듭니다. case는 일회용 런타임 폴더입니다.
 for child in list(case.iterdir()):
  if child.name=='hand_v1':continue
  if child.is_symlink() or child.is_file():child.unlink()
  else:shutil.rmtree(child)
 for name in ('calibrate.pkl','source_frames.json'):link(case/name,prepared/name)
 for cam in sorted(p for p in (prepared/'color').iterdir() if p.is_dir()):
  dst=case/'color'/cam.name;dst.mkdir(parents=True,exist_ok=True)
  for f in cam.glob('*.png'):
   with Image.open(f) as im:im.convert('RGB').resize((W,H),Image.BILINEAR).save(dst/f.name)
 for c,info in infos.items():
  for f in (mask/str(c)).rglob('*.png'):
   dst=case/'mask'/str(c)/f.relative_to(mask/str(c));dst.parent.mkdir(parents=True,exist_ok=True)
   with Image.open(f) as im:im.convert('L').resize((W,H),Image.NEAREST).point(lambda v:255 if v>127 else 0).save(dst)
  (case/'mask'/str(c)).mkdir(parents=True,exist_ok=True);link(case/'mask'/f'mask_info_{c}.json',info)
 meta=json.loads((prepared/'metadata.json').read_text())
 ks=[]
 for K in meta['intrinsics']:
  K=[list(map(float,r)) for r in K]
  K[0][0]*=sx;K[0][2]=(K[0][2]+.5)*sx-.5;K[1][1]*=sy;K[1][2]=(K[1][2]+.5)*sy-.5;ks.append(K)
 meta.update(WH=[W,H],intrinsics=ks,resized_from=list(wh),resize_scale=[sx,sy])
 save(case/'metadata.json',meta)
 save(marker,{'key':key,'from':list(wh),'to':[W,H],'scale':[sx,sy],'note':'손 단계 전용 리사이즈 사본. 원본은 변경하지 않음.'})
 print(f'손 단계 입력 리사이즈: {wh[0]}×{wh[1]} → {W}×{H} (x {sx:.4f}, y {sy:.4f}), 카메라 내부 파라미터 보정',flush=True)

def prepare_view(out,prepared,mono,episode):
 # Stable relative links keep checkpoint arguments unchanged across restarts.
 runtime=out/'_runtime';runmono=runtime/'Mono';data=runmono/'data_process';data.mkdir(parents=True,exist_ok=True)
 for p in mono.iterdir():
  if p.name!='data_process':link(runmono/p.name,p)
 for p in (mono/'data_process').iterdir():link(data/p.name,p)
 case=runtime/'inputs'/episode;case.mkdir(parents=True,exist_ok=True)
 mask,infos=hand_mask_inputs(out.parent)
 wh=json.loads((prepared/'metadata.json').read_text())['WH']
 if list(wh)!=list(HAND_WH):
  # HaMBA/MANO 코드는 848×480(RES)에 맞춰져 있습니다. 다른 해상도는 원본을 건드리지 않고
  # 런타임 입력만 848×480으로 늘린 사본을 만들고, 카메라 내부 파라미터도 같은 비율로 보정합니다.
  resized_view(case,prepared,mask,infos,wh)
 else:
  for name in ('color','metadata.json','calibrate.pkl','source_frames.json'):
   link(case/name,prepared/name)
  # Keep approved PNGs and semantic IDs together in the disposable runtime view.
  (case/'mask').mkdir(exist_ok=True)
  for c,info in infos.items():
   link(case/'mask'/str(c),mask/str(c))
   link(case/'mask'/f'mask_info_{c}.json',info)
 (out/'hand_v1').mkdir(exist_ok=True);link(case/'hand_v1',out/'hand_v1')
 return case,runmono

def run_v7(case,side=None,check=False,new=False,open_view=True,profile_ref=None):
 case=case.resolve()
 if case.parent.name!='06_reconstruction':raise ValueError('06_reconstruction/<episode> 폴더를 입력하세요.')
 project=case.parent.parent
 with lock(project):
  recon.verify_outputs(case);prepared=source(case);root,pt,env=pipeline.runtime();mono=pt/'Mono';python=str(root/'hamba-env/bin/python');out=case/'hands'
  previous=json.loads((out/'settings.json').read_text()) if (out/'settings.json').exists() else None
  side,side_source=resolve_side(root,case.name,side,previous)
  env['PYTHONPATH']=str(mono/'data_process')+os.pathsep+str(mono/'data_process/Hamba')+os.pathsep+env.get('PYTHONPATH','');env.pop('DISPLAY',None);env.pop('XAUTHORITY',None);env['PYOPENGL_PLATFORM']='egl';env['HF_HUB_OFFLINE']='1'
  subprocess.run([python,str(HERE/'hand_stage_worker.py'),'check','--mono',str(mono)],cwd=mono,env=env,check=True)
  print('선택한 손:',side,'· 근거:',side_source,flush=True)
  profile_path,profile=resolve_profile(root,case.name,profile_ref,None if new else previous)
  if profile and side!='right':raise ValueError('손 형상 프로필은 아직 오른손 단일 피팅에서만 지원합니다.')
  print('손 형상:',f"프로필 {profile['id']} ({profile['sha256'][:12]}) · {profile_path}" if profile else '에피소드별 공유 형상 보정',flush=True)
  hand_mask_inputs(case)
  if check:print('HaMBA/MANO 실행 전 검사 완료 (추론은 실행하지 않음)');return
  if new and out.exists():
   # Archive entire self-contained run. Historic runtime links are reference-only.
   target=project/'99_history/hands'/case.name/pipeline.stamp();target.parent.mkdir(parents=True,exist_ok=True);__import__('stage_refs').move(out,target)
  out.mkdir(exist_ok=True);T=int(json.loads((prepared/'metadata.json').read_text())['frame_num'])
  settings=fit_settings(side,side_source,profile)
  contract=make_hand_contract(case,prepared,mono,settings)
  cp=out/'_resume/contract.json';cp.parent.mkdir(exist_ok=True)
  if cp.exists() and json.loads(cp.read_text())!=contract:raise ValueError('손 복원 입력/코드/설정 변경: --new-attempt로 기존 결과를 보관하고 재실행하세요.')
  save(cp,contract);save(out/'settings.json',settings)
  work,runmono=prepare_view(out,prepared,mono,case.name);display=Display();started=time.monotonic()
  hamba_out=out/'hamba'/case.name;hamba_out.mkdir(parents=True,exist_ok=True)
  validated=set()  # 이번 실행에서 방금 만든 결과를 이미 검사한 구간(같은 파일을 연달아 두 번 검사하지 않음)
  def validate(action):subprocess.run([python,str(HERE/'hand_stage_worker.py'),action,'--out',str(out),'--case',str(work),'--frames',str(T),'--side',side],cwd=runmono,env=env,check=True)
  try:
   save(out/'state.json',{'status':'running','side':side})
   def hamba():
    for dependent in ('19','preview'):preserve(out/'_resume'/f'{dependent}.json',out)
    if (out/'hand_v1/fit_checkpoint.pkl').exists():
     preserve(out/'hand_v1',out);(out/'hand_v1').mkdir()
    # Only camera results from successful validation can be reused after interruption.
    for c in range(4):
     folder=hamba_out/str(c)
     if (folder/'results.pt').exists():
      receipt=out/'_resume'/f'hamba_camera_{c}.json'
      try:
       old=json.loads(receipt.read_text());valid=old['files']==snapshot([folder/'results.pt']+[folder/f'{f}_all.jpg' for f in range(T)],out)
      except (OSError,ValueError,KeyError):valid=False
      if not valid:preserve(folder,out)
    cmd=[python,'-u','script_hand_recon.py','--img_folder',str(work.parent),'--out_folder',str(out/'hamba')]
    def keep_valid_cameras():
     # Save only individually validated completed cameras, even on interruption.
     for c in range(4):
      if not (hamba_out/str(c)/'results.pt').exists():continue
      result=subprocess.run([python,str(HERE/'hand_stage_worker.py'),'camera','--camera',str(c),'--out',str(out),'--case',str(work),'--frames',str(T),'--side',side],cwd=runmono,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
      if result.returncode==0:save(out/'_resume'/f'hamba_camera_{c}.json',{'files':snapshot([hamba_out/str(c)/'results.pt']+[hamba_out/str(c)/f'{f}_all.jpg' for f in range(T)],out)})
    # 전체 검사(validate 'hamba')가 통과하면 4개 카메라 기록을 모두 남기므로, 카메라별 개별 검사는
    # 중단·실패했을 때만 합니다(예전에는 성공해도 같은 파일을 카메라별로 한 번 더 검사·해시했음).
    try:
     recon.logged(cmd,mono/'data_process/Hamba',env,out/'logs/18_hamba.log','18 · HaMBA 손 복원',display)
     validate('hamba')
    except BaseException:
     keep_valid_cameras();raise
    for c in range(4):save(out/'_resume'/f'hamba_camera_{c}.json',{'files':snapshot([hamba_out/str(c)/'results.pt']+[hamba_out/str(c)/f'{f}_all.jpg' for f in range(T)],out)})
    validated.add('hamba')
   step(out,'18',hamba,[f'hamba/{case.name}/{c}' for c in range(4)])
   if 'hamba' not in validated:validate('hamba')  # 재개로 18을 건너뛴 경우에만 다시 검사
   def fit():
    preserve(out/'_resume/preview.json',out)
    cmd=[python,'-u',str(runmono/'data_process/data_process_hands.py'),'--hamba_base_path',str(out/'hamba'),'--phystwin_base_path',str(work.parent),'--case_name',case.name,'--temp_weight','500000','--hamba_weight','0.01','--log','hand_v1','--seed','1027','--num_iters','1500','--num_hands','1' if side=='right' else '2','--num_cams','4','--resume','--observations-cache',str(out/'observations.pkl')]
    for key in ('w_mask','w_mask_cover','cover_max_px','wrist_weight','w_silhouette','silhouette_size','silhouette_every','pose_temp_weight','w_pose_prior','camera_init_iters','fit_shape_lr','fit_shape_max_delta','fit_shape_temporal_weight','robust_joint_delta'):
     cmd += ['--'+key,str(settings[key])]
    if settings.get('mp_crop'):cmd += ['--mp_crop']
    if settings.get('mp_smooth'):cmd += ['--mp_smooth',str(settings['mp_smooth'])]
    if settings['fit_shape']:cmd += ['--fit_shape']
    if settings['staged_fit']:cmd += ['--staged_fit']
    if settings.get('shape_profile'):
     if hand_profile.sha256(profile_path)!=settings['shape_profile']['sha256']:raise ValueError('손 형상 프로필 파일이 바뀌었습니다. 새 ID로 만들거나 --new-attempt로 다시 실행하세요.')
     cmd += ['--shape_profile',str(profile_path),'--shape_profile_sha256',settings['shape_profile']['sha256']]
    if settings['shared_shape']:
     cmd += ['--shared_shape']
     for key in ('shape_frames','shape_frame_count','shape_iters','shape_lr','shape_prior_weight','shape_max_delta'):
      cmd += ['--'+key,str(settings[key])]
    recon.logged(cmd,runmono,env,out/'logs/19_mano.log','19 · MANO 시간축 피팅 (프레임 체크포인트 재개)',display);validate('fit');validated.add('fit')
   fit_outputs=['hand_v1/hand_reg.pkl','hand_v1/hand_reg_params.pkl','hand_v1/hand_reg_cidx.pkl','hand_v1/integrity.json','observations.pkl']
   if settings['shared_shape']:fit_outputs += ['hand_v1/shared_shape.pkl','hand_v1/shared_shape.json']
   if settings.get('shape_profile'):fit_outputs += ['hand_v1/shape_profile_used.json']
   if settings.get('mp_crop') or settings.get('mp_smooth'):fit_outputs += ['hand_v1/mediapipe_v7.json']
   step(out,'19',fit,fit_outputs)
   if 'fit' not in validated:validate('fit')  # 재개로 19를 건너뛴 경우에만 다시 검사
   step(out,'preview',lambda:validate('preview'),['review/mano_review.mp4','review/frames','review/validation.json'])
   recon.verify_outputs(case);save(out/'state.json',{'status':'review_pending','seconds':round(time.monotonic()-started,2),'side':side})
   print(f'손 복원 완료 · 이번 실행 {time.monotonic()-started:.1f}초\n결과: {out}\n검수: python3 {HERE/"19_review_hands.py"} {out}')
  except BaseException as ex:save(out/'state.json',{'status':'interrupted','error':str(ex)});raise
  finally:display.clear()
 if open_view and os.environ.get('DISPLAY'):subprocess.Popen([sys.executable,str(HERE/'19_review_hands.py'),str(out)],start_new_session=True)

# ---- HandQuery (오른손 · 왼손 · 양손) ------------------------------------------------------------
HQ_SIDES={'right':['right'],'left':['left'],'both':['right','left']}
HQ_ALGORITHM='handquery-multiview-mano-v1'
HQ_CKPT='handquery/checkpoints/handquery_vitb.pt'  # weight 폴더 기준 상대경로 (repro/weights.py의 handquery, compose.yaml에서 마운트)

def hq_ckpt(root):
 """체크포인트 위치: pipeline_root 아래, 없으면 dependency_root 아래(Docker 이미지에서 weight가 마운트되는 곳)."""
 dep=json.loads((HERE/'runtime.local.json').read_text()).get('dependency_root')
 for base in [root]+([Path(dep)] if dep else []):
  if (base/HQ_CKPT).is_file():return base/HQ_CKPT
 raise ValueError('Model missing: '+str((Path(dep) if dep else root)/HQ_CKPT))

def hq_settings(side_source,side='right'):
 # 값은 hq_stage_worker.py의 상수(TEMPORAL_W, FIT_ITERS, LR)와 같아야 합니다. 2026-12-07~09 평가(시간 평활 1e6)에서 고른 설정입니다.
 settings={'algorithm':HQ_ALGORITHM,'rotation_representation':'axis_angle_PCA45_to_SO3','side':side,'side_source':side_source,
  'network':'HandQuery ViT-B (arXiv 2611.36369)','checkpoint':Path(HQ_CKPT).name,'num_cams':4,
  'landmarks':'778 MANO vertices, 2D + sigma + visibility per camera','fit_iters':[150,300,200],'lr':0.01,'temporal_weight':1e6,'beta_weight':0.0,
  'shared_shape':'sequence-estimated by HandQuery fit','shape_profile':None,'mediapipe':False,'hamba':False,
  'converted_to':'production hand_reg_params format (SO3 matrices, camera-0 frame)'}
 if side!='right':
  # 왼손·양손에만 더하는 키(오른손 실행의 설정은 그대로). 값은 hq_stage_worker.py의 상수와 같아야 합니다.
  settings.update(sides=HQ_SIDES[side],shape_per_hand=True,
   hand_split={'source':'approved per-hand labels (review/approved/<ver>/hand_sides/<cam>/<side>: SAM per-hand tracks edited in mask review); approvals without labels: SAM per-hand tracks (04_masks/<ep>/hand_track/<cam>/sides/<side>)',
               'rule':'approved hand pixel -> its hand label; unlabeled pixel -> nearest labeled hand','max_px':'4% of max(W,H)'},
   left_hand={'fit_model':'MANO_LEFT with shapedirs x-sign fix','stored_as':'right MANO + x mirror (production convention), hand_reg_cidx key 0'})
 return settings

def hq_codepaths(mono):
 return [HERE/'18_fit_hands.py',HERE/'hq_stage_worker.py',HERE/'mano_integrity.py',mono/'data_process/models/mano_wrapper.py']+sorted(p for p in (HERE/'handquery').rglob('*.py') if '__pycache__' not in p.parts)

def hand_tracks(case):
 """양손 나누기 기준 폴더.
 승인본의 손별 라벨(review/approved/<ver>/hand_sides/<cam>/<side>/): SAM 손별 추적으로 시작해 마스크 검수에서 오른손/왼손으로 고친 것.
 승인본에 라벨이 없으면(이 기능 이전 승인) SAM 손별 추적(04_masks/<ep>/hand_track/<cam>/sides/<side>/). 승인 시 폴더째 이동하므로 링크로 찾습니다."""
 labels=(case/'mask').resolve().parent/'hand_sides'
 if labels.is_dir():return labels
 from mask_paths import episode_root
 return episode_root(case.parent.parent,case.name)/'hand_track'

def hand_side_dir(tracks,c,side):
 # hq_stage_worker.side_track_path와 같은 규칙입니다.
 return tracks/str(c)/side if tracks.name=='hand_sides' else tracks/str(c)/'sides'/side

def hand_track_contract(case,sides):
 tracks=hand_tracks(case);files=[];labels=tracks.name=='hand_sides'
 for c in range(4):
  for side in sides:
   if not hand_side_dir(tracks,c,side).is_dir():
    raise ValueError(f'손별 라벨이 없습니다: camera {c+1} {side}. 마스크 검수를 다시 승인하세요.' if labels else f'손별 SAM 추적 마스크가 없습니다: camera {c+1} {side}. 손 포인트를 손마다 찍어 SAM3를 다시 실행하세요.')
   files.append(hand_side_dir(tracks,c,side))
  if not labels:files.append(tracks/str(c)/'record.json')
 return {'source':'approved_labels' if labels else 'sam_tracks','files':snapshot(files,tracks)}

def make_hq_contract(case,prepared,mono,root,settings):
 models=snapshot([mono/'data/mano_faces.pkl',mono/'data_process/Hamba/_DATA/data/mano'],mono);models[HQ_CKPT]=digest(hq_ckpt(root))
 extra={'hand_tracks':hand_track_contract(case,settings['sides'])} if settings['side']!='right' else {}
 return {**extra,'settings':settings,'hand_masks':hand_mask_contract(case),'inputs':snapshot([prepared/'color',prepared/'metadata.json',prepared/'calibrate.pkl',prepared/'source_frames.json'],prepared),'code':{str(p):digest(p) for p in hq_codepaths(mono)},'models':models,'tracking_approval':json.loads((case/'tracking_approval.json').read_text())['decision_id']}

def hand_mask_ids(case):
 """카메라별 손 마스크 ID 목록(승인된 마스크의 mask_info 라벨에 'hand'가 든 것)."""
 _,infos=hand_mask_inputs(case)
 return {str(c):[str(k) for k,v in json.loads(p.read_text()).items() if isinstance(v,str) and 'hand' in v.lower()] for c,p in infos.items()}

def run_handquery(case,project,prepared,root,mono,python,env,out,side_source,check,new,profile_ref,side='right'):
 env['PYTHONPATH']=str(HERE)+os.pathsep+str(mono/'data_process')+os.pathsep+env.get('PYTHONPATH','');env.pop('DISPLAY',None);env.pop('XAUTHORITY',None);env['PYOPENGL_PLATFORM']='egl';env['HF_HUB_OFFLINE']='1'
 worker=[python,'-u',str(HERE/'hq_stage_worker.py')];common=['--mono',str(mono),'--ckpt',str(hq_ckpt(root))]
 subprocess.run(worker+['check']+common,cwd=mono,env=env,check=True)
 sides=HQ_SIDES[side]
 print('선택한 손:',side,'· 근거:',side_source,flush=True)
 print('손 피팅: HandQuery 다시점 피팅 · 손 형상(β)은 에피소드 영상에서 추정'+(' (지정한 형상 프로필 '+str(profile_ref)+'은(는) 쓰지 않습니다)' if profile_ref else ''),flush=True)
 ids=hand_mask_ids(case)
 if side!='right':
  # 손별 라벨/추적 마스크가 없으면 추론 전에 멈춥니다
  source=hand_track_contract(case,sides)['source']
  print('양손 나누기 기준:',{'approved_labels':'마스크 검수에서 승인한 손별 라벨','sam_tracks':'SAM 손별 추적 (승인본에 손별 라벨 없음)'}[source],'·',hand_tracks(case),flush=True)
 if check:print('HandQuery/MANO 실행 전 검사 완료 (추론은 실행하지 않음)');return
 if new and out.exists():
  target=project/'99_history/hands'/case.name/pipeline.stamp();target.parent.mkdir(parents=True,exist_ok=True);__import__('stage_refs').move(out,target)
 out.mkdir(exist_ok=True)
 settings=hq_settings(side_source,side);contract=make_hq_contract(case,prepared,mono,root,settings)
 cp=out/'_resume/contract.json';cp.parent.mkdir(exist_ok=True)
 if cp.exists() and json.loads(cp.read_text())!=contract:raise ValueError('손 복원 입력/코드/설정 변경: --new-attempt로 기존 결과를 보관하고 재실행하세요.')
 save(cp,contract);save(out/'settings.json',settings)
 display=Display();started=time.monotonic();args=common+['--out',str(out),'--case',str(case),'--prepared',str(prepared)]
 if side!='right':args+=['--sides',json.dumps(sides),'--tracks',str(hand_tracks(case))]
 try:
  save(out/'state.json',{'status':'running','side':side})
  def net():
   for dependent in ('19','preview'):preserve(out/'_resume'/f'{dependent}.json',out)
   recon.logged(worker+['net']+args+['--hand-ids',json.dumps(ids)],mono,env,out/'logs/18_handquery.log','18 · HandQuery 다시점 2D 추정',display)
  step(out,'18',net,[f'handquery/{s}_pred2d.npz' for s in sides]+['handquery/scene_inputs.npz','handquery/net.json'])
  fitted=[]
  def fit():
   preserve(out/'_resume/preview.json',out)
   recon.logged(worker+['fit']+args,mono,env,out/'logs/19_mano.log','19 · MANO 피팅 (HandQuery, 시간 평활)',display);fitted.append(1)
  step(out,'19',fit,[f'handquery/{s}_mano_fit.npz' for s in sides]+['handquery/fit.json','hand_v1/hand_reg.pkl','hand_v1/hand_reg_params.pkl','hand_v1/hand_reg_cidx.pkl','hand_v1/integrity.json','hand_v1/shape_profile_used.json'])
  if not fitted:subprocess.run(worker+['validate']+args,cwd=mono,env=env,check=True)  # 재개로 19를 건너뛴 경우에만 다시 검사
  step(out,'preview',lambda:subprocess.run(worker+['preview']+args,cwd=mono,env=env,check=True),['review/mano_review.mp4','review/frames','review/validation.json'])
  recon.verify_outputs(case);save(out/'state.json',{'status':'review_pending','seconds':round(time.monotonic()-started,2),'side':side})
  print(f'손 복원 완료 · 이번 실행 {time.monotonic()-started:.1f}초\n결과: {out}\n검수: python3 {HERE/"19_review_hands.py"} {out}')
 except BaseException as ex:save(out/'state.json',{'status':'interrupted','error':str(ex)});raise
 finally:display.clear()

def run(case,side=None,check=False,new=False,open_view=True,profile_ref=None):
 case=case.resolve()
 if case.parent.name!='06_reconstruction':raise ValueError('06_reconstruction/<episode> 폴더를 입력하세요.')
 project=case.parent.parent;root,pt,env=pipeline.runtime();out=case/'hands'
 previous=json.loads((out/'settings.json').read_text()) if (out/'settings.json').exists() else None
 side,side_source=resolve_side(root,case.name,side,previous)
 if side not in HQ_SIDES:raise ValueError('Unsupported hand side')
 with lock(project):
  recon.verify_outputs(case);prepared=source(case)
  run_handquery(case,project,prepared,root,pt/'Mono',str(root/'hamba-env/bin/python'),env,out,side_source,check,new,profile_ref,side)
 if not check and open_view and os.environ.get('DISPLAY'):subprocess.Popen([sys.executable,str(HERE/'19_review_hands.py'),str(out)],start_new_session=True)

def verify(out):
 out=Path(out).resolve()
 recon.verify_outputs(out.parent)
 prepared=source(out.parent);root,pt,env=pipeline.runtime()
 verify_hand_contract(out,prepared,pt/'Mono',root)
 if json.loads((out/'state.json').read_text())['status']!='review_pending':raise ValueError('MANO 실행 완료 후 검수하세요.')
 for stage in ('18','19','preview'):
  r=json.loads((out/'_resume'/f'{stage}.json').read_text())
  if r['files']!=snapshot([out/p for p in r['files']],out):raise ValueError('손 복원 결과 변경: '+stage)
 return json.loads((out/'review/validation.json').read_text())

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('input',type=Path);p.add_argument('--hand-side',choices=['right','left','both']);p.add_argument('--hand-profile',help='사람별 손 형상 프로필 ID 또는 JSON 경로 (hand_profile.py)');p.add_argument('--check',action='store_true');p.add_argument('--new-attempt',action='store_true');p.add_argument('--no-view',action='store_true');a=p.parse_args()
 if a.check and a.new_attempt:p.error('--check와 --new-attempt 동시 사용 불가')
 try:run(a.input,a.hand_side,a.check,a.new_attempt,not a.no_view,a.hand_profile)
 except KeyboardInterrupt:p.exit(130,'중단됨. 같은 명령으로 재개하세요.\n')
 except Exception as ex:p.exit(1,'중단: '+str(ex)+'\n')
if __name__=='__main__':main()
