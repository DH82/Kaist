# 손·물체 마스크 겹침 정리 — 짧은 설계 (2026-12-04)

## 왜
SAM3 결과에서 물체 마스크가 손 위까지 덮는 경우가 있다. 겹친 픽셀을 한쪽에서 지워 정리한다.
기본은 "물체에서 지우기(손 우선)", 반대("손에서 지우기")도 선택 가능.

## 목표 / 비목표
- 목표: 검수 화면에서 에피소드 단위 일괄 정리(A) + SAM3 직후 자동 정리 옵션(B, 기본 꺼짐).
- 비목표: 여러 에피소드 한꺼번에 정리(C), 파이프라인 스크립트(pipeline/) 수정, SAM3 재실행.
- 안티골: 이전 마스크를 잃는 것, 진행 중인 run의 해시 고정을 깨는 것, PC2~6 배포.

## 방식 (사용자 선택: A + B 옵션)
- A. 검수 화면 '마스크 수정' 마법봉 패널의 일괄 영역에 '겹침 정리' 추가
  - 방향 선택: 물체에서 지우기(기본) / 손에서 지우기
  - 범위: 기존 '일괄 프레임 구간'(비우면 전체) × 카메라 4대
  - 먼저 겹침 조회 → "겹친 프레임 N개(카메라별), 픽셀 합" 확인창(uiConfirm 계열 hcAsk) → 적용
  - 적용 후 결과 요약, 기존 승인 해제(다른 일괄 기능과 동일)
- B. SAM3 끝난 직후 자동 정리 (PC 설정, 기본 꺼짐)
  - 실행 설정 화면에 'SAM3 후 겹침 자동 정리: 끔 / 물체에서 지우기 / 손에서 지우기' (이 PC 기본값, ui_settings 저장)
  - launch()가 pipeline 실행 conf에 sam_overlap_clean을 넣음(꺼짐이면 키 없음 → 기존 요청·작업 폴더 그대로)
    → direct_worker가 sam3 단계 요청에만 키 전달 → runner가 sam3 성공 직후 A와 같은 함수로 전체 프레임 정리
  - 연속 모드·대기열·일괄 준비도 launch()를 거치므로 같이 적용
  - 정리 실패는 로그만 남기고 sam3 단계는 성공 유지(검수에서 수동 정리 가능)

## 구현 위치
- worker/app/worker/mask_editor.py: overlap_scan / overlap_clean (op='overlap_scan'|'overlap_clean', 기존 /edit 경로 재사용)
  - 겹침 = 같은 카메라·프레임의 물체(0)와 손(1) 마스크 AND. 지울 쪽에서 겹침 픽셀을 0으로.
  - 바뀐 파일은 edit_history/<event>/before/<cam>_<frame>.png 보관, kind='overlap_clean' 이력 1건
  - episode_lock + idle() 확인(계산 중 에피소드 거부), review.write_mask로만 저장
- worker/app/worker/runner.py: folder() 검증에 sam_overlap_clean∈{object,hand} 허용(sam3 단계만), sam3 성공 후 호출
- code/dags/direct_worker.py: request_for에 키 전달
- code/platform/platform_app.py: 설정 API + launch() conf
- code/platform/mask-editor.js / index.html: 버튼·방향 선택·설정 UI

## 배포
- 정식 PC1(18083)에만 반영(UI·Worker·DAG). PC2~6 미배포.
- 커밋 후 origin/Test에만 push (main 병합·push 안 함).
- 진행 중 run 고정(identity/contract) 영향 확인 후 반영.

## 빌더 재량
- 겹침 최소 픽셀 기준(잡음 무시) 여부, 화면 문구 세부.
