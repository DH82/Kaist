# SAM3 · MANO 변경 이력

- 범위: GitHub 최초 커밋 `a094179`(2026-11-13, *Initial import of KAIST PC stack*) → 2026-11-30
- 최초 커밋에는 파이프라인 원본(`pipeline/current/…`, `00_scripts`, `kaist-full`)이 없고, 어댑터 `worker/app/dags/kaist_runtime.py`가 원본 스크립트를 그대로 호출하는 구조만 있었습니다. 원본은 같은 날 `d7b808d`에서 그대로 가져왔습니다. 아래 "최초"는 **원본 스크립트를 그대로 호출하던 방식**을 뜻합니다.
- MANO 피팅 결과가 버전 사이에 어떻게 달라졌는지는 [mano-fit-verification.md](mano-fit-verification.md)에 따로 정리했습니다.

## 1. 한눈에 보기

| 구분 | 최초 (`a094179`) | 현재 (2026-11-30) |
|---|---|---|
| SAM3 실행 | `05_sam3.py` CLI (프로젝트 전체 잠금, 카메라마다 모델 로드) | `sam3_episode.py` → `sam3_fast.py` (에피소드 단위 잠금, 단계별 모델 1회 로드) |
| SAM3 물체 지정 | 텍스트 프롬프트만 | `text` / `bbox_track` / `point_track` (첫 프레임 bbox·포인트 + 텍스트로 단일 물체 추적) |
| SAM3 손 지정 | 텍스트 | 텍스트(기본) 또는 첫 프레임 손 포인트 추적. PC별 기본 분할 방식 |
| SAM3 카메라 2 손 | — | 180° 돌린 사본으로 추적한 뒤 되돌림 |
| SAM3 소요 시간 | 98프레임 예시 437 s | 272 s (특징 재사용 시험 옵션 211 s) |
| SAM3 동시 실행 | 제한 없음 | RTX 4090 1개, RTX 5090 2개(한 자리를 마법봉과 공유) |
| 마스크 검수 도구 | 수동 편집 | SAM3.1 마법봉, 추적 일괄 교체(앞으로만/양방향), 작업자별 마스크 색 |
| 처리 fps | 30fps | 기본 15fps(30fps 선택 가능) |
| 실행 흐름 | 한 번에 끝까지 | 첫 실행은 추적 검수까지 → **3D 복원 일괄 실행**이 3D 복원 → MANO → 저장, 평일 09:00 이후 새 에피소드 시작 안 함 |
| 일괄 실행 실패 | 한 에피소드 실패 시 전체 중단 | 실패 에피소드만 건너뜀, 업데이트 전 결과는 항상 3D부터 다시, PC 간 이관 |
| MANO 실행 | `18_fit_hands.py` CLI (원본 그대로) | 같은 진입점, `data_process_hands.py` 최적화(CUDA graph) |
| MANO 피팅 속도 | 프레임당 12.8–13.2 s (에피소드당 약 34분) | 프레임당 약 1.9 s (약 6.8배) |
| MANO 알고리즘 | `mano-geometric-shared-shape-v6` | `…-v7` (손가락 시간 가중치 5e5→500, MediaPipe 크롭 재검출, 관절 ±4프레임 평활) → **2026-12-11부터 `handquery-multiview-mano-v1`** (4.9) |
| MANO 보정 실패 | 멈춤 | 다른 기준 카메라·MediaPipe 재검출로 구제(`shape_rescue`) |
| 손 형상 프로필 | — | 사람별 β 고정. NAS `settings.json`으로 PC별 켜기(PC1만)·12-03 촬영분 `User2` 자동, 다른 날짜는 실행할 때 선택(PC 기본값) — [hand-profile.md](hand-profile.md) |

## 2. SAM3

### 2.1 최초 상태

```python
elif stage == 'sam3':
    changed = sam_confirmed and sam_settings_changed(...)
    cli('05_sam3.py', prepared, '--project', project, *(['--new-attempt'] if changed else []))
```

- `05_sam3.py` → `pipeline.main('05')`가 `99_history/pipeline.lock`(**프로젝트 전체 잠금**)을 잡아, SAM3가 도는 동안 다른 에피소드의 SAM3·마스크 검수가 모두 실패.
- 기준선·손 ROI 단계 모두 카메라마다 SAM3 프로세스를 새로 띄워 모델을 에피소드당 8번(회당 약 8–17 s) 로드.
- 물체 분할은 텍스트 프롬프트만.

### 2.2 변경 이력

