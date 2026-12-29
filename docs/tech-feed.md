# tech-feed — AI를 사용하지 않는 기술 구독

개발·연구에 유용한 한국어·영어 RSS/Atom을 원문 제목, 링크, 피드에 있는 짧은 설명으로 전달한다.
공식 발표뿐 아니라 실무 기술 블로그와 커뮤니티를 포함해 보안·인프라·데이터·개발 도구의 변화를 다룬다.
수집·선별·발송·댓글에 모델 호출을 사용하지 않는다. 정기 요약, 자동 번역, 본문 크롤링도 없다.
발송 전용 Slack 앱 **Tech Scout**, 기존 회사 서버, PostgreSQL 및 발송 영수증을 사용한다.
새 AI/API/피드 구독 비용은 없으며 기존 인프라 사용량은 증가한다.

## 발송 정책

- 전용 `tech-feed` 루프가 10분 대기 간격으로 최대 12개 피드를 수집한다. HTTP 처리 시간과 장애에 따라 지연될 수 있다.
- 한국 시간 06:00 이상 24:00 미만에만 자동 발송한다. 밤에는 수집을 계속하며 06시부터 개별 링크를 보낸다.
- 채널 전체에서 실제 HTTP 전송 시도 사이에 최소 60초를 둔다. 재시작 후에도 DB의 발송 간격을 유지한다.
- 처음 성공적으로 연결한 소스의 기존 글은 기준점으로만 등록한다. 이후 처음 본 글 중 최근 72시간 자료만 발송한다.
- 피드 식별자와 정규화한 URL로 중복을 제거한다. 수정된 설명을 재발송하지 않고, 채널에서 이미 게시를 준비한 URL은 다시 준비하지 않는다.
- 미리보기 중 발견한 글은 발송 활성화 후에도 재생하지 않는다. 소스 설정 변경은 그 소스의 새 기준점을 만든다.
- 날짜가 없거나 5분을 넘겨 미래인 글은 발송하지 않는다. 수정 시각만 있는 소스는 `수정`이라고 표시한다.
- 설명은 원문 피드의 HTML을 제거한 최대 160자 발췌다. 설명이 없으면 제목·링크만 보낸다.
- GeekNews 링크는 GeekNews 게시글로 연결한다. 같은 사건의 다른 URL·다른 언어 소개까지 의미상 중복을 제거하는 기능은 없다.
- `@channel`/`@here` 및 링크·이미지 미리보기를 사용하지 않는다. Tech Scout는 이벤트 구독과 대화 기능이
  없는 발송 전용 identity이며, 잘못 연결된 이벤트도 AI 작업을 만들지 않는다.
  다른 직원에게 명시적으로 요청하는 별도 업무는 그 직원의 일반 실행 정책을 따른다.

등록 소스는 `src/quant_company/tech_feed/sources.json`에 있다. OpenAI, Google DeepMind, Hugging Face,
Simon Willison, GitHub Engineering, DuckDB, PostgreSQL 릴리스, Cloudflare, Kubernetes, GeekNews,
NAVER D2, 토스 기술 블로그의 12개다. OpenAI는 기술 관련 분류, GitHub는 `Engineering` 분류, NAVER D2는
`/helloworld/` 및 `FE News` 제목만 전달한다. 분야는 소스에 부여한 표시이며 개별 글을 AI로 분류한 결과가 아니다.
원문 소스의 주장·설명을 그대로 소개하는 링크 피드이며 독립적으로 검증한 뉴스라는 표시는 붙이지 않는다.

## Insight Invest에 싣기

`TECH_FEED_ENABLED`와 `INSIGHT_MARKET_BUCKET`이 함께 있으면 `news-worker`의 `insight-tech-publication` 루프가 5분마다
모인 글을 `app/market_desk/tech.json`으로 쓴다. Insight Invest 뉴스 화면의 `테크 피드` 탭이 이 파일을 읽는다
([ADR 0056](adr/0056-tech-feed-read-in-insight.md), [게시 신원과 권한](runbooks/insight-market-desk.md)).

