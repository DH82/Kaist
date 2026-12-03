# 사람별 손 형상 (MANO β) 프로필

MANO 손 피팅은 원래 에피소드마다 β(손 크기·모양 10개 값)를 새로 맞춥니다. 같은 사람이 찍은 영상이 많으면,
그 사람의 손만 따로 찍어 β를 한 번 측정해 두고(프로필) 이후 에피소드는 그 β를 고정해서 피팅할 수 있습니다.

## 지금 상태 (2026-12-03)

| 항목 | 값 |
|---|---|
| 프로필 | `User2` — 11-25 오른손만 찍은 영상 5개를 마스크 편집 후 `--shape_only`로 보정한 β 평균. 손 길이 167.8mm · 폭 62.1mm (MANO 평균 175.3 / 66.9) |
| 켜진 PC | PC1~PC6 (`enabled_pcs: ["pc1", …, "pc6"]`, 12-03 12:25부터. 시험 스택 `pct`는 제외). 각 PC는 `9340215` 이후 코드로 업데이트된 뒤부터 적용 |
| 자동 규칙 | 12-03 촬영분(`ep_20261203_*`) → `User2` |
| 다른 날짜 | 실행할 때 작업자가 선택. 처음 선택값은 PC 기본값(작업자가 저장, 처음에는 '에피소드마다 β 보정') |

## 파일 (NAS `control/hand_profiles/`)

| 파일 | 내용 |
|---|---|
| `<ID>.json` | 프로필(`kaist-mano-shape-profile/v1`): 오른손 β 10개, MANO 모델 해시, 측정에 쓴 에피소드·설정. 내용을 바꾸면 sha256이 달라져 그 프로필을 지정한 RAW가 손 단계에서 멈춥니다 → 고칠 때는 새 ID(`User2_v2`)로 만듭니다 |
| `assign/<RAW>.json` | RAW별 지정 `{"profile", "sha256", "by", "at"}` |
| `assign/history/<RAW>.<시각>.json` | 해제 기록. 이 기록이 있는 RAW는 자동 규칙이 다시 지정하지 않습니다 |
| `settings.json` | `{"enabled_pcs": ["pc1"] 또는 "all", "auto_assign": [{"raw_prefix": "ep_20261203_", "profile": "User2"}]}` |

켜기를 Worker 설정 json(`"hand_profiles": true`)이 아니라 NAS `settings.json`으로 하는 이유: Worker 설정은 실행 고정
(`identity.json`의 `config`)에 들어가서, 고치면 진행 중인 모든 run이 "Code/config changed during run"으로 멈춥니다.
Worker 설정의 `"hand_profiles": true`도 그대로 동작합니다(둘 중 하나면 켜짐).

## 어떤 β를 쓰는지 정하는 순서

손 단계(hands)에서 Worker(`worker/app/dags/kaist_runtime.py`)가 정합니다. 이 PC가 꺼져 있으면 항상 에피소드마다 보정합니다.

1. `assign/<RAW>.json`이 있으면 그 프로필
2. 없고 해제 기록도 없으면 `auto_assign` 규칙(RAW 이름 앞부분)에 맞는 프로필 → 지정 파일을 만들고 사용
3. 둘 다 아니면 에피소드마다 β 보정(기존 방식)

UI는 실행할 때 고른 값을 1번 지정 파일(또는 해제 기록)로 남깁니다.

| 실행 경로 | 남기는 값 |
|---|---|
| 작업 실행 → ▶ 파이프라인 실행 | 실행 설정 **손 형상 (MANO β)** 에서 고른 값. RAW를 고르면 자동 규칙 → 기존 지정 → PC 기본값 순으로 미리 선택됩니다 |
| SAM3 연속 모드 → 완료 · 다음 | 연속 모드 카드 **손 형상 (β)** 에서 고른 값(같은 순서로 미리 선택). 대기열에 넣을 때 바로 남깁니다 |
| 전처리 일괄 실행 · 실행 대기열 · 연속 모드 대기열의 실제 시작 | 자동 규칙·지정·해제 기록이 있는 RAW는 그대로, 나머지는 PC 기본값(기본값이 '에피소드마다 β 보정'이면 아무것도 남기지 않음) |

'에피소드마다 β 보정'을 고르면 기존 지정을 해제하고 해제 기록을 남깁니다. 해제 기록이 있는 RAW는 Worker 자동 규칙(예: 12-03)도, PC 기본값도 다시 지정하지 않습니다.

## 화면

- **실행 설정 → 손 형상 (MANO β)**: 이 PC가 켜져 있고 프로필이 있을 때만 보입니다. 안내 문구에 자동 규칙·지정·PC 기본값 중 무엇으로 골라졌는지 나옵니다.
  **지금 선택을 이 PC 기본값으로 저장**으로 기본값을 바꿉니다(UI DB `ui_settings.hand_profile_default`, PC마다 따로).
- **SAM3 연속 모드 → 손 형상 (β)**: 분할 대상·처리 fps 옆. 옆의 짧은 문구(자동 규칙 / 지정된 값 / 이 PC 기본값 / 이 RAW에만 적용)가 왜 그 값인지 알려 줍니다.
- **✋ User2 배지**: RAW 목록 에피소드 칸과 내 작업 현황 줄. 회색 `· 미적용`은 지정은 됐지만 이 PC가 꺼져 있다는 뜻입니다.
- **MANO beta 화면**(작업 현황, `KAIST_HAND_PROFILE_UI=1`인 PC만): β 측정과 프로필 만들기, RAW 목록 '손 형상' 열.
- API: `GET /api/hand-profile-marks`(지정·규칙·프로필·켜짐·PC 기본값), `POST /api/hand-profile-default {"profile": ""|ID}`.

## 결과

프로필로 피팅한 실행은 `hands/settings.json`에 `shape_profile {id, sha256}`, 알고리즘 `mano-geometric-profile-shape-v2`가 남고,
최종 저장에는 `shared_shape.pkl` 대신 `hands/hand_v1/shape_profile_used.json`이 들어갑니다. 손 단계 로그에는 `손 형상 프로필 지정: …`이 찍힙니다.
오른손 단일 피팅만 지원합니다(`--hand-side right`).

## 주의

- 업데이트 전 코드가 도는 PC에서는(`enabled_pcs`에 있어도) 프로필이 적용되지 않습니다. PC를 새로 넣거나 빼려면 `enabled_pcs`를 고칩니다(`"all"`이면 시험 스택까지 포함).
- 손 단계를 이미 지난 RAW의 지정을 바꾸면 이전 설정과 달라 손 단계가 멈출 수 있습니다 → 손 단계 초기화(새 시도)로 다시 실행합니다.
- 측정 작업 폴더(`KAIST_HAND_SHAPE_DIR`, 기본 `~/Desktop/test_shape`)는 PC1에서 지워졌고, Docker UI에는 이 값이 없습니다. 새로 측정하려면 `.runtime` 아래 폴더로 지정해야 합니다. 프로필 β는 NAS 파일에 모두 들어 있어 사용에는 지장이 없습니다.
- 프로필로 MANO→최종 저장까지 간 첫 run의 확인은 아직입니다(12-03 첫 run에서 위 '결과' 항목을 볼 것).