| 커밋 | 날짜 | 내용 |
|---|---|---|
| `d7b808d` | 11-13 | `sam3_episode.py`: 같은 `pipeline.sam3()`를 **에피소드 단위 잠금**(`99_history/locks/<ep>.lock`)으로 실행 → 에피소드 2개 동시 실행. `sam_object_track.py`(bbox 단일 물체 추적), `sam_wand_server.py`(마법봉). `gpu/env/sam.lock` 고정 |
| `cbbca23` | 11-13 | `sam_object_point_track.py`(포인트 포함/제외 + 텍스트 시드). DAG 파라미터 `sam_object_mode`(`text`/`bbox_track`/`point_track`), `sam_object_bboxes`, `sam_object_points` |
| `11e49bd` | 11-16 | 마스크 검수 **추적 일괄 교체**: 한 프레임 마법봉 결과를 시드로 정·역방향 전파해 대상 마스크 교체. 이전 마스크는 `edit_history`에 보관 |
| `9aaa39f` | 11-16 | 추적 일괄 교체 OOM 수정(역방향 전파 방향 인자, 151프레임 17 s·최대 7.1 GB). **SAM3 설정 대기**: 프롬프트 없이 전처리만 하고 `sam_settings_ready`에서 대기 |
| `426a190` | 11-17 | **SAM3 단계 속도 개선** (2.3) |
| `087a5d7` | 11-17 | 마스크 검수: Enter로 브러시/지우개 편집 저장 |
| `6339f05` | 11-17 | **이미지 특징 재사용** 시험 옵션 (2.4) |
| `c5153df` | 11-18 | **처리 fps 옵션**(기본 15 / 30). 15fps면 전처리에서 동기화된 프레임을 하나 걸러 하나만 남겨 이후 모든 단계·NAS 결과가 15fps. 값은 실행 identity와 전처리 계약에 고정. 이전 실행은 30fps 그대로 |
| `c3da5d7` | 11-18 | 마스크 검수: 현재 프레임부터 **앞으로만** 추적 교체 |
| `37b5b0a` | 11-18 | 고속 경로가 현재 `pipeline.py` 해시를 고정(`PINNED` 갱신) |
| `32cf50e` | 11-19 | **손 포인트 추적 모드**, PC별 기본 분할 방식 (2.5) |
| `0b7cc0d` | 11-19 | **RTX 4090은 SAM3 한 개씩**(다른 GPU 단계는 계속). `gpu_slots.acquire_sam` |
| `7a4ddef` | 11-19 | **RTX 5090**: SAM3 두 자리 중 하나를 마법봉과 공유(`acquire_wand`). 마법봉이 거절되면 10분간 그 자리를 비워 둠. `KAIST_SAM3_SLOTS`로 강제 지정 |
| `c2f9330` | 11-19 | 마법봉 클릭 속도, 한 번 요청으로 저장, 빈 마스크 일괄 조회 |
| `d26f40e` | 11-25 | 연속 모드에서 물체/손 대상 버튼 상시 표시: 4캠 모두 손 포인트가 있으면 손 포인트 모드, 없으면 손 텍스트 |
| `11222cc` | 11-26 | **카메라 2 손 180° 회전 추적** (2.6) |
| `4d68703`, `f04e398` | 11-26 | 작업자가 고르는 손/물체 마스크 색, 마법봉 뒤 Enter 저장 수정, 브러시 반경 기억 |
| `b308e83` | 11-27 | 브라우저 대화상자 대신 화면 안 확인 창(크롬이 대화상자를 막으면 버튼이 무반응이던 문제) |

### 2.3 `426a190` — 모델 1회 로드, bbox/point 모드는 기준선 손만

`sam3_episode.py`가 `pipeline.sam3()` 대신 어댑터 쪽 동등 구현 `dags/sam3_fast.py`를 실행합니다.

- 원본 `00_scripts`는 고치지 않음: 모든 `.py`가 실행 `identity.json`에 해시로 고정되어, 고치면 진행 중·MANO 대기 실행이 모두 실패하기 때문.
- 기준선·ROI 단계를 **단계별 SAM3 프로세스 1개**에서 모든 카메라 처리 → 모델 로드 8회 → 2회. 카메라별 세션은 그대로라 마스크 동일, 재개 기록 형식 유지.
- ROI 단계(`sam_roi_fast.py`)는 SAM이 도는 동안 다음 카메라 영상을 미리 준비(무손실 `libx264rgb`, 디코드 프레임 동일). 기준선 미리보기를 ROI 단계와 동시에 생성.
- bbox/point 모드에서는 물체를 추적기가 따로 계산하므로 기준선은 **손 그룹만** 계산. 물체 추적도 `sam_object_multi.py`로 4캠을 predictor 1개로 처리.
- 안전장치: 미러링한 파이프라인 파일의 sha256(`PINNED`)이 다르면 원본 `pipeline.sam3()`로 자동 대체.
- 검증: `ep_20261116_065605`(98프레임) 손/물체 마스크 픽셀 단위 동일, 437 s → 272 s.

### 2.4 `6339f05` — 이미지 특징 재사용 (시험 옵션, 기본 꺼짐)

