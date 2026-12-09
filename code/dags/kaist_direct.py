"""중앙 Airflow 하나에서 PC별 전체 파이프라인 6개를 생성합니다."""
import sys
from pathlib import Path
from datetime import datetime,timezone
sys.path.insert(0,str(Path(__file__).parent))
from direct_worker import poll, poll_mano_batch
from workers import dag_entries,worker,DEFAULT_WORKER,BATCH_DAG,MAX_PARALLEL_RUNS,MAX_OPEN_RUNS,POOL_SLOTS
from airflow.sdk import DAG,Param
from airflow.providers.standard.sensors.python import PythonSensor

STAGES=['prepare_raw','sam_settings_ready','sam3','mask_approved','preflight','track','tracking_approved',
        'prepare_reconstruction','reconstruct','hands','validate','publish']

# PC를 추가/활성화할 때 workers.json의 주소·이름·enabled와 연결 토큰을 설정하세요.
# 반복문을 PC 수만큼 복사하지 않습니다. 모델 코드도 공통 버전을 각 PC에 배포합니다.
for worker_id,mode,dag_id in dag_entries():
    pc=worker(worker_id,require_enabled=False)
    raw=mode=='raw'
    # 특정 촬영 에피소드를 기본값으로 고정하지 않고 실행할 때 반드시 받습니다.
    # target_fps: 처리 fps. UI는 기본 15를 보냅니다. 값이 없는 실행(옵션이 생기기 전)은 30으로 처리된 실행입니다.
    params={'episode_id':Param(type='string',pattern='^ep_[A-Za-z0-9_]+$'),'target_fps':Param(30,enum=[15,30])}
    if not raw:
        # 빈 sam_prompt = RAW 전처리만 하고 sam_settings_ready에서 분할 대상 저장을 기다립니다(UI 'SAM3 설정 대기').
        params.update(sam_prompt=Param(type='string',minLength=0,maxLength=200),
                      sam_scene=Param('2d',enum=['2d']),sam_settings_confirmed=Param(False,type='boolean'),
                      # text: 기존 텍스트 분할 / bbox_track: 첫 프레임 bbox+텍스트 단일 물체 추적(테스트 옵션)
                      # point_track: 첫 프레임 포인트(포함/제외)+텍스트 단일 물체 추적(테스트 옵션)
                      sam_object_mode=Param('text',enum=['text','bbox_track','point_track']),
                      sam_object_bboxes=Param(None,type=['null','object']),
                      sam_object_points=Param(None,type=['null','object']),
                      # 손 분할 방식. text: 텍스트 기준선+손 ROI(기존) / point_track: 첫 프레임 포인트 → 손 추적(텍스트 손 분할 생략)
                      sam_hand_mode=Param('text',enum=['text','point_track']),
                      sam_hand_points=Param(None,type=['null','object']),
                      # 기준 프레임(테스트 옵션): 포인트를 찍은 프레임의 카메라별 RAW 번호 [c1,c2,c3,c4]. 없으면 첫 프레임 기준.
                      sam_seed_raw=Param(None,type=['null','array']))
    with DAG(dag_id,schedule=None,catchup=False,start_date=datetime(2026,1,1,tzinfo=timezone.utc),
             max_active_runs=MAX_OPEN_RUNS,max_active_tasks=POOL_SLOTS,is_paused_upon_creation=True,
             params=params,tags=['kaist',worker_id,'연결됨' if pc['enabled'] else '미연결'],
             default_args={'pool':pc['pool'],'retries':0}) as dag:
        previous=None
        # 낮 실행(첫 실행): 추적 검수까지만. 3D 복원 준비·3D 복원·MANO·저장은 '3D 복원 일괄 실행'(BATCH_DAG)이 순서대로 합니다.
        stages = STAGES[:STAGES.index('prepare_reconstruction')] if mode=='day' else STAGES
        for stage in ['prepare_raw'] if raw else stages:
            # worker_id는 DAG에 고정합니다. 실행 파라미터를 바꿔 다른 PC로 우회하지 않습니다.
            task=PythonSensor(task_id=stage,python_callable=poll,
                              op_kwargs={'stage':stage,'worker_id':worker_id},mode='reschedule',
                              poke_interval=15,timeout=7*24*3600)  # 15초 간격 확인. 5초로 줄이면 이전 확인의 종료 보고보다 다음 확인이 먼저 예약돼 Airflow가 "state mismatch"로 실패 처리합니다(2026-11-13). 승인 직후는 UI가 바로 깨웁니다(nudge).
            if previous:previous >> task
            previous=task
    globals()[dag_id]=dag
# PC마다 에피소드 최대 MAX_PARALLEL_RUNS(2)개가 동시에 진행되고, 그 이상은 대기합니다.
# Sensor는 원격 GPU를 직접 점유하지 않으므로 실제 GPU 동시 연산 수 제한은 각 PC Worker의 GPU 슬롯(gpu_slots.py)이 담당합니다.

# 3D 복원 일괄 실행: 낮 실행(추적 검수까지 끝남)을 선택한 순서로 3D 복원 → MANO → 저장까지 이어갑니다.
with DAG(BATCH_DAG, schedule=None, catchup=False, max_active_runs=1,
         start_date=datetime(2026,1,1,tzinfo=timezone.utc), tags=['kaist', DEFAULT_WORKER],
         params={'sources': Param(type='array', minItems=1),
                 # 이미 3D 복원까지 끝난 에피소드 중 업데이트 전 코드로 만든 것도 3D 복원부터 다시 함
                 'redo_3d': Param(True, type='boolean')},
         default_args={'pool':worker(DEFAULT_WORKER,False)['pool'],'retries':0}) as mano_batch:
    PythonSensor(task_id='process_in_order', python_callable=poll_mano_batch,
                 mode='reschedule', poke_interval=20, timeout=7*24*3600)
