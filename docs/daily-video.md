# Daily brief 영상 자동화

뭐든story의 시장 브리핑 영상은 **Slack에 발송된 브리핑 본문**(daily-brief edition의 rendered 본문)만으로 만든다.
기사 원문·수집 묶음·초안은 대본 작성기와 검사기에 전달하지 않는다. AM·PM 회차가 커밋·발송되면 서버의 video worker가
대본·장면·모션 렌더·Runway 내레이션·단어 단위 자막·썸네일·업로드 문안을 만들고, 기본 설정에서는 **완성 파일을
그 회차 brief 스레드로 전달**한다. 소유자가 전체 시청 후 YouTube에 직접 올린다. YouTube API 업로드는 구현돼 있지만
`VIDEO_UPLOAD_ENABLED=false`(기본)로 꺼져 있다(Google OAuth 앱이 Testing·미검증 상태라 업로드가 비공개로 잠긴다).
[daily video 제작 기준](DAILY_VIDEO_PRODUCTION_STANDARD.md)과 [디자인 명세](DAILY_BRIEF_DESIGN_SPEC.md)를 따른다.

```mermaid
flowchart LR
    B[AM·PM brief 커밋] --> S[Slack 발송 · root 수신 확인]
    B -->|본문 없는 대체 공지| K[영상 안 만듦 · 스레드 알림]
    S --> P[본문 줄 번호로 대본·장면 작성 · 검토]
    P --> C[Runway 계정·잔액·월/회차 한도 확인]
    C -->|불가| X[중단 · 스레드 알림 · 유료 전환 없음]
    C --> V[Runway 장면별 음성]
    V --> R[1080p 모션 렌더 · 자막 · 썸네일 · upload.txt · 기술 검사]
    R -->|VIDEO_UPLOAD_ENABLED=false| F[brief 스레드에 MP4·PNG·SRT·upload.txt 전달]
    R -->|true| Y[YouTube 비공개 업로드 → Slack 공개 승인]
```

## 구현과 현재 운영의 경계

이 경로는 구현했고 기본값은 꺼짐이다(`VIDEO_ENABLED=false`). 운영 서버에 배포·활성화한 증거는 아직 없다.
`briefing_publish_enabled=true`인 실제 발송 회차(AM·PM)가 DB에 커밋되는 같은 트랜잭션에서 영상 작업을 만든다.