- SAM3는 텍스트 프롬프트마다 세션을 리셋해 손·팔·물체마다 모든 프레임을 다시 인코딩(한 프롬프트 시간의 약 70%).
- `sam_feature_reuse.py`: ViT trunk 출력을 GPU에 (영상, 프레임) 단위로 캐시하고 이후 프롬프트는 넥·검출기·트래커만 실행. 상한 `KAIST_SAM_FEATURE_CACHE_GB`(기본 4), 여유 GPU 메모리 2 GB 미만이면 캐시 중단.
- 켜기: Worker 설정 폴더의 `sam_feature_reuse.on` 또는 `KAIST_SAM_FEATURE_REUSE=1`(`=0`은 강제 끔). 완료 기록에 `feature_reuse_test`.
- 검증: 마스크 픽셀 동일, 272 s → 211 s.

### 2.5 `32cf50e` — 손 포인트 추적 모드

- `물체 포인트 + 손 포인트`: 텍스트 기준선 + 손 ROI 대신 첫 프레임 클릭으로 손을 추적(`sam_hand_point_track.py`). 텍스트 "hand" 검출 중 클릭한 손을 고르고, 남은 클릭은 포인트 시드(화면 15% 초과면 거부). 여러 손을 한 번에 추적해 `mask/<cam>/1`로 합침.
- 단계 이름·재개 기록·검수 화면은 그대로. 물체 bbox/포인트 추적과 함께만 허용. 이 모드의 키와 추적기 해시는 사용할 때만 identity에 들어감.
- PC별 기본 분할 방식은 UI DB(`/api/sam-default`)에 저장.
- 검증(PC1, 117프레임): 4캠 66 s, 텍스트 손 마스크 대비 IoU 0.87–0.94, 빈 프레임 없음.

### 2.6 `11222cc` — 카메라 2 손 180° 회전 추적

- 카메라 2는 팔이 아래에서 들어와 손가락이 위를 향합니다. 이 방향에서 SAM3.1 추적 점수가 0 아래로 떨어져 손을 다시 잡지 못했습니다(11-25 촬영 149개 중 25개, 11-26 5개 중 3개).
- `sam_hand_rotate.py`가 `sam_hand_point_track.py`(해시 고정이라 그대로)를 감싸, 돌린 사본으로 추적하고 마스크를 되돌립니다(픽셀 치환, 보간 없음). 대상 카메라는 `KAIST_HAND_ROTATE_CAMS`(기본 `1`, 빈 값 = 끔).
- 30개 시험: 손 프레임 1201 → 3317/3621, 정상 에피소드는 100% 유지, 운영 마스크 대비 IoU 0.91–0.97.

## 3. 실행 흐름 (3D 복원 일괄 실행)

| 커밋 | 날짜 | 내용 |
|---|---|---|
| `cbbca23` | 11-13 | 야간 일괄 실행에 평일 오전 컷오프(시작 뒤 처음 오는 평일 08:00 이후 새 에피소드 시작 안 함) |
| `00ce6fb` | 11-16 | **MANO 이관**(`adopt`): 다른 PC 작업 폴더를 NAS에서 가져와 코드 해시가 같은지 확인 후 이 PC의 새 실행으로 고정 |
| `5818013` | 11-16 | MANO·검사·저장이 "3D 입력/코드/설정 계약 변경"으로 실패하면 재시도를 3D 복원부터(`--auto-new-attempt`, 이전 결과는 `99_history`) |
| `9e60e97`, `a572827` | 11-17 | **단계 초기화**(끝난 단계부터 다시, 결과는 `99_history/reset/`로 이동). 기본값 "3D 복원까지만": MANO는 skipped 처리하고 대기 목록으로 |
| `3c518f8` | 11-17 | 일괄 실행: **실패 에피소드는 건너뛰고 다음 진행**. GPU PC 연결 오류는 다음 확인 때 재시도 |
| `d13b2b5` → `f6af772` | 11-17 | 업데이트 뒤 3D 자동 재복원을 넣었다가 수동 선택 방식으로 되돌림 |
| `2f2af93` | 11-17 | "업데이트 전 대기열은 3D 복원부터 다시": 실행별 identity 고정값과 현재 코드를 비교(`drift`)해 코드가 바뀐 실행만 `prepare_reconstruction`부터 초기화 |
| `05cb3fa` | 11-18 | **첫 실행은 추적 검수까지**(`tracking_approved`에서 끝나고 `3D 복원 대기`). MANO 일괄 실행이 **3D 복원 일괄 실행**이 됨: 에피소드마다 `prepare_reconstruction → reconstruct → hands → validate → publish`, 끝난 단계는 건너뜀. DAG/API 이름(`kaist_pc1_mano_batch`, `/api/pc1/mano`)은 호환을 위해 유지 |
| `f018d7e`, `f4dc44b` | 11-18 | 업데이트 전 결과는 **항상** 3D부터 다시(옵션 `redo_3d`를 꺼도 무시 — 그대로 MANO만 하면 "Code/config changed"로 실패) |
| `e0891a1` | 11-18 | 같은 데이터를 다시 읽고 검증하던 부분 제거(결과 바이트 동일). 고정 파일이 바뀌어 그 전 실행은 3D부터 다시 |
| `1d1fdd9` | 11-18 | 저장(publish)은 NAS 최종 결과 검증까지만 하고 작업 폴더 미러링·로컬 삭제는 백그라운드 업로드로 → 다음 에피소드가 약 22분 일찍 시작. 검수 대기·검사·저장·이관은 GPU 자리를 잡지 않음 |
| `016718b` | 11-19 | 컷오프 **평일 08:00 → 09:00**. 업로드 제한 시간대를 `HH:MM`으로 |
| `d26f40e` | 11-25 | 3D 대기 목록 **⊘ 제거**: 작업 데이터(이 PC 작업 폴더 + NAS 작업 사본) 바로 삭제, 그 RAW는 모든 PC에서 제외. RAW 원본·저장된 결과는 남김 |

