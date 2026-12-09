"""Channel copies (owner, 2026-12-09; video/channels.py): each delivered episode and Shorts rendered once more for
another channel (settings.video_copy_channel: 그래서, 오늘장) with only the channel's marks changed, and handed to the
owner in the brief's thread like the 뭐든story files, for an upload there by hand.

A copy writes, reviews and voices nothing new: the same plan, takes and pictures as the delivered 뭐든story files, the
channel's greeting line recorded once and kept for every later copy, the delivered thumbnail with the channel's bar.
So it takes a step whenever no episode step is due, before the Shorts, and renders on Fargate. Nothing about a copy
holds or changes the 뭐든story episode or Shorts: a copy that cannot be made is given up with one line in the thread."""

from datetime import UTC, datetime, timedelta

from psycopg.types.json import Jsonb

from ..company import PolicyError, stable
from . import shorts_store, slack_files
from . import store as video_store
from .channels import CHANNELS
from .store import EDITION_NAMES, LOCK, VideoStore

KINDS = ('episode', 'shorts')
# Copies start only for the newest episode and its Shorts, delivered in the last hours: nothing older after a release.
RECENT = timedelta(hours=6)
# A copy still not rendered this long after it started is given up (its render attempts are bounded too).
EXPIRY = timedelta(hours=4)
# A step that ends without saving keeps the copy this long after its claim (video.store.LEASE, runner.holding).
HOLD = timedelta(minutes=30)
WHAT = {'episode': '영상', 'shorts': '쇼츠'}
# The same word with its particle: object, topic, 'and'.
OBJECT, TOPIC, WITH = {'episode': '영상을', 'shorts': '쇼츠를'}, {'episode': '영상은', 'shorts': '쇼츠는'}, {'episode': '영상과', 'shorts': '쇼츠와'}


def names(job, kind, channel):
    """Owner file names in the thread: the 뭐든story files' names with the channel's tag before the suffix."""
    listed = slack_files.names(job) if kind == 'episode' else shorts_store.names(job)
    stem = ('마감브리핑_' if job['source'].get('edition_kind') == 'close' else '아침브리핑_') + str(job['source']['day']).replace('-', '')
    tag = CHANNELS[channel]['file_tag']
    return [(source, stem + tag + filename[len(stem):], f"{CHANNELS[channel]['name']} {title}")
            for source, filename, title in listed]


def delivery_text(job, row, artifacts):
    marks, kind = CHANNELS[row['channel']], row['kind']
    qa = row.get('qa') or {}
    findings = ([f'렌더: {f}' for f in qa.get('render_findings', [])]
                + [f'화면·음성: {f}' for f in artifacts.get('findings') or []])
    check = '자동 검사 통과' if not findings else f'자동 검사 지적 {len(findings)}건(아래, 제작은 계속함)'
    notes = ''.join(f'• {f[:180]}\n' for f in findings[:8]) + (f'• 외 {len(findings) - 8}건\n' if len(findings) > 8 else '')
    minutes, seconds = divmod(round(artifacts.get('duration', 0)), 60)
    length = f'{minutes}분 {seconds:02}초' if kind == 'episode' else f"{round(artifacts.get('duration', 0))}초"
    generated = artifacts.get('generated_images') or []
    images = (f"생성 그림 {len(generated)}장 포함(화면 표기 없음) · 업로드 때 YouTube의 "
              "'변경되었거나 합성된 콘텐츠' 항목을 '예'로 선택해 주세요\n") if generated else ''
    brand = ''
    if kind == 'episode':
        brand = (f"시작·마무리 장면 없이 만들었습니다({qa['brand_skipped'][:80]})\n" if qa.get('brand_skipped')
                 else "시작·마무리 장면 없이 만들었습니다(뭐든story 영상도 없이 나감)\n" if not artifacts.get('brand')
                 else f"{marks['name']} 시작 인사 음성을 이번에 처음 만들었습니다. 들어 보시고 다시 만들어야 하면 말씀해 주세요\n"
                 if 'sting' in qa.get('brand_new', []) else '')
    files = ('영상(MP4) · 썸네일(PNG) · 자막(SRT) · 업로드 문안(upload.txt)' if kind == 'episode'
             else '쇼츠 영상(MP4) · 자막(SRT) · 업로드 문안')
    after = (f"{marks['name']} 채널에 직접 업로드해 주세요." if kind == 'episode' else
             f"{marks['name']} 채널에 올린 뒤 YouTube Studio에서 '관련 동영상'을 {marks['name']}에 올린 오늘 본편으로 지정해 주세요.")
    return (f"{marks['name']}용 {WHAT[kind]} 준비 완료 · {EDITION_NAMES.get(job['source'].get('edition_kind'), '브리핑')}\n"
            f"{artifacts.get('title', '')}\n길이 {length} · 뭐든story {WITH[kind]} 같은 대본·음성, 채널 표시만 바꿈 · {check}\n"
            + notes + images + brand + f"첨부: {files}\n{after}")


