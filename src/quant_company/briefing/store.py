"""Frozen requests and one committed edition; external delivery remains receipt-based."""

from datetime import date, datetime, timedelta

from psycopg.types.json import Jsonb

from ..company import as_json, fingerprint, stable
from ..contracts import ProviderRequest
from ..owner_controls import effective_limits
from ..providers.routing import expected_provider
from ..staff.packs import coaching, pack
from ..web_tools import search_prompt, search_result
from . import schedule
from .contracts import (
    BRIEFER,
    BriefComposition,
    BriefEdition,
    BriefProposal,
    BriefReview,
    ConditionPatch,
    EditorialPatch,
    MarketObservation,
    MaterialFactPatch,
    SourceDocument,
    SourceNotesPatch,
    SourcePlan,
)
from .coverage import COVERAGE_VERSION, inventory
from .data_reader import (
    CHART_PROVIDER,
    FIRST_POLL_MINUTES,
    US_CLOSE,
    chart_catalogue,
    close_slot,
    summarize,
    us_close_snapshot,
)
from .editor import (
    EDITORIAL_PATCH,
    FACT_PATCH,
    FORMAT_VERSION,
    PATCH,
    REVIEW,
    SOURCE_NOTES_PATCH,
    VALIDATION_VERSION,
    WRITE,
    SourceNotesValidationError,
    apply_condition_patch,
    apply_editorial_patch,
    apply_material_fact_patch,
    apply_source_notes_patch,
    artifact,
    original_facts,
    prompt,
    prune,
    publishable,
    render,
    revision_bundle,
    source_notes_revision_bundle,
    validate,
    validate_review,
    validate_source_notes,
)
from .execution import (
    COMPOSE_SECONDS,
    EXECUTION_VERSION,
    FINAL_MINUTES,
    FRAGMENT_INVENTORY_SECONDS,
    PHASE_SECONDS,
    final_at,
    has_runway,
    output_contract,
    phase_deadline,
)
from .inputs import market_report, registrations, source_policy
from .inventory import INVENTORY, compose, freeze_inventory, inventory_model, inventory_prompt
from .planning import PLAN, apply_plan, plan_prompt
from .quality import reconcile
from .quotations import QUOTE_REFERENCE_VERSION
from .repair import EMPTY_DRAFT, hollow, repair_prompt, retry_note

LOCK = 71350241
TERMINAL = {"committed", "previewed", "missed", "stale"}
# Owner rule (2026-10-12, repair.py): a phase whose turn produced no accepted draft is asked again, under a new
# attempt ID, while the edition's final time (execution.final_at) leaves room. A rejected draft is repaired: the retry
# carries it with the rule it broke. An uncertain or timed-out turn keeps its receipt and is never replayed; the next
# attempt is a new request. The runtime accepts -r1..-r9, so a phase has at most ten attempts.
RETRYABLE_FAULTS = {"invalid_brief_response", "invalid_output", "uncertain", "timeout"}
MAX_PHASE_ATTEMPTS = 10
# The supplementary search only adds candidates to collection. A failed search is asked once more while the cutoff is
# at least this far away, and never blocks the edition: the writer goes on with the collected originals (2026-10-13 AM
# shipped a salvage because one invalid search output blocked the whole edition before planning).
SEARCH_RETRY_MARGIN = timedelta(minutes=5)