| 발송본 (`brief_editions.quality`) | 영상 |
| --- | --- |
| `fallback`이 비어 있는 본문(전체·`일부 확인 중` 축소 포함) | 만든다 (일반 회차, 9~16장면) |
| `fallback`이 있어도 `original_facts`가 있는 본문(분석 대신 수집 사실 목록, briefing PR #132 'always body') | 만든다. `issue_count=0`이면 짧은 회차: `cold_open` → `market_board` → 사실 장면 2~4개 → `calendar` → `signals` |
| `fallback`이 있고 `original_facts`도 없는 공지(수집된 것이 없음) | 만들지 않는다. `video_skips`에 기록하고 root 발송 확인 뒤 스레드에 한 번 알린다 |
| 미리보기·미검토 초안·만료 이후 | 만들지 않는다 |

작업은 brief root 메시지의 Slack 수신(`outbox.status=delivered`, `sent_ts`)이 확인된 뒤에만 시작한다. 그 전에는 모델·음성 비용을
쓰지 않는다. 대본 원천은 본문을 줄 단위로 번호(`b001`…) 매긴 목록이며(`video/body.py`), 장면은 줄 ID를 인용하고 화면·자막·
내레이션·티커·제목·썸네일의 모든 숫자가 인용한 줄 안에 있어야 한다. 본문 출처 목록에서 매체 1곳만 인용한 보도 문장은
그 장면 카드에 그 매체를 출처로 보여야 하고(말로는 "보도에 따르면"이라고 하지 않는다, 소유자 2026-10-19), `정규장 종가` 값을 화면에 쓰면 "정규장 종가 기준", 순매수·순매도 수급을 쓰면
"장 마감 기준"을 화면에 표시해야 한다. 화면·내레이션·제목·설명·태그에 제작 도구 문구(AI 분석·Analyst·Claude·Runway 등)는
검사기가 거부한다. 회차 구성은 이번 주 손으로 만든 회차(13장면, 4~5분)와 같은 틀로 9~16장면, `cold_open` → `summary3` →
`market_board` → 핵심 이슈 → 함께 볼 이슈 → `calendar` → `signals`다. 제목 규칙(시리즈 이름은 끝, 앞 20자 숫자·종목, 급락 기준)은
[디자인 명세 §15](DAILY_BRIEF_DESIGN_SPEC.md)를 따른다. 썸네일·장면 이미지는 회차별로 기록하고(`video_asset_usage`)
최근 7일 안에 쓴 이미지는 대본 단계에 제시하지 않는다(그 태그의 모든 이미지가 최근이면 가장 오래전에 쓴 한 장만).

연출 규칙(소유자 결정 2026-10-22, `video/craft.py`)
- 출처: 개설 1주 만에 구독자 약 9천 명이 된 설명형 채널 분석. 썸네일 전환, 한 가지 약속, 첫 15초 훅, 비유 하나, 댓글 질문이 성장 요인이었다.
- 규칙
  - 제목 훅: 그날의 숫자나 종목명(앞 20자 안, 기존 제목 규칙)과 긴장 하나만 담는다. 시리즈 꼬리표 앞 28자 이내로,
    시청자 입장의 말로 쓴다.
  - 썸네일 문구: 14자 이내, 1~3단어씩 두 줄로 쓴다. 문장으로 쓰지 않고, 숫자는 `thumbnail_stat`에 둔다.
  - 오프닝(`cold_open`, 인사 뒤 약 15초): 오늘 시청자가 보거나 느낀 장면 하나 → 겉보기 해석과 그것이 틀릴 수 있는 이유
    (여기서 제목의 질문에 답하기 시작한다, 기존 30초 규칙) → 끝에서 풀어 줄 작은 질문 하나(신호나 흔한 오해) 순서로 간다.
    마지막 `signals` 장면이 그 질문에 답한다.
  - 비유: 핵심 이슈에 일상적인 비유 하나를 오프닝(또는 핵심 이슈)과 마무리에서 쓴다. 사실과 방향을 바꾸지 않고, 억지면 뺀다.
  - 말 걸기: 시청자가 가졌을 법한 질문이나 기분을 한두 번 짚는다. 권유는 하지 않는다.
  - 마무리: 다음 장에 확인할 것 하나를 말한다(매매가 아닌 신호). 시청자가 한 단어·선택·숫자로 답할 질문을 마지막 내레이션에서
    묻고, 고정 댓글 끝(면책 문구 앞)에도 같은 질문을 넣는다.
  - 전망(2판, 소유자 결정 2026-10-22): 마지막 `signals` 장면의 신호마다, 그 신호가 나오면 시장·업종·수급에 무슨 일이 생길
    수 있는지를 그 장면이 인용한 해석·작동 원리·반론 줄에서 말한다. 줄의 강도를 그대로 지킨다('~할 수 있습니다'를
    '가능성이 큽니다'로 올리지 않는다). 인용한 줄에 근거가 있으면 오늘 장(아침 편)이나 다음 장·며칠(마감 편)의 기본
    시나리오를 '브리핑의 판단'으로 말하고, 무엇이 나오면 틀린 것인지도 말한다. 근거가 없으면 기본 시나리오는 뺀다.
    조건과 방향만 말한다: 인용한 줄에 없는 숫자, 지수·주가의 수준·폭·시점('3,000선 회복', '내일 2% 반등'), 목표,
    매수·매도·비중 제안, '반드시'·'확실히'는 쓰지 않는다.
  - Shorts는 이 규칙으로 만든 본편(`policy.craft` 2 이상)의 컷만 끝 장면 신호 음성에 같은 전망을 한 마디 넣는다.
  - 메일은 10/22 이후 만든 회차부터 '앞으로의 전망'을 쓴다. 메일에는 모델 검토가 없으므로, 단정 표현(반드시·확실히·
    틀림없이·무조건)과 '매수 기회'·'비중을 늘/줄'은 검사가 막는다.
- 적용 방식
  - 규칙은 대본 작성 프롬프트의 데이터 줄 바로 앞에 붙는다. 검토 프롬프트에는 위 항목이 빠졌을 때 대안과 함께 지적하라는 문장이
    붙고, 제목 훅과 썸네일 문구의 글자 수는 서비스가 재서 함께 준다(모델은 글자 수를 잘 세지 못한다).
  - 원문 줄·숫자·크기 표현·제목 규칙·권유 금지가 우선한다.
  - 회차는 만들어질 때 `policy.craft` 버전을 고정한다. 그 전에 만든 회차는 프롬프트가 그대로라, 진행 중인 모델 요청이 같은 요청으로 다시 나간다.
  - `episode.py`·`contracts.py`(렌더 이미지 입력) 밖에 두어서, 이 규칙을 바꿔도 렌더 이미지를 다시 빌드하지 않는다.

제목 3판과 회차별 썸네일(소유자 결정 2026-11-06, [ADR 0050](adr/0050-episode-thumbnail-designed-per-episode.md))
- 계기: 브리핑 본편 40편의 썸네일 클릭률이 평균 약 2.1%였고 계속 떨어졌다. 제목 40개 중 30개가 '지수 X.XX%'로 시작했고,
  썸네일은 모두 같은 틀(남색 배경·흐린 사진·작은 숫자 줄)이었다.
- 제목(`policy.craft` 3): 정해진 공식 없이 그날 핵심 이슈에서 경제에 관심 있는 시청자가 가장 누르고 싶을 한 가지를 쓴다.
  지수와 등락률로 여는 것은 그 움직임 자체가 뉴스일 때만이다. 예시 문구는 따라 쓰지 않는다. 최근 회차 훅 8개를 보여 주고
  같은 시작·끝말('왜?'·'믿어도 될까')·모양을 되풀이하면 검토가 지적한다. 앞 20자 숫자·이름 검사(`check_title`)와 숫자는
  원문 그대로라는 규칙은 그대로다.
- 썸네일(`policy.thumbnail` 1, `VIDEO_THUMBNAIL_DESIGN`, 기본 켬): 그림이 준비되면(목소리 녹음 전) Claude가 그 회차만의 썸네일을
  작은 HTML/CSS 페이지로 짠다(`video_thumbnail_v1`, claude-runtime 전용 계약). 인물이 핵심인 날은 그 사람 얼굴을 크게 쓴다.
  - 서비스 검사: 제공한 그림·글꼴·로고 말고는 아무것도 불러오지 않고 스크립트가 없어야 한다. 모든 숫자는 원문에 있어야 하고,
    '급락'·'폭락'·'장중'·권유 금지 규칙을 지킨다.
  - 이 서버에서 Chromium으로 그린 뒤 글자를 잰다: 168px 추천 칸에서 읽히는지(가장 큰 줄 90px, 모든 줄 30px 이상),
    화면 밖·빨간 진행 줄·재생 시간 표시(오른쪽 아래)에 걸리지 않는지, 글자가 26자를 넘지 않는지, 어떤 줄도 120px(글꼴 약
    100px)보다 크지 않은지, 숫자가 하나뿐인지.
  - 통과하면 Claude(검토 effort)가 원본·추천 칸 크기·최근 썸네일과 나란히 본다. 지적이 있으면 다시 짜고, 3번째 뒤(또는
    시작 25분 뒤)에는 지적이 가장 적은 것을 남은 지적과 함께 내보낸다. 원문 규칙을 어긴 디자인은 내보내지 않고, 내보낼
    것이 없으면 기존 틀 썸네일이 나간다(제작은 멈추지 않는다). 빨간 진행 줄은 그린 뒤에 서비스가 칠한다.
  - 렌더가 끝나면 이 파일이 렌더의 `thumbnail.png`를 대신하고 매니페스트 해시를 다시 계산한다. 렌더 이미지는 바뀌지 않는다.
  - 마지막 화면 검수는 이미 검수한 썸네일을 다시 보지 않는다. 남은 썸네일 지적은 Slack 전달 글의 화면 검수 줄에 붙는다.
- 썸네일 2판(소유자 2026-11-09, "글자랑 숫자가 너무 크고, 제목과 문구도 이상해 … 구식 같아 보여"): 첫 회차별 썸네일
  (11/06 마감·11/07 아침)은 숫자 150~240px, 화살표로 이은 숫자 둘, 노랑·검정 형광펜 상자, 일반 제품 사진, 날짜·수치 나열
  문구였다. 이제 지금 경제 채널 같은 담백한 편집형으로 짠다: 이야기의 실제 대상 사진 한 장을 크게, 글자는 사진 옆 빈 곳에
  흰 글씨와 강조색 하나, 상자·스티커·화살표 없음. 헤드라인 76~100px 한두 줄(약 14자, 전체 26자 이내), 숫자는 하나만,
  쉬운 말로 시청자에게 걸린 것이나 영상이 답할 질문을 쓴다(날짜·요일·수치 나열·전문용어 없이). 마지막 검토도 크기·숫자
  개수·낡은 꾸밈·전문용어·볼 이유 없는 문구를 지적한다.
- 제목·썸네일 문구(`policy.craft` 4, 소유자 2026-11-09): 3판에 '쉬운 말' 규칙을 더했다. 한 주제 한 요점, 두 이야기를 쉼표로
  잇지 않는다('규제는 아직, SK하이닉스는 10.76% 급락' 같은 것), 전문용어(잉여현금흐름·경상수지·담보비율 …)는 그 말이
  이야기일 때만 풀어서 쓴다. 3판으로 만든 작업은 3판 문구를 그대로 쓴다.
- Shorts 제목도 숫자나 이름 하나와 긴장 하나로, 약 40자 이내로 쓴다.

모든 본편은 채널 고정 장면으로 시작하고 끝난다(소유자 결정 2026-10-19, `motion.BRAND`).
- 시작: 로고와 "뭐든story"가 나오며 "안녕하세요, 뭐든story입니다."라고 말한다. 약 3초다.
- 끝: 마지막 `signals` 다음에 구독·좋아요·알림을 차례로 누르는 장면이 나오고, "오늘 영상이 도움이 되셨다면 구독과 좋아요,
  알림 설정 부탁드려요."라고 말한다.

두 장면은 대본에 들어가지 않아서 길이 제한, 대본 검토, 화면 검토 프레임과 무관하다. 렌더러가 앞뒤에 붙인다.
- 시작 장면은 첫 챕터 안에 있어 챕터는 계속 00:00에서 시작한다.
- 끝 장면은 새 챕터를 만들지 않는다.

두 문장의 음성은 (문장, voice, model)마다 처음 한 번만 만든다. 영상 저장소의 `brand/`에 두고 다음 회차부터 재사용한다.
- 처음 만든 회차의 전달 메시지에는 그 사실이 한 줄 붙는다.
- 다시 만들려면 `runner.BRAND_TAKE`를 올리는 PR을 낸다.
- 음성 생성이 실패하거나 불확실하거나 크레딧이 부족하면, 그 회차는 기다리지 않고 고정 장면 없이 만든다. 전달 메시지에 한 줄
  남긴다. 불확실한 생성은 다시 보내지 않는다.

일정은 브리핑 일정(`briefing/schedule.py`)을 그대로 따르므로 휴장일 처리도 같다. 브리핑이 만들어지지 않는 날은
영상도 만들지 않는다.

| 회차 | 원문 발송 | 영상 준비 목표 | 공개 승인 만료 |
| --- | --- | --- | --- |
| 아침 | 07:45 KST(미국 마감 조기 발송 시 더 이르게) | 공개 07:00 KST(미국 서머타임) / 07:50 KST(11/1부터) · 파일은 10분 전(06:50 / 07:40) | 09:00 KST |
| 마감 | KRX 거래일 15:50 수집 시작 · 16:10 기준 · 17:25 마감(`BRIEFING_KR_CLOSE_ENABLED`, 준비되면 조기 발송) | 공개 18:00 KST · 파일은 17:50 | 목표+2시간 30분 (기본 20:20 KST) |

목표 시각까지 영상이 없으면 한 번 상태를 알린다. 늦어지더라도 제작(대본·검토·음성·렌더링)은 중단하지 않고,
완성되면 늦은 시간을 한 줄 적어 Slack 스레드에 전달한다. 만료 시각은 YouTube 공개 승인에만 적용된다.
공개 요청 직전에도 마감과 계정·파일을 확인한다. 목표 시간의 실제 달성은 서버 사양과 실제 음성으로 관찰해야 한다.

## Shorts (소유자 결정 2026-10-19)

`VIDEO_SHORTS_ENABLED=true`이면 본편이 스레드에 전달된 뒤 같은 회차의 세로 Shorts(1080×1920, 약 60~75초, 최대 90초)를 하나 더 만든다.
설계는 [docs/superpowers/specs/2026-10-19-daily-shorts-design.md](superpowers/specs/2026-10-19-daily-shorts-design.md)다.

구성 (본편의 요약, 설계: [2026-10-27-shorts-episode-summary-design.md](superpowers/specs/2026-10-27-shorts-episode-summary-design.md))
- 이슈는 브리핑 '주요 이슈'의 번호 이슈와 같다. 같은 순서로 하나씩 모두 담고, 쪼개거나 합치거나 빼지 않는다(소유자 2026-10-26:
  "본편에서의 이슈와 개수가 … 같아야지"). 목록은 `video/lineup.py`가 브리핑 번호 제목과, 그 이슈의 줄을 인용한 본편 장면
  ('핵심 이슈'·'함께 볼 이슈' 챕터)으로 정한다.
  - 본편 '핵심 이슈'로 다룬 이슈(최대 3개)는 60~85자로 무슨 일 → 왜 → 그래서를 말하고, 카드 끝에 '그래서' 한 줄을 둔다.
  - 나머지 이슈는 25~40자로 숫자 하나와 그 뜻을 한 문장으로 말한다.
  - 본편 대본이 브리핑 이슈를 빠뜨리면 본편 검사가 지적해 다시 쓴다(`lineup.coverage_findings`).
- 첫 장면: 훅 한 문장을 먼저 말하고 날짜 문장("M월 D일 아침/마감 브리핑입니다.")이 뒤따른다(소유자 2026-10-22). 훅은 본편 제목의
  긴장을 앞뒤가 안 맞는 사실로 말한다. 질문이면 그 답이 이 Shorts 안에 있다(소유자 2026-10-27: "이 짧은 영상 안에서 고품질의
  정보를"). 훅 음성은 32자 이내의 한 호흡이고, 자세한 내용은 화면의 큰 제목이 맡는다. 큰 제목은 첫 쉼표 뒤에서 줄을 바꾼다.
- 목록: 이슈 이름과 한 줄 요지를 한 장면에 보여 주고, 음성은 개수만 말한다("오늘 이슈는 여섯 가지입니다.", 2026-10-27:
  목록은 시청자가 가장 많이 떠나는 장면이다). 줄은 0.3초 간격으로 나타난다.
- 질문 띠: 목록과 이슈 장면에서는 헤더 아래에 "오늘의 질문 · {훅 질문}" 띠가 계속 보인다(2026-10-22).
- 이슈마다 한 장면: 한 줄 요지가 큰 제목으로 앞에 서고, 숫자(있으면), 무슨 일 문장, 핵심 이슈는 '그래서' 한 줄이 온다. k/N을 보여 준다.
  - 화살표(▲/▼)는 숫자 자체가 오르내린 폭일 때만 붙인다. 금리·가격·지수 같은 수준값에는 붙이지 않는다(10/29 마감: ▲5.044%가 5% 상승처럼 읽힘).
  - 자막과 카드에서 가운뎃점으로 이어진 이름('엔비디아·AMD')은 줄이 나뉘지 않는다. 사진은 위쪽에 보이고, 글자가 놓이는 아래쪽은 밝은 사진이어도 읽히게 어둡게 깐다.
  - 화면 v3(2026-12-07, `DAILY_BRIEF_DESIGN_SPEC.md`): 사진을 위쪽 960px에 밝게 크게 깔고, 사진이 없는 이슈와 정리 화면은 노란 바탕에 검은 글자다.
- 끝 장면: "정리하면, …" 결론(시작 훅에 대한 답)을 크게 보여 주고 말한 뒤, 확인할 신호와 조건부 전망, "▶ 본편 보기 ↓" 버튼,
  메일 신청 줄이 나온다. 음성은 결론 → 신호 → 고정 끝맺음 "자세한 분석은 본편에서, 매일 리포트 메일은 프로필 링크에서 신청하세요."다.
- 업로드 문안에 `[고정 댓글]`("{훅 질문} 여러분은 어떻게 보세요? 댓글로 남겨 주세요.")이 들어간다. 소유자가 달고 고정한다.
- 음성은 `2 + N + 1`개(열기, 목록, 이슈 N개, 끝 장면)다. 이슈 6개(핵심 2)면 약 74초, 4개면 약 61초다. 대본은 90초를 넘으면 음성 전에 검사에서 반려된다.

사진과 출처
- 그림은 인용한 본편 장면에서 가져온다. 본편 썸네일 그림이 훅 배경이 되고, 사진을 쓰면 출처가 `shorts-upload.txt`의 `[사진 출처]`에 들어간다.
- 이슈 장면은 그 이슈를 다룬 본편 장면의 그림만 쓴다(그 이슈의 줄을 인용했어도 다른 이슈를 다룬 장면의 그림은 쓰지 않는다). 앞 이슈가 이미 쓴 그림은 다음 자기 그림으로 넘어가고, 쓸 그림이 없으면 노란 화면이며 출처도 없다. 실제 사진(자료사진)만 그림으로 친다: 일러스트는 쓰지 않는다(2026-12-07). 다른 이슈 그림을 빌려 오지 않는다(소유자 결정 2026-11-06: Shorts의 챕터가 '핵심 이슈'·'함께 볼 이슈' 둘뿐이라 '같은 챕터 그림'이 다른 이슈 그림이 되어 지난 9일 화면 지적 232건 중 54건이 배경 사진이었다). 사진 없는 이슈 장면은 화면 지적으로 세지 않는다. 출처는 실제로 보인 그림의 것이다.
- 업로드 문안 설명 바로 아래에 채널 프로필의 리포트 메일 신청 안내 한 줄이 들어간다(Shorts 설명의 링크는 누를 수 없다).
- `shorts-upload.txt`의 `[태그]`는 같은 날 본편 `upload.txt`의 태그와 같다(같은 순서, 채널 태그 마지막; 소유자 2026-11-09).
  본편에 업로드 문안이 없으면(사실 회차) 이 칸은 빠진다.

음악
- `{VIDEO_ASSET_DIR}/music/*.mp3`가 있으면 날짜에 따라 한 곡을 고른다. 내레이션보다 약 -22 dB 낮게 깔고 말할 때 더 낮추며,
  1초 페이드 인·아웃과 리미터를 거친다. 폴더가 없거나 비었거나 읽을 수 없으면 음악 없이 만든다(실패가 아니다).
- 본편도 같은 곡을 같은 수준으로 깐다(소유자 결정 2026-10-20, `video/render.py`의 `music_track`·`mix_music`). Fargate 렌더는
  작업자가 고른 곡 하나를 입력 묶음(`in/music.json`·`in/music.mp3`)으로 받고, 라이브러리 묶음에는 `music/` 폴더를 넣지 않는다.
  manifest의 `music`에 쓴 곡 이름(없으면 null)이 남고, 섞지 못하면 지적 한 줄을 남기고 음악 없이 만든다.

작성과 점검 (본편과 같은 강도, 소유자 2026-10-26: "shorts도 본편수준으로 점검하고")
- 대본은 전달된 본편 대본과 브리핑 본문만 근거로 쓴다(`video/shorts.py`, 계약 `video_shorts_v1`, 작업 정책의 작성 effort).
  두 번째 판부터는 처음부터 다시 쓰지 않고 마지막 판을 지적과 함께 고친다.
- 결정적 검사: 브리핑 이슈를 같은 순서로 하나씩, 이슈마다 자기 줄만 인용, 핵심·함께 볼 이슈의 길이, 핵심 이슈의 '그래서' 줄,
  결론·신호 길이, 화면 숫자는 인용한 줄과 본편에 나온 것만(본편이 다루지 않은 이슈는 브리핑 줄만), 권유 표현·도구 언급·"보도에 따르면" 없음.
- 독립 검토(`video/shorts_review.py`, 계약 `video_review_v1`, 작성과 같은 xhigh, 최대 2회): 사실, 숫자, 해석 강도와 유보문만 있는 줄,
  이슈·순서·핵심 해석·시작 질문에 대한 답, 휴대폰으로 한 번 듣고 알아듣는지. 지적이 있으면 고쳐 쓰고 다시 검토한다.
- 화면 검수(계약 `video_visual_review_v1`, xhigh, 최대 2회: 한 번 보고, 고쳐서 한 번 다시 렌더한 뒤 한 번 더 본다. 10/30 아침 회차는
  3회·다시 렌더 2번에 약 30분이 걸렸다). 화면 글자나 다시 녹음으로 고칠 수 없는 템플릿 문제(자막 줄바꿈, 사진 밝기, 카드 배치)는
  기록만 하고 다시 렌더하지 않는다: 렌더된 장면별 정지 화면과 음성 정렬 지적을 본다. 화면 글자만
  고칠 때는 말을 한 글자도 바꾸지 않아 음성을 다시 만들지 않고(`keep_spoken`), 고친 판이 검사 지적을 늘리면 되돌린다. 잘못 읽힌
  장면은 숫자를 한국어로 풀어 다시 녹음한다.
- 작성·검토·검수·화면 수정은 모두 API 크레딧 레인을 먼저 쓴다(소유자 2026-10-23, 요청 ID `video-<job>-shorts-…`). 크레딧이
  없으면 구독으로 가고, 1시간마다 다시 물어 충전되면 다시 API를 쓴다(ADR 0054, 2026-11-23. 그 전에는 31일 $190 상한).
- Shorts 검토·검수는 본편 검토(max)가 아니라 작성과 같은 xhigh다(10/27 시안 측정: 같은 대본에서 xhigh 5분, max 15분, 같은 핵심을 잡음;
  사장님 10/28 결정 위임). Shorts 한 편은 API 크레딧 약 $4~5다. 대본을 본편 곁에서 미리 쓰므로(아래 '본편 우선') 본편 전달 뒤에는
  대조·음성·렌더·검수만 남는다(11/05 시험: Fargate 렌더 2분 47초). 미리 쓰기 전에는 본편 전달 뒤 약 45~60분이었다.
- 본편처럼 검사·검토·검수 때문에 건너뛰지 않는다(소유자 결정 2026-10-20 저녁). 최대 5번 쓰고(유실된 턴은 세지 않음), 그래도 지적이
  남으면 지적이 가장 적은 판(같으면 나중 판)으로 만든다. 남은 지적은 전달 메시지에 "대본: …", "검토: …", "화면: …"으로 적는다.
- 쓸 수 있는 판이 하나도 없으면(모두 거부·형식 오류·유실) 30분마다 한 번씩 다시 쓴다. 다음 본편이 시작되면 그때 포기한다.
- 배포 전 형식으로 저장된 대본은 새 형식으로 다시 쓴다(`older_shape`). 검사가 바뀐 뒤 다시 확인할 때 이전 형식의 시도는
  'older plan shape'로 기록하고 넘어간다.
- 본편 검토에서 남은 지적은 Shorts 작성·검토 지시에 함께 넘겨, 지적된 오류를 옮기지 않게 한다.
- 브리핑에 번호 이슈가 없는 회차(사실 나열형)는 만들지 않는다(`too_few_issues`).

본편 우선
- 본편이 제작 중이면 Shorts의 음성·렌더·검수 단계는 기다린다.
- 본편 곁에서 미리 쓴다(사장님 2026-11-05). 본편 대본이 검토를 통과하면(`synthesizing`·`rendering`·`inspecting`·`delivering`)
  그 회차 Shorts의 작성과 검토를 시작한다(`shorts_store._beside`). 음성·렌더는 본편이 전달된 뒤에 한다.
  - 이때 Shorts 턴은 API 레인을 먼저 쓰고, API가 받지 않으면(꺼짐·상한·혼잡) 구독의 Shorts 전용 자리
    (`.runtime-shorts.lock`, 사장님 2026-11-18)에서 본편과 함께 돈다. 본편 자리(`.runtime.lock`)는 쓰지 않으므로 본편은
    Shorts를 기다리지 않는다. 11-18 아침에는 API 31일 사용액이 상한에 닿아, 그 전 규칙(API 전용)으로는 Shorts가 본편이 끝날
    때까지 50분을 기다렸다.
  - Shorts 자리가 이미 쓰이고 있으면(`busy`) 아무것도 실행되지 않은 것이므로 시도로 세지 않고(`lane_refused`) 새 요청으로
    다시 묻는다.
  - 턴을 넘기고 5초 안에 돌아온다(`EARLY_WAIT_SECONDS`). claude-runtime은 같은 요청 ID로 턴을 계속 돌리므로, 작업기는 그사이
    본편의 다음 단계를 한다.
  - 아직 돌던 턴은 처음 보낸 그대로 다시 묻는다. 11-18 배포 전에 API 전용으로 보낸 턴도 그대로(API 전용) 묻는다. 요청이
    달라지면 실행기 영수증과 맞지 않아 답을 잃는다(`asked_api_only`).
  - 구독 CLI가 둘 동시에 돌므로 claude-runtime 메모리 상한은 2048m(`CLAUDE_MEMORY_LIMIT`)이어야 한다. 512m에서는 본편 턴이
    메모리 부족으로 끊길 수 있다.
  - 대본은 시작할 때의 본편(`qa.episode`: 계획과 본편 검토의 남은 지적)을 기준으로 쓴다. 본편 화면 검수가 그 뒤에 화면 글자나
    사진을 고쳐도 같은 턴은 같은 지시로 다시 묻는다.
  - 본편이 전달되면 음성 전에 전달된 본편과 다시 대조한다(`shorts_recheck`). 고친 본편이 Shorts 규칙을 새로 깨면(예: Shorts가 보여 주는
    숫자가 본편 화면에서 빠짐) 그 지적을 넣어 다시 쓰고 검토한다. 깨지 않으면 바로 음성으로 간다. 사진은 렌더 때 전달된 본편에서 고른다.
- 메일이 모델을 기다리는 동안(작성 중이고 `newsletter_issues.fallback_at` 전)에는 Shorts 단계가 모두 기다린다.
- 아침(06:30~09:30)·마감(15:30~19:00) 시간대에는 다음 본편을 위해 기다린다. 그날 그 시간대의 본편(아침 편·마감 편)이
  전달되면 시간대가 끝나기 전이라도 바로 시작한다(`shorts_store.QUIET`).
- 다음 본편 작업이 생기면 끝나지 않은 Shorts는 포기하고 스레드에 한 줄 남긴다.
- 본편 다음 회차를 위해 월 크레딧 80을 남길 수 없으면 Shorts는 만들지 않는다.
- `deploy/release.py`는 Shorts가 작업 중일 때(쓰기·검토·음성·렌더·검수 단계에서 lease가 남은 동안) video-worker를 교체하지 않고 기다린다.
- 작업을 잡으면 lease는 5분이고, 단계가 도는 동안 1분마다 갱신한다. 작업기가 죽으면(메모리 초과 등) 다시 켜진 작업기가
  5분 안에 이어받는다. 저장하지 않고 끝난 단계만 잡은 뒤 60분(본편 200분)까지 기다린다(`runner.holding`).
  11/02 마감: 19:12 메모리 초과로 작업기가 죽었고, 60분 lease 때문에 20:10에야 이어졌다.

렌더와 전달
- 렌더는 본편처럼 Fargate 태스크에서 `shorts_design/` 템플릿으로 한다(소유자 결정 2026-11-05: 서버 2코어에서 한 번에 약
  13분, 화면 검수 뒤 다시 렌더하면 두 번이 걸려 쇼츠 전체가 45분이었다). 아래 "렌더링 위치"의 시도·토큰·fallback 규칙을
  그대로 쓰고, 기록은 `video_shorts.qa.render`에 남긴다. 입력(`in/shorts.json`이 있으면 Shorts)에는 컷 계획, 잘라 온 본편
  계획, 장면별 음성과 그 문장, 음악, 라이브러리, 그리고 **이 회차 본편에 쓴 사진 파일과 기록**(`qa.illustrations`)이
  들어간다. 태스크는 사진을 서버와 같은 경로(`/state/video/<job>/illustrations/`)에 두고 서버와 같은 `cut_pictures`로
  고르므로, 쇼츠 배경은 서버에서 렌더할 때와 똑같이 본편 사진이다. 태스크는 `VIDEO_RENDER_WORKERS`개 브라우저로 프레임을
  나눠 찍어 이어 붙인다(같은 프레임, 다시 인코딩하지 않음). 서버 렌더는 지금처럼 브라우저 하나로 찍고 다음 회차가 시작되면
  멈춘다. 원격 렌더 중 다음 회차가 시작되면 태스크를 멈추고 같은 방식으로 포기한다. 마지막 시도까지 실패하면 서버에서
  렌더한다(`qa.render_local`). 쇼츠 manifest의 `renderer`(`SHORTS_RENDERER_DIGEST`: shorts.py·`shorts_design/`·본편
  렌더러)가 서버 코드와 다르면 전달 글의 화면 지적 첫 줄에 "Render image code … differs"가 붙는다.
- `video.remote`가 `video/shorts.py`를 불러오므로 Shorts 렌더 코드나 `shorts_design/`을 바꾸면 렌더 이미지도 새로 만들어야
  한다(`release.py`의 render_required).
- 같은 스레드에 쇼츠 영상(MP4)·자막(SRT)·업로드 문안을 올리고, 업로드가 필요한 메시지라 소유자를 태그한다.
- 제목에는 시리즈 이름("| …오늘의 증시story", 11/4~11/10에는 "그래서, 오늘장")을 붙이지 않는다. 그래서 본편 성과 분석에 섞이지 않는다.
- 업로드 뒤 Studio에서 '관련 동영상'을 같은 날 본편으로 지정한다.

## 다른 채널용 사본: 그래서, 오늘장 (소유자 결정 2026-12-09)

`VIDEO_COPY_CHANNEL=sotodaysmarket`이면 전달된 본편과 Shorts를 그래서, 오늘장(@sotodaysmarket)용으로 한 번 더 렌더해 같은
스레드에 따로 올린다. 소유자 말: 같은 템플릿에서 "뭐든 story" 부분만 "그래서 오늘장"으로 바꿔 같은 내용을 그 채널에도 올린다.
채널 정의는 `video/channels.py`, 제작·전달은 `video/copies.py`(`video_copies` 표)다.

- 같은 대본·음성·사진을 쓴다. 새로 쓰거나 검토하는 것이 없어 모델 사용량이 늘지 않고, 늘어나는 것은 Fargate 렌더 한 번씩이다.
- 바뀌는 것만 바뀐다.
  - 화면 위 채널 이름과 로고(11/4~11/10에 쓰던 노란 원 막대 로고 `design/brand_mark.svg`), 시작·마무리 장면의 이름
  - 시작 인사 음성 "안녕하세요, 그래서, 오늘장입니다."(처음 한 번 녹음해 두고 계속 쓴다. 마무리 말은 채널 이름이 없어 같은 녹음)
  - 썸네일 하단 바: 뭐든story에 나간 썸네일 그대로, 바만 그 채널 로고·이름으로 다시 칠한다(`thumbnail.rebrand`)
  - Shorts 위 채널 표시(노란 화면에서도 로고를 검게 칠하지 않는다)
  - 업로드 문안: 제목 끝 "· 그래서, 오늘장", 맺음말·서명, `#그래서오늘장 #오늘장`, 태그 끝 "그래서 오늘장, 그래서오늘장",
    "▶ 그래서, 오늘장 모아보기"(그 채널 재생목록 PLAMiTJ2pkjHY). 리포트 메일 신청 줄은 그대로 둔다.
- 순서: 본편이나 Shorts가 전달 완료(`delivered`)되면 사본이 생긴다(가장 최근 회차, 전달 6시간 안). 에피소드 단계가 없을
  때 Shorts보다 먼저 한 걸음씩 간다. 뭐든story 파일은 기다리지 않는다.
- 렌더 검사(화면 겹침 등)는 사본도 돌리고 남은 지적을 전달 글에 적는다. Claude 화면 검수는 내용이 같으므로 뭐든story 본편에서 한 번만 한다.
- 전달 파일 이름에는 채널 표시가 붙는다: `아침브리핑_YYYYMMDD_그래서오늘장.mp4`, `…_그래서오늘장_썸네일.png`, `…_그래서오늘장.srt`,
  `…_그래서오늘장_업로드문안.txt`, Shorts는 `…_그래서오늘장_쇼츠.mp4` 등. 준비 완료 글은 소유자를 태그한다.
- 만들 수 없으면(Fargate 시도를 모두 실패, 4시간 초과, 그 밖의 오류) 사본만 포기하고 스레드에 한 줄 남긴다. 사본 렌더를 서버
  worker에서 하지 않는다(다음 본편을 붙잡으므로).
- 성과 분석은 뭐든story만 읽는다(`VIDEO_YOUTUBE_CHANNEL_ID`). 그래서, 오늘장 업로드는 측정하지 않는다.
- 렌더 코드(`motion.py`·`design/`·`shorts.py`·`shorts_design/`·`channels.py`)가 바뀌었으므로 렌더 이미지도 새로 만든다.

## 비용과 계정

대본 작성(`video_plan_v1`)과 별도 검토(`video_review_v1`)는 서버의 기존 Claude 구독 실행기
([Claude runtime](claude-runtime.md), Pro/Max 공식 로그인, `claude-opus-5-5`, 대본 xhigh·검토 max, Claude Code 2.1.280)에서 실행한다. Codex runtime으로
자동 전환하지 않으며 Codex는 영상 계약을 받지 않는다. 실행기는 요청 계약에 맞는 JSON schema만
`--json-schema`로 전달하고 도구·MCP·세션 저장 없이 한 번 실행한다. 직원 독립 검토와 같은 단일 실행 lane과
구독 한도를 공유한다. lane 사용 중(`busy`)이나 구독 한도 소진(`quota`)은 실행 전 거절이므로 호출 예약을
반환하고 같은 요청 ID로 나중에 재시도한다. 회사 일일 호출 제한 집계는 그대로 적용한다.
검색·앱·MCP·셸 도구와 media credentials는 모델에 전달하지 않는다. Claude 계정의 usage credits/extra
usage가 꺼져 있어야 하며(`CLAUDE_USAGE_CREDITS_DISABLED_CONFIRMED=true`) 결제 API 키로 전환하지 않는다.
Runway 음성은 OAuth로 `https://mcp.runwayml.com/mcp`에 연결한다.
[공식 Runway 안내](https://help.runwayml.com/hc/en-us/articles/51931843164691-Connecting-to-Runway-MCP)에
따르면 이 MCP는 웹 계정 크레딧을 사용한다. `dev.runwayml.com/mcp`와 직접 유료 API로 전환하지 않는다.
기존 ChatGPT 앱 연결 토큰이 서버로 자동 이관되지는 않으므로 서버에서 처음 한 번 로그인한다.

음성 모델은 `eleven_v4`(`VIDEO_SPEECH_MODEL`), 목소리는 Runway 음성 라이브러리의 Chris - Warm and Clear(`VIDEO_VOICE_ID`, 2026-11-05 소유자 선택)이다. 그 전에는
Anna Kim(2026-11-04), 그보다 전에는 preset `Vincent`였다.
2026-10-12 서버에서 MCP `generate_speech`의 `tools/list` 스키마를 조회해 `eleven_v3`·`eleven_multilingual_v2`·`eleven_v4`
선택지를 확인했다. `eleven_v4`는 유료 플랜이 필요하고 호출당 최대 2,500자다(장면 내레이션은 최대 600자). 현재 확인한 MCP 조건인
문자 50개당 1 credit을 **장면별 올림**으로 예약한다. 실제 한국어 발음·서비스 조건은 첫 비공개
샘플에서 다시 확인한다. 예를 들어 한 회 3,000자는 최소 약 60 credits이고,
26회면 약 1,560 credits라서 기본 월 제한 1,500을 넘길 수 있다. 수정본도 같은 회차 한도에 합산한다.
기존 다른 영상이 같은 계정 잔액을 쓰므로 생성 직전 잔액과 workspace를 확인한다.
월 한도는 아침·마감 두 회차를 합친 값이다. 회차 한도는 회차(edition)마다 따로 센다. 장면을 내기 전에 남은 장면 전체의
예상 크레딧을 먼저 검사해, 한도를 넘으면 첫 요청도 보내지 않고 작업을 `blocked`(Insufficient narration budget)로 멈춘다.
예상치는 장면(음성 1회 생성)마다 시작한 500자당 1 credit이고, 다시 만들 몫으로 남은 장면 수의 20%를 더해 검사한다.
2026-10-07 Runway 웹(ElevenLabs Eleven v4)에서는 55~210자 장면 20회 생성에 1회당 1 credit이 차감됐다. 19장면 회차면
예상 19+4=23 credits, 하루 두 편·한 달 약 60편이면 약 1,400 credits라 기본 월 한도 1,500 안에 든다. 한도 검사 자체(월 1,500·회차 100)는 그대로다.
13장면 회차(4~5분, 장면당 500자 미만)는 13+3=16 credits로 검사하고 실제 약 13~17 credits를 쓴다.
잔액이 부족하면 `runway_balance`, 월/회차 한도면 `credit_cap`, Runway 연결·로그인 실패면 `runway_unavailable`로 첫 음성 요청 전에
멈추고 brief 스레드에 사유·이번 회차/월 사용량을 한 번 알린다. 구매·충전 도구와 자동 유료 API fallback은 없다.
보낸 음성 작업을 Runway가 실패로 답하면(`get_task` status `FAILED`, 2026-12-03·12-14 아침: "Third-party call failed due to a
connection error. Please try again later.") 렌더는 그 문장만 1분 뒤 새로 요청한다. 실패한 영수증은 `<key>~failed-N`으로 남고
(요금 합계에도 그대로 남음) 렌더 시도 횟수는 쓰지 않는다. 같은 문장이 세 번(`SPEECH_TRIES`) 실패하면 `runway_speech_failed`로
멈추고 더 요청하지 않는다. Shorts 음성도 같다. 전에는 같은 실패 작업을 20분 동안 다시 묻다가 본편이 멈췄고 `video retry`로도
살아나지 않았다.
원화 5만원은 추가 지출 목표이며, 서버 증설과 별도 구독 구매는 이 코드가 실행하지 않는다.

화면은 [아침 시장 브리핑 디자인 명세](DAILY_BRIEF_DESIGN_SPEC.md)의 고정 틀(`VIDEO_TEMPLATE=motion-v2`, 기본값)로 만든다.
Claude는 `video_episode_v1` 계약으로 정해진 카드 종류와 필드만 채운다(`video/episode.py`). 화면 배치·색·모션은
패키지에 포함된 템플릿(`video/design/`, Pretendard OFL 글꼴 포함)이 정한다. 검사기는 화면·티커·자막·내레이션의
모든 숫자가 해당 장면이 인용한 동결 원문 주장 안에 있는지(부호는 ▲▼로 표시하므로 절댓값 비교), 카드 종류·아이콘·
지도 지역·이미지 ID가 허용 목록 안에 있는지 확인한다. `motion.py`는 실제 음성 단어 타임스탬프로 자막을 맞추고,
장면 최종 상태에서 글자 겹침·카드 넘침·빈 공간·자막 3줄을 DOM으로 검사한 뒤 `seek(t)`로 30fps 프레임을 찍어
FFmpeg로 합성한다. 검사 실패, true peak -1.5 dBTP 초과, 검은 화면·긴 무음이면 결과를 만들지 않는다.
이 템플릿 이전에 만든 작업은 정책에 기록된 `text-v1`로 그대로 렌더한다.

이미지는 서버에서 매일 찾지 않는다. 사람이 검수한 라이브러리(`${STATE_DIR}/video-assets`, 읽기 전용 mount)의
`manifest.json`에 있는 ID만 쓸 수 있다. 자료사진은 CC0·퍼블릭 도메인·CC BY만 쓰고 화면 칩(자료사진 · 저작자 ·
라이선스)과 업로드 설명란 출처를 렌더러가 manifest에서 자동으로 만든다. 일러스트는 Codex 구독으로 만든 비사진풍
그림이며 화면에 칩을 달지 않는다(DAILY_BRIEF_DESIGN_SPEC v1.1-screen). 라이브러리 원본은 iCloud `뭐든story/아침브리핑/library/`(images·photos·manifest.json)에
있고 서버 반영은 사람이 복사한다. 본편에도 Shorts와 같은 배경음악을 같은 수준으로 깐다(아래 Shorts의 '음악').
렌더링 시도마다 별도 디렉터리를 쓰므로 중단된 렌더가 승인한 파일을 덮어쓰지 않는다.
DB와 media-auth는 기존 복구 정책에 포함하고, 업로드 영상·manifest·영수증을 함께 백업한다.
렌더와 검사가 끝나면 중간 파일(프레임 조각, 무음 영상, 음성 WAV, 화면 폴더, 회차당 약 0.2GB)을 바로 지운다.
최종 MP4·자막·문안·manifest는 작업이 끝난(공개·만료·보류·대체·차단) 뒤 `VIDEO_RETENTION_DAYS`(기본 14일)가 지나면 지운다.
DB의 계획·영수증·파일 해시는 남는다. 영상 볼륨 여유가 `VIDEO_MIN_FREE_GB`(기본 10GB)보다 적으면 대기 중인 회차를
시작하지 않고 `blocked`(insufficient_disk)로 두며 brief 스레드에 한 번 알린다. 크레딧은 쓰지 않는다.
공간을 확보한 뒤 운영자가 `quant-company video retry --job-id <id> --note "<사유>"`로 그 회차를 `queued`로 되돌리면
처음부터 제작한다(2026-11-09, 그날 아침 회차가 빌드 이미지로 디스크가 찬 사이에 멈춤).
고정 댓글 문안은 업로드 패키지에 제공하며 댓글 자동 게시·고정은 이 버전에 포함하지 않았다.
업로드 문안의 설명 맨 위 두 줄과 고정 댓글 마지막 줄에 구독자 리포트 메일 신청 링크(`upload.SIGNUP_URL`)가 붙는다
(소유자 결정 2026-10-20). 서비스가 붙이는 고정 문구라 문안 검사 뒤에 붙이며, YouTube에 올리는 설명에도 같은 두 줄이 들어간다.

## 렌더링 위치: ECS Fargate (소유자 결정 2026-10-12)

2 vCPU 서버에서 8.7분 영상 렌더에 60~70분이 걸려, 상시 서비스(DB·Slack·worker·Claude 실행기)는 서버에 두고
렌더링만 렌더할 때만 존재하는 ECS Fargate 태스크(16 vCPU/32GB, Spot 우선)로 보낸다(`VIDEO_RENDER_BACKEND=remote`).
리소스는 [deploy/render.json](../deploy/render.json) CloudFormation 스택 `quant-company-render`(ap-northeast-2), 이미지는
[deploy/Dockerfile.render](../deploy/Dockerfile.render)다.

1. worker는 렌더 디렉터리 키(계획·음성 take·템플릿·fps의 digest)마다 입력(job·plan·음성·이미지 라이브러리)을
   `s3://<bucket>/render/<job>/<key>/in/`에 올리고 `ready.json`을 마지막에 쓴다. 같은 키는 다시 올리지 않는다.
2. 시도 기록(`video_jobs.qa.render`)을 먼저 저장한 뒤 `RunTask`를 부른다. client token은 job·키·시도 번호다. 응답을
   못 받은 호출(연결 끊김·시간 초과)은 같은 token으로 다시 물어 태스크가 두 개 뜨지 않는다. AWS가 거절하면(용량 부족·권한)
   그 시도는 실패다. 1·2번째 시도는 FARGATE_SPOT, 마지막 시도는 FARGATE다.
3. 태스크(`quant-company video render-task --prefix s3://…`)는 서버와 같은 `MotionRenderer`로 렌더한다. Whisper 모델은
   `models/small/`에서 받는다. 끝난 장면 조각·정렬·배치·검수 프레임은 15초마다, Spot 회수·StopTask(SIGTERM) 때는 즉시
   `out/`에 올린다. 다음 태스크는 그 조각부터 이어서 렌더한다. `manifest.json`을 마지막에 올리는 것이 완료 표시다.
4. worker는 tick마다 상태만 묻는다(60초 간격). 끝나면 manifest의 파일과 검수 프레임만 받아 체크섬을 검증하고 화면 검수로
   넘긴다. 상태 조회 실패는 기다리고(10회 연속이면 그 시도를 포기), 태스크는 90분(`VIDEO_RENDER_TIMEOUT_MINUTES`)이 지나면
   스스로 끝난다. worker도 100분이 지나면 StopTask한다.
5. 3번 실패하면 그 회차는 서버에서 렌더한다(`qa.render_local`). 영상은 항상 만들어진다.

권한: 태스크 역할은 `render/*` 읽기·쓰기와 `models/*` 읽기만 있다. DB·Slack·Runway·Claude 인증은 없다.
worker 사용자(`quant-company-render-worker`)는 이 태스크 정의의 RunTask·DescribeTasks·StopTask, 두 역할의 PassRole,
`render/*`만 쓸 수 있다. 접근 키는 서버 secret `render_aws_credentials`(root:10001, 0440)로 video-worker에만 mount한다.
보안 그룹은 inbound가 없고 HTTPS outbound만 연다. 기본 VPC의 public subnet과 public IP를 써서 NAT 비용이 없다.

비용(서울, 16 vCPU/32GB 온디맨드 $0.908/시간): 2026-10-12 검증에서 4분 52초 영상 렌더 태스크가 약 280초 과금됐다
(온디맨드 기준 약 $0.07, Spot은 그보다 낮다). 하루 2회면 월 약 $5 이하다. `render/`는 3일 뒤 자동 삭제, 로그는 7일,
ECR은 최근 5개 이미지만 남긴다. AWS Budgets `quant-company-render-monthly`가 ECS+ECR 비용 $20/월 기준으로 알린다.

이미지 갱신: `docker build --provenance=false -f deploy/Dockerfile.render .`(linux/amd64) → ECR에 새 태그로 push →
digest로 스택의 `ImageUri`를 바꾸면 새 태스크 정의 revision이 생긴다(이전 revision은 남는다) → worker의
`VIDEO_RENDER_TASK_DEFINITION`을 그 revision으로 바꾼다. worker와 렌더 이미지는 같은 소스 버전으로 만든다.
호스트에 남은 렌더 이미지는 릴리스가 정리한다. `VIDEO_RENDER_COMMIT`·`VIDEO_RENDER_ACCEPTED`의 이미지와 이틀이 안 된 이미지만
남긴다. 그러니 새 이미지는 이틀 안에 push하고 `VIDEO_RENDER_COMMIT`을 바꾼다(2026-11-10, ADR 0045).

## 서버 준비

`deploy/video.compose.yaml`은 선택 프로필이다. media worker만 OAuth 파일·영상 파일에 접근하고,
Slack 토큰은 기존 API/socket/dispatcher에만 있다.
[영상 설정 예제](../deploy/video.env.example)는 기존 private runtime.env에 필요한 값만 추가할 때 사용한다.
DB를 기존 서비스와 공유하며
media worker는 영상·메일 작성·영상 분석 루프를 자기 프로세스에서 돌린다. 모든 프로세스가 같은 버전의
코드·영상 플래그·brief owner/channel 설정을 사용해야 한다.

먼저 기존 app 이미지를 만들고 video 이미지를 만든다. 아래 명령은 템플릿이며 운영 서버에서
실행한 증거가 아니다. 기존 설치의 추가 overlay와 release 고정값을 유지한다.

```sh
docker compose -f deploy/compose.yaml build api
docker compose -f deploy/compose.yaml -f deploy/video.compose.yaml --profile video --profile claude build video-worker
```

video worker는 `claude-runtime`이 healthy일 때 시작한다. 항상 `--profile video --profile claude`를 함께 쓴다.
Claude 실행기 로그인과 usage credits 확인은 [Claude runtime 최초 연결](claude-runtime.md)을 따른다.
영상만 켤 때 `COMPANY_STAFF_REVIEW_ENABLED`를 켤 필요는 없다.

호스트의 `${STATE_DIR}/video`, `media-auth`, `video-models`, `video-assets`를 uid/gid 10001 소유로 먼저 만든다.
`media-auth`는 0700, 토큰/YouTube client 파일은 0600이다. 파일을 Git에 넣지 않는다.
video 이미지에 Chromium, FFmpeg, 한국어 Noto 폰트와 영상 optional dependencies가 들어 있다.
Whisper small은 `/state/models`에 캐시한다. 첫 다운로드와 최초 렌더링을 미리 끝낸다.
Shorts 렌더의 음성 정렬은 별도 프로세스에서 하고, 정렬이 끝나면 화면을 찍기 전에 그 프로세스를 닫는다
(`video/speech_process.py`). 11/02까지는 렌더마다 모델을 작업기 안에 새로 올렸다. 작업기가 한 편에 약 0.2GB씩
돌려주지 못해 며칠 뒤 3.2GB가 됐고, 렌더가 더해져 한도 3.5GB를 넘었다(10/30 아침·11/02 마감).
기본 worker 한도는 1.5 CPU/1536MiB다. 2GB 서버에는 켜지 않는다. 8GB(권장)·4GB 메모리 설정은
[8GB 예시](../deploy/lightsail-8gb.env.example)·[4GB 예시](../deploy/lightsail-4gb.env.example), 서버 이전은
[서버 요금제 변경 안내](server-migration.md)를 따른다. 렌더 속도는 `quant-company video bench`로 잰다. 추가 서버 구매·사양 변경을 자동으로 수행하지 않는다.

Google Cloud에서 해당 채널용 YouTube Data API v3와 Desktop OAuth client를 준비하고,
`media-auth/youtube-client.json`에 둔다. OAuth scope는 업로드와 `youtube.force-ssl`이다.
OAuth testing 상태의 refresh token 만료와 브랜드 계정 선택을 확인한다.
[YouTube 공식 문서](https://developers.google.com/youtube/v3/docs/videos/insert)는 미검증 API 프로젝트의
업로드가 비공개로 제한될 수 있다고 명시한다. 공개 기능은 필요한 심사와 채널 권한 확인 뒤 켠다.

로컬 또는 서버의 SSH 터널을 통해 로그인한다.

```sh
# 노트북에서: 로그인 동안만 유지
ssh -L 8766:127.0.0.1:8766 -L 8767:127.0.0.1:8767 SERVER
# 서버의 video worker가 실행된 뒤: container listener, 호스트 포트는 loopback에만 노출
docker compose -f deploy/compose.yaml -f deploy/video.compose.yaml exec video-worker \
  quant-company video-auth runway --listen-host 0.0.0.0
docker compose -f deploy/compose.yaml -f deploy/video.compose.yaml exec video-worker \
  quant-company video-auth youtube --listen-host 0.0.0.0
```

처음에는 플래그를 모두 false로 두고 worker를 실행할 수 있다. 로그인은 생성·업로드·공개를 하지 않는다.
출력된 authorization URL을 노트북 브라우저에서 열고 완료한다. 기존 ChatGPT 로그인이나
브라우저 쿠키를 복사하지 않는다. 서버·터미널 인증 출력은 공개 증거에 남기지 않는다.

| 설정 | 기본값 | 의미 |
| --- | --- | --- |
| `VIDEO_ENABLED` | false | 발송된 AM·PM 본문에서 영상 제작 허용; brief 발송도 허용되어야 함 |
| `VIDEO_UPLOAD_ENABLED` | false | false: 완성 파일을 brief 스레드로 전달(소유자 직접 업로드). true: YouTube 비공개 업로드 + Slack 공개 승인. 작업 생성 시점 값이 그 회차에 고정됨 |
| `VIDEO_PUBLISH_ENABLED` | false | 사람의 유효한 Slack 승인 후 공개 허용 |
| `VIDEO_RUNWAY_WORKSPACE_ID` | 0 | 명시적 기존 웹 workspace |
| `VIDEO_YOUTUBE_CHANNEL_ID` | 빈 값 | 명시적 해당 채널 ID |
| `VIDEO_MONTHLY_CREDIT_LIMIT` | 1500 | 예약/불확실 요청을 포함한 KST 월 한도 |
| `VIDEO_EPISODE_CREDIT_LIMIT` | 100 | 수정본을 포함한 회차 한도 |
| `VIDEO_MODEL` | claude-opus-5-5 | Claude 구독 대본·검토 모델(`claude-opus-5` 또는 `claude-opus-5-5`만 허용). 새 작업의 policy에 고정 |
| `VIDEO_REASONING_EFFORT` | xhigh | 대본 작성·화면 카드 수정의 추론 강도(high/xhigh/max). 새 작업의 policy에 고정 |
| `VIDEO_REVIEW_EFFORT` | max | 대본 검토·최종 화면 검수·채널 전략 리포트의 추론 강도. 새 작업의 policy에 고정(이전 작업은 단일 강도 유지) |
| `VIDEO_MODEL_RUNTIME_URL` | http://claude-runtime:8080 | 기존 Claude 실행기 내부 주소 |
| `VIDEO_VOICE` | Chris (배포 기본값) | `VIDEO_VOICE_ID`가 있으면 접수 기록의 이름표로만 쓴다. ID가 비어 있으면 Runway preset 이름(예: Vincent)으로 만든다 |
| `VIDEO_VOICE_ID` | PDoCXqBQFGsvfO0hNkEs (배포 기본값) | Runway 음성 라이브러리 ID(search_voices, eleven_v4 전용). 소유자 선택 2026-11-05: Chris - Warm and Clear(젊은 남성, 밝고 또렷함, 서울; 그 전 2026-11-04 Anna Kim). preset 대신 이 목소리로 만들고 새 작업의 policy에 고정한다. 바꾸면 고정 문구(BRAND)도 새 목소리로 다시 녹음된다 |
| `VIDEO_ALIGNMENT_MODEL` | small | 실제 음성 검증·자막 시점용 로컬 모델/경로 |
| `VIDEO_TEMPLATE` | motion-v2 | 카드·모션 고정 틀. text-v1은 이전 글 화면 |
| `VIDEO_RENDER_WORKERS` | 2 | 프레임 캡처 프로세스 수. 8GB 서버 2(아침 06:50 목표), 작은 서버 1 |
| `VIDEO_AM_PUBLISH_DST` / `VIDEO_AM_PUBLISH_STD` / `VIDEO_PM_PUBLISH` | 07:00 / 07:50 / 18:00 | 유튜브 공개 목표(KST). 아침은 뉴욕 서머타임 여부로 고른다 |
| `VIDEO_PUBLISH_LEAD_MINUTES` | 10 | 공개 몇 분 전까지 파일을 스레드에 올릴지. 작업은 본문 발송 즉시 시작하고, 늦어도 완성되면 바로 올리며 늦은 시간을 한 줄 적는다. 지연돼도 제작은 계속한다 |
| `VIDEO_PLAYLIST_URL` | `https://www.youtube.com/playlist?list=PLbCkACCer37U` | 설명란 "증시story 모아보기" 주소. 뭐든story 채널의 증시story 재생목록이다(2026-11-10부터 다시; 11/6~11/10에는 「그래서, 오늘장」 채널의 PLAMiTJ2pkjHY). 빈 값이면 그 두 줄을 뺀다. 업로드는 손으로 하므로 새 영상은 올릴 때 이 재생목록을 고른다 |
| `VIDEO_RETENTION_DAYS` | 14 | 작업 종료 뒤 최종 파일 보관 일수 |
| `VIDEO_MIN_FREE_GB` | 10 | 이보다 여유가 적으면 새 회차를 시작하지 않음 |
| `VIDEO_ANALYTICS_ENABLED` | false | 공개 업로드의 성과 분석([성과 분석](#성과-분석)). YouTube 채널 ID·브리핑 소유자·전용 성과 채널이 필요 |
| `VIDEO_ANALYTICS_CHANNEL_ID` | 빈 값 | 성과 카드·채널 전략 리포트를 받을 전용 Slack 채널(`SLACK_ALLOWED_CHANNELS`에 포함, 브리핑 채널과 다름) |
| `VIDEO_ANALYTICS_MAX_LESSONS` | 8 | 동시에 제작에 반영되는 채택 교훈 수 상한 |

활성화 순서는 upstream full brief 품질 통과 → 계정/잔액/채널과 서버 자원 확인 →
첫 비공개 샘플 전체 시청 → 비공개 자동 제작 → 공개 승인 허용이다. 기존 Analyst Slack 앱의
interactivity를 켜고, HTTP 방식이면 `/slack/events/market_brief`로 설정한다.
`quant-company slack-manifests --include-market-brief ...`는 영상이 활성화된 설정에서
해당 interactivity를 포함한다. Socket Mode는 기존 인증 연결로 상호작용을 받는다.

## Slack 파일 전달 (기본)

렌더와 기술 검사가 끝나면 worker는 `video_files` 메시지를 만들고 작업을 `delivering`으로 둔다. Slack bot token은 dispatcher에만
있으므로 전달은 dispatcher가 한다(영상 볼륨은 dispatcher에 읽기 전용으로 mount, media-auth는 mount하지 않음). manifest의 파일
해시를 다시 확인한 뒤 Slack 외부 업로드 API를 쓴다.

1. 파일마다 `files.getUploadURLExternal`(filename, length) → 받은 `file_id`를 `video_deliveries.receipt`에 먼저 기록
2. 받은 URL로 파일 바이트를 스트리밍 POST(영상 전체를 메모리에 올리지 않음)
3. `files.completeUploadExternal`(files, `channel_id`, brief root의 `thread_ts`, 안내 문구)

전달 파일은 `{아침|마감}브리핑_YYYYMMDD.mp4`, `_썸네일.png`, `.srt`, `_업로드문안.txt`(제목·설명·챕터·태그·고정 댓글)다.
3단계 전에는 Slack에 아무것도 공유되지 않으므로 그 전의 거절·전송 실패는 확정 실패(`delivery_failed`)다. 이때 스레드에 실패 사유와
서버 보관 경로(`/state/video/<job>/<attempt>`, 호스트 `${STATE_DIR}/video/...`)를 알린다. 3단계 응답을 잃으면 공유 여부를 알 수
없으므로 `delivery_uncertain`으로 두고 같은 안내를 하되 다시 올리지 않는다. 429는 공유 전이므로 나중에 처음부터 다시 시도한다.
dispatcher가 업로드 중 죽어 outbox가 `uncertain`이 되면 다음 worker tick이 작업도 `delivery_uncertain`으로 바꾸고 알린다.
정확히 한 번 전달을 보장하지 않는다. Analyst 앱에 `files:write` scope가 필요하다(`slack-apps/market_brief.json`).

## 운영자 runbook (서버)

아래는 절차이며 운영 서버에서 실행한 증거가 아니다. 비밀 값은 runtime.env·secret 파일이 참조하며 Git·로그에 복사하지 않는다.

**1. 사전 준비(한 번)**
- 8GB 호스트 한도: [lightsail-8gb.env.example](../deploy/lightsail-8gb.env.example)의 `VIDEO_MEMORY_LIMIT=2048m`, `VIDEO_CPUS=2`,
  `VIDEO_RENDER_WORKERS=2`. 다른 서비스 한도 합계는 그 파일의 6,592MiB 계산을 그대로 따른다.
- 호스트 디렉터리(uid/gid 10001): `${STATE_DIR}/video`, `media-auth`(0700), `video-models`, `video-assets`(검수 라이브러리 복사).
- Slack: Analyst 앱 설정에서 bot scope `files:write`를 추가하고 워크스페이스에 **재설치**한다(소유자만 가능). Analyst 봇이 brief 채널에
  들어 있어야 한다(`not_in_channel` 방지). 새 bot token이 발급되면 slack credentials secret 파일만 갱신한다.
- runtime.env에 [video.env.example](../deploy/video.env.example) 값 추가: 처음에는 `VIDEO_ENABLED=false`,
  `VIDEO_UPLOAD_ENABLED=false`, `VIDEO_PUBLISH_ENABLED=false`, `VIDEO_RUNWAY_WORKSPACE_ID=<기존 웹 workspace ID>`.

**2. Runway 최초 로그인(한 번, 소유자)**

```sh
ssh -L 8766:127.0.0.1:8766 SERVER          # 노트북, 로그인 동안 유지
docker compose -f deploy/compose.yaml -f deploy/video.compose.yaml --profile video --profile claude up -d video-worker
docker compose -f deploy/compose.yaml -f deploy/video.compose.yaml exec video-worker \
  quant-company video-auth runway --listen-host 0.0.0.0
```

출력된 URL을 노트북 브라우저에서 열어 기존 Runway 계정으로 승인한다. 토큰은 `media-auth/runway-*.json`(0600)에만 저장된다.

**다시 로그인(30일마다, 소유자).** Runway 로그인은 한 일로부터 30일 뒤 풀린다. 함께 받은 갱신 토큰으로도 늘어나지 않았다
(10-10·11-10 로그인이 모두 30일 뒤 풀려 다음 날 아침 회차가 음성 단계에서 `runway_unavailable`로 멈춤, 11-10·12-10).
호스트 점검(`deploy/ops_probe.py`)이 토큰 파일이 쓰인 시각 + `expires_in`으로 만료 시각을 계산하고, #ops-alerts가 7일 전,
2일 전(사장님 태그), 풀린 뒤에 알린다. 회차가 `runway_unavailable`로 멈추면 그 알림에도 아래 한 줄이 붙는다.

```sh
ssh -t -i ~/.ssh/quant-company-lightsail-rsa -L 8766:127.0.0.1:8766 ubuntu@15.165.137.122 \
  sudo bash /opt/quant-company/current/deploy/runway-login.sh      # status: 만료 시각만 출력
```

스크립트는 예전 로그인 파일을 `.old-<시각>`으로 옮긴 뒤 새로 로그인하고(실패하면 되돌림), 지난 24시간 안에
`runway_unavailable`로 멈춘 회차를 `video retry`로 다시 시작한다. 토큰은 출력하지 않는다.
브라우저가 `invalid client_id`를 보이면 Runway가 예전 앱 등록을 지운 것이다. `runway-client.json`과 `runway-tokens.json`을
지우지 말고 이름을 바꿔 두면 다음 로그인이 앱을 새로 등록한다(2026-11-10, 10월 10일 등록이 한 달 만에 거절됨).
`runway-login.sh`는 매번 이렇게 한다.
로그인 뒤 `video retry`(멈춘 회차)나 `video reconcile`(`uncertain` 회차)은 그 회차 자신의 미확인 요청만 기다리고, 옆에서 만드는
Shorts의 요청(`shorts-*`)은 기다리지 않는다. Shorts는 본편이 제작 중이거나 전달된 뒤에만 다음 단계로 가므로, 기다리면 둘 다
멈춘다(2026-11-10 아침 회차).

**3. YouTube 자격 증명(나중에 켤 때만)**
소유자 노트북의 `~/.config/quant-company/video/youtube-client.json`·`youtube-tokens.json`에 해당하는 파일은 서버의
`${STATE_DIR}/media-auth/youtube-client.json`, `${STATE_DIR}/media-auth/youtube-tokens.json`(uid 10001, 0600)에 둔다.
내용을 출력·커밋하지 않는다. 또는 client 파일만 두고 `quant-company video-auth youtube --listen-host 0.0.0.0`(포트 8767 터널)으로
서버에서 새로 로그인한다. OAuth 앱이 Testing·미검증이면 업로드는 비공개로 잠기므로 `VIDEO_UPLOAD_ENABLED`는 false로 둔다.

**4. 켜기**

```sh
# runtime.env: VIDEO_ENABLED=true (VIDEO_UPLOAD_ENABLED=false 유지)
docker compose -f deploy/compose.yaml -f deploy/video.compose.yaml --profile video --profile claude up -d \
  api worker dispatch slack-socket news-worker video-worker
```

모든 프로세스가 같은 플래그를 써야 한다(dispatcher가 전달 게이트를 같은 설정으로 검사). 끄기는 `VIDEO_ENABLED=false` 후 같은
명령. 끄면 대기 작업은 시작하지 않고, 전달 대기 중인 파일 메시지는 `stale`로 남으며 파일은 서버에 보관된다.

**5. 첫 실행 확인**
- brief가 발송된 뒤 `docker compose ... exec video-worker quant-company video status`에서 그 회차 작업이
  `queued → reviewing → synthesizing → rendering → delivering → delivered`로 가는지 본다. `skips`에는 대체 공지 회차만 있어야 한다.
- brief 스레드에 4개 파일과 "영상 준비 완료" 안내가 왔는지, 파일을 받아 전체 시청(숫자·발음·자막·썸네일·upload.txt 제목/설명)한다.
- `effects`의 speech credits 합계가 Runway 웹 사용 내역과 같은지(약 13~17) 확인한다.
- 실패 시 스레드 알림의 사유를 보고 처리한 뒤 `quant-company video retry --job-id ... --note '...'`.
  재시도 가능한 경우: 렌더 실패(Runway가 실패로 답한 음성은 그 문장만 다시 요청), `runway_unavailable`/`runway_account`(음성 요청 전),
  `delivery_failed`(새 전달 시도).
  `uncertain`/`delivery_uncertain`은 Runway 생성 이력·Slack 스레드를 직접 확인하고 `video reconcile`로만 정리한다.

**6. 되돌리기**
`VIDEO_ENABLED=false`로 바꾸고 위 up 명령을 다시 실행한다(브리핑에는 영향 없음). 코드 롤백은 이전 `RELEASE_COMMIT` 이미지로
같은 명령을 실행한다. 추가된 테이블·열(`video_deliveries`, `video_skips`, `video_asset_usage`, `video_jobs.delivery_message_id`)은
이전 코드가 무시하므로 지우지 않는다. 남은 파일은 `VIDEO_RETENTION_DAYS` 뒤 정리된다.

## 상태와 복구

```sh
uv run --extra video quant-company video status
# 수동 점검: 한 단계만 실행. 실제 설정에서는 크레딧/쓰기가 발생할 수 있음
uv run --extra video quant-company video tick
uv run --extra video quant-company video-worker
```

운영 API `GET /v1/videos`는 operator 인증을 요구한다. 상태와 공개용 영상 ID만 보여 주며
토큰·signed media URL·resumable session은 출력하지 않는다. video-worker의 루프는 실행·대기를,
PostgreSQL은 버전·예산 예약·task ID·승인·효과 영수증을 보존한다.

진행 중인 효과에 결과가 없으면 `uncertain`이다. Runway history의 기존 task를 확인하고
YouTube의 기존 session/video ID를 조회해 원래 요청 결과와 대조한다. 확인 전에는 작업/효과 행을
삭제하거나 새 음성·업로드 요청을 보내지 않는다. 알려진 upload session은
[공식 resumable protocol](https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol)에
따라 현재 offset을 조회해 이어 올린다. session이 만료되면 자동 대체 업로드를 만들지 않는다.
공개 요청 응답을 잃으면 실제 visibility를 확인하기 전까지 공개 완료라고 보고하지 않는다.
검토 메시지 전송이 불확실하면 기존 Slack client message ID/수신 결과를 대조한다.
복구 전에 DB·영상 파일과 해당 receipt를 보존하고 운영자 reconciliation 기록을 남긴다.

원래 요청의 확인된 receipt를 운영자가 비공개 JSON 파일에 작성하고 아래처럼 대사한다.
이 명령은 외부 생성/쓰기를 하지 않으며 원래 `running` 요청에 결과를 연결하고 기록을 남긴다.
`speech-N`은 원래 `taskId`, `upload-session`은 원래 `session`, `captions`는 `caption_id`,
`thumbnail`은 `video_id`와 `thumbnail_set=true`, `publish`는 기존 `video_id`와 확인한 `privacy=public`을
요구한다. 모델 receipt는 해당 `request_id`, typed `output`을 포함한다. 로컬 단말에 비밀 receipt를 출력하지 않는다.

```sh
quant-company video reconcile --job-id JOB_UUID --effect-key speech-0 \
  --receipt-file /private/verified-receipt.json --note '원래 요청의 task ID와 계정 생성 이력을 대조함'
quant-company video retry --job-id JOB_UUID --note '기존 음성 task와 로컬 렌더 환경을 확인하고 복구함'
```

`retry`는 미확인 요청이 없는 로컬 렌더링 또는 기존 upload session만 재개한다.
크레딧 요청이나 새 업로드를 자동 재전송하는 복구 명령은 없다. Claude 실행기의 `busy`와 `quota`는 실행 전에
반환되는 명시적 거절이므로 모델 호출 예약을 반환하고 같은 요청 ID로 재시도한다(`busy` 최대 60초,
`quota` 최대 15분 뒤). 대기 중에도 마감으로 제작을 끝내지 않는다. 응답 대기 시간이 지나면 같은 요청 ID로 다시 묻는다.
영상 대본·검토 요청의 실행기 프로세스 한도는 2시간, 출력 스트림 한도는 32MiB다(직원 검토는 300초·1MiB). worker는 한 번에 120초까지 기다린다. 서버 렌더링(fallback)을 위해 한 번의 tick은 3시간이다. 작업 lease는 5분이고 단계가 도는 동안 갱신하며, 저장하지 않고 끝난 단계는 잡은 뒤 200분까지 둔다. Fargate 렌더는 tick마다 상태만 묻는다. 직원 검토는 계속 `claude-opus-5`를 쓴다.
실행기의 `claude/jobs/video-<job>-<phase>.json` receipt와 DB 효과 행을 먼저 대사한다.

### 검사와 수정 (소유자 결정 2026-10-12: 검사 결과로 제작을 멈추지 않는다)

Claude 세션에서 편집자가 하듯 서버도 쓰고 → 검사하고 → 고치고 → 다시 검토한 뒤 반드시 완성본을 전달한다.

1. 대본은 시도마다 새 요청 ID(`plan`, `plan-2`…)로 작성한다. 출력 계약 위반(실행기가 규칙·위치만 기록)이나 코드 검사
   지적(`episode_violations`가 모든 지적을 한 번에 수집)은 다음 시도의 수정 지시가 된다. 최대 6회 뒤에는 지적이 가장
   적은 버전으로 계속 제작하고 남은 지적을 전달문에 적는다.
2. Claude 검토(`review`, `review-2`)의 지적은 먼저 제자리 수정(`revise`, 계약 `video_script_fix_v1`)으로 고친다: 지적이 가리킨
   장면과 문안만 바꾸고 나머지 장면은 그대로 둔 뒤 다시 검토한다(11/06: 지적마다 대본 전체를 다시 쓰느라 7~16분이 걸렸다).
   수정본이 코드 검사를 통과하지 못하거나 적용할 수 없으면 예전처럼 마지막 판을 지적과 함께 다시 쓴다. 검토가 끝까지
   통과하지 못해도 음성·렌더링으로 진행하고 지적을 전달문에 적는다.
3. 최종 화면 검수는 최대 2번 본다: 한 번 보고, 화면 글자를 고쳐 한 번 다시 렌더한 뒤 한 번 더 보고 남은 지적과 함께 전달한다
   (11/01~11/06: 11편 모두 3번 보고 2번 다시 렌더했고 한 편도 통과하지 못했다. 한 바퀴에 약 13분). 자주 나온 템플릿 문제
   (행 밖으로 넘친 글자, 혼자 남은 마지막 단어, '·'로 시작하는 줄, 상승처럼 그려진 하락 막대, 'undefined' 행, 숫자를 덮는
   비교 화살표, 티커 숫자 표기 섞임, 사진 출처의 '(category)')는 템플릿이 막는다.
4. 렌더링의 글자 넘침·자막 3줄·썸네일 넘침·음량/무음/검은 화면, 업로드 문안 규칙은 지적으로 기록하고 파일은 만든다.
   파일 손상(디코딩 실패·길이/해상도 불일치)과 템플릿 오류만 실제 실패다.
5. 모델 호출은 비동기다. worker는 최대 120초 기다린 뒤 같은 요청 ID로 다시 묻는다. 실행기는 끝난 결과를 영수증에서
   돌려주거나(`complete`), 아직 실행 중이면 `pending`, 확정 실패면 같은 코드와 규칙을 다시 돌려준다. 같은 요청 ID로
   추론이 두 번 실행되지 않는다. 시도·지적·검토 기록은 `video_jobs.qa`에 남는다.

보류는 `held`, 새 수정본은 이전 버전을
`superseded`로 만든다. 이전 버전의 버튼은 새 버전을 승인하지 못한다. 09:00 이후에는
최신성 재검토를 거친 별도 발간으로 다뤄야 하며 일반 승인 버튼으로 연장하지 않는다.
자동 기술 QA는 수치 의미와 전체 청취를 보증하지 않는다. 소유자의 전체 시청이 최종 조건이다.

## 성과 분석

소유자가 올린 공개 영상(본편과 Shorts)의 성과를 읽고, 월·목 아침 채널 전략 리포트로 다음 영상을 어떻게 만들지
제안한다. 소유자가 채택한 전략(교훈)만 다음 회차 대본 작성에 반영한다
([ADR 0043](adr/0043-video-performance-analytics.md), [ADR 0047](adr/0047-channel-strategy-report.md)).
기본값은 꺼짐이다. 운영에서는 2026-10-15 11:43 KST에 켰고, 첫 카드 3건이 11:51~11:53에 성과 채널에 올라갔다
([실연결 기록](project/evidence/video-analytics-20261014/verification.json)).

```mermaid
flowchart LR
    U[채널 공개 업로드] -->|제목의 회차·같은 제목·Shorts 제목·수동 link| P[video_publications]
    R[Reporting API 노출·CTR 일보고서] --> D[video_reach_daily]
    A[Analytics API 조회·이탈 곡선·유입·검색어] --> S[D+3·D+7·D+28 스냅샷]
    D --> S
    S -->|같은 종류 중앙값에서 튄 영상만| C[Claude 진단 → 성과 채널 카드 · 바꿔볼 것]
    C -->|Slack 수신 뒤| T[스레드: 자세한 진단 · 7일 갱신]
    S --> W[월·목 09:00 채널 전략 리포트 · 전략 버튼]
    B[월요일: 한국 인기 영상 벤치마크] --> W
    W -->|Slack 수신 뒤| WT[스레드: 넘친 내용 · 벤치마크]
    Q[소유자의 스레드 답글] -->|질문마다 워크플로| AN[Claude 답변 · 지시는 전략 제안 버튼]
    W -->|소유자 채택| L[적용 중인 전략]
    AN -->|소유자 채택| L
    L -->|새 작업 policy에 고정| V[다음 본편 대본 지시]
    L -->|범위 shorts만| SV[다음 Shorts 대본 지시]
```

- 수집: video worker 프로세스 안의 별도 루프(`video-analytics` 레인)가 30분마다 돈다.
  YouTube 토큰은 이 컨테이너(media-auth)에만 있다. 외부 쓰기는 Reporting API 작업 생성뿐이며, 보고서 종류마다
  한 번 만들고 영수증(`video_report_jobs`)을 남긴다. 나머지는 모두 읽기다(월요일 벤치마크 읽기 포함).
- 측정 대상: 제목에 `오늘의 증시story`(2026-11-04~11-10 회차는 `그래서, 오늘장`)가 들어간 본편과 그 회차의 Shorts다.
  - Shorts 제목에는 시리즈 이름이 없다. 컷이 만든 제목과 같은 업로드를 그 컷에 연결한다(`matched_by='shorts_title'`,
    `edition_kind='shorts'`). 소유자가 붙인 해시태그(`#Shorts`)는 빼고 비교한다.
  - 업로드보다 먼저 만들어졌고 아직 다른 업로드가 연결되지 않은 컷만 고른다. 아침·마감 컷 제목이 같으면 최근 컷이다.
  - Shorts는 본편 작업의 `job_id`를 함께 쓰고, 장면별 이탈은 Shorts manifest의 장면으로 잰다. 한 작업에 업로드가
    여럿일 수 있다.
  - 채널의 다른 시리즈(`[역사story]` 등)는 업로드 목록에만 남고 측정·카드·리포트에서 빠진다. 시리즈 이름을 지우고
    올린 회차는 `link`로 작업에 연결하면 측정한다. 회차는 지금 형식(`… | 11월 10일 마감 · 오늘의 증시story`), 11월 4~10일의 `· 그래서, 오늘장` 꼬리와
    10월 12일까지 쓰던 형식(`[오늘의 증시story] … | 10월 8일 마감 브리핑`)을 모두 읽는다.
- 노출수·CTR은 Reporting API에만 있다. 작업을 만든 뒤 약 이틀 안에 과거 30일 보고서가 채워지고, 매일 약 2일
  늦게 새 보고서가 나온다. 과거분은 최근 날짜부터 온다(2026-10-14 첫 보고서는 이틀 전인 10월 12일치였다).
  같은 날짜의 더 새 보고서는 그날 값을 교체한다. CTR은 0~1 비율로 온다(2026-10-14 첫 보고서, Studio와 같음).
  공식 문서에 단위가 없어서, 1보다 큰 값이 있는 보고서는 백분율로 읽는다.
- 스냅샷: 업로드의 태평양 시간 날짜부터 3·7·28일 고정 구간을 측정한다. 두 노출 보고서(합계, 유입 경로별)는 따로
  도착한다. 구간의 모든 날짜에 두 보고서가 다 오면 측정하고, 4일 지나도 다 오지 않으면 그때까지 온 값으로 측정한다.
  그날 노출이 없던 영상은 보고서에 행이 없지만, 보고서가 왔으면 그날은 채워진 것으로 본다. 구간이 끝나고 6일이
  지나서 측정한 업로드(처음 켤 때의 과거 영상)는 카드 없이 기준선과 전략 리포트에만 쓴다.
- 3일 카드(튀는 영상만, [ADR 0046](adr/0046-video-analytics-studio-edits-and-thread-answers.md)·ADR 0047):
  d3 스냅샷을 같은 종류(아침·마감·Shorts)의 최근 28일 d3 중앙값과 비교해, 하나라도 해당하면 카드를 올린다.
  - 조회 2배 이상 또는 0.5배 이하
  - CTR 1.5배 이상 또는 2/3배 이하
  - 30초 유지 1.3배 이상 또는 0.77배 이하
  - 같은 종류가 3편 미만이면 카드가 없다. 튀지 않은 영상은 진단(모델 호출)도 7일 갱신도 없고, 전략 리포트에만 들어간다.
  - 최근 28일에 올린 업로드만 확인한다.
  - 카드는 "튄 지표: 조회 2.7배 (같은 아침 최근 28일 3편 중앙값 대비)", 노출, CTR, 조회, 평균 시청, 30초 유지,
    구독 두 줄, "✏️ YouTube에서 바꿔볼 것", 한 줄 진단을 담는다. 수치 옆 기준은 같은 종류 최근 28일 5편 이상의
    중앙값이고, 모자라면 "기준 부족"이다. 진단은 Claude(`video_performance_v1`, 실제 썸네일 첨부,
    `VIDEO_REASONING_EFFORT`)가 한다. Shorts 카드는 Shorts 대본(훅, 이슈)을 본다.
  - 바꿔볼 것: Studio에 그대로 붙여 넣을 제목, 설명 첫 줄, 태그 최대 3개와 근거 한 줄이다. 새 제목은 100자 이내이고
    그 회차의 꼬리표(`| M월 D일 아침|마감 · 오늘의 증시story`, 11/4~11/10 회차는 `· 그래서, 오늘장`)로 끝나야 한다. 다른 회차로 읽히는 제목은 서비스가 버린다.
  - 자세한 진단(비교 구간, 유입 상위, 검색어 상위, 가장 가파른 장면, 강점·약점·가설)은 카드의 Slack 수신이 확인된
    뒤 그 스레드의 첫 답글로 붙는다. 카드를 보낸 tick 다음 tick은 2분 뒤에 돈다.
  - 진단이 실패하면 수치와 유입·검색어만으로 올리고 스레드 답글은 없다. 7일 갱신은 같은 스레드에 수치로 단다.
- 채널 전략 리포트(월·목 09:00 KST, 월요일 주간 리뷰를 대신한다): 영상 하나하나가 아니라 지금까지의 영상을 묶어
  보고, 다음 영상의 제작 방식을 바꿀 전략을 낸다.
  - 대상: 리포트 시작(09:00 KST) 전에 올리고 스냅샷이 있는 모든 업로드(본편과 Shorts)다. 직전 리포트 이후 d3를
    잰 영상이 "이번 기간"이며 프롬프트에서 먼저 나온다.
  - 따라잡기: worker가 멈췄으면 48시간 안에 돈다. 월요일 리포트는 수요일 09:00, 목요일 리포트는 토요일 09:00까지라
    두 리포트가 겹치지 않는다.
  - 서비스가 숫자를 계산해 요청과 함께 고정한다(`request.extra.stats`).
    - 기간 숫자: 본편과 Shorts를 따로, 지난 기간과 함께. 기간이 3일 또는 4일이라 편당 값으로 비교한다(조회·노출·
      30초 유지·평균 시청은 중앙값, CTR은 노출 가중, 구독은 합계, 두 기간의 편수를 같이 적는다).
    - 유입 경로 비중(이번·지난 기간), 검색어 상위 15개(누적), Shorts→본편 짝(누적, 프롬프트에는 최근 30쌍),
      7가지 특성(질문형 제목, 제목 속 숫자, 짧은 썸네일 문구, 마감, 긴 영상, 연출 규칙, 교훈)이 있는 본편과 없는
      본편의 중앙값
    - 첫 줄에 데이터 기준일(태평양 시간)을 적는다. YouTube 보고서는 2~3일 늦다.
    - 제작 작업과 연결 안 된 업로드는 최근 28일 것만 센다.
  - 모델: `video_weekly_v1` 계약(출력 형태 `StrategyReport`), `VIDEO_REVIEW_EFFORT`, 썸네일 최대 12장(+ 월요일
    벤치마크 5장). 한 줄 결론, 효과 비교(비교 편수 n과 확신), 시청자가 좋아한 것, 유입·키워드, Shorts→본편,
    전략 3가지, 실험 1개, 적용 중인 전략 평가(유지·해제 권고·아직 판단 이름), 벤치마크 메모를 낸다.
  - 글 항목은 500자 이내(결론 300, 전략 문장 200)이고 프롬프트가 한도를 알린다. 비교 한쪽이 5편 미만이면 서비스가
    "아직 판단 이름"으로 적는다. 프롬프트는 작은 표본임을 밝히고 상관관계를 인과로 읽지 말라고 한다.
  - 전략마다 채택·거절 버튼, 적용 중인 전략마다 채택 해제 버튼이 붙는다. 채널에 없는 영상을 근거로 든 전략과 이미
    적용 중인 전략은 버린다.
- 다시 묻기와 실패 글: 출력이 계약에 맞지 않으면(`invalid_output`) 같은 요청에 검증 오류(위치와 규칙만, 500자 이내)를
  붙여 한 번 더 묻는다(`-r2`). 모델·effort·썸네일은 첫 요청과 같다. 그래도 실패하면 "분석 실행 실패(코드)", 다음
  리포트 날짜와 이번 기간 숫자를 올린다. 프롬프트가 요청 한도(90,000자)를 넘으면 묻지 않고 `prompt_too_long`으로 같은
  실패 글을 올린다.
- Slack 길이: 루트 글은 2,900자 이내다(분석 글 저장 한도 2,900, Slack 섹션 블록 3,000, 본문 목표 4,000).
  - 다 들어가면 한 글이다. 넘치면 루트에는 결론, 숫자, 들어가는 만큼의 효과 비교·교훈 평가, 실험, 전략 안내 줄을 둔다.
  - 나머지는 루트의 Slack 수신이 확인된 뒤 스레드 답글로 한 번 붙는다(`weekly:<날짜>:detail`, 넘치면 `:detail:2` …).
    루트에 못 들어간 효과 비교·교훈 평가가 먼저, 그다음 시청자·유입·검색어·키워드·Shorts 순이다.
  - 줄 사이에서만 나누고, 어떤 줄도 버리지 않는다.
- 벤치마크(월요일 리포트만, 분야 무관): 첫 요청이 저장되기 전에 읽어 요청과 함께 고정한다. 첫 요청이 저장된 뒤의
  재요청과 `-r2`는 다시 읽지 않는다. 첫 요청을 만들지 못한 틱(모델 일일 한도 소진 등)은 다음 틱에 다시 읽는다(틱당 약 13단위).
  - 읽기: `videos.list chart=mostPopular regionCode=KR maxResults=50`(카테고리 전체·22·27·28) 4회,
    `channels.list`(구독자 수·개설일, 50개씩) 최대 4회, 고른 5편의 `commentThreads.list`(관련도순 5개) 5회.
  - 쿼터: 리포트 1회 최대 13단위(목표 약 20 이하). `search.list`(100단위)는 쓰지 않는다.
  - 기존 YouTube 토큰(`youtube.force-ssl` scope)으로 GET만 한다. API 키나 새 scope는 없다. 썸네일은 토큰 없이
    `i.ytimg.com`에서 받아 분석 썸네일과 같은 곳에 둔다.
  - 점수: 조회수 ÷ 구독자 수, 개설 365일 이내 채널은 2배. 우리 채널, 구독자 수를 숨긴 채널, 조회수가 없는 영상은
    뺀다. 채널마다 1편, 상위 5편이다.
  - 영상마다 제목, 설명 앞 300자, 길이, 게시일, 조회·좋아요·댓글 수, 인기 댓글 5개(각 200자), 썸네일을 준다.
    모델은 왜 잘됐는지와 우리 채널에 옮길 점 1~3개를 쓴다. 남의 사실·숫자를 옮기지 않는다.
  - 루트 다음 스레드 답글(`weekly:<날짜>:benchmark`)로 올린다. "1. 채널 · 「제목」 조회 · 구독 · 링크", "왜:",
    "옮길 점:" 세 줄씩이며, 한 글에 안 들어가면 메모 단위로 다음 답글에 잇는다.
  - 읽기에 실패하면 리포트는 그대로 나가고 "*벤치마크*: 이번에는 후보를 가져오지 못했습니다(이유)." 한 줄을 단다.
- 스레드 질문: 소유자가 전달된 카드나 전략 리포트의 스레드에 답글을 달면 질문 하나가 된다(`video_questions`).
  dispatch가 질문마다 `VideoQuestionWorkflow`를 분석 큐에서 시작하고, Claude(`video_answer_v1`)가 그 보고서의
  입력(수치, 기준선, 진단, 썸네일)과 앞선 문답 최대 5개를 보고 같은 스레드에 답한다. 리포트 스레드에서는 리포트,
  고정된 숫자, 최근 측정 영상 40편을 본다. 카드 스레드에서는 바꿔볼 것도 함께 낸다. 답은 물은 것부터 짧게(약 600자
  이내, 근거는 한 줄) 쓰고, 바꿔볼 것과 교훈은 본문에서 되풀이하지 않고 아래 목록과 버튼으로만 보인다.
  - 영상 제작 중이면 "제작이 끝나면 답할게요"를 한 번 알리고 5분마다 다시 시도한다. 약 7시간 안에 못 하면 다시
    물어 달라고 알린다.
  - "다음부터 ~해" 같은 지시는 전략 제안 하나로 돌아오고, 그 답변에 채택·거절 버튼이 붙는다. 다른 사용자, 스레드
    밖 메시지는 질문이 아니다. 질문 하나가 회사 일일 호출 하나를 쓴다.
- 교훈(Slack에는 '전략'으로 보인다): 리포트 메시지의 버튼(`채택`·`거절`, 적용 중인 전략은 `채택 해제`), 답변 메시지의
  버튼(`채택`·`거절`), 결정 답글의 버튼(`채택 해제`, 그 전략이 아직 적용 중일 때)은 브리핑 소유자만 누를 수 있다.
  이미 적용 중인 전략에 `채택`을 다시 누르면 `채택 해제`가 붙은 답글이 온다(v7 전에 채택한 전략을 되돌리는 길).
  버튼은 그 메시지(Slack 수신 확인된 ts·채널)에 묶여 있고, 결과는 그 스레드에 답한다. 답글은
  `video_lesson_actions.message_id`로 그 결정에 묶인다. 같은 클릭이 재전달되면 처음 결과를 돌려준다. 적용 중인
  전략이 상한이면 채택하지 않는다. 채택한 교훈은 그 뒤 새로 만드는 작업의
  `policy.lessons`에 고정된다. 원문 줄·숫자·표기·제목 규칙이 우선한다고 명시하며, 검토 프롬프트에는 넣지 않는다.
  이미 만든 작업의 요청은 바뀌지 않는다.
  - 범위: 제목·썸네일·오프닝·구성·길이·키워드는 본편 대본(`video_episode_v1`)에만, `shorts`는 Shorts 대본에만 들어간다.
  - Shorts 컷은 본편 작업이 만들어질 때 고정된 `policy.lessons`에서 `shorts` 교훈만 고른다. 해당 교훈이 없으면 두
    프롬프트 모두 이전과 같다.
- 실행 lane: 분석은 영상 대본·검토와 같은 Claude 구독 실행기를 쓰므로 queued~delivering 상태의 영상 작업이 있으면
  요청하지 않는다. 요청은 처음 만들 때 분석 행에 고정되고, 다시 물을 때 같은 내용이 나간다. 회사 일일 호출 한도에
  들어간다. busy·quota는 환불 후 다음 tick에 같은 ID로 다시 요청한다. 요청 ID는 고정이다.
  - `video-analytics-<영상>-d3`: 튀는 영상의 3일 진단
  - `video-analytics-weekly-<월·목 날짜>`: 전략 리포트, 다시 묻기는 `video-analytics-weekly-<월·목 날짜>-r2`
  - `video-analytics-answer-<질문>`: 스레드 질문 답
- 렌더 manifest에 장면 시각(`scenes`)이 추가됐다. 이전 회차와, 이 버전 이전 이미지로 렌더한 Fargate 작업은
  챕터 시각으로 대신한다.

**켜는 순서(소유자 작업 포함)**

1. Google Cloud 프로젝트에서 YouTube Analytics API와 YouTube Reporting API를 사용 설정한다.
2. OAuth 동의 화면을 프로덕션으로 게시한다. Testing 상태에서는 refresh token이 7일마다 만료돼 수집이 끊긴다.
3. 서버에서 `quant-company video-auth youtube --listen-host 0.0.0.0`으로 다시 로그인한다(포트 8767 터널, 해당 채널의
   브랜드 계정 선택). 이제 scope는 upload, force-ssl, yt-analytics.readonly다.
4. Slack에 성과 채널을 만들고 Analyst 봇을 초대한다. runtime.env의 `SLACK_ALLOWED_CHANNELS`에 넣고
   `VIDEO_ANALYTICS_CHANNEL_ID`를 설정한다. Analyst 앱의 interactivity가 꺼져 있으면 켠다. Socket Mode는 그대로 쓰고,
   HTTP 방식이면 `/slack/events/market_brief`로 설정한다. 파일 전달만 쓰는 현재 운영에서는 꺼져 있을 수 있다.
5. claude-runtime을 이 버전으로 갱신한다. 새 출력 계약 두 개는 실행기가 알아야 한다.
6. `docker compose ... exec video-worker quant-company video-analytics sync --dry-run`을 실행한다. 저장, 게시, 모델 호출
   없이 업로드 목록과 회차 해석, Reporting 작업, 최근 3일 구간 수치를 출력하므로 Studio와 대조한다.
7. `VIDEO_ANALYTICS_ENABLED=true`로 api, worker, dispatch, slack-socket, video-worker를 같은 설정으로 다시 띄운다.
   서버 overlay가 `VIDEO_*` 값을 직접 나열한다면(예: `deploy/combined73/*`), 세 값(`VIDEO_ANALYTICS_ENABLED`,
   `VIDEO_ANALYTICS_CHANNEL_ID`, `VIDEO_ANALYTICS_MAX_LESSONS`)을 같은 서비스들에 넣는다.
   상태는 `quant-company video-analytics status`로 보고, 연결 안 된 업로드는
   `quant-company video-analytics link --youtube-id … --job-id …`로 연결한다.

끄기는 `VIDEO_ANALYTICS_ENABLED=false`다. 대기 중인 성과 채널 글은 `stale`이 되고, 활성 교훈은 새 작업에 고정되지
않는다. 테이블(`video_publications` … `video_lesson_actions`)은 이전 코드가 무시한다.

## 로컬 데모와 검증

```sh
uv sync --extra video
uv run --extra video playwright install chromium
# FFmpeg/ffprobe 설치 후 macOS 기본 음성으로 로컬 디자인 샘플 생성
uv run --extra video python demos/daily_video.py
# Linux에서는 샘플 대본을 읽은 로컬 파일 세 개를 --audio로 제공
uv run --extra video pytest tests/test_video*.py
uv run ruff check .
```

데모는 합성 문안과 macOS 음성/제공 음원을 사용한다. Runway 과금과 YouTube 업로드를 하지 않는다.
Chromium/FFmpeg 실제 렌더링, 실제 오디오 시간과 로컬 ASR를 확인한다. 자동 테스트의 cloud/Slack/model은
명시적 fixture이며 PostgreSQL·Chromium·FFmpeg 확인과 구분한다.
[구현 검증 기록](project/DAILY-VIDEO-VALIDATION.md)에 최종 검사와 남은 운영 연결을 기록한다.