class CopyStore:
    def __init__(self, company):
        self.company, self.settings, self.db = company, company.settings, company.db
        self.video = VideoStore(company)

    def enabled(self):
        return bool(self.settings.video_copy_channel) and self.video.enabled()

    def claim(self):
        """The next due copy, starting the copies of the newest delivered episode and its delivered Shorts."""
        if not self.enabled():
            return None
        channel = self.settings.video_copy_channel
        with self.db.transaction() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            expired = conn.execute("""UPDATE video_copies SET state='skipped',error='expired',lease_until=NULL,
                updated_at=now() WHERE state='rendering' AND created_at<now()-%s RETURNING id,job_id,kind,channel""",
                                   (EXPIRY,)).fetchall()
            conn.execute("""INSERT INTO video_copies(job_id,kind,channel) SELECT j.id,'episode',%s FROM video_jobs j
                WHERE j.state='delivered' AND j.updated_at>now()-%s AND j.policy->>'template'='motion-v2'
                AND j.policy->>'delivery'='slack' AND NOT EXISTS (SELECT 1 FROM video_jobs n WHERE n.created_at>j.created_at)
                ON CONFLICT DO NOTHING""", (channel, RECENT))
            conn.execute("""INSERT INTO video_copies(job_id,kind,channel) SELECT s.job_id,'shorts',%s FROM video_shorts s
                JOIN video_jobs j ON j.id=s.job_id WHERE s.state='delivered' AND s.updated_at>now()-%s
                AND NOT EXISTS (SELECT 1 FROM video_jobs n WHERE n.created_at>j.created_at)
                ON CONFLICT DO NOTHING""", (channel, RECENT))
            row = conn.execute("""SELECT * FROM video_copies WHERE state='rendering'
                AND (lease_until IS NULL OR lease_until<now()) ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED""").fetchone()
            if row:
                row['lease_until'] = conn.execute("""UPDATE video_copies SET lease_until=now()+%s WHERE id=%s
                    RETURNING lease_until""", (video_store.LEASE, row['id'])).fetchone()['lease_until']
        for gone in expired:
            self.note(gone, f"{CHANNELS[gone['channel']]['name']}용 {OBJECT[gone['kind']]} 시간 안에 만들지 못해 그만뒀습니다. "
                            f"뭐든story {TOPIC[gone['kind']]} 영향이 없습니다.")
        return row

    def get(self, identity):
        with self.db.transaction() as conn:
            return conn.execute('SELECT * FROM video_copies WHERE id=%s', (identity,)).fetchone()

    def save(self, row, state, **values):
        if not values.keys() <= {'qa', 'artifacts', 'error'}:
            raise ValueError('Unknown copy update')
        assignments, parameters = ['state=%s', 'lease_until=NULL', 'updated_at=now()'], [state]
        if 'error' not in values:
            assignments.append('error=NULL')
        for key, value in values.items():
            assignments.append(key + '=%s')
            parameters.append(value if key == 'error' else Jsonb(value))
        with self.db.transaction() as conn:
            if not conn.execute('UPDATE video_copies SET ' + ','.join(assignments) + ' WHERE id=%s AND state=%s',
                                (*parameters, row['id'], row['state'])).rowcount:
                raise PolicyError('Copy changed while processing')

    def renew(self, row, held, until):
        """Moves a claim's lease from held to until; False once a save or a wait of its step replaced it."""
        with self.db.transaction() as conn:
            return conn.execute('UPDATE video_copies SET lease_until=%s WHERE id=%s AND lease_until=%s',
                                (until, row['id'], held)).rowcount == 1

    def update_qa(self, row, qa):
        with self.db.transaction() as conn:
            conn.execute('UPDATE video_copies SET qa=%s,updated_at=now() WHERE id=%s AND state=%s',
                         (Jsonb(qa), row['id'], row['state']))

    def wait(self, row, seconds, reason, qa=None):
        with self.db.transaction() as conn:
            conn.execute('UPDATE video_copies SET error=%s,lease_until=%s,qa=COALESCE(%s,qa),updated_at=now() '
                         'WHERE id=%s AND state=%s', (reason, datetime.now(UTC) + timedelta(seconds=seconds),
                                                      None if qa is None else Jsonb(qa), row['id'], row['state']))

    def skip(self, row, reason, text):
        """Given up for this episode, with one line in its thread; the 뭐든story files are never affected."""
        self.save(row, 'skipped', error=reason[:200])
        self.note(row, text)

    def note(self, row, text, notify_owner=False):
        with self.db.transaction() as conn:
            job = conn.execute('SELECT * FROM video_jobs WHERE id=%s', (row['job_id'],)).fetchone()
            project = self.company._project(conn, job['source']['project_id'])
            message_id = stable(f"video-copy-note:{row['id']}:{text}")
            if conn.execute('SELECT 1 FROM messages WHERE id=%s', (message_id,)).fetchone():
                return
            if project['thread_ts'] and project['status'] == 'active':
                self.company._message(conn, project, None, 'market_brief', 'video_status', text,
                                      message_id=message_id, notify_owner=notify_owner)

    # ---- Delivery (Slack dispatcher, video/slack_files.py) -------------------------------------------------------

    def deliver(self, row, job, artifacts, qa):
        with self.db.transaction() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            current = conn.execute('SELECT * FROM video_copies WHERE id=%s FOR UPDATE', (row['id'],)).fetchone()
            if current['state'] != 'rendering':
                raise PolicyError('Copy changed while processing')
            project = self.company._project(conn, job['source']['project_id'])
            if not project['thread_ts'] or project['status'] != 'active':
                raise PolicyError('Brief thread receipt missing')
            mid = stable(f"video-copy:{row['id']}")
            # Ready files wait for the owner's upload: the message mentions the owner (2026-10-19 tag rule).
            self.company._message(conn, project, None, 'market_brief', 'video_copy',
                                  delivery_text(job, {**current, 'qa': qa}, artifacts), message_id=mid, notify_owner=True)
            conn.execute("""UPDATE video_copies SET state='delivering',artifacts=%s,qa=%s,delivery_message_id=%s,error=NULL,
                lease_until=NULL,updated_at=now() WHERE id=%s""", (Jsonb(artifacts), Jsonb(qa), mid, row['id']))
            return str(mid)

    def delivery_gate(self, conn, row):
        current = conn.execute('SELECT c.state AS copy_state,j.* FROM video_copies c JOIN video_jobs j ON j.id=c.job_id '
                               'WHERE c.delivery_message_id=%s', (row['id'],)).fetchone()
        if (current and current['copy_state'] == 'delivering' and row['thread_ts'] and self.settings.video_copy_channel
                and self.video.allowed(current)):
            return True
        conn.execute("UPDATE outbox SET status='stale',error='video_copy_changed' WHERE id=%s", (row['id'],))
        return False

    def delivery_job(self, message_id):
        """What the dispatcher uploads: the episode's source with the copy's artifacts, kind and channel."""
        with self.db.transaction() as conn:
            row = conn.execute('SELECT c.artifacts AS copy,c.kind AS copy_kind,c.channel AS copy_channel,j.* '
                               'FROM video_copies c JOIN video_jobs j ON j.id=c.job_id WHERE c.delivery_message_id=%s',
                               (message_id,)).fetchone()
        return {**row, 'artifacts': row['copy']} if row else None

    @staticmethod
    def listed(job):
        return names(job, job['copy_kind'], job['copy_channel'])

    def delivery_receipt(self, message_id, receipt):
        with self.db.transaction() as conn:
            conn.execute('UPDATE video_copies SET qa=qa||%s,updated_at=now() WHERE delivery_message_id=%s',
                         (Jsonb({'delivery': receipt}), message_id))

    def delivery_result(self, message_id, state, receipt, error=None):
        """delivered | failed (nothing shared) | uncertain (completion outcome unknown, never replayed)."""
        final = {'delivered': 'delivered', 'failed': 'delivery_failed', 'uncertain': 'delivery_uncertain'}[state]
        with self.db.transaction() as conn:
            row = conn.execute("""UPDATE video_copies SET state=%s,error=%s,qa=qa||%s,updated_at=now()
                WHERE delivery_message_id=%s AND state='delivering' RETURNING id,job_id,kind,channel,artifacts""",
                               (final, error, Jsonb({'delivery': receipt}), message_id)).fetchone()
        if row and state != 'delivered':
            # The owner fetches the files by hand: a failed delivery needs the owner (2026-10-19 tag rule).
            self.note(row, f"{CHANNELS[row['channel']]['name']}용 {WHAT[row['kind']]} 파일 전달 "
                           + ('실패: 파일이 공유되지 않았습니다.' if state == 'failed' else
                              '결과 확인 필요: 공유됐는지 알 수 없어 같은 파일을 자동으로 다시 올리지 않습니다.')
                           + f" 사유: {error}\n서버 보관 경로: {row['artifacts']['directory']}", notify_owner=True)

    def sync_deliveries(self):
        with self.db.transaction() as conn:
            rows = conn.execute("""SELECT c.delivery_message_id AS id,c.qa->'delivery' AS receipt,o.status,o.error
                FROM video_copies c JOIN outbox o ON o.id=c.delivery_message_id WHERE c.state='delivering'
                AND o.status IN ('uncertain','blocked','stale')""").fetchall()
        for row in rows:
            self.delivery_result(row['id'], 'uncertain' if row['status'] == 'uncertain' else 'failed', row['receipt'] or {},
                                 row['error'] or 'outbox_' + row['status'])
        return len(rows)
