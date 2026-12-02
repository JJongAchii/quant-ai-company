"""Records of the daily Shorts (video/shorts.py): one cut per delivered episode, in the episode's Slack thread.

The episode always goes first: a cut takes a step only when no episode step is due, and is given up once the next
episode has started (design §7). Its script is written and reviewed beside its own episode once that episode's script
is final (owner, 2026-11-05), off the episode's model slot (runner), against the episode as it was then (qa.episode);
the episode is checked again before the voice. A closing cut is voiced and rendered once its episode is delivered. A
morning cut (FIRST, owner 2026-11-06) is voiced, rendered, inspected and delivered beside its episode once the
episode's pictures are final, so it can be up before the market opens; it meets the episode's latest edits again
before its render and before its delivery. Its paid steps use the episode's effect receipts (video_effects, job_id =
episode)."""

from datetime import UTC, datetime, time, timedelta

from psycopg.types.json import Jsonb

from ..company import PolicyError, stable
from . import store as video_store
from .shorts import CHECKS
from .store import ACTIVE as EPISODE_ACTIVE
from .store import EDITION_NAMES, KST, LOCK, VideoStore, codex_delivery_note

ACTIVE = ('writing', 'reviewing', 'synthesizing', 'rendering', 'inspecting')
# The steps a cut takes beside its episode, and the episode's states once its script passed review (it never goes
# back to writing then; its later edits change screen text and pictures, which the delivery check covers).
EARLY = ('writing', 'reviewing')
SCRIPTED = ('synthesizing', 'rendering', 'inspecting', 'delivering')
# Owner, 2026-11-06: the morning cut goes out before its episode, so it can be up before the market opens. Once the
# episode's pictures are final (it is rendering or later) the cut is voiced, rendered, inspected and delivered beside it;
# the closing cut still waits for its episode.
FIRST = ('am',)
PICTURED = ('rendering', 'inspecting', 'delivering')
# A step that ends without saving keeps the cut this long after its claim (video.store.LEASE, runner.holding).
HOLD = timedelta(minutes=60)
# The next episode is usually in production then (briefs at about 07:20 and 16:10-17:25, then about 1.5 hours of
# script, speech and render): only the episode's own cut takes steps beside it (_beside), off the episode's slot. A window
# (its edition kind is the third value) ends early once that day's episode of its kind is delivered (claim).
QUIET = ((time(6, 30), time(9, 30), 'am'), (time(15, 30), time(19, 0), 'close'))


def quiet(at, delivered=None):
    """delivered: the source of the newest episode when it is delivered."""
    local = at.astimezone(KST)
    for start, end, kind in QUIET:
        if start <= local.time() < end:
            return not (delivered and str(delivered.get('day')) == local.date().isoformat()
                        and delivered.get('edition_kind') == kind)
    return False
# Owner file names in the thread: the episode's stem with a Shorts suffix.
FILES = (('shorts.mp4', '_쇼츠.mp4', '쇼츠 영상'), ('shorts.srt', '_쇼츠.srt', '쇼츠 자막'),
         ('shorts-upload.txt', '_쇼츠_업로드문안.txt', '쇼츠 업로드 문안'))


def names(job):
    day = str(job['source']['day']).replace('-', '')
    stem = ('마감브리핑_' if job['source'].get('edition_kind') == 'close' else '아침브리핑_') + day
    return [(source, stem + suffix, title) for source, suffix, title in FILES]


def delivery_text(job, artifacts, script_findings=(), review_findings=(), inspection_findings=(), early=False, *, model_note=""):
    """What is left when the cut goes out anyway (owner, 10/20 PM: never skipped on its checks): the checks after its
    last version, the reviewer's concerns after the last review, the final editor's after the last look at the frames,
    and the renderer's own findings. early: a morning cut ready before its episode (FIRST)."""
    findings = ([f'대본: {f}' for f in script_findings] + [f'검토: {f}' for f in review_findings]
                + [f'화면: {f}' for f in inspection_findings] + [f'화면·음성: {f}' for f in artifacts.get('findings') or []])
    check = '자동 검사 통과' if not findings else f'자동 검사 지적 {len(findings)}건(아래, 제작은 계속함)'
    notes = ''.join(f'• {f[:180]}\n' for f in findings[:8]) + (f'• 외 {len(findings) - 8}건\n' if len(findings) > 8 else '')
    issues = sum(1 for x in artifacts.get('scenes', []) if x.get('type') == 'issue')
    return (f"쇼츠 준비 완료 · {EDITION_NAMES.get(job['source'].get('edition_kind'), '브리핑')}\n{artifacts.get('title', '')}\n"
            f"길이 {round(artifacts.get('duration', 0))}초 · 이슈 {issues}개 · 세로 1080×1920 · {check}\n" + notes +
            model_note + "첨부: 쇼츠 영상(MP4) · 자막(SRT) · 업로드 문안\n"
            + ("본편보다 먼저 준비됐습니다. 본편은 화면 검수를 마치는 대로 따로 옵니다. 본편을 올린 뒤 YouTube Studio에서 "
               "'관련 동영상'을 오늘 본편으로 지정해 주세요." if early else
               "업로드 후 YouTube Studio에서 '관련 동영상'을 오늘 본편으로 지정해 주세요."))


