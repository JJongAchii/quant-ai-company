# 0056. 테크 피드는 Insight Invest에서 읽는다

- 상태: 승인 (소유자, 2026-12-29)
- 관련: [0032](0032-zero-model-tech-feed.md) AI를 쓰지 않는 기술 구독, Insight Invest ADR-0044와 설계
  `docs/superpowers/specs/2026-12-29-tech-feed-tab-design.md`

## 배경

- 소유자는 Slack `#tech-feeds`로 받던 글을 Insight Invest 뉴스 화면의 별도 탭에서 받기로 했다.
- 소스 두 곳은 주소가 바뀐 뒤로 끊겨 있었다. GeekNews는 10월 29일, GitHub Engineering은 12월 2일부터다. 수집기는 다른
  호스트로 넘기는 응답을 거부하고 그 소스의 실패로만 적는다. Slack에는 글이 줄어든 것 말고 드러나는 표시가 없었다.
- Google DeepMind는 압축하지 말라는 요청에도 gzip으로 답할 때가 있다. 수집기는 그 응답을 버렸다.

## 결정

- **수집은 이 회사가 계속한다.** `news-worker`의 `insight-tech-publication` 루프가 5분마다 모인 글을
  `app/market_desk/tech.json`으로 쓴다. 보드와 같은 인증서·버킷·S3 연결을 쓰고 파일은 따로 둔다. 한쪽 쓰기가 실패해도 다른
  쪽은 계속 나간다. 모델 호출이 없고 새 설정도 없다. `TECH_FEED_ENABLED`와 `INSIGHT_MARKET_BUCKET`이 함께 있으면 돈다.
- **최근 7일 동안 받은 글을 담는다.** 받을 때 이미 발행 72시간이 지난 글과 날짜 없는 글은 뺀다. Slack 발송과 같은 기준이다.
  Slack으로 보냈는지는 따지지 않는다. 그래서 새로 연결한 소스의 최근 글과 Slack을 끈 뒤의 글도 실린다.
- **순서는 받은 시각이다.** 최근 60일에 GeekNews를 뺀 소스의 글 487건 중 164건이 발행 시각보다 3시간 넘게 늦게 피드에
  나타났다. 발행 시각으로 세우면 새로 온 글이 목록 아래쪽에 끼어든다.
- **소스마다 마지막 성공 시각을 함께 싣는다.** 다른 소스는 받아지는데 어떤 소스만 24시간 넘게 멈추면 Insight가 그 이름을 보인다.
- **끊긴 소스를 고친다.** GeekNews와 GitHub는 새 주소를 등록한다. GitHub는 분야별 피드가 전체 블로그로 넘어가므로 `Engineering`
  분류만 받는다. gzip 응답은 풀어서 읽고, 푼 크기에도 피드 크기 상한을 적용한다. 다른 호스트로 넘어가지 않는 규칙은 그대로다.
- **Slack 발송은 탭을 확인한 뒤 끈다.** 릴리스 운영자가 `runtime.env`에 `TECH_FEED_PUBLISH_ENABLED=false`를 둔다. 수집은
  계속된다. `true`로 되돌리면 그때부터 받는 글을 다시 Slack으로 보낸다.

## 결과

- 주소가 바뀐 두 소스는 새 기준점을 만든다. 처음 받는 글은 Insight에는 실리고 Slack에는 가지 않는다.
- 소스 목록이 바뀌면 발송 정책 지문도 바뀐다. 릴리스 순간 Slack 발송을 기다리던 글은 `stale`이 되고, Insight에는 그대로 실린다.
- gzip을 읽는 것은 같은 수집 함수를 쓰는 뉴스·브리핑·트렌드 피드에도 적용된다.
- Insight의 게시 역할이 `tech.json` 쓰기를 허용하기 전에는 이 루프만 거절되고 5분 뒤 다시 시도한다.