- 최근 7일 동안 받은 글을 받은 시각의 역순으로 최대 600건 싣는다. 받을 때 이미 발행 72시간이 지난 글과 날짜 없는 글은 뺀다.
  발행 시각이 미래인 글은 그 시각이 지난 뒤에 싣는다. 한 주소가 두 피드에 있으면 먼저 받은 쪽만 싣는다.
- Slack 발송 여부와 무관하다. 기준점으로 등록한 글과 미리보기 중 받은 글도 위 조건에 맞으면 싣는다.
- Slack 발송만 끄려면 `TECH_FEED_ENABLED=true`는 두고 `TECH_FEED_PUBLISH_ENABLED=false`로 바꾼다. 수집과 이 파일은 계속된다.
  다시 `true`로 바꾸면 그 뒤에 받은 글부터 Slack으로 간다.
- 성공한 수집이 한 번도 없으면 파일을 쓰지 않는다. 쓰기가 거절되면 `news-worker` 로그에 이 루프의 실패가 남고 5분 뒤 다시 시도한다.

### 끊긴 소스

어떤 소스가 24시간 넘게 성공하지 못하면 탭에 그 이름과 마지막으로 받은 시각이 보인다. `tech-feed status`에서도 소스별 마지막
성공과 오류를 볼 수 있다. 수집기는 다른 호스트로 넘기는 응답을 따라가지 않으므로 피드 주소가 바뀌면 `feed_parse_or_policy_error`로
남는다. 피드는 읽히는데 글이 모두 등록한 사이트 밖에 있거나 링크·제목이 없을 때도 같다. 새 주소를 직접 확인해 `sources.json`에
등록하고 `tech-feed probe`로 읽히는지 본 뒤 릴리스한다.

분류·경로로 고른 글이 없는 것은 오류가 아니다. 그래서 발행처가 분류 이름을 바꾸면 탭에 표시되지 않는다. OpenAI·GitHub·NAVER D2가
오래 조용하면 `tech-feed probe`의 `entries`와 `skipped`로 확인한다.

## 연결

전용 [Tech Scout manifest](../slack-apps/tech_scout.json)로 Slack 앱을 만들고
[프로필 이미지](../slack-apps/avatars/tech_scout.png)를 적용한 뒤 실제 채널에 초대한다.
현재 워크스페이스의 실제 채널명은 `#tech-feeds`이며 채널 ID는 `C0C2KPB76KE`다.
권한은 `chat:write` 하나뿐이다. 이벤트 구독·Socket Mode·App-Level Token·signing secret은 필요 없다.
서버 비밀 저장소의 `tech_scout` 항목에는 `app_id`, `bot_user_id`, `bot_token`만 두며
코드·채팅·모델 컨테이너로 복사하지 않는다. Reporter 자격증명과 hot-news 동작은 그대로 유지한다.
다음 설정을 API·worker·dispatcher·slack-socket에 동일하게 전달한다. Compose 공통 환경에 포함되어 있다.

```dotenv
TECH_FEED_ENABLED=true
TECH_FEED_PUBLISH_ENABLED=false
TECH_FEED_CHANNEL_ID=C_ACTUAL_TECH_FEED_ID
TECH_FEED_OWNER_USER=U_ACTUAL_OWNER_ID
```

패키지와 배포 템플릿의 두 활성화 기본값은 false다. 필요할 경우 `TECH_FEED_SOURCES_FILE`로
같은 스키마의 JSON 파일을 지정한다. 컨테이너에서는 동일한 파일을 모든 회사 프로세스에 읽기 전용
마운트하고 환경 변수에 해당 경로를 지정한다. 기본 소스는 패키지에 포함되어 별도 마운트가 필요 없다.

```bash
uv sync --frozen
uv run --frozen quant-company tech-feed probe --output .local/tech-feed-probe.json
uv run --frozen quant-company migrate
uv run --frozen quant-company tech-feed collect
uv run --frozen quant-company tech-feed status
```