class ShortsStore:
    def __init__(self, company):
        self.company, self.settings, self.db = company, company.settings, company.db
        self.video = VideoStore(company)

    def enabled(self):
        return self.settings.video_shorts_enabled and self.video.enabled()

    def claim(self):
        """The next due step of a cut, starting the cut of the latest delivered episode when there is none, or of the
        episode in production once its script is final (_beside)."""
        if not self.enabled():
            return None
        with self.db.transaction() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            given_up = conn.execute("""UPDATE video_shorts s SET state='skipped',error='superseded',lease_until=NULL,
                updated_at=now() FROM video_jobs j WHERE j.id=s.job_id AND s.state=ANY(%s)
                AND EXISTS (SELECT 1 FROM video_jobs n WHERE n.created_at>j.created_at) RETURNING s.job_id""",
                                    (list(ACTIVE),)).fetchall()
            latest = conn.execute("""SELECT id,state,source,policy->>'edition' AS edition,
                created_at>now()-interval '24 hours' AS recent FROM video_jobs ORDER BY created_at DESC LIMIT 1""").fetchone()
            delivered = latest['source'] if latest and latest['state'] == 'delivered' else None
            if conn.execute("SELECT 1 FROM newsletter_issues WHERE state='writing' AND fallback_at>now() LIMIT 1").fetchone():
                # Any mail that still waits for the model goes first (newsletter/store.py, at most until its fallback_at).
                row = None
            elif quiet(video_store.utcnow(), delivered) or conn.execute("""SELECT 1 FROM video_jobs WHERE state=ANY(%s)
                    AND created_at>now()-interval '24 hours' LIMIT 1""", (list(EPISODE_ACTIVE),)).fetchone():
                # An episode in production goes first; one stuck for a day (a lost brief post) does not stop the cuts.
                row = self._beside(conn, latest)
            else:
                # A cut given up on older checks gets one more look at what it already wrote (Runner.shorts_step).
                conn.execute("""UPDATE video_shorts s SET state='writing',error=NULL,qa=s.qa||'{"recheck": true}'
                    FROM video_jobs j WHERE j.id=s.job_id AND s.state='skipped' AND s.error='check_failed'
                    AND COALESCE((s.qa->>'checks')::int,1)<%s AND j.state='delivered'
                    AND j.updated_at>now()-interval '12 hours'
                    AND NOT EXISTS (SELECT 1 FROM video_jobs n WHERE n.created_at>j.created_at)""", (CHECKS,))
                # Only the newest episode, delivered in the last 12 hours: nothing older is cut after a release.
                conn.execute("""INSERT INTO video_shorts(job_id) SELECT j.id FROM video_jobs j
                    WHERE j.state='delivered' AND j.updated_at>now()-interval '12 hours'
                    AND j.policy->>'template'='motion-v2' AND j.policy->>'delivery'='slack'
                    AND NOT EXISTS (SELECT 1 FROM video_jobs n WHERE n.created_at>j.created_at)
                    ON CONFLICT DO NOTHING""")
                # A cut begun beside its episode is voiced only once that episode is delivered.
                row = conn.execute("""SELECT s.* FROM video_shorts s JOIN video_jobs j ON j.id=s.job_id
                    WHERE s.state=ANY(%s) AND (j.state='delivered' OR (s.state=ANY(%s) AND j.state=ANY(%s)))
                    AND (s.lease_until IS NULL OR s.lease_until<now()) ORDER BY s.created_at LIMIT 1
                    FOR UPDATE OF s SKIP LOCKED""", (list(ACTIVE), list(EARLY), list(SCRIPTED))).fetchone()
            if row:
                row['lease_until'] = conn.execute("""UPDATE video_shorts SET lease_until=now()+%s WHERE job_id=%s
                    RETURNING lease_until""", (video_store.LEASE, row['job_id'])).fetchone()['lease_until']
        for gone in given_up:
            self.note(gone['job_id'], '쇼츠는 다음 회차 제작이 시작돼 만들지 않았습니다.')
        return row

    @staticmethod
    def _beside(conn, latest):
        """The writing or review of the newest episode's own cut while that episode is in production past its script,
        begun against the episode as it is then (qa.episode: its plan and its review's open findings); a morning cut
        (FIRST) takes every later step too once the episode's pictures are final."""
        if not latest or latest['state'] not in SCRIPTED or not latest['recent']:
            return None
        conn.execute("""INSERT INTO video_shorts(job_id,qa) SELECT j.id,jsonb_build_object('episode',jsonb_build_object(
            'plan',j.plan,'concerns',COALESCE(j.qa->'review_findings','[]'::jsonb))) FROM video_jobs j
            WHERE j.id=%s AND j.policy->>'template'='motion-v2' AND j.policy->>'delivery'='slack'
            ON CONFLICT DO NOTHING""", (latest['id'],))
        states = ACTIVE if latest.get('edition') in FIRST and latest['state'] in PICTURED else EARLY
        return conn.execute("""SELECT * FROM video_shorts WHERE job_id=%s AND state=ANY(%s)
            AND (lease_until IS NULL OR lease_until<now()) FOR UPDATE SKIP LOCKED""",
                            (latest['id'], list(states))).fetchone()

    def superseded(self, job_id):
        with self.db.transaction() as conn:
            return bool(conn.execute("""SELECT 1 FROM video_jobs j JOIN video_jobs n ON n.created_at>j.created_at
                WHERE j.id=%s LIMIT 1""", (job_id,)).fetchone())

    def get(self, job_id):
        with self.db.transaction() as conn:
            return conn.execute('SELECT * FROM video_shorts WHERE job_id=%s', (job_id,)).fetchone()

    def save(self, row, state, **values):
        if not values.keys() <= {'plan', 'qa', 'artifacts', 'error'}:
            raise ValueError('Unknown Shorts update')
        # A step clears the reason of the last wait (10/30 AM: 'model_pending' stayed through the later render).
        assignments, parameters = ['state=%s', 'lease_until=NULL', 'updated_at=now()'], [state]
        if 'error' not in values:
            assignments.append('error=NULL')
        for key, value in values.items():
            assignments.append(key + '=%s')
            parameters.append(value if key == 'error' else Jsonb(value))
        with self.db.transaction() as conn:
            if not conn.execute('UPDATE video_shorts SET ' + ','.join(assignments) + ' WHERE job_id=%s AND state=%s',
                                (*parameters, row['job_id'], row['state'])).rowcount:
                raise PolicyError('Shorts changed while processing')

    def renew(self, row, held, until):
        """Moves a claim's lease from held to until; False once a save or a wait of its step replaced it."""
        with self.db.transaction() as conn:
            return conn.execute('UPDATE video_shorts SET lease_until=%s WHERE job_id=%s AND lease_until=%s',
                                (until, row['job_id'], held)).rowcount == 1

    def wait(self, row, seconds, reason):
        with self.db.transaction() as conn:
            conn.execute('UPDATE video_shorts SET error=%s,lease_until=%s,updated_at=now() WHERE job_id=%s AND state=%s',
                         (reason, datetime.now(UTC) + timedelta(seconds=seconds), row['job_id'], row['state']))

    def skip(self, row, reason, text, qa=None):
        """Given up for this episode, with one line in its thread; the episode itself is never affected."""
        self.save(row, 'skipped', error=reason, **({'qa': qa} if qa is not None else {}))
        self.note(row['job_id'], text)

    def note(self, job_id, text, notify_owner=False):
        with self.db.transaction() as conn:
            job = conn.execute('SELECT * FROM video_jobs WHERE id=%s', (job_id,)).fetchone()
            project = self.company._project(conn, job['source']['project_id'])
            message_id = stable(f'video-shorts-note:{job_id}:{text}')
            # The same line is said once: a cut given up again on a recheck must not fail on its own earlier note.
            if conn.execute('SELECT 1 FROM messages WHERE id=%s', (message_id,)).fetchone():
                return
            if project['thread_ts'] and project['status'] == 'active':
                self.company._message(conn, project, None, 'market_brief', 'video_status', text,
                                      message_id=message_id, notify_owner=notify_owner)

    # ---- Delivery (Slack dispatcher, video/slack_files.py) -------------------------------------------------------

    def deliver(self, row, job, artifacts):
        with self.db.transaction() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            current = conn.execute('SELECT * FROM video_shorts WHERE job_id=%s FOR UPDATE', (row['job_id'],)).fetchone()
            if current['state'] != 'inspecting':
                raise PolicyError('Shorts changed while processing')
            project = self.company._project(conn, job['source']['project_id'])
            if not project['thread_ts'] or project['status'] != 'active':
                raise PolicyError('Brief thread receipt missing')
            mid = stable(f"video-shorts:{job['id']}")
            # Ready files wait for the owner's upload: the message mentions the owner (2026-10-19 tag rule).
            qa = current['qa'] or {}
            episode = conn.execute('SELECT state FROM video_jobs WHERE id=%s', (job['id'],)).fetchone()
            text = delivery_text(job, artifacts, qa.get('shipped_with_findings', []), qa.get('review_findings', []),
                                 qa.get('inspection_findings', []),
                                 early=episode['state'] not in ('delivering', 'delivered'),
                                 model_note=codex_delivery_note(conn, job["id"], shorts=True))
            self.company._message(conn, project, None, 'market_brief', 'video_shorts', text, message_id=mid, notify_owner=True)
            conn.execute("""UPDATE video_shorts SET state='delivering',artifacts=%s,delivery_message_id=%s,error=NULL,
                lease_until=NULL,updated_at=now() WHERE job_id=%s""", (Jsonb(artifacts), mid, row['job_id']))
            return str(mid)

    def delivery_gate(self, conn, row):
        current = conn.execute('SELECT s.state AS shorts_state,j.* FROM video_shorts s JOIN video_jobs j ON j.id=s.job_id '
                               'WHERE s.delivery_message_id=%s', (row['id'],)).fetchone()
        if current and current['shorts_state'] == 'delivering' and row['thread_ts'] and self.video.allowed(current):
            return True
        conn.execute("UPDATE outbox SET status='stale',error='video_shorts_changed' WHERE id=%s", (row['id'],))
        return False

    def delivery_job(self, message_id):
        """What the dispatcher uploads: the episode's source with the cut's artifacts."""
        with self.db.transaction() as conn:
            row = conn.execute('SELECT s.artifacts AS shorts,j.* FROM video_shorts s JOIN video_jobs j ON j.id=s.job_id '
                               'WHERE s.delivery_message_id=%s', (message_id,)).fetchone()
        return {**row, 'artifacts': row['shorts']} if row else None

    def delivery_receipt(self, message_id, receipt):
        with self.db.transaction() as conn:
            conn.execute('UPDATE video_shorts SET qa=qa||%s,updated_at=now() WHERE delivery_message_id=%s',
                         (Jsonb({'delivery': receipt}), message_id))

    def delivery_result(self, message_id, state, receipt, error=None):
        """delivered | failed (nothing shared) | uncertain (completion outcome unknown, never replayed)."""
        final = {'delivered': 'delivered', 'failed': 'delivery_failed', 'uncertain': 'delivery_uncertain'}[state]
        with self.db.transaction() as conn:
            row = conn.execute("""UPDATE video_shorts SET state=%s,error=%s,qa=qa||%s,updated_at=now()
                WHERE delivery_message_id=%s AND state='delivering' RETURNING job_id,artifacts""",
                               (final, error, Jsonb({'delivery': receipt}), message_id)).fetchone()
        if row and state != 'delivered':
            # The owner fetches the files by hand: a failed delivery needs the owner (2026-10-19 tag rule).
            self.note(row['job_id'], '쇼츠 파일 전달 ' + ('실패: 파일이 공유되지 않았습니다.' if state == 'failed' else
                                                     '결과 확인 필요: 공유됐는지 알 수 없어 같은 파일을 자동으로 다시 올리지 않습니다.')
                      + f" 사유: {error}\n서버 보관 경로: {row['artifacts']['directory']}", notify_owner=True)

    def sync_deliveries(self):
        with self.db.transaction() as conn:
            rows = conn.execute("""SELECT s.delivery_message_id AS id,s.qa->'delivery' AS receipt,o.status,o.error FROM video_shorts s
                JOIN outbox o ON o.id=s.delivery_message_id WHERE s.state='delivering'
                AND o.status IN ('uncertain','blocked','stale')""").fetchall()
        for row in rows:
            # The stored file IDs stay with the result: they are what the owner checks by hand.
            self.delivery_result(row['id'], 'uncertain' if row['status'] == 'uncertain' else 'failed', row['receipt'] or {},
                                 row['error'] or 'outbox_' + row['status'])
        return len(rows)