class BriefStore:
    def __init__(self, company):
        self.company, self.db = company, company.db

    def authorized(self):
        s = self.company.settings
        role = self.company.roles.get(BRIEFER)
        return bool(s.briefing_enabled and role and role.active and s.briefing_owner_user in s.slack_allowed_users
                    and s.briefing_channel_id in s.slack_allowed_channels and s.briefing_channel_id.startswith(("C", "G")))

    def _execution_role(self, conn):
        if getattr(self.company.settings, "model_assignments_enabled", False):
            from ..model_policy import effective_role

            return effective_role(self.company, conn, BRIEFER)
        return self.company.roles.get(BRIEFER)

    def policy(self, conn=None):
        s = self.company.settings
        if getattr(s, "model_assignments_enabled", False) and conn is None:
            with self.db.transaction() as current:
                return self.policy(current)
        role = self._execution_role(conn)
        return fingerprint({"version": FORMAT_VERSION, "validation_version": VALIDATION_VERSION,
                            "execution_version": EXECUTION_VERSION, "phase_seconds": PHASE_SECONDS,
                            "compose_seconds": COMPOSE_SECONDS,
                            "fragment_inventory_seconds": FRAGMENT_INVENTORY_SECONDS,
                            "selection_version": COVERAGE_VERSION,
                            "schedule_version": schedule.version(s),
                            "editorial_contract": fingerprint([PLAN, INVENTORY, WRITE, REVIEW, PATCH, FACT_PATCH, EDITORIAL_PATCH, SOURCE_NOTES_PATCH]),
                            "enabled": s.briefing_enabled, "publish": s.briefing_publish_enabled,
                            "analyst_procedure": pack(BRIEFER)["digest"],
                            "lake": s.company_lake_uri,
                            # Absent while disabled, so the default keeps the existing digest.
                            **({"us_close": s.briefing_us_close_stocks} if s.briefing_us_close_enabled else {}),
                            **({"kr_close": {"start": s.briefing_kr_close_start_minutes,
                                             "cutoff": s.briefing_kr_close_cutoff_minutes,
                                             "due": s.briefing_kr_close_due_minutes,
                                             "basis": s.briefing_kr_close_basis}}
                               if s.briefing_kr_close_enabled else {}),
                            "search": s.briefing_search_enabled, "web": s.company_web_enabled,
                            "source_notes": s.briefing_source_notes_enabled,
                            "max_revisions": s.briefing_max_revisions,
                            "evaluation_edition": s.briefing_evaluation_edition_id,
                            "evaluation_editions": s.briefing_evaluation_edition_ids,
                            "channel": s.briefing_channel_id, "owner": s.briefing_owner_user,
                            "allowed_users": s.slack_allowed_users, "allowed_channels": s.slack_allowed_channels,
                            "role": role.model_dump() if role else None,
                            "provider": s.model_provider, "sources": source_policy(s),
                            "overrides": [x.model_dump(mode="json") for x in schedule.overrides(s).values()]})

    def register(self, at=None):
        at = at or schedule.utcnow()
        if not self.authorized():
            return []
        s = self.company.settings
        changes = schedule.overrides(s) if s.briefing_us_close_enabled else {}
        # Close polls begin at C+5, possibly before collection opens; claims still wait for starts_at.
        definitions = [e for e in schedule.scheduled(s, at) if e.starts_at <= at or (
            s.briefing_us_close_enabled and e.kind == "am" and e.us_session
            and schedule.close("US", e.us_session, changes)+timedelta(minutes=FIRST_POLL_MINUTES) <= at)]
        policy = self.policy()
        with self.db.transaction() as conn:
            for definition in definitions:
                state = "missed" if definition.expires_at <= at else "collecting"
                conn.execute("""INSERT INTO brief_editions(id,day,kind,channel,owner_user,definition,due_at,cutoff,
                    expires_at,policy_digest,publish,state,next_collection,next_data) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING""", (definition.id, definition.day, definition.kind,
                        self.company.settings.briefing_channel_id, self.company.settings.briefing_owner_user,
                        Jsonb(definition.model_dump(mode="json")), definition.due_at, definition.cutoff,
                        definition.expires_at, policy, self.company.settings.briefing_publish_enabled, state, at, at))
        return definitions

    def claim_collection(self, at=None):
        at = at or schedule.utcnow()
        self.register(at)
        if not self.authorized():
            return None
        policy = self.policy()
        with self.db.transaction() as conn:
            row = conn.execute("""SELECT * FROM brief_editions WHERE state='collecting' AND cutoff>%s
                AND policy_digest=%s AND next_collection<=%s AND (collection_lease IS NULL OR collection_lease<%s)
                AND (definition->>'starts_at')::timestamptz<=%s
                ORDER BY due_at FOR UPDATE SKIP LOCKED LIMIT 1""", (at, policy, at, at, at)).fetchone()
            if not row:
                return None
            row["lease"] = at+timedelta(minutes=6)
            conn.execute("UPDATE brief_editions SET collection_lease=%s WHERE id=%s", (row["lease"], row["id"]))
            search = conn.execute("SELECT result FROM brief_calls WHERE edition_id=%s AND phase='search' AND state='completed'",
                                  (row["id"],)).fetchone()
            row["candidates"] = (search["result"] or {}).get("results", []) if search else []
            return row

    def save_collection(self, claimed, bundle):
        with self.db.transaction() as conn:
            conn.execute("""UPDATE brief_editions SET bundle=COALESCE(bundle,'{}'::jsonb)||%s,collected_at=%s,collection_lease=NULL,
                next_collection=%s WHERE id=%s AND collection_lease=%s AND state='collecting' AND policy_digest=%s""",
                         (Jsonb(bundle), schedule.utcnow(), schedule.utcnow()+timedelta(minutes=5),
                          claimed["id"], claimed["lease"], self.policy()))

    def _freeze(self, conn, row):
        if (row['bundle'] or {}).get('inputs_frozen'):
            return row['bundle']
        bundle = {**(row["bundle"] or {"documents": [], "collection_errors": []}), "edition": row["definition"]}
        bundle["analyst_procedure"] = pack(BRIEFER)
        bundle["quote_reference_version"] = QUOTE_REFERENCE_VERSION
        bundle["source_notes_required"] = self.company.settings.briefing_source_notes_enabled
        bundle["fact_inventory_required"] = bool(bundle["source_notes_required"] and bundle.get("candidate_documents"))
        if bundle["fact_inventory_required"]:
            bundle["fact_inventory_version"] = 2
            bundle["combined_editorial_repair"] = True
            bundle["editorial_patch_version"] = 2
            bundle['deadline_budget_version'] = 1
        role = self._execution_role(conn)
        bundle["execution_model"] = {"model": role.model, "reasoning_effort": role.reasoning_effort}
        bundle["professional_feedback"] = as_json(coaching(conn, row["owner_user"], BRIEFER,
                                                          role.model, role.reasoning_effort))
        data = row["market_data"] or {}
        polls = data.get(US_CLOSE)
        if "documents" not in data:
            data = {"documents": [], "observations": [], "contexts": [],
                    "diagnostics": [{"dataset": "lake", "error": "data_not_collected"}]}
        if polls:
            # Recorded close polls are derived like a lake dataset; reconcile decides whether they lock.
            derived = summarize(us_close_snapshot(polls), BriefEdition.model_validate(row["definition"]))
            data = {key: data[key]+derived[key] for key in ("documents", "observations", "contexts", "diagnostics")}
        bundle["documents"] = bundle.get("documents", []) + data["documents"]
        bundle["locked_observations"] = data["observations"]
        bundle["market_context"] = data["contexts"]
        bundle["data_diagnostics"] = data["diagnostics"]
        definition = row["definition"]
        changes = schedule.overrides(self.company.settings)
        bundle["exchange_closes"] = {
            market: schedule.close(market, date.fromisoformat(definition[key]), changes).isoformat()
            for market, key in (("US", "us_session"), ("KR", "kr_session")) if definition.get(key)
        }
        if row["kind"] == "am" and definition.get("previous_kr_session"):
            bundle["exchange_closes"]["KR_previous"] = schedule.close(
                "KR", date.fromisoformat(definition["previous_kr_session"]), changes).isoformat()
        # A body shipped without a completed or passing review is never the next edition's evidence.
        morning = conn.execute("""SELECT proposal FROM brief_editions a WHERE a.channel=%s AND a.owner_user=%s
            AND a.day=%s AND a.kind='am' AND a.committed_at IS NOT NULL AND a.proposal IS NOT NULL
            AND NOT COALESCE((a.quality->>'review_incomplete')::boolean OR (a.quality->>'review_withheld')::boolean, false)
            AND (NOT a.publish OR EXISTS(SELECT 1 FROM brief_messages m JOIN outbox o ON o.id=m.id
                WHERE m.edition_id=a.id AND m.part=0 AND o.status='delivered'))""",
                               (row["channel"], row["owner_user"], row["day"])).fetchone() if row["kind"] == "pm" else None
        bundle["morning_watchpoints"] = morning["proposal"]["watchpoints"] if morning else []
        recent = conn.execute("""SELECT day,kind,proposal->'summary' AS summary FROM brief_editions
            WHERE channel=%s AND owner_user=%s AND due_at<%s AND proposal IS NOT NULL
            AND NOT COALESCE((quality->>'review_incomplete')::boolean OR (quality->>'review_withheld')::boolean, false)
            AND committed_at IS NOT NULL ORDER BY due_at DESC LIMIT 3""",
                              (row["channel"], row["owner_user"], row["due_at"])).fetchall()
        bundle["previous_briefs_context_only"] = as_json(recent)
        bundle['inputs_frozen'] = True
        return bundle

    def claim_data(self):
        at = schedule.utcnow()
        self.register(at)
        if not self.authorized():
            return None
        with self.db.transaction() as conn:
            row = conn.execute("""SELECT * FROM brief_editions WHERE state='collecting' AND cutoff>%s
                AND next_data<=%s AND policy_digest=%s AND (data_lease IS NULL OR data_lease<%s)
                AND (definition->>'starts_at')::timestamptz<=%s
                ORDER BY due_at FOR UPDATE SKIP LOCKED LIMIT 1""", (at, at, self.policy(), at, at)).fetchone()
            if row:
                row["lease"] = at+timedelta(minutes=2)
                conn.execute("UPDATE brief_editions SET data_lease=%s WHERE id=%s", (row["lease"], row["id"]))
            return row

    def save_data(self, claimed, result):
        at = schedule.utcnow()
        with self.db.transaction() as conn:
            # The lake result replaces its own fields; recorded close polls are kept.
            conn.execute("""UPDATE brief_editions SET market_data=%s::jsonb||CASE WHEN market_data ? 'us_close'
                THEN jsonb_build_object('us_close',market_data->'us_close') ELSE '{}'::jsonb END,data_lease=NULL,next_data=%s
                WHERE id=%s AND data_lease=%s AND state='collecting' AND cutoff>%s AND policy_digest=%s""",
                         (Jsonb(result), at+timedelta(minutes=5), claimed["id"], claimed["lease"], at, self.policy()))

    def us_close_target(self, at=None):
        """The AM edition whose current close-poll slot is open and not yet recorded."""
        at = at or schedule.utcnow()
        if not self.company.settings.briefing_us_close_enabled or not self.authorized():
            return None
        self.register(at)
        changes = schedule.overrides(self.company.settings)
        with self.db.transaction() as conn:
            rows = conn.execute("""SELECT id,definition,market_data->'us_close' AS polls FROM brief_editions
                WHERE state='collecting' AND kind='am' AND cutoff>%s AND policy_digest=%s
                AND definition->>'us_session' IS NOT NULL ORDER BY due_at""", (at, self.policy())).fetchall()
        for row in rows:
            close_at = schedule.close("US", date.fromisoformat(row["definition"]["us_session"]), changes)
            index = close_slot(close_at, at) if close_at else None
            recorded = (row["polls"] or {}).get("polls", [])
            if index is not None and all(p["slot"] != index for p in recorded):
                # The first recorded poll fixes the symbol list for this edition.
                items = (row["polls"] or {}).get("catalogue") or chart_catalogue(
                    self.company.settings.briefing_us_close_stocks)
                return {"id": row["id"], "definition": row["definition"], "close_at": close_at, "slot": index,
                        "catalogue": items}
        return None

    def save_us_close(self, target, poll):
        """Append one slot; a recorded slot is never replaced and nothing observed at or after the cutoff is kept."""
        if not poll.get("ok"):
            return {"state": "discarded", "reason": poll.get("error", "poll_failed")}
        observed = datetime.fromisoformat(poll["observed_at"])
        with self.db.transaction() as conn:
            row = conn.execute("""SELECT market_data,cutoff,state,policy_digest FROM brief_editions
                WHERE id=%s FOR UPDATE""", (target["id"],)).fetchone()
            if (not row or row["state"] != "collecting" or row["cutoff"] <= observed
                    or row["policy_digest"] != self.policy()):
                return {"state": "discarded", "reason": "edition_closed_or_cutoff_passed"}
            state = (row["market_data"] or {}).get(US_CLOSE) or {
                "provider": CHART_PROVIDER, "session": target["definition"]["us_session"],
                "close_at": target["close_at"].isoformat(), "catalogue": target["catalogue"], "polls": []}
            if any(p["slot"] == poll["slot"] for p in state["polls"]):
                return {"state": "duplicate", "slot": poll["slot"]}
            entry = {k: poll[k] for k in ("slot", "started_at", "observed_at", "quotes", "errors")}
            state = {**state, "polls": [*state["polls"], entry]}
            conn.execute("""UPDATE brief_editions SET market_data=COALESCE(market_data,'{}'::jsonb)
                ||jsonb_build_object('us_close',%s::jsonb) WHERE id=%s""", (Jsonb(state), target["id"]))
            return {"state": "polled", "slot": poll["slot"], "quotes": len(poll["quotes"])}

    def prepare(self, at=None):
        at = at or schedule.utcnow()
        if not self.authorized():
            return {"state": "paused"}
        self.register(at)
        self.flush(at)
        policy = self.policy()
        with self.db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            if conn.execute("SELECT 1 FROM runtime_control WHERE paused_until>%s", (at,)).fetchone():
                return {"state": "defer"}
            query = """SELECT * FROM brief_editions WHERE state IN ('collecting','planning','inventorying','writing','reviewing','revising','final_reviewing')
                AND committed_at IS NULL AND policy_digest=%s AND due_at+make_interval(mins => %s)>%s
                """
            parameters = (policy, FINAL_MINUTES, at)
            if selected := self.company.settings.briefing_evaluation_ids:
                query += ' AND id=ANY(%s::uuid[])'
                parameters += (selected,)
            row = conn.execute(query+' ORDER BY due_at LIMIT 1 FOR UPDATE', parameters).fetchone()
            if not row:
                return {"state": "idle"}
            if row["policy_digest"] != self.policy(conn):
                return {"state": "blocked", "reason": "execution_policy_changed"}
            active = conn.execute("SELECT * FROM brief_calls WHERE edition_id=%s AND state='running' ORDER BY phase LIMIT 1",
                                  (row["id"],)).fetchone()
            if active:
                return ({"state": "defer"} if active["next_at"] > at
                        else {"state": "ready", "request": active["request"]})
            if self._extend_cutoff(conn, row, at):
                return {"state": "idle", "reason": "cutoff_extended"}
            if row["state"] == "collecting" and at < row["cutoff"]:
                s = self.company.settings
                if s.briefing_evaluation_ids:
                    return {'state': 'idle'}  # Bounded evaluations use plan/write/review on sealed inputs.
                if not (s.briefing_search_enabled and s.company_web_enabled and row["collected_at"]):
                    return {"state": "idle"}
                if conn.execute("SELECT 1 FROM brief_calls WHERE edition_id=%s AND phase='search' AND state<>'retry'",
                                (row["id"],)).fetchone():
                    return {"state": "idle"}
                docs = (row["bundle"] or {}).get("documents", [])
                origins = {d.get("origin_group") or d["publisher"] for d in docs if d["kind"] == "media"}
                if (sum(d["kind"] == "media" for d in docs) >= 4 and len(origins) >= 2
                        and not inventory([SourceDocument.model_validate(d) for d in docs])["missing_topics"]
                        and any(market_report(d, row["kind"]) for d in docs)):
                    return {"state": "idle"}
                phase = "search"
                hosts = sorted({h for spec in registrations(s) for h in spec.article_hosts})
                args = {"query": (f"As of {at.isoformat()}, find public original closing market reports for "
                    f"{row['definition']['us_session'] if row['kind'] == 'am' else row['day']} "
                    + ("US S&P 500 Nasdaq Treasury yields, overnight macro and Korea implications. " if row["kind"] == "am"
                       else "Korea KOSPI KOSDAQ KRW investor flows and tonight US economic releases. ")
                    + "Also fill missing policy, geopolitical, corporate/sector and cross-asset coverage; seek opposing evidence. Registered URLs: "
                    + ", ".join(hosts) + "; at most two native searches, no opening pages.")[:1000],
                        "limit": 6}
                model_prompt = search_prompt(args)
                bundle = row["bundle"] or {"documents": []}
                bundle["search_arguments"] = args
            else:
                phase = {"inventorying": "inventory", "reviewing": "review", "revising": "revise",
                         "final_reviewing": "final_review"}.get(row["state"], "write")
                bundle = self._freeze(conn, row) if row["state"] == "collecting" else row["bundle"]
                if phase in {'review', 'final_review'}:
                    try:
                        validate_source_notes(BriefProposal.model_validate(row['proposal']), bundle)
                    except SourceNotesValidationError as exc:
                        if phase == 'review' and bundle.get('combined_editorial_repair'):
                            # Let the independent critic find semantic gaps before
                            # spending the single correction on all known gaps.
                            bundle['pre_review_source_notes_violations'] = exc.violations
                        else:
                            repair = (self.company.settings.briefing_max_revisions > 0 and phase == 'review'
                                      and at+timedelta(seconds=PHASE_SECONDS['revise']+PHASE_SECONDS['review']+60) < final_at(row['due_at'])
                                      and not conn.execute("SELECT 1 FROM brief_calls WHERE edition_id=%s AND phase='revise'",
                                                           (row['id'],)).fetchone())
                            if repair:
                                revised_bundle = source_notes_revision_bundle(bundle, row['proposal'], exc.violations)
                                try:
                                    prompt(revised_bundle, 'revise')
                                except ValueError:
                                    repair = False
                            if repair:
                                bundle, phase = revised_bundle, 'revise'
                            else:
                                # The independent review still judges the body; the unresolved mapping ships as a
                                # diagnostic with what the review accepts (owner rule, 2026-10-10).
                                bundle['pre_review_source_notes_violations'] = exc.violations
                if row["state"] in {"collecting", "planning"} and bundle.get("candidate_documents"):
                    phase = "plan"
                if not bundle.get("documents"):
                    conn.execute("UPDATE brief_editions SET state='blocked',error='no_current_originals',bundle=%s WHERE id=%s",
                                 (Jsonb(bundle), row["id"]))
                    return {"state": "blocked", "reason": "no_current_originals"}
                if phase == 'plan' and self.company.settings.briefing_evaluation_ids:
                    originals = [SourceDocument.model_validate(d) for d in bundle['candidate_documents']
                                 if d['kind'] not in {'calendar', 'dataset'}]
                    origins = {d.origin_group or d.publisher for d in originals}
                    closes = {d.origin_group or d.publisher for d in originals if market_report(d, row['kind'])}
                    needs_close = row['kind'] == 'pm' or bool(row['definition']['us_session'])
                    if len({d.id for d in originals}) < 8 or len(origins) < 2 or (needs_close and len(closes) < 2):
                        reason = 'evaluation_source_coverage_incomplete'
                        conn.execute("UPDATE brief_editions SET state='blocked',error=%s,bundle=%s WHERE id=%s",
                                     (reason, Jsonb(bundle), row['id']))
                        return {'state': 'blocked', 'reason': reason}
                if not has_runway(phase, bundle, at, row['due_at']):
                    reason = "insufficient_review_time"
                    conn.execute("UPDATE brief_editions SET state='blocked',error=%s,bundle=%s WHERE id=%s",
                                 (reason, Jsonb(bundle), row['id']))
                    return {"state": "blocked", "reason": reason}
                model_prompt = (plan_prompt(bundle, direct_output=True) if phase == "plan" else
                                inventory_prompt(bundle) if phase == "inventory" else
                                prompt(bundle, phase, row["proposal"] if phase in {"review", "final_review"} else None,
                                       direct_output=True))
            previous = conn.execute("SELECT state,result FROM brief_calls WHERE edition_id=%s AND phase=%s ORDER BY attempt",
                                    (row["id"], phase)).fetchall()
            if previous and (len(previous) >= MAX_PHASE_ATTEMPTS or previous[-1]["state"] != "retry"):
                return {"state": "blocked", "reason": "phase_already_attempted"}
            last = (previous[-1]["result"] or {}) if previous else {}
            rejected = last.get("rejected")
            repair = repair_prompt(bundle, phase, last.get("draft"), rejected, last.get("detail")) if rejected else None
            note = retry_note(EMPTY_DRAFT if hollow(phase, last.get("draft")) else rejected) if rejected else ""
            if repair:
                model_prompt = repair
            elif rejected and len(model_prompt) + len(note) <= 90000:  # ProviderRequest prompt limit
                model_prompt += note
            attempt = len(previous)
            identity = f"news-brief-{row['id']}-{phase}" + (f"-r{attempt}" if attempt else "")
            conn.execute("INSERT INTO daily_usage(day,reserved) VALUES(CURRENT_DATE,0) ON CONFLICT DO NOTHING")
            used = conn.execute("SELECT reserved FROM daily_usage WHERE day=CURRENT_DATE FOR UPDATE").fetchone()["reserved"]
            cap = effective_limits(conn, self.company)["company"]
            if cap is not None and used >= cap:
                return {"state": "defer", "reason": "daily_limit"}
            role = self._execution_role(conn)
            model_selection = {"model": role.model, "reasoning_effort": role.reasoning_effort}
            if phase != 'search' and bundle.get('execution_model') != model_selection:
                reason = 'frozen_execution_changed'
                conn.execute("UPDATE brief_editions SET state='blocked',error=%s WHERE id=%s", (reason, row['id']))
                return {"state": "blocked", "reason": reason}
            request = ProviderRequest(request_id=identity, model=role.model, reasoning_effort=role.reasoning_effort,
                                      prompt=model_prompt, web_search=phase == "search",
                                      output_contract=output_contract(phase, bundle))
            if deadline := phase_deadline(phase, bundle, row['due_at']):
                request.brief_deadline_unix = int(deadline.timestamp())
            from ..model_policy import bind

            request = bind(self.company, conn, request, BRIEFER)
            conn.execute("UPDATE daily_usage SET reserved=reserved+1 WHERE day=CURRENT_DATE")
            conn.execute("""INSERT INTO brief_calls(id,edition_id,phase,request,next_at,requested_at,attempt)
                VALUES(%s,%s,%s,%s,%s,%s,%s)""", (identity, row["id"], phase, Jsonb(request.model_dump()), at, at, attempt))
            conn.execute("UPDATE brief_editions SET state=%s,bundle=%s WHERE id=%s",
                         ({"search": "collecting", "plan": "planning", "inventory": "inventorying", "write": "writing", "review": "reviewing",
                           "revise": "revising", "final_review": "final_reviewing"}[phase], Jsonb(bundle), row["id"]))
            return {"state": "ready", "request": request.model_dump()}

    def _extend_cutoff(self, conn, row, at):
        """At the first AM cutoff with no US close report, postpone inputs, due and expiry once."""
        definition = row["definition"]
        if (not self.company.settings.briefing_us_close_enabled
                or row["state"] != "collecting" or row["kind"] != "am" or not definition.get("us_session")
                or definition.get("cutoff_extended") or at < row["cutoff"]
                or at >= row["cutoff"]+timedelta(minutes=schedule.CUTOFF_EXTENSION_MINUTES)
                or self.company.settings.briefing_evaluation_ids):
            return False
        bundle = row["bundle"] or {}
        if any(market_report(d, "am") for d in [*bundle.get("documents", []), *bundle.get("candidate_documents", [])]):
            return False
        extended = schedule.extend_cutoff(definition, "no_us_close_report_at_cutoff")
        conn.execute("""UPDATE brief_editions SET definition=%s,cutoff=%s,due_at=%s,expires_at=%s,
            next_collection=%s,next_data=%s WHERE id=%s AND state='collecting'""",
                     (Jsonb(extended.model_dump(mode="json")), extended.cutoff, extended.due_at, extended.expires_at,
                      at, at, row["id"]))
        self.company._event(conn, "briefing_cutoff_extended", {"edition_id": str(row["id"]), **extended.cutoff_extension})
        return True

    def commit(self, response):
        at = schedule.utcnow()
        with self.db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            call = conn.execute("SELECT * FROM brief_calls WHERE id=%s FOR UPDATE", (response.request_id,)).fetchone()
            if not call:
                raise ValueError("unknown_brief_call")
            body = response.model_dump(mode="json")
            if call["response"] is not None:
                if fingerprint(body) != fingerprint(call["response"]):
                    raise ValueError("committed_brief_response_changed")
                return {"state": call["state"], "duplicate": True}
            row = conn.execute("SELECT * FROM brief_editions WHERE id=%s FOR UPDATE", (call["edition_id"],)).fetchone()
            if (not self.authorized() or row["policy_digest"] != self.policy() or row["committed_at"]
                    or final_at(row["due_at"]) <= at
                    or call["state"] != "running" or row["state"] in TERMINAL):
                conn.execute("UPDATE brief_calls SET state='stale',response=%s,completed_at=%s WHERE id=%s",
                             (Jsonb(body), at, call["id"]))
                return {"state": "stale"}
            if response.provider != expected_provider(self.company.settings, call["request"]["model"]):
                raise ValueError("brief_provider_mismatch")
            if call["phase"] == "search":
                result = search_result(response, row["bundle"]["search_arguments"])
                conn.execute("UPDATE brief_editions SET next_collection=%s WHERE id=%s", (at, row["id"]))
            elif call["phase"] == "plan":
                plan = artifact(response, SourcePlan)
                selected = apply_plan(row["bundle"], plan)
                # Check the actual writer context before spending another call.
                if selected.get("fact_inventory_required"):
                    inventory_prompt(selected)
                else:
                    prompt(selected, "write")
                result = plan.model_dump(mode="json")
                conn.execute("UPDATE brief_editions SET state=%s,bundle=%s WHERE id=%s",
                             ("inventorying" if selected.get("fact_inventory_required") else "writing", Jsonb(selected), row["id"]))
            elif call["phase"] == "inventory":
                inventory = artifact(response, inventory_model(row["bundle"]), row["bundle"])
                selected = freeze_inventory(inventory, row["bundle"])
                prompt(selected, "write", direct_output=True)
                result = {"inventory_digest": selected["fact_inventory_digest"], "sources": len(inventory.sources)}
                conn.execute("UPDATE brief_editions SET state='writing',bundle=%s WHERE id=%s", (Jsonb(selected), row["id"]))
            elif call["phase"] in {"write", "revise"}:
                feedback = row["bundle"].get("revision_feedback", {})
                skipped = {}  # patched claims whose merged evidence could not fit; they keep the reviewed text
                if call['phase'] == 'revise' and feedback.get('repair_mode') == 'source_notes_patch':
                    proposed = apply_source_notes_patch(BriefProposal.model_validate(row['proposal']),
                        artifact(response, SourceNotesPatch, row['bundle']), feedback, bundle=row['bundle'],
                        skipped=skipped)
                elif call["phase"] == "revise" and feedback.get("repair_mode") == "conditions_only":
                    proposed = apply_condition_patch(BriefProposal.model_validate(row["proposal"]),
                        artifact(response, ConditionPatch, row["bundle"]), feedback["allowed_ids"])
                elif call["phase"] == "revise" and feedback.get("repair_mode") == "material_append":
                    proposed = apply_material_fact_patch(BriefProposal.model_validate(row["proposal"]),
                        artifact(response, MaterialFactPatch, row["bundle"]), feedback["allowed_sources"],
                        bundle=row["bundle"], skipped=skipped)
                elif call["phase"] == "revise" and feedback.get("repair_mode") == "editorial_patch":
                    proposed = apply_editorial_patch(BriefProposal.model_validate(row["proposal"]),
                        artifact(response, EditorialPatch, row["bundle"]), feedback["allowed_sources"],
                        preserve_notes=bool(row['bundle'].get('fact_inventory_required')), bundle=row['bundle'],
                        skipped=skipped)
                else:
                    proposed = (compose(artifact(response, BriefComposition, row["bundle"]), row["bundle"])
                                if row["bundle"].get("fact_inventory_required") else
                                artifact(response, BriefProposal, row["bundle"]))
                    if not proposed.summary and not proposed.issues:
                        raise ValueError(EMPTY_DRAFT)
                rejected = validate(proposed, row["bundle"])
                if call['phase'] == 'revise' and feedback.get('repair_mode') == 'source_notes_patch':
                    rejected = {**(row['quality'] or {}).get('rejected', {}), **rejected}
                proposal = prune(proposed, rejected)
                proposal, conflicts = reconcile(proposal, row["bundle"])
                row["bundle"]["quote_conflicts"] = conflicts
                result = {"rejected": rejected, **({"patch_skipped": skipped} if skipped else {})}
                row["bundle"].pop("revision_feedback", None)
                next_state = "final_reviewing" if call["phase"] == "revise" else "reviewing"
                if (call['phase'] == 'revise' and feedback.get('repair_mode') == 'source_notes_patch'
                        and row['bundle'].get('source_notes_repair', {}).get('review_phase') == 'review'):
                    next_state = 'reviewing'
                conn.execute("UPDATE brief_editions SET state=%s,proposal=%s,quality=%s,bundle=%s WHERE id=%s",
                             (next_state, Jsonb(proposal.model_dump(mode="json")), Jsonb(result), Jsonb(row["bundle"]), row["id"]))
            else:
                review = artifact(response, BriefReview, row["bundle"])
                proposal = BriefProposal.model_validate(row["proposal"])
                validate_review(review, proposal, row["bundle"])
                notes_violations = []
                try:
                    validate_source_notes(proposal, row['bundle'])
                except SourceNotesValidationError as exc:
                    notes_violations = exc.violations
                    row['bundle']['pre_review_source_notes_violations'] = notes_violations
                rejected = {**(row["quality"] or {}).get("rejected", {}),
                            **dict.fromkeys(review.rejected_ids, "semantic_review")}
                proposal = prune(proposal, set(rejected) | validate(proposal, row["bundle"]).keys())
                validity = {k: v for k, v in review.checks.items() if k not in {"coverage", "depth", "readability", "materiality"}}
                # A withheld verdict no longer replaces the edition with a notice: the findings go to the one
                # correction below, and whatever remains unresolved ships as a reduced body without the
                # rejected items (owner rule, 2026-10-10: every edition carries a brief body).
                withheld = review.verdict == "withhold" or (not all(validity.values()) and not review.rejected_ids)
                parts, quality, proposal = publishable(proposal, row["bundle"], rejected=rejected,
                    review_reduced=withheld or review.verdict == "reduce" or bool(notes_violations))
                quality["review_withheld"] = withheld
                quality["editorial_review"] = review.model_dump(mode="json")
                quality["source_notes_violations"] = notes_violations
                result = review.model_dump(mode="json")
                # One confirmed repair, with both correction and final-review time reserved.
                repair = (self.company.settings.briefing_max_revisions > 0 and call["phase"] == "review"
                          and (quality["reduced"] or rejected or review.verdict != "publish")
                          and has_runway('revise', row['bundle'], at, row['due_at'])
                          and not conn.execute("SELECT 1 FROM brief_calls WHERE edition_id=%s AND phase='revise'",
                                               (row["id"],)).fetchone())
                if repair:
                    revised_bundle = revision_bundle(row["bundle"], row["proposal"], review, rejected)
                    # Do not reserve a repair whose full frozen context cannot fit the runtime contract.
                    try:
                        prompt(revised_bundle, "revise")
                    except ValueError as exc:
                        # A full revision over the input limit becomes a patch of the reviewed problems (owner rule
                        # 2026-10-12: fix only what is wrong); server-rejected items stay out of the draft.
                        patched = revision_bundle(row["bundle"], row["proposal"], review, rejected, patch_rejected=True)
                        try:
                            if (patched["revision_feedback"]["repair_mode"]
                                    == revised_bundle["revision_feedback"]["repair_mode"]):
                                raise exc
                            prompt(patched, "revise")
                            revised_bundle = patched
                            quality["repair_patch_fallback"] = str(exc)
                        except ValueError as again:
                            repair = False
                            quality["repair_skipped"] = str(again)
                if repair:
                    conn.execute("UPDATE brief_editions SET state='revising',bundle=%s,review=%s,quality=%s WHERE id=%s",
                                 (Jsonb(revised_bundle), Jsonb(result), Jsonb(quality), row["id"]))
                else:
                    if notes_violations:
                        # The body's citations come from each claim's own evidence; only the per-source notes
                        # are unresolved, so the reduced body ships and the violation stays in diagnostics.
                        quality["source_notes_unresolved"] = True
                    quality["revision_used"] = call["phase"] == "final_review" or bool(row['bundle'].get('source_notes_repair'))
                    quality['source_notes_repair_used'] = bool(row['bundle'].get('source_notes_repair'))
                    conn.execute("""UPDATE brief_editions SET state='ready',proposal=%s,review=%s,rendered=%s,quality=%s
                    WHERE id=%s""", (Jsonb(proposal.model_dump(mode="json")) if proposal else None,
                                     Jsonb(result), Jsonb(parts), Jsonb(quality), row["id"]))
            conn.execute("UPDATE brief_calls SET state='completed',response=%s,result=%s,completed_at=%s WHERE id=%s",
                         (Jsonb(body), Jsonb(result), at, call["id"]))
            return {"state": "completed", "phase": call["phase"]}

    def fault(self, identity, code, seconds=0, rejected=None, draft=None, detail=None):
        at = schedule.utcnow()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT edition_id,phase,attempt FROM brief_calls WHERE id=%s AND state='running' FOR UPDATE",
                               (identity,)).fetchone()
            if not row:
                return
            edition = conn.execute("SELECT * FROM brief_editions WHERE id=%s FOR UPDATE", (row["edition_id"],)).fetchone()
            # pending: the same request ID is still running on the runtime; ask again by that ID (never a new call).
            if code in {"busy", "quota", "unavailable", "pending"}:
                conn.execute("UPDATE brief_calls SET next_at=%s,error=%s WHERE id=%s",
                             (at+timedelta(seconds=max(5, min(seconds or 60, 604800))), code, identity))
            elif row["phase"] == "search":
                retry = (code in RETRYABLE_FAULTS and row["attempt"] == 0 and edition["state"] == "collecting"
                         and not edition["committed_at"] and at+SEARCH_RETRY_MARGIN < edition["cutoff"])
                conn.execute("UPDATE brief_calls SET state=%s,error=%s,completed_at=%s WHERE id=%s",
                             ("retry" if retry else "blocked", code, at, identity))
                conn.execute("UPDATE brief_editions SET next_collection=%s WHERE id=%s AND state='collecting'",
                             (at, row["edition_id"]))
                self.company._event(conn, "briefing_search_failed", {"edition_id": str(row["edition_id"]),
                                                                     "attempt": row["attempt"], "error": code,
                                                                     "retry": retry})
            elif (code in RETRYABLE_FAULTS and row["attempt"]+1 < MAX_PHASE_ATTEMPTS
                  and not edition["committed_at"] and edition["state"] not in TERMINAL | {"blocked", "ready"}
                  and has_runway(row["phase"], edition["bundle"] or {}, at, edition["due_at"])
                  # Owner, 2026-12-10: once the brief is due, a failed correction is not retried; the reviewed
                  # draft ships at once (blocked → flush) and the morning video starts from it. Retries that ran
                  # past due cost 37 min on 11-05 PM and 37 min on 12-10 AM.
                  and not (row["phase"] == "revise" and at >= edition["due_at"])):
                # The edition keeps its phase state; the next prepare issues the same phase as attempt+1. The fixed
                # server-check label and the rejected draft are kept so the retry repairs only what was wrong.
                result = ({"rejected": rejected, **({"draft": draft} if draft else {}),
                           **({"detail": detail} if detail else {})} if rejected else None)
                conn.execute("UPDATE brief_calls SET state='retry',error=%s,completed_at=%s,result=%s WHERE id=%s",
                             (code, at, Jsonb(result) if result else None, identity))
                self.company._event(conn, "briefing_phase_retry", {"edition_id": str(row["edition_id"]),
                                                                   "phase": row["phase"], "error": code})
            else:
                conn.execute("UPDATE brief_calls SET state='blocked',error=%s WHERE id=%s", (code, identity))
                conn.execute("UPDATE brief_editions SET state='blocked',error=%s WHERE id=%s AND committed_at IS NULL",
                             (code, row["edition_id"]))

    def flush(self, at=None):
        """Dispatcher also calls this: a slow/blocked model must not suppress the deadline notice."""
        at = at or schedule.utcnow()
        if not self.authorized():
            return {"state": "paused"}
        policy = self.policy()
        with self.db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            conn.execute("""UPDATE brief_editions SET state='stale',error='brief_policy_changed'
                WHERE committed_at IS NULL AND state NOT IN ('missed','stale') AND policy_digest<>%s""", (policy,))
            conn.execute("""UPDATE brief_editions SET state='missed',error='delivery_window_expired'
                WHERE committed_at IS NULL AND state NOT IN ('missed','stale') AND expires_at<=%s""", (at,))
            conn.execute("""UPDATE brief_calls c SET state='unresolved',error=COALESCE(c.error,'edition_window_closed')
                FROM brief_editions e WHERE e.id=c.edition_id AND c.state='running'
                AND (e.state IN ('missed','stale') OR e.due_at+make_interval(mins => %s)<=%s)""", (FINAL_MINUTES, at))
            # v7 (AM) and v8 (PM): a ready edition is posted once its cutoff has passed, without waiting for due.
            early = [*(["am"] if self.company.settings.briefing_us_close_enabled else []),
                     *(["pm"] if self.company.settings.briefing_kr_close_enabled else [])]
            if early:
                rows = conn.execute("""SELECT * FROM brief_editions WHERE policy_digest=%s AND committed_at IS NULL
                    AND state NOT IN ('missed','stale') AND expires_at>%s
                    AND ((state='ready' AND (due_at<=%s OR (kind=ANY(%s) AND cutoff<=%s)))
                         OR (state='blocked' AND due_at<=%s) OR due_at+make_interval(mins => %s)<=%s)
                    ORDER BY due_at FOR UPDATE""", (policy, at, at, early, at, at, FINAL_MINUTES, at)).fetchall()
            else:
                # A blocked edition has nothing left to wait for, so it ships at due like a ready one.
                rows = conn.execute("""SELECT * FROM brief_editions WHERE policy_digest=%s AND committed_at IS NULL
                    AND state NOT IN ('missed','stale') AND due_at<=%s AND expires_at>%s
                    AND (state IN ('ready','blocked') OR due_at+make_interval(mins => %s)<=%s) ORDER BY due_at FOR UPDATE""",
                                    (policy, at, at, FINAL_MINUTES, at)).fetchall()
            for row in rows:
                if row["state"] != "ready" and row["publish"]:
                    bundle = self._freeze(conn, row)
                    parts, quality, proposal = self._salvage(row, bundle)
                    row.update(bundle=bundle, rendered=parts, quality=quality, proposal=proposal)
                elif row["state"] != "ready":
                    bundle = self._freeze(conn, row)
                    preview = (BriefProposal.model_validate(row['proposal'])
                               if not row['publish'] and row['proposal'] else None)
                    parts, quality = render(preview, bundle, fallback=row["error"] or "deadline",
                                            review_reduced=bool(preview))
                    if preview:
                        parts[0] = '*품질 검사 미통과 초안 · Slack 미발송*\n\n'+parts[0]
                        quality['unreviewed_draft_preserved'] = True
                    # A partial, unreviewed proposal must never become the next edition's morning evidence.
                    row.update(bundle=bundle, rendered=parts, quality=quality, proposal=None)
                if row["publish"]:
                    project = conn.execute("""INSERT INTO projects(id,title,instruction,owner_user,channel)
                        VALUES(%s,%s,%s,%s,%s) RETURNING *""", (stable("brief-project:"+str(row["id"])),
                            f"{row['day']} {row['kind']} 시장 브리핑",
                            "이 발간본과 원문을 기준으로 후속 질문에 답한다. 새 정보는 새 조회 시각을 표시한다. "
                            "금융전략 업무는 사용자가 명시적으로 요청할 때만 전달한다.", row["owner_user"], row["channel"])).fetchone()
                    row["project_id"] = project["id"]
                    self._message(conn, row, project, 0)
                    for doc in row["bundle"].get("documents", []):
                        identity = f"brief:{row['id']}:{doc['id']}"
                        conn.execute("""INSERT INTO sources(id,title,uri,content,available_at,approved,project_id,synthetic,metadata)
                            VALUES(%s,%s,%s,%s,%s,true,%s,%s,%s) ON CONFLICT DO NOTHING""",
                                     (identity, doc["title"], doc["url"], doc["content"], doc["retrieved_at"], project["id"],
                                      self.company.settings.fixture_mode,
                                      Jsonb({"edition_id": str(row["id"]), "cutoff": row["definition"]["cutoff"],
                                             "published_at": doc["published_at"], "sha256": doc["sha256"]})))
                conn.execute("""UPDATE brief_editions SET state=%s,committed_at=%s,project_id=%s,bundle=%s,
                    rendered=%s,quality=%s,proposal=%s WHERE id=%s""",
                             ("committed" if row["publish"] else "previewed", at, row["project_id"], Jsonb(row["bundle"]),
                              Jsonb(row["rendered"]), Jsonb(row["quality"]), Jsonb(row["proposal"]) if row["proposal"] else None, row["id"]))
                if self.company.settings.video_enabled:
                    from ..video.store import VideoStore

                    VideoStore(self.company).enqueue_isolated(conn, row, at)
                if self.company.settings.newsletter_enabled:
                    from ..newsletter.store import NewsletterStore

                    NewsletterStore(self.company).enqueue_isolated(conn, row, at)
            parents = conn.execute("""SELECT e.*,o.sent_ts FROM brief_editions e JOIN brief_messages m ON m.edition_id=e.id
                JOIN outbox o ON o.id=m.id WHERE m.part=0 AND o.status='delivered' AND o.sent_ts IS NOT NULL
                AND e.expires_at>%s AND e.policy_digest=%s AND e.state='committed'""", (at, policy)).fetchall()
            for row in parents:
                project = self.company._project(conn, row["project_id"])
                if project["status"] != "active" or project["revision"] != 1:
                    continue
                project["thread_ts"] = row["sent_ts"]
                for part in range(1, len(row["rendered"])):
                    if not conn.execute("SELECT 1 FROM brief_messages WHERE edition_id=%s AND part=%s", (row["id"], part)).fetchone():
                        self._message(conn, row, project, part)
            result = {"state": "flushed", "committed": len(rows)}
        self.record_observation(at)
        return result

    def _salvage(self, row, bundle):
        """Owner rule (2026-10-10): an edition never ends as a notice. At its deadline the latest draft ships
        without every item the server checks or a completed review rejected; with no draft, the frozen
        inventory's original-bound facts (else the originals' headlines) ship with the collected numbers."""
        reason, failures = row["error"] or "deadline", []
        marks = {"review_incomplete": True, "salvaged_from": row["state"], "salvage_reason": reason}
        if row["proposal"]:
            try:
                proposal = BriefProposal.model_validate(row["proposal"])
                rejected = {**(row["quality"] or {}).get("rejected", {}),
                            **dict.fromkeys((row["review"] or {}).get("rejected_ids", []), "semantic_review")}
                rejected.update(validate(proposal, bundle))
                proposal = prune(proposal, set(rejected))
                parts, quality, proposal = publishable(proposal, bundle, rejected=rejected, review_reduced=True)
                # Kept for the record and the video script, never as the next edition's evidence (see _freeze).
                return parts, {**quality, **marks}, proposal.model_dump(mode="json")
            except (ValueError, KeyError, TypeError) as exc:
                failures.append(f"draft:{exc}"[:200])
        try:
            locked = {o["instrument"]: o for o in bundle.get("locked_observations", [])}
            numbers = (BriefProposal(summary=[], observations=[MarketObservation.model_validate(o) for o in locked.values()][:18],
                                     issues=[], internals=[], watchpoints=[], watch_results=[], calendar=[])
                       if locked else None)
            parts, quality = render(numbers, bundle, fallback=reason, review_reduced=True, facts=original_facts(bundle))
        except (ValueError, KeyError, TypeError) as exc:
            # Last resort only: nothing collected renders, so the deadline notice is the honest output.
            failures.append(f"facts:{exc}"[:200])
            parts, quality = render(None, bundle, fallback=reason)
        return parts, {**quality, **marks, **({"salvage_failures": failures} if failures else {})}, None

    def record_observation(self, at):
        ids = self.company.settings.briefing_evaluation_edition_ids
        if not ids:
            return
        policy = self.policy()
        with self.db.transaction() as conn:
            if conn.execute("SELECT 1 FROM events WHERE kind='briefing_observation_finished' "
                            "AND detail->>'policy_digest'=%s", (policy,)).fetchone():
                return
            rows = conn.execute("SELECT committed_at,state,due_at,policy_digest FROM brief_editions "
                                "WHERE id=ANY(%s::uuid[])", (ids,)).fetchall()
        if (len(rows) != len(ids) or any(row['policy_digest'] != policy for row in rows)
                or any(not row['committed_at'] and row['state'] not in {'missed', 'stale'} for row in rows)
                or final_at(max(row['due_at'] for row in rows)) > at):
            return
        from .qualification import qualify

        report = qualify(self.company, at=at)
        with self.db.transaction() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
            if not conn.execute("SELECT 1 FROM events WHERE kind='briefing_observation_finished' "
                                "AND detail->>'policy_digest'=%s", (policy,)).fetchone():
                self.company._event(conn, 'briefing_observation_finished', {
                    'policy_digest': policy, 'edition_ids': ids, 'qualification': report,
                    'automatic_publication_changed': False})

    def _message(self, conn, row, project, part):
        identity = stable(f"brief-message:{row['id']}:{part}")
        root = stable(f"brief-message:{row['id']}:0") if part else None
        self.company._message(conn, project, None, BRIEFER, "briefing", row["rendered"][part], message_id=identity)
        conn.execute("""INSERT INTO brief_messages(id,edition_id,part,root_id,policy_digest,expires_at)
            VALUES(%s,%s,%s,%s,%s,%s)""", (identity, row["id"], part, root, row["policy_digest"], row["expires_at"]))

    def gate(self, conn, row, *, claimed=False):
        at = schedule.utcnow()
        message = conn.execute("""SELECT m.*,e.owner_user FROM brief_messages m JOIN brief_editions e ON e.id=m.edition_id
            WHERE m.id=%s""", (row["id"],)).fetchone()
        project = self.company._project(conn, row["project_id"])
        valid = (message and self.authorized() and self.company.settings.briefing_publish_enabled
                 and message["policy_digest"] == self.policy() and message["expires_at"] > at
                 and row["channel"] == self.company.settings.briefing_channel_id
                 and message["owner_user"] == self.company.settings.briefing_owner_user
                 and project["status"] == "active" and project["revision"] == row["revision"])
        if valid and message["part"]:
            valid = bool(conn.execute("SELECT 1 FROM outbox WHERE id=%s AND status='delivered' AND sent_ts=%s",
                                      (message["root_id"], row["thread_ts"])).fetchone())
        if not valid:
            conn.execute("UPDATE outbox SET status='stale',error='brief_policy_or_receipt_changed' WHERE id=%s", (row["id"],))
            return False
        if conn.execute("SELECT 1 FROM runtime_control WHERE paused_until>%s", (at,)).fetchone():
            conn.execute("""UPDATE outbox SET status='pending',next_at=%s,started_at=NULL,
                attempts=GREATEST(0,attempts-%s),error='runtime_paused' WHERE id=%s""",
                         (at+timedelta(minutes=1), int(claimed), row["id"]))
            return False
        return True

    def status(self, *, include_rendered=False):
        s = self.company.settings
        with self.db.transaction() as conn:
            rows = conn.execute("""SELECT id,day,kind,state,due_at,cutoff,collected_at,committed_at,error,quality,
                publish,rendered,bundle->'collection_errors' AS collection_errors,
                market_data->'diagnostics' AS data_diagnostics FROM brief_editions
                WHERE channel=%s AND owner_user=%s ORDER BY due_at DESC LIMIT 20""",
                                (s.briefing_channel_id, s.briefing_owner_user)).fetchall()
            deliveries = conn.execute("""SELECT m.edition_id,m.part,o.status,o.error,o.sent_ts FROM brief_messages m
                JOIN outbox o ON o.id=m.id JOIN brief_editions e ON e.id=m.edition_id
                WHERE e.channel=%s AND e.owner_user=%s ORDER BY e.due_at DESC,m.part LIMIT 60""",
                                      (s.briefing_channel_id, s.briefing_owner_user)).fetchall()
            calls = conn.execute("""SELECT c.id,c.edition_id,c.phase,c.state,c.error,c.completed_at FROM brief_calls c
                JOIN brief_editions e ON e.id=c.edition_id WHERE e.channel=%s AND e.owner_user=%s
                ORDER BY e.due_at DESC,c.phase LIMIT 60""", (s.briefing_channel_id, s.briefing_owner_user)).fetchall()
        if not include_rendered:
            for row in rows:
                row.pop("rendered", None)
        return as_json({"enabled": s.briefing_enabled, "publish_enabled": s.briefing_publish_enabled,
                        "authorized": self.authorized(), "editions": rows, "deliveries": deliveries, "calls": calls,
                        "qualification": "Preview is not Slack delivery or five-trading-day qualification."})


def priority_pending(company):
    if not company.settings.briefing_enabled:
        return False
    store = BriefStore(company)
    if not store.authorized():
        return False
    at = schedule.utcnow()
    try:
        policy = store.policy()
    except (ValueError, OSError):
        # A broken optional calendar file must not stop existing news service.
        return False
    lead = schedule.PREPARATION_MINUTES+schedule.COLLECTION_MINUTES
    anchor = schedule.kr_close_minutes(company.settings)
    if anchor:
        # v8: a PM edition anchored to the KRX close may start earlier than the fixed lead before its due.
        lead = max(lead, anchor[2]-anchor[0])
    with company.db.transaction() as conn:
        return bool(conn.execute("""SELECT 1 FROM brief_editions WHERE policy_digest=%s AND committed_at IS NULL
            AND state IN ('collecting','planning','inventorying','writing','reviewing','revising','final_reviewing') AND due_at>=%s AND due_at<=%s LIMIT 1""",
                                 # News yields the shared model lane only until due+10: a repair that runs on toward the
                                 # final time (execution.final_at) does not hold news back for that long.
                                 (policy, at-timedelta(minutes=10), at+timedelta(minutes=lead))).fetchone())