## 4. MANO (손 복원·피팅)

### 4.1 최초 상태

```python
elif stage == 'hands':
    cli('18_fit_hands.py', recon, '--hand-side', 'right', '--no-view')
elif stage == 'validate':
    module(scripts / '18_fit_hands.py').verify(recon / 'hands')
```

18단계(HaMBA 손 복원) → 19단계(MANO 시간축 피팅, `data_process_hands.py`)를 원본 그대로 실행. 이 진입점은 지금도 같고, 바뀐 것은 실행 환경·피팅 내부·일괄 실행 흐름입니다.

### 4.2 변경 이력

| 커밋 | 날짜 | 내용 |
|---|---|---|
| `d7b808d` | 11-13 | Docker GPU 환경을 고정 버전으로 빌드(`gpu/env/hamba.lock`, `phystwin.lock`), weight는 마운트 |
| `85f2ec4` | 11-16 | 18단계(HaMBA) 실패 수정: VMamba Triton 커널이 C 컴파일러를 못 찾음 → 이미지에 gcc/g++/libc6-dev |
| `023c23f` | 11-17 | HaMBA를 자체 폴더에서만 빌드 → PhysTwin 스크립트 수정이 HaMBA 층·38 GB 환경 복사를 다시 만들지 않음 |
| `928da04` | 11-17 | **MANO 피팅 CUDA graph** (4.3) |
| `cb2c5d2` | 11-19 | **공유 shape 보정 구제**: 한 손 피팅이 "Too few geometrically consistent calibration frames"로 멈추던 경우에만 다른 기준 카메라를 시도하고, 그래도 모자라면 승인된 손 마스크 주변 크롭에서 MediaPipe로 다시 검출. 결정은 `hand_v1/shape_rescue.pkl`에 저장. 이미 보정되던 에피소드는 변화 없음 |
| `c368deb` ~ `4d7a20e` | 11-26 | **사람별 손 형상 프로필**(MANO beta): 측정 도구, RAW별 지정(NAS `control/hand_profiles/`), `--shape_profile`로 β 고정, 기본 β와 비교 화면 |
| `288f0d2` ~ `347c739` | 11-26 | 손가락 추적 평가 지표·자동 설정 탐색·실루엣 대 SAM3 손 마스크 IoU 평가(실험 전용, 운영 결과 영향 없음) |
| `c527fb1` | 11-26 | **MANO v7** (4.4) |
| `ce6f756` | 11-26 | 손 형상 프로필 **기본 꺼짐**: UI는 `KAIST_HAND_PROFILE_UI=1`, Worker는 설정 `"hand_profiles": true`일 때만 |
| `2604542` → `2198802` | 11-26 | MANO v8(다시점 삼각측량으로 첫 프레임 손 위치, 깊이 이미지 항)을 넣었다가 사용자 요청으로 **되돌림**. 현재 운영은 v7 |
| `c8b6f1d` · `2ae8834` · 이번 커밋 | 12-03 | 손 형상 프로필을 NAS `control/hand_profiles/settings.json`으로 PC별 켜기·RAW 이름 앞부분 자동 지정(12-03 → `User2`), ✋ 배지, 실행 설정 '손 형상 (MANO β)' 선택과 PC 기본값. 피팅 계산은 그대로 |
| `4b02b86` | 11-30 | HaMBA가 쓰는 ViTDet 손 검출 weight를 로컬에서 읽음(새 컨테이너마다 2.8 GB를 내려받던 문제). 피팅 계산은 그대로 |

MANO 피팅 본체(`data_process_hands.py`)와 실행 스크립트(`18_fit_hands.py`)는 `2198802`(11-26) 이후 바뀌지 않았습니다. 11-30에 PC1 정식·시험 Worker 컨테이너의 두 파일 해시가 저장소와 같음을 확인했습니다(다른 PC는 확인하지 않음).

