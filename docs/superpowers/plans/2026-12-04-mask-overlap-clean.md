# 손·물체 마스크 겹침 정리 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:executing-plans (사용자 "진행해줘" → 이 세션에서 직접 구현)

**Goal:** 검수 화면 겹침 정리(A) + SAM3 직후 자동 정리 PC 설정(B).
**Architecture:** worker mask_editor.py에 overlap_scan/overlap_clean(PIL만 사용), /edit POST op로 노출. runner.py가 sam3 성공 직전 같은 함수 호출(overlap_auto). UI 설정은 ui_settings 'overlap_clean_auto' → launch() conf → direct_worker → runner.
**Spec:** docs/superpowers/specs/2026-12-04-mask-overlap-clean-design.md

## Global Constraints
- obj 번호: 0=물체, 1=손 (UI hcEditObj와 동일). drop = 지울 쪽 obj.
- 브라우저 confirm/alert 금지 → hcAsk/uiConfirm.
- 옵션 꺼짐이면 conf/요청에 키 없음(기존 작업 폴더·요청 동일).
- 파이프라인(pipeline/) 수정 금지. identity는 scripts_dir·data_process만 해시 → 워커/DAG/UI 변경은 run 고정 무관.
- 배포: 정식 PC1만(.runtime/kaist-pc1/gpu_state/worker, docker cp ui·airflow). push는 origin Test만.

## Review Focus
- 손/물체 한쪽 파일이 없는 프레임 → 건너뜀(겹침 0).
- 계산 중 에피소드 → HTTP 경로는 idle() 거부, 자동 경로는 자기 sam3 작업만 예외.
- 프레임 수 많을 때 /edit 120s 제한 → 실측.
- 다시 누르면 겹침 0 → 변경 없음, 승인 유지.
- 승인된 에피소드 → 저장 시 승인 해제 안내.

### Task 1: worker overlap 함수 + 테스트 (가짜 review 모듈로 임시 폴더에서)
### Task 2: runner.py 검증·자동 호출, direct_worker.py 키 전달
### Task 3: platform_app 설정 API + launch conf, index.html/outputs.js 설정 UI
### Task 4: mask-editor.js 겹침 정리 버튼·확인창·결과
### Task 5: 문법 검사(py_compile, gjs), 실측(실제 draft 사본), PC1 배포, Test 커밋·push