`probe`는 실제 공개 피드와 렌더링 예시만 검사한다. DB·Slack·모델에 연결하지 않는다.
`collect`는 설정한 DB에 기준점·새 글·발송 대기를 기록한다. 기본 소스로부터 실제 피드만 읽는다.
`status`는 실제 발송의 pending/delivered/uncertain/blocked/stale 상태와 소스별 최근 성공·오류를 보여준다.
`uv run --frozen`은 이 독립 작업트리에 존재하지 않을 수 있는 선택적 `../quant-data` 소스의 재해석을 피한다.

미리보기와 실제 채널 접근을 확인한 다음 `TECH_FEED_PUBLISH_ENABLED=true`로 바꾸고 기존 배포 절차로
회사 프로세스를 갱신한다. 상시 실행은 `worker`·`dispatch`가 맡고 별도 서버나 cron은 필요 없다.
수집 workflow ID는 `company-tech-feed-collection-v1`, task queue는 회사 queue의 `-tech-feed` 접미사다.
모델 업무 queue를 사용하지 않는다. Tech Scout는 active model role이나 Socket Mode 연결에 포함되지 않는다.
기존 `hot-news` 설정·소스·Reporter identity는 별도다.

## 검증과 복구

```bash
uv run --frozen pytest -q tests/test_tech_feed.py tests/test_tech_feed_loops.py
uv run --frozen ruff check .
```

DB 테스트는 기존 pytest 규약에 따라 임시 DB를 생성·삭제할 수 있는 전용 PostgreSQL을 사용한다.
루프 검사는 재시도·재시작 뒤에도 발송이 한 번만 기록되는지 확인한다.
Slack은 이 자동 검사에서 모의 HTTP이며 실제 Slack 검사로 해석하지 않는다. AI 자격검사도 실행하지 않는다.

HTTP 429는 같은 메시지 ID로 지연 재시도한다. 타임아웃·서버 5xx·성공 응답의 ts 누락·전송 중 프로세스
종료는 `uncertain`으로 보존하고 자동 재발송하지 않는다. 운영자가 Slack 기록과 저장 영수증을 대조한다.
정확히 한 번 전달을 보장하지 않는다. 소스/권한/정책 변경과 72시간 만료는 전송 직전 다시 검사한다.
수집까지 모두 중지하려면 두 활성화 설정을 false로 바꾼다. 이미 네트워크로 전송 중인 요청은 취소할 수 없다.
DB 테이블과 발송 영수증은 기존 회사 DB 백업에 포함된다.

## 2026-10-08 정책·전용 수집 worker 복구

정책 v2는 Tech 채널·소유자·활성화·원문 소스와 실제 Tech 권한만 지문에 포함한다.
다른 허용 채널/사용자의 추가·제거·순서 변경은 Tech 게시를 무효화하지 않는다.
Tech 채널/소유자 권한 철회, interactive identity, 소스 변경 및 72시간 만료 검사는 유지한다.

`TECH_FEED_DEDICATED_WORKER=true`와 Compose `--profile tech-feed`는 모델 호출 없는 전용 수집
프로세스에서 `tech-feed` 루프를 돌린다. false(기본값)면 shared worker가 같은 루프를 돌리고 전용
프로세스는 아무것도 하지 않는다. 두 곳이 동시에 수집하지 않는다. 전용 수집기는 DB secret만 받으며
Slack·모델 자격증명을 받지 않는다. 당시 Temporal workflow를 새 큐로 옮기던 일회성 도구
`deploy/tech_feed_recovery_release.py`는 Temporal을 걷어내며 지웠다([ADR 0049](adr/0049-in-process-loops-instead-of-temporal.md)).

복구는 당시 정책을 재구성할 수 있고 아직 72시간 안인, 전송 시도 0회·sent_ts/started_at 없음이
확인된 `stale` 행만 대상으로 한다. 원문 소스·본문·발송 identity·프로젝트 revision을 재검증하고
기존 메시지 ID와 본문은 유지한다. 불명·이미 발송·만료·변경된 글은 복구하지 않는다.
운영 도구는 직접 Slack에 쓰지 않으며 실제 전송은 평소 발송기가 60초 간격과 유효기간을 다시 확인한다.