### 4.3 `928da04` — MANO 피팅 CUDA graph (약 6.8배)

대상: `kaist-full/PhysTwin/Mono/data_process/data_process_hands.py`

- 문제: 19단계가 에피소드당 41분 중 약 34분. 프레임당 1500회 반복, 반복당 GPU 작업은 약 2 ms인데 작은 커널 약 1,490개 + 호스트 동기화 54회로 GPU 사용률 약 39%.
- 변경:
  - smplx `batch_rigid_transform`: 부모 관절 인덱스를 한 번만 읽음(동기화 15회 제거, 결과 비트 동일).
  - 마스크 정렬/커버 손실·투영을 전 카메라 일괄 계산, 불리언 인덱싱·`int(x.sum())` 동기화 제거, 프레임 상수는 프레임당 1회 준비.
  - forward+backward를 프레임당 한 번 CUDA graph로 캡처해 재생. 옵티마이저·LR 스케줄·단계별 gradient mask는 그대로 eager.
  - 관통·실루엣·ball-anchor·유효성 필터 경로는 eager 유지. `KAIST_MANO_CUDA_GRAPH=0`이면 끔.
- 결과(`ep_20261113_061926_1`, RTX 4090): 프레임당 12.8–13.2 s → 1.9 s. 40프레임에서 정점 차이 최대 0.16 mm, 누적 없음. 양손 경로는 데이터가 없어 미검증.

### 4.4 `c527fb1` — MANO v7 (손가락이 영상을 따라감)

- 알고리즘 `mano-geometric-shared-shape-v7`(프로필 사용 시 `mano-geometric-profile-shape-v2`).
- 손가락 자세 시간 가중치 `pose_temp_weight` 5e5 → **500**.
- `--mp_crop`: 전체 화면 MediaPipe가 놓친 오른손을 승인된 손 마스크 주변 2배 확대 크롭에서 다시 검출(관절 80% 이상이 마스크 위일 때만 채택).
- `--mp_smooth 4`: 검출 관절을 ±4프레임 **삼각 가중 평균**(검출된 프레임끼리만). 기록은 `hand_v1/mediapipe_v7.json`.
- 시험(TEST/Set): `ep_20261126_005323` 손끝 오차 6.2 → 5.0 px, SAM3 손 마스크 IoU 0.559 → 0.589, 떨림 0.88 → 0.46 mm. PC5 `ep_20261126_005859_1` 관통 68/133프레임 → 0. 실험 코드와 운영 코드의 정점 차이 0.0 mm. 재검출로 약 10 s 증가.
- v6로 고정된 실행은 설정이 달라 MANO 단계에서 새 시도로 다시 피팅합니다.

### 4.5 현재 피팅이 하는 것과 하지 않는 것 (11-30 코드 확인)

| 항목 | 상태 | 내용 |
|---|---|---|
| 2D 관절 검출 | 있음 | 카메라 4대에서 MediaPipe 관절 21개(손 점수 0.9 미만은 버림). 3D 관절은 MANO를 맞춘 결과 |
| 관절별 신뢰도 | 없음 | 손 전체 점수를 21개 관절에 똑같이 사용. 가려진 관절도 보이는 관절과 같은 비중 |
| 관절 각도 범위 제한 | 없음 | 관절 15개가 어느 방향으로든 회전. 손가락끼리 겹침 방지도 없음 |
| 깊이 이미지 항 | 없음 | v8에서 넣었다가 되돌림 |
| 물체 관통 항(`w_pen`) | 꺼짐 | 코드에 있으나 운영에서 쓰지 않음 |
| 자세 유지 벌점(`w_pose_prior` 25) | 있음 | 기준은 첫 프레임만 HaMBA, 이후는 **앞 프레임의 결과**. 사람 손의 가동 범위를 뜻하지 않음 |
| 손 모양 제한 | 있음 | β 변화 ±1.0, 뼈 길이 변화 ±10%. 관절 각도와 무관 |
| 결과 검사(`mano_integrity.py`) | 구조만 | 프레임 누락·비유한값·회전행렬·파라미터와 메시 일치. 비정상적으로 꺾인 자세는 걸러내지 않음 |

### 4.6 참고 논문과 비교 (11-30)

