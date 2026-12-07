# 0055. 연구 우편함은 원문 전체를 받는다

- 상태: 승인 (소유자, 2026-12-07)
- 관련: [0044](0044-production-runs-one-main-commit.md)·[0045](0045-ci-green-main-releases-itself.md) 릴리스, Insight Invest
  ADR-0040(기관 리서치 분석)과 설계 `docs/superpowers/specs/2026-12-07-institutions-full-read-design.md`

## 배경

- Insight Invest의 기관 리서치·연구 서재 분석은 단계(추출·검토, 초안·검토)를 Lambda에서 OpenAI API로 돌린다. 시간이나
  크레딧이 모자라면 이 회사의 Codex 구독으로 넘긴다. 넘기는 길은 S3 우편함(`app/institutions/analysis/codex/`,
  `app/research_analysis/library/codex/`)이다. 여기서 `ResearchFallback`이 한 번에 한 요청씩 처리한다(`inst-sub-`,
  `lib-sub-`).
- 지금까지 Insight는 원문 앞부분만 읽었다(하우스 뷰 48,000자, 그 밖 24,000자). 소유자(2026-12-07):

  > "상한 같은 거 없애버려. 그리고 처리 시간도 한도 우리가 정한거야? 만약 그렇다면 늘리던 없애던 하고, 우리가 정한게
  > 아니라면 처리시간 넘겼을떄 어떻게 해결할 수 있을지 고민해보고 대안줘"

  이제 Insight는 원문 전체를 읽는다. Lambda(최대 900초)에 들어가지 않는 단계는 이 우편함으로 보낸다.
- 지금 한도로는 원문 전체가 들어오지 못한다. 프롬프트는 90,000자, 런타임 요청은 512KiB, 우편함 객체는 512,000바이트다.
  넘는 요청이 오면 일꾼이 예외를 내고 결과를 쓰지 않는다. 우편함은 한 번에 한 요청이라, 그 요청이 바뀔 때까지 대기열 전체가
  멈춘다.
- 원문 전체는 한 번 실행도 길다. 지금 요청(발췌)의 Codex 추출은 중앙값 72초, 최대 546초였다. 연구 요청은 회사 레인
  (`.runtime.lock`)을 같이 쓰고, 실행 시간은 런타임 설정값(`CODEX_TIMEOUT_SECONDS`, 기본 900초)이다. 일꾼은 뉴스 루프의
  공유 모델 레인(`news_loops`의 `model`, 루프 제한 420초)을 잡은 채 끝까지 기다린다.

## 결정

- **크기 한도는 연구 우편함만 넓힌다.** `lib-sub-`·`inst-sub-` 요청(`contracts.is_research_request`)은 프롬프트
  9,000,000자(`RESEARCH_PROMPT_MAX_CHARS`), 런타임 요청 16MiB(`RESEARCH_MAX_REQUEST_BYTES`)까지 받는다. 우편함 객체는
  8MiB(`research_fallback.MAX_BYTES`)다. 다른 요청은 90,000자(`PROMPT_MAX_CHARS`)와 512KiB 그대로다.
  - 프롬프트 검사는 따로 둔 검증기(`ProviderRequest.bounded_prompt`)다. `ClaudeRequest`는 `scoped_output`을 바꿔 쓰므로,
    거기 두면 메일·썸네일 요청이 검사를 건너뛴다.
  - 영상 러너의 프롬프트 한도는 필드 최대값이 아니라 `PROMPT_MAX_CHARS`를 읽는다.
- **처리할 수 없는 요청은 실패 결과를 남기고 넘어간다.** 8MiB를 넘으면 `too_large`, 검증에 실패하면 `invalid_request`다.
  결과는 `{"version": 1, "id": <id>, "state": "failed", "reason": <이유>}`다. 요청 파일은 32MiB까지 읽어 작업 ID(64자
  소문자 hex)를 찾는다. 누구의 요청인지 알 수 없으면(JSON이 아님, ID 없음, 32MiB 초과) 지금처럼 예외다.
- **실패한 단계는 새 요청으로 다시 맡긴다.** 작업에 선택 필드 `attempt`·`revision`(0–1,000 정수)을 더한다. 둘 다 작업 ID
  해시에 들어가므로, 다시 맡긴 단계는 새 요청 ID를 받는다. 번호가 없는 작업의 ID는 지금과 같다.
- **연구 요청은 자기 레인에서 돈다.** 잠금은 `.runtime-research.lock`이고 영수증에는 `execution_lane: "research"`가 남는다.
  회사·뉴스·브리핑·Quant 레인은 그대로다. 긴 문서 하나가 회사 업무를 막지 않고, 연구 요청은 한 번에 하나만 돈다.
- **연구 요청의 실행 시간은 3,600초다**(`RESEARCH_TIMEOUT_SECONDS`). 런타임 설정이 허용하는 최대값이다.
- **일꾼은 120초만 기다린다**(`WAIT_SECONDS`). 넘으면 결과를 쓰지 않고 60초 뒤 다시 본다. 런타임은 연결이 끊겨도 그
  실행을 끝까지 돌려 영수증에 남긴다. 다음 틱은 같은 요청 ID로 묻는다. 아직 돌고 있으면 `busy`라 기다리고, 끝났으면 영수증의
  결과를 받는다. 그래서 공유 모델 레인을 한 번에 2분 넘게 잡지 않는다.
