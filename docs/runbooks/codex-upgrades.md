# Codex 프로그램 갱신

직원의 모델을 지정하는 `모델 지정 TARGET MODEL_ID EFFORT`와 Codex CLI의 배포 버전은
별도 설정입니다. CLI 갱신은 기존 직원 배정·기본값·진행 중인 요청의 모델을 변경하지 않습니다.

## 버전과 신버전 감지

- `src/quant_company/providers/codex_release.json`이 검증 대상 버전과 공식 npm 배포 integrity,
  Linux x86_64 실행 파일 SHA-256을 정의합니다. Docker 설치와 실행·목록 조회 gate가 이 기준을 공유합니다.
- `Codex stable release watch`는 매일 09:17 KST에 공식 npm의 stable `latest`를 읽습니다.
  GitHub 스케줄에는 지연이 있을 수 있습니다. `workflow_dispatch`로 즉시 확인할 수도 있습니다.
- 신버전은 `updates/codex-cli-VERSION` 브랜치의 후보 PR로 기록합니다. 같은 버전의 기존·종료 PR은
  재생성하지 않습니다. 중단된 branch 생성은 원격 후보 identity/integrity를 확인한 뒤 PR만 이어갑니다.
- 후보 파일 `deploy/codex-candidate.json`은 `state=unqualified`입니다. 후보 PR을 병합해도 검증 manifest,
  운영 이미지, 직원 배정은 바뀌지 않습니다. 감지 workflow에는 운영 자격증명·모델 호출·배포 기능이 없습니다.
- 실제 계정 목록은 private runtime의 인증된 `GET /v1/models/primary` 또는 `backup`에서 확인합니다.
  응답의 `cli_version`은 실제 바이너리 gate 통과 버전이고 `checked_at`은 목록 검사 완료 시각입니다.
  기존 회사 client는 `profile`과 `models`를 그대로 사용하며 `모델 목록`이 새 목록을 읽습니다.

## 후보를 실제 배포하기

1. 공식 변경 기록과 npm 배포를 확인하고 manifest의 정확한 version/integrity/실행 파일 hash를 준비합니다.
   검증 pin을 바꾸는 PR은 실제 자격검증과 운영 반영에 대한 소유자의 승인으로 처리합니다.
2. `uv run ruff check .`와 실제 PostgreSQL 회귀 검사를 통과시킵니다. CI `codex-protocol`은
   검증 파일로 Linux CLI를 설치하고, 운영 실행기와 같은 컨테이너 제한(읽기 전용, 권한 없음, 512MB)에서 빈 인증의
   configuration/model-list protocol을 검사합니다. 또 로컬 모의 모델에 연결해 실제 CLI가 내보내는 이벤트(설정 경고,
   웹검색, 세션 이어받기)를 회사 해석기로 읽습니다.
   버전만 올리면 이 검사에서 멈추는 변경이 있을 수 있습니다. 0.180.0이 그랬습니다.
   이 검사는 실제 계정 사용권이나 추론 성공을 증명하지 않습니다.
3. 선택한 실제 ChatGPT 계정으로 모델 목록을 확인하고, 작은 실제 구조화 응답·native Quant JSON,
   웹검색 event/사용량, 세션 이어받기, 이미지 생성을 검증합니다. 모델도 바뀌면 운영에 저장된 실제 입력을 새 모델로
   풀어 운영 검사기로 채점합니다. 요청 ID와 receipt를 고정하고 실패·불명 결과를 새 ID로 재실행하지 않습니다.
   테스트는 메시지를 발송하거나 연구 실행을 하지 않습니다.
   개발 컴퓨터의 `~/.codex` 로그인을 쓸 때는 `CODEX_SQLITE_HOME`을 따로 두고 한 번 채운 뒤 시작합니다.
   비어 있으면 CLI가 모든 대화 기록으로 색인을 다시 만들어 15초 설정 검사를 넘깁니다.
4. PR을 main에 병합하면 `deploy/release.py`가 이미지를 빌드해 교체합니다
   ([ADR 0045](../adr/0045-ci-green-main-releases-itself.md)). 호스트를 직접 바꾸지 않습니다.
   영상 렌더가 쓰는 파일(`contracts.py` 등)을 함께 바꾸면 `render_required`로 멈추므로 병합 전에 확인합니다.
5. 반영 뒤 `release-status.json`의 운영 커밋, `GET /v1/models/primary`의 `cli_version`과 새 모델, 새 receipt를
   확인합니다. 그다음에 [모델 배정](model-assignments.md)을 바꿉니다. 이전 CLI에서는 새 모델을 지정할 수 없습니다.

되돌릴 때는 순서가 반대입니다. 먼저 `모델 배정 복원`으로 이전 모델 배정으로 돌아간 뒤 되돌리는 PR을 병합합니다.
배정을 그대로 두고 CLI만 내리면 새 모델 요청이 모두 실패합니다. 서버의 `roles.json`도 새 파일로 바꿨다면 함께 먼저 되돌립니다.
코드는 자기가 아는 총괄 모델이 아니면 시작하지 않습니다. 완료된 호출과 외부 효과는 없애거나 다시 실행하지 않습니다.

## 배포 기록

- [2026-12-30 0.180.0 갱신](../project/CODEX-UPGRADE-20261230.md): GPT-6.2 Sol·GPT-6.3 Astra
- [2026-10-06 0.160.1 갱신](../project/CODEX-UPGRADE-20261006.md): 호스트에서 직접 교체하던 때의 기록

직원 모델 배정 명령은 [모델 배정 runbook](model-assignments.md)을 따릅니다.