코드에 출처가 적혀 있지는 않지만, 최적화 설정(AdamW 1500회, lr 2e-3, 40회마다 0.98배, 시간축 5e5, HaMBA 기본값 0.5)이 [PhysHanDI](https://arxiv.org/abs/2605.09538)(ICML 2026) 부록 B.1과 같아 원 논문으로 **추정**합니다.

| 항목 | PhysHanDI | 현재 v7 |
|---|---|---|
| 손실 항 | 2D 관절, 깊이(100), 시간축(5e5) | 2D 관절, 손 마스크, 시간축, 자세 유지 |
| 손가락 시간축 | 5e5 (MANO 파라미터 공통) | 500 (손 정점은 5e5) |
| HaMBA 2D | 손실 가중치 0.5 | `hamba_weight` 0.01. 코드가 MSE **안쪽**에서 곱하므로 제곱되어 작용 |
| 첫 프레임 | 무작위 시작 | HaMBA + 카메라 정렬 |
| 물체 물리로 손 정밀화 | 있음 | 없음 |
| 관절 각도 제한 | 논문에 언급 없음 | 없음 |

- PhysHanDI에서 시뮬레이션하는 것은 변형 물체입니다. 손은 MANO 정점 위치·속도를 **고정 경계 조건**으로 넘기며, 손가락 압력은 다루지 않는다고 한계에 적혀 있습니다.
- [MANO](https://arxiv.org/abs/2201.02610)는 관절을 1축이 아닌 ball joint로 단순화했고, 몸 전체 스캔을 추적할 때는 학습된 손 자세 분포(GMM)를 사전으로 씁니다. 현재 피팅에는 이 사전이 없습니다.

### 4.7 알려진 약점 (11-26 결과 774개 분석)

- MANO 손이 카메라 쪽으로 평균 약 4.5 cm 떠 있는 경우가 많습니다(v8은 이것을 고치려던 시도였고 되돌림).
- 결과 QC가 이를 걸러내지 못합니다.

### 4.8 MANO 입력을 바꾼 변경

MANO 코드가 같아도 다음 변경은 입력을 바꿔 결과에 영향을 줍니다. 버전을 비교할 때는 입력 조건을 맞춥니다.

| 커밋 | 날짜 | 내용 |
|---|---|---|
| `c5153df` | 11-18 | 기본 처리 fps 30 → 15. 프레임 간격이 2배가 되어 시간축 항의 작용이 달라짐 |
| `32cf50e`, `11222cc` | 11-19, 11-26 | 손 포인트 추적, 카메라 2 손 180° 회전 추적 → 손 마스크가 달라짐 |
| `e86b5ab` | 11-27 | 카메라 동기화 기준을 PC 도착 시각에서 카메라 시각(`hw_timestamp_ms`)으로 변경(모든 카메라에서 쓸 수 있을 때). 11-27 데이터의 어긋난 4카메라 묶음 15.8% → 0.7% |
| `240d164` | 11-30 | RAW 전처리에서 캘리브레이션 점검·보정 제안. 보정을 적용하면 카메라 위치가 달라짐 |

### 4.9 2026-12-11 — HandQuery 방식으로 교체 (`handquery-multiview-mano-v1`)

오른손 한 손 피팅(운영의 모든 실행)을 HaMBA → MediaPipe → v7 피팅에서 **HandQuery**(arXiv 2611.36369, 다시점 MANO 정점 2D 추정 + MANO 피팅)로 바꿨습니다. v7에서 검지 끝마디가 뒤로 꺾이는 문제(12-07 30개 평가: 꺾임 이상 28.7% → 2.1%) 때문입니다.

| | v7 | HandQuery |
|---|---|---|
| 18단계 | HaMBA 손 복원(카메라별) | HandQuery 신경망: 4카메라 영상 + 승인된 손 마스크 bbox → MANO 정점 778개의 2D 위치·불확실도·가시성 |
| 19단계 | MediaPipe 관절 + 마스크 항으로 프레임별 MANO 피팅 | 정점 2D에 MANO를 직접 맞춤(3단계 150/300/200회, 시간 평활 1e6) → v7과 같은 파일 형식으로 변환 |
| 손 형상(β) | 에피소드별 공유 형상 보정 또는 사람별 프로필 | 에피소드 영상에서 추정. **형상 프로필은 쓰지 않음**(지정돼 있어도 무시하고 로그에 남김) |
| 소요 시간 | 에피소드당 수 분 | 약 1~2분 (150프레임 76초, RTX 5090) |
| 해상도 | 848×480이 아니면 늘린 사본 | 원본 그대로(카메라 내부 파라미터 사용) |

- **결과 파일 구조는 그대로입니다.** `hands/hand_v1/{hand_reg.pkl, hand_reg_params.pkl, hand_reg_cidx.pkl, integrity.json}`, `hands/settings.json`, `hands/review/{mano_review.mp4, validation.json, frames/}`의 이름·키·모양·dtype이 v7과 같고(파라미터는 기준 카메라 0 좌표계의 회전행렬, `world = calibrate[0] @ (MANO + transl)`), 같은 검증(`mano_integrity`)을 통과해야 저장됩니다.
- 달라지는 파일: `hand_v1/shared_shape.pkl`·`shared_shape.json`·`mediapipe_v7.json`, `hands/hamba/`, `hands/observations.pkl`, `hands/_runtime/`은 만들지 않습니다. 대신 `hand_v1/shape_profile_used.json`(추정한 β, `profile_id: null`)과 중간 결과 `hands/handquery/{right_pred2d.npz, scene_inputs.npz, right_mano_fit.npz, net.json, fit.json}`이 생깁니다. NAS `results`에는 `shared_shape.pkl` 대신 `shape_profile_used.json`이 저장됩니다(형상 프로필 실행과 같은 목록).
- `gt_valid (4,21,1)`: v7은 카메라별 MediaPipe 관절 신뢰도, HandQuery는 카메라별 관절 가시성입니다.
- 코드: `00_scripts/18_fit_hands.py`(실행·재개·계약), `00_scripts/hq_stage_worker.py`(추론·피팅·변환·검수 영상), `00_scripts/handquery/`(HandQuery 추론 코드, Apache-2.0, github.com/ReconWorldLab/handquery `e078118` 그대로). Python 환경은 기존 hamba-env를 그대로 씁니다(새 패키지 없음).
- weight: `handquery/checkpoints/handquery_vitb.pt`(632 MB). 없으면 업데이터가 NAS `Weight/handquery/checkpoints/`에서 받습니다.
- 양손(`--hand-side both`)은 HandQuery로 검증하지 않아 v7 경로가 그대로 남아 있습니다(운영 Worker는 항상 오른손). → 4.10에서 HandQuery 양손으로 바뀜.
- 업데이트 전에 3D 복원까지 끝나고 MANO를 기다리던 실행은 다른 `00_scripts` 변경 때와 같이 3D 복원부터 다시 합니다.
- 알려진 한계(12-09 100개 비교): v7 실루엣 IoU가 낮던(약 0.74) 에피소드 약 30개에서 HandQuery의 꺾임 이상 비율이 오히려 높았습니다(70~98%). 원인은 아직 확인하지 못했습니다.
- Docker를 쓰지 않는 PC(native GPU Worker)는 `00_scripts`를 수동으로 옮기고 체크포인트를 `<dependency_root 또는 pipeline_root>/handquery/checkpoints/`에 둡니다.
- 되돌리기: 이 커밋을 `git revert` 하고 업데이트합니다.

### 4.10 2026-12-14 — 양손·왼손 (작업자가 손마다 포인트)

양손 영상이 들어오기 시작했는데, 지금까지는 두 손을 "손" 포인트로 같이 찍어 SAM 손 마스크 하나(`mask/<cam>/1`)로 합치고 손 단계가 그 합집합의 bbox 하나로 **오른손 하나**를 피팅했습니다(두 손을 덮는 크롭 → 한쪽 손에 붙거나 사이로 끌려감). 검증(`mano_integrity`)은 구조만 보므로 그대로 저장됐습니다. 왼손만 나온 영상도 오른손으로 피팅됐습니다.

| 단계 | 바뀐 것 |
|---|---|
| UI (실행 설정·연속 모드) | 찍는 대상 `물체 / 오른손 / 왼손` (H 키 순환). 오른손 파랑 네모, 왼손 보라 네모. 왼손을 하나도 안 찍으면 지금까지 형식(카메라별 리스트 = 오른손 한 손)으로 보냅니다 |
| 손 포인트 형식 | 양손: `{"0".."3": {"right": [[x,y,l],...], "left": [...]}}`. 카메라 4대가 같은 손 구성이어야 합니다(UI `hand_points_by_side`, Worker `parse_hand_points`) |
| SAM 손 추적 | `sam_hand_rotate.run_sides`: 손마다 지금까지의 한 손 추적(카메라 2 회전 포함)을 따로 돌려 `1/`(합집합, 검수·추적·3D 복원은 그대로), `sides/<side>/`(손별), `record.json`의 `hand_sides`를 씁니다. 한 번 로드(`sam_combo`)·기준 프레임(`sam_seed_frame.merge`)도 같은 경로 |
| 손 단계 | Worker가 `04_masks/<ep>/hand_track/<cam>/record.json`의 `hand_sides`로 `--hand-side right\|left\|both`를 넘깁니다(기록이 없으면 `right`). `left`/`both`도 HandQuery입니다 |
| 손 나누기 | 승인된 손 마스크(합집합, 작업자 수정 반영)의 픽셀을 가장 가까운 손별 SAM 추적 마스크의 손으로 보냅니다. 두 추적에서 `0.04·max(W,H)`(848×480에서 34 px)보다 먼 픽셀은 버립니다. 손마다 그 bbox로 HandQuery 추론(`side=left`는 HandQuery가 원래 지원) |
| 왼손 피팅·저장 | `MANO_LEFT.pkl`의 shapedirs x 성분이 오른손과 부호가 같아(알려진 버그) β≠0이면 왼손이 오른손의 거울이 되지 않습니다(β 크기 1에서 14 mm). 피팅 레이어에 HandQuery의 `fix_left_shapedirs`와 같은 보정을 넣고, 운영 형식(v7·`mano_integrity`와 같음: 오른손 MANO + x 반전, 회전은 `M·R·M`, `hand_reg_cidx` 키 0)으로 바꿔 저장합니다. 합성 시험에서 변환 오차 2e-6 m, `mano_integrity` 통과 |
| 검수 영상 | 두 손을 함께 렌더(오른손 보라, 왼손 초록) |

- 오른손 한 손 실행은 settings·계약·결과가 그대로입니다(`hq_settings`가 같은 dict, `convert` 결과 pickle 바이트 동일 확인). 왼손·양손 실행만 settings에 `sides`·`hand_split`·`left_hand`, 계약에 `hand_tracks`(손별 추적 마스크 스냅샷)가 더해집니다.
- 결과 파일: `hand_reg.pkl` 등의 프레임별 dict에 `'left'` 키가 더해집니다(하류 `export_hand_mano_trajectory.py`, `viz_prepare.py`는 이미 `{side: ...}`를 읽음). 중간 결과 `hands/handquery/<side>_pred2d.npz`, `<side>_mano_fit.npz`, `net.json`·`fit.json`은 양손이면 손별 항목.
- 손별 추적 마스크가 없는 양손 실행(예: 업데이트 전에 SAM을 돌린 에피소드)은 손 단계가 추론 전에 멈춥니다 → 손 포인트를 손마다 찍어 SAM3부터 다시.
- 예전 v7 양손 경로(`run_v7`)는 이미 만든 결과의 검증에만 남습니다.
- 시험: `deploy/test_two_hands.py`(UI 이미지 + GPU 이미지 `python3`), `deploy/test_two_hands_sam.py`(sam-env).

## 5. 관련 파일

| 파일 | 역할 |
|---|---|
| `worker/app/dags/sam3_episode.py` | 에피소드 단위 잠금으로 SAM3 실행, 고속/원본 선택 |
| `worker/app/dags/sam3_fast.py` | `pipeline.sam3()` 고속 동등 구현 |
| `worker/app/dags/sam_roi_fast.py` | 손 ROI 단계 일괄 실행 + 다음 카메라 영상 선준비 |
| `worker/app/dags/sam_object_track.py`, `sam_object_point_track.py`, `sam_object_multi.py` | bbox·포인트 + 텍스트 단일 물체 추적, 4캠을 predictor 1개로 |
| `worker/app/dags/sam_hand_point_track.py`, `sam_hand_rotate.py` | 첫 프레임 손 포인트 추적, 지정 카메라 180° 회전 |
| `worker/app/dags/sam_feature_reuse.py`, `sam_run_reuse.py` | 이미지 특징 재사용(시험 옵션) |
| `worker/app/worker/sam_wand_server.py`, `mask_editor.py` | 마법봉·추적 일괄 교체 상주 서버, 추적 결과 적용 |
| `worker/app/worker/gpu_slots.py` | SAM3·마법봉 자리(`acquire_sam`, `acquire_wand`, `KAIST_SAM3_SLOTS`) |
| `worker/app/dags/kaist_runtime.py` | `hands`/`validate` 단계(원본 `18_fit_hands.py` 호출), `adopt`(이관) |
| `worker/app/dags/stage_reset.py` | 단계 초기화·재고정 |
| `code/dags/direct_worker.py`, `kaist_direct.py` | 3D 복원 일괄 실행(`BATCH_STAGES`), 09:00 컷오프, 업데이트 전 결과 3D 재실행 |
| `pipeline/current/project/00_scripts/18_fit_hands.py`, `hand_profile.py` | MANO v7 설정, 손 형상 프로필 |
| `…/Mono/data_process/data_process_hands.py` | MANO 피팅(CUDA graph, `--mp_crop`, `--mp_smooth`, `--shape_profile`, shape 보정 구제) |
| `code/platform/hand_shape.py`, `mano_compare.py` | MANO beta 화면·비교(기본 숨김) |

## 6. 공통 설계 원칙

1. **원본 파이프라인 코드는 최소한으로 수정**: `00_scripts`·`data_process`는 실행 identity에 해시로 고정되어 있어 SAM3 최적화는 어댑터(`worker/app/dags/`)에 두었습니다. MANO 피팅처럼 원본을 고친 경우에는 업데이트 전 실행을 3D부터 다시 하거나 재고정합니다.
2. **결과 동일성 확인 후 반영**: SAM3 최적화는 마스크 픽셀 동일, CUDA graph는 정점 오차 0.16 mm 이내, v7은 실험 코드와 0.0 mm를 확인했습니다.
3. **자동 대체·끄는 스위치**: `sam3_fast`는 원본이 바뀌면 원본 경로로 대체, 특징 재사용은 플래그 파일, CUDA graph는 `KAIST_MANO_CUDA_GRAPH=0`, 카메라 회전은 `KAIST_HAND_ROTATE_CAMS=`(빈 값)로 끕니다.
4. **삭제 대신 보관**: 재시도·초기화·재복원 때 기존 결과는 `99_history/`로 옮겨 둡니다.