- 배포 스크립트(`analyst_preview_release.py`, `quant_feed_release.py`)가 비우는 잠금 목록에 `.runtime-research.lock`을
  더한다. 연구 실행은 지금까지 `.runtime.lock`을 써서 이 목록의 보호를 받았다.

## 그대로 둔 것

- **Codex 출력 한도.** 결과는 `ArtifactDraft.content` 60,000자 안에 와야 한다. Insight 추출 결과는 스키마 상한까지 채워도
  압축 JSON 52,322자다. Insight 쪽 시험(`test_the_largest_extraction_fits_one_codex_artifact`)이 이 여유를 지킨다. 넘는
  결과는 지금처럼 `invalid_output` 실패가 되고, Insight는 새 요청으로 다시 맡긴다. 세 번 실패하면 이유와 함께 보류한다.
- **릴리스 정책**(ADR-0044·0045). 이 변경은 main 병합 뒤 `deploy/release.py`가 내보낸다. runtime.env·compose 값은 바뀌지
  않는다. `release.py`의 조용함 확인은 잠금이 아니라 Codex 프로세스와 'running' 영수증을 세므로 바꾸지 않는다.
- **API 크레딧 레인.** `lib-sub-`·`inst-sub-`는 전부터 OpenAI API 레인에서 빠져 있다(`openai_credits`). 연구 요청은 구독으로만
  돈다.

## 결과

- Codex CLI가 최대 다섯 동시에 돈다(회사·뉴스·브리핑·Quant·연구, 이전 넷). 운영 `CODEX_MEMORY_LIMIT`은 512MiB이고,
  컨테이너는 스왑을 512MiB까지 더 쓸 수 있다. 2026-12-06 18:22 UTC 시작 뒤 최고 사용량은 100MiB, OOM은 0이었다(12-07 읽기
  전용 점검).
  - Codex 프로세스 하나는 최고 약 125MiB다. 2GB 검증에서 한 번에 한 작업일 때 컨테이너 최고가 177.6MiB였고, uvicorn이 약
    55MiB다.
  - 지금 최고치에 하나를 더하면 약 225MiB(44%)다.
  - 다섯이 한꺼번에 돌면 약 680MiB로 메모리 한도를 넘어 스왑을 쓴다. 넷일 때도 약 555MiB로 이미 넘는다. 메모리와 스왑을
    합친 1GiB 안이라 OOM은 아니다.
  - 한도를 1g(8GB 호스트 예시값)로 올리는 것은 runtime.env 값이라 릴리스 운영자의 몫이다.
- 긴 연구 실행은 한 시간까지 구독 한도를 쓴다. 회사 업무와 같은 구독 한도다.
- Codex 런타임의 릴리스는 돌고 있는 연구 실행이 끝날 때까지 기다린다(`busy`의 Codex 프로세스 수). 자동 릴리스는 600초 안에
  조용해지지 않으면 다음 실행에 맡긴다. 그래서 한 시간짜리 연구 실행 중에는 런타임 릴리스가 다음 창으로 밀릴 수 있다.
- `worker` 서비스의 조용함 확인은 jobs 디렉터리의 'running' 영수증 가운데 `news`·`quant-feed`·`video`만 빼고 센다. 그래서
  연구 영수증도 처음 20분(`fresh=1200`) 동안은 `worker` 릴리스를 붙잡는다. 이 변경 전부터 그랬고, 길어도 20분이라 그대로 둔다.

## 검증

- `tests/test_codex_runtime.py`
  - `test_only_research_requests_may_exceed_the_prompt_limit`
  - `test_the_runtime_accepts_a_whole_document_research_request`, `test_the_runtime_keeps_the_request_limit_for_other_requests`
  - `test_research_requests_run_on_their_own_lane`, `test_research_requests_get_the_runtime_maximum_time`
  - `test_an_old_running_research_receipt_is_not_replayed_after_the_lane_change`
- `tests/test_research_fallback.py`
  - `test_the_mailbox_carries_whole_document_jobs`
  - `test_a_job_without_attempt_or_revision_keeps_its_request_id`, `test_attempt_and_revision_give_a_new_request_id`
  - `test_an_invalid_request_gets_a_failed_result_and_the_mailbox_moves_on`, `test_an_oversize_request_gets_a_too_large_result`
  - `test_an_unattributable_request_still_raises`
  - `test_a_run_longer_than_the_wait_returns_waiting_and_the_next_tick_collects_it`
- `tests/test_claude_runtime.py::test_claude_only_contracts_keep_the_prompt_limit`,
  `tests/test_video_motion.py::test_video_prompts_keep_the_company_prompt_limit`
- 배포 뒤: `release-status.json`이 병합 SHA를 드리프트 없이 가리키고, `inst-sub-` 결과가 S3에 계속 쌓인다.
