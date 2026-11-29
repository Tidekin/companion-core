"""Owner revisions over native Core custody; permission never substitutes for a lease."""

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from companion import job_queue
from companion.contracts import CoreError
from companion.owner_authority_protocol import OwnerGrantPolicy
from companion.store import encode, uid
from companion_delivery_protocol.authority import AuthorityRef

CURRENT = "owner_authority_current"
MODE = "owner_authority_mode"
GENERATION = "owner_authority_restore_generation"
RECORD_KIND = "authority_revision"
RECORD_FIELDS = {
    "kind",
    "version",
    "grant_id",
    "revision",
    "operation_id",
    "request_sha256",
    "state",
    "policy_sha256",
    "restore_generation",
    "predecessor_sha256",
    "at",
    "previous",
}


def _sha(value):
    from companion.paid_budget import sha

    return sha(value)


def _meta(store, key):
    row = store.one("SELECT value FROM runtime_meta WHERE key = %s", (key,))
    return row["value"] if row else None


def _put(store, key, value):
    store.execute(
        "INSERT INTO runtime_meta (key, value) VALUES (%s, %s) ON CONFLICT(key) DO "
        "UPDATE SET value = excluded.value, record_sequence = DEFAULT",
        (key, value),
    )


# Keep the revision projection independent of physical record ordering columns.
_REVISION_FIELDS = (
    "r.grant_id, r.revision, r.operation_id, r.request_sha256, r.state, r.policy_json, "
    "r.policy_sha256, r.policy_redacted, r.restore_generation, r.predecessor_sha256, "
    "r.record_sha256, r.journal_id, r.journal_path, r.created_at"
)

_CUSTODY_PROJECTION = (
    "(SELECT jsonb_agg(history ORDER BY history.revision) FROM "
    f"(SELECT {_REVISION_FIELDS}, pointer.value AS current_head "
    "FROM owner_authority_revisions r) history)"
)
# SHA-256 of every projection field authority_custody validates, plus the head
# pointer. Equal digests mean byte-identical projection content in this statement.
_CUSTODY_DIGEST = (
    "(SELECT encode(sha256(convert_to(COALESCE(string_agg(ROW("
    f"{_REVISION_FIELDS})::text, chr(30) ORDER BY r.revision), '') || chr(29) || "
    "CASE WHEN pointer.value IS NULL THEN 'n' ELSE 'p' || pointer.value END, 'UTF8')), "
    "'hex') FROM owner_authority_revisions r)"
)
_CUSTODY_FIELDS = (
    "identity.value AS custody_journal_id, lifecycle.value AS custody_lifecycle, "
    f"{_CUSTODY_DIGEST} AS custody_digest"
)
CUSTODY_PROJECTION_SQL = (
    f"SELECT {_CUSTODY_PROJECTION} AS projection, {_CUSTODY_DIGEST} AS digest "
    "FROM (VALUES (1)) AS anchor(v) LEFT JOIN runtime_meta pointer ON pointer.key=%s"
)
_CUSTODY_JOINS = (
    "LEFT JOIN runtime_meta pointer ON pointer.key=%s "
    "LEFT JOIN runtime_meta identity ON identity.key='model_budget_journal_id' "
    "LEFT JOIN runtime_meta lifecycle ON lifecycle.key='model_budget_live_lifecycle' "
)


def _latest(store):
    return store.one(
        f"SELECT {_REVISION_FIELDS} FROM runtime_meta pointer "
        "JOIN owner_authority_revisions r ON r.record_sha256 = NULLIF(pointer.value, '') "
        "WHERE pointer.key = %s", (CURRENT,),
    )


def required(store, settings):
    """Live execution and persisted authority custody cannot fall back to mock admission."""
    return bool(
        settings.mode == "live" or settings.owner_runtime.mode != "OFF" or _meta(store, CURRENT)
    )


def reference(row):
    return AuthorityRef(
        version=2,
        **{
            k: row[k]
            for k in (
                "grant_id",
                "revision",
                "policy_sha256",
                "restore_generation",
            )
        },
    )


@dataclass(frozen=True)
class OwnerAuthorityView:
    authority: AuthorityRef
    policy: OwnerGrantPolicy
    journal_id: str
    journal_path: str
    created_at: str


def check_response(view, purpose):
    """Serialize an already checked current view; this does not grant permission."""
    return {
        "approved": True,
        "authority": view.authority.as_dict(),
        "purpose": purpose,
        "capability_policies": dict(view.policy.capability_policies),
        "budget_journal_id": view.journal_id,
        "capture": view.policy.capture.model_dump(mode="json") if view.policy.capture else None,
        "expires_at": view.policy.expires_at.isoformat() if view.policy.expires_at else None,
    }


def fold(records, row, digest):
    """Fold only versioned native journal evidence; a DB snapshot cannot invent it."""
    if set(row) != RECORD_FIELDS or row["kind"] != RECORD_KIND or row["version"] != 2:
        raise ValueError("invalid authority record")
    AuthorityRef.from_dict(
        {
            "version": 2,
            **{
                k: row[k]
                for k in (
                    "grant_id",
                    "revision",
                    "policy_sha256",
                    "restore_generation",
                )
            },
        }
    )
    prior = records[-1] if records else None
    if (
        row["state"] not in {"ACTIVE", "STOPPED"}
        or row["predecessor_sha256"] != (prior["record_sha256"] if prior else None)
        or row["revision"] != (prior["revision"] + 1 if prior else 1)
        or prior
        and row["grant_id"] != prior["grant_id"]
        or any(r["operation_id"] == row["operation_id"] for r in records)
        or datetime.fromisoformat(row["at"]).tzinfo is None
        or prior
        and datetime.fromisoformat(row["at"]) < datetime.fromisoformat(prior["at"])
    ):
        raise ValueError("authority revision chain")
    records.append({**row, "record_sha256": digest})


PROJECTION_SQL = (
    f"SELECT {_REVISION_FIELDS}, pointer.value AS current_head FROM (VALUES (1)) AS anchor(v) "
    "LEFT JOIN owner_authority_revisions AS r ON true "
    "LEFT JOIN runtime_meta AS pointer ON pointer.key=%s ORDER BY r.revision NULLS FIRST"
)


def validate_projection(store, records, journal_id, journal_path):
    # The native baseline requires this projection, including for an empty grant
    # history. Its pointer and rows must be read at the same statement boundary.
    return _validate_projection(records, journal_id, journal_path,
                                store.rows(PROJECTION_SQL, (CURRENT,)))


def _validate_projection(records, journal_id, journal_path, projection):
    rows = [row for row in projection if row["grant_id"] is not None]
    if len(rows) != len(records):
        raise ValueError("authority DB behind journal")
    paths, policies = {}, {}

    def resolved(value):
        if value not in paths:
            paths[value] = Path(value).resolve()
        return paths[value]

    for saved, record in zip(rows, records, strict=True):
        if (
            any(
                saved[key] != record[key]
                for key in (
                    "grant_id",
                    "revision",
                    "operation_id",
                    "request_sha256",
                    "state",
                    "policy_sha256",
                    "restore_generation",
                    "predecessor_sha256",
                    "record_sha256",
                )
            )
            or saved["created_at"] != record["at"]
            or (
                saved["journal_id"] != journal_id
                or resolved(saved["journal_path"]) != resolved(str(journal_path))
            )
        ):
            raise ValueError("authority projection mismatch")
        if not saved["policy_redacted"]:
            text = saved["policy_json"]
            if text not in policies:
                policies[text] = _sha(json.loads(text))
            if policies[text] != saved["policy_sha256"]:
                raise ValueError("authority policy mismatch")
        if saved["policy_redacted"] and saved["policy_json"] != "{}":
            raise ValueError("invalid erased authority")
    # Reuse is confined to this validation; a changed alias invalidates the batch.
    if any(Path(value).resolve() != path for value, path in paths.items()):
        raise ValueError("authority projection mismatch")
    expected = records[-1]["record_sha256"] if records else None
    if projection[0]["current_head"] != expected:
        raise ValueError("authority pointer behind journal")


def custody(store, settings, *, settlement=False):
    return _journal_custody(store, settings, _latest(store), settlement=settlement)


def _journal_custody(store, settings, row, *, settlement=False):
    from companion import paid_budget

    approval = settings.paid_model
    if row:
        approval = SimpleNamespace(journal_path=row["journal_path"])
    if approval is None:
        raise CoreError("OWNER_AUTHORITY_BUDGET_REQUIRED", 503)
    return paid_budget.journal(store, approval, allow_settlement=settlement)


def _lock_current(store):
    from companion.postgres import BUDGET_LEDGER, ERASURE_LEDGER

    store.ledger_locks(((BUDGET_LEDGER, store.in_read_snapshot), (ERASURE_LEDGER, True)))


def _current_query():
    from companion.live_text import ERASURE_PROJECTION_SQL

    return (
        f"SELECT {_REVISION_FIELDS}, mode.value AS runtime_mode, "
        f"generation.value AS runtime_generation, {_CUSTODY_FIELDS}, "
        f"(SELECT jsonb_agg(erasure) FROM ({ERASURE_PROJECTION_SQL}) erasure) AS custody_erasure "
        f"FROM runtime_meta mode {_CUSTODY_JOINS}"
        "LEFT JOIN owner_authority_revisions r ON r.record_sha256 = NULLIF(pointer.value, '') "
        "LEFT JOIN runtime_meta generation ON generation.key = %s "
        "WHERE mode.key = %s"
    )


def current(store, settings, clock, *, purpose=None, authority=None, read=None):
    """Current policy plus original journal custody; never returns a synthetic window."""
    if read is not None:
        read.require(store)
    if settings.owner_runtime.mode != "ENABLED":
        raise CoreError("OWNER_AUTHORITY_DISABLED", 403)
    if not store.in_transaction:
        return store.read_or_write(lambda: current(
            store, settings, clock, purpose=purpose, authority=authority))
    _lock_current(store)
    row = (read.one if read is not None else store.one)(
        _current_query(), (CURRENT, GENERATION, MODE))
    return _checked_current(store, settings, clock, row, purpose=purpose, authority=authority)


def keepsake_retention(store, settings, clock):
    """Return the grant for new excerpts and the verified limit on existing ones."""
    from companion import authority_custody
    from companion.live_text import _ledger_custody

    if not required(store, settings) and not store.one("SELECT 1 FROM keepsakes LIMIT 1"):
        return None, None
    _lock_current(store)
    row = store.one(_current_query(), (CURRENT, GENERATION, MODE))
    try:
        policy = _checked_current(store, settings, clock, row).policy
        active = True
    except CoreError as error:
        if error.code.startswith("ERASURE_") or error.code == "OWNER_AUTHORITY_CUSTODY_REQUIRED":
            raise
        if (error.code == "OWNER_AUTHORITY_EXPIRED"
                or not store.one("SELECT 1 FROM keepsakes LIMIT 1")):
            return None, None
        if not row or not row["record_sha256"] or not row["runtime_generation"]:
            raise CoreError("OWNER_AUTHORITY_CUSTODY_REQUIRED", 503) from error
        if row["restore_generation"] != row["runtime_generation"]:
            return None, None  # A controlled restore persistently fences the old grant.
        authority_custody.check(store, row, historical=True)
        _ledger_custody(store, settings, projection=row["custody_erasure"])
        if row["state"] == "STOPPED" or row["policy_redacted"]:
            return None, None
        policy = OwnerGrantPolicy.model_validate_json(row["policy_json"])
        if policy.expires_at is not None and datetime.fromisoformat(clock()) >= policy.expires_at:
            return None, None
        active = False  # A local runtime/config change cannot authorize new retention.
    if "memory" not in policy.purposes or policy.memory_scope != "owner_private":
        return None, None
    kept = policy.keepsake
    return (kept if active else None), kept


def _checked_current(store, settings, clock, row, *, purpose=None, authority=None):
    """Apply original policy, custody and time checks to this boundary's native rows."""
    from companion.live_text import _ledger_custody

    if not store.in_transaction:
        raise RuntimeError("OWNER_AUTHORITY_CHECKED_TRANSACTION_REQUIRED")
    if settings.owner_runtime.mode != "ENABLED":
        raise CoreError("OWNER_AUTHORITY_DISABLED", 403)
    if not row or row["runtime_mode"] != "ENABLED":
        raise CoreError("OWNER_AUTHORITY_DISABLED", 403)
    if (
        row["state"] != "ACTIVE"
        or row["policy_redacted"]
        or row["restore_generation"] != row["runtime_generation"]
    ):
        raise CoreError("OWNER_AUTHORITY_REQUIRED", 403)
    ref = reference(row)
    if authority is not None:
        try:
            supplied = AuthorityRef.from_dict(authority)
        except (ValueError, TypeError):
            raise CoreError("OWNER_AUTHORITY_REFERENCE_INVALID", 403) from None
        if supplied != ref:
            raise CoreError("OWNER_AUTHORITY_REVISION_CHANGED", 409)
    policy = OwnerGrantPolicy.model_validate_json(row["policy_json"])
    if problem := policy_problem(settings, policy):
        raise problem
    if purpose is not None and purpose not in policy.purposes:
        raise CoreError("OWNER_AUTHORITY_PURPOSE_REQUIRED", 403)
    from companion import authority_custody

    authority_custody.check(store, row)
    _ledger_custody(store, settings, projection=row["custody_erasure"])
    if policy.expires_at is not None and datetime.fromisoformat(clock()) >= policy.expires_at:
        raise CoreError("OWNER_AUTHORITY_EXPIRED", 403)
    return OwnerAuthorityView(
        ref, policy, row["journal_id"], row["journal_path"], row["created_at"],
    )


def evidence(store, settings, authority):
    """Original policy for proof verification only; never grants execution permission."""
    from companion import authority_custody
    from companion.postgres import BUDGET_LEDGER

    if not store.in_transaction:
        return store.read_or_write(lambda: evidence(store, settings, authority))
    store.ledger_lock(BUDGET_LEDGER, shared=store.in_read_snapshot)
    try:
        ref = AuthorityRef.from_dict(authority)
    except (ValueError, TypeError):
        raise CoreError("OWNER_AUTHORITY_REFERENCE_INVALID", 400) from None
    row = store.one(
        f"SELECT {_REVISION_FIELDS}, {_CUSTODY_FIELDS} "
        f"FROM owner_authority_revisions r {_CUSTODY_JOINS}"
        "WHERE r.grant_id=%s AND r.revision=%s", (CURRENT, ref.grant_id, ref.revision),
    )
    if not row or reference(row) != ref or row["state"] != "ACTIVE" or row["policy_redacted"]:
        raise CoreError("OWNER_AUTHORITY_EVIDENCE_REQUIRED", 403)
    authority_custody.check(store, row, historical=True)
    return OwnerAuthorityView(
        ref,
        OwnerGrantPolicy.model_validate_json(row["policy_json"]),
        row["journal_id"],
        row["journal_path"],
        row["created_at"],
    )


def bind_job(store, settings, clock, job_id, *, purpose):
    """Pin a native job once, in its admission transaction; revisions never rebind it."""
    if not store.in_transaction:
        raise RuntimeError("authority binding requires the job admission transaction")
    view = current(store, settings, clock, purpose=purpose)
    row = store.one("SELECT authority_json, state FROM jobs WHERE job_id = %s", (job_id,))
    if not row or row["state"] != "QUEUED":
        raise CoreError("OWNER_AUTHORITY_JOB_ADMISSION_REQUIRED", 409)
    saved = json.loads(row["authority_json"])
    if saved and saved != view.authority.as_dict():
        raise CoreError("OWNER_AUTHORITY_REVISION_CHANGED", 409)
    job_queue.bind_authority(store, job_id, view.authority.as_dict())
    return view


def check_job(store, settings, clock, job, *, purpose, executing=False, read=None, _reads=None):
    """Re-read native state and permission; a durable grant is never a native lease."""
    if read is not None:
        read.require(store)
    if not store.in_transaction:
        if _reads is not None:
            raise RuntimeError("OWNER_AUTHORITY_CHECKED_TRANSACTION_REQUIRED")
        return store.read_or_write(lambda: check_job(
            store, settings, clock, job, purpose=purpose, executing=executing,
        ))
    row = _reads.job if _reads is not None else (read.one if read is not None else store.one)(
        "SELECT state,lease_token,lease_until,authority_json FROM jobs WHERE job_id=%s",
        (job["job_id"],),
    )
    ref = _job_reference(row)
    view = (_checked_current(store, settings, clock, _reads.authority,
                              purpose=purpose, authority=ref) if _reads is not None
            else current(store, settings, clock, purpose=purpose, authority=ref, read=read))
    return _checked_job(row, job, view, clock, executing=executing)


def _job_reference(row):
    try:
        ref = AuthorityRef.from_dict(json.loads(row["authority_json"])) if row else None
    except (ValueError, TypeError):
        ref = None
    if ref is None:
        raise CoreError("OWNER_AUTHORITY_JOB_BINDING_REQUIRED", 403)
    return ref


def _checked_job(row, job, view, clock, *, executing):
    """Match the native row and lease to this batch's freshly checked authority."""
    if _job_reference(row) != view.authority:
        raise CoreError("OWNER_AUTHORITY_REVISION_CHANGED", 409)
    if (view.policy.expires_at is not None
            and datetime.fromisoformat(clock()) >= view.policy.expires_at):
        raise CoreError("OWNER_AUTHORITY_EXPIRED", 403)
    if executing and (
        row["state"] != "RUNNING"
        or not row["lease_token"]
        or row["lease_token"] != job["lease_token"]
        or not row["lease_until"]
        or datetime.fromisoformat(row["lease_until"]) <= datetime.fromisoformat(clock())
    ):
        raise CoreError("JOB_LEASE_LOST", 409)
    return view


def model_purpose(store, scenario, job_id):
    from companion import notices

    if scenario == "activity":
        job = (
            store.one(
                (
                    'SELECT j.job_id AS job_id, j.event_id AS event_id, '
                    'j.kind AS kind, j.state AS state, j.idempotency_key AS '
                    'idempotency_key, j.attempts AS attempts, '
                    'j.max_attempts AS max_attempts, j.lease_owner AS '
                    'lease_owner, j.lease_until AS lease_until, '
                    'j.next_attempt_at AS next_attempt_at, '
                    'j.last_error_code AS last_error_code, j.created_at AS '
                    'created_at, j.updated_at AS updated_at, j.lease_token '
                    'AS lease_token, j.context_tracked AS context_tracked, '
                    'j.authority_json AS authority_json, e.body_json AS '
                    'body_json FROM jobs AS j JOIN events AS e ON '
                    'j.event_id = e.event_id WHERE j.job_id = %s'
                ),
                (job_id,),
            )
            if job_id
            else None
        )
        return (
            "life"
            if notices.shadow(job)
            else ("goals" if notices.required(store, job_id) else "proactive")
        )
    purpose = {
        "chat": "chat",
        "memory_extract": "memory",
        "memory_review": "memory",
        "diary": "diary",
        "reflection": "reflection",
        "qq_poke": "poke",
        "social_autonomy": "social",
        "content_vision": "image",
        "content_video": "content",
        "content_video_preview": "bili_video",
        "meme_caption": "meme",
        "evaluation": "evaluation",
        "rem": "rem",
        "watch_review": "exploration",
        "style_distill": "expression",
        "jargon": "memory",
    }.get(scenario)
    if purpose is None:
        raise CoreError("OWNER_AUTHORITY_MODEL_PURPOSE_REQUIRED", 403)
    return purpose


def owner_waiting(store, settings, now, *, authority=None):
    """Native accepted captures preempt background work before event ingestion too."""
    from companion.budget import chat_pending

    if chat_pending(store, now):
        return True
    ref = authority or current(store, settings, lambda: now).authority.as_dict()
    return bool(
        store.one(
            (
                (
                    'SELECT 1 FROM runtime_meta r LEFT JOIN events e ON '
                    'e.event_id=(CASE WHEN r.value IS JSON THEN '
                    "(r.value::json#>>'{event_id}') END) WHERE r.key LIKE "
                    "'owner_input:%%' AND e.event_id IS NULL AND (CASE WHEN "
                    "r.value IS JSON THEN (r.value::json#>>'{authority}') "
                    'END)=%s AND NOT EXISTS(SELECT 1 FROM runtime_meta '
                    "erased WHERE erased.key='erased_event:' || (CASE WHEN "
                    "r.value IS JSON THEN (r.value::json#>>'{event_id}') "
                    'END)) LIMIT 1'
                )
            ),
            (encode(ref),),
        )
    )


def admit_model(store, settings, clock, job_id, scenario, *, yield_to_chat=True):
    """Check the model's independent purpose and its native task before budget admission.

    Background work yields to a waiting owner at admission and at the HTTP boundary,
    where the model client can prove the request was never sent. The intermediate
    recheck (`yield_to_chat=False`) has no such proof; yielding there left calls UNKNOWN.
    """
    if not store.in_transaction:
        return store.read_or_write(lambda: admit_model(
            store, settings, clock, job_id, scenario, yield_to_chat=yield_to_chat,
        ))
    purpose = model_purpose(store, scenario, job_id)
    view, reads = _model_view(store, settings, clock, job_id, purpose=purpose)
    return _admit_model(store, settings, clock, job_id, scenario, view,
                        yield_to_chat=yield_to_chat, reads=reads)


def _model_view(store, settings, clock, job_id, *, purpose, authority=None):
    if job_id is None:
        return current(store, settings, clock, purpose=purpose, authority=authority), None
    from companion.conversation_guard import read_model

    reads = read_model(store, job_id)
    view = _checked_current(store, settings, clock, reads.authority,
                            purpose=purpose, authority=authority)
    return view, reads


def _admit_model(store, settings, clock, job_id, scenario, view, *, yield_to_chat, reads):
    """Finish one synchronous admission with the authority this transaction just checked."""
    from companion import owner_input, reply_revision
    from companion.budget import is_background

    if not store.in_transaction:
        raise RuntimeError("OWNER_MODEL_CHECKED_TRANSACTION_REQUIRED")
    background = is_background(scenario, job_id)
    if (
        background
        and yield_to_chat
        and owner_waiting(store, settings, clock(), authority=view.authority.as_dict())
    ):
        raise CoreError("BACKGROUND_YIELD_TO_CHAT", 409)
    if job_id is not None:
        job = reads.job
        if job is None:
            raise CoreError("OWNER_AUTHORITY_JOB_BINDING_REQUIRED", 403)
        _checked_job(
            job, job, view, clock,
            executing=scenario not in {"content_vision", "content_video", "content_video_preview"},
        )
        reply_revision._checked_job(job, reads.reply)
        if job["kind"] == "chat":
            owner_input._checked_source(store, settings, view, job["event_id"], clock(),
                                        allow_commands=True, _loaded=reads.source)
        allowed = {
            "chat": {
                "chat",
                "memory_review",
                "content_vision",
                "content_video",
                "content_video_preview",
            },
            "activity": {"activity", "memory_review"},
            "poke": {"qq_poke"},
            "meme_caption": {"meme_caption"},
            "social_plan": {"social_autonomy"},
            "evaluation": {"evaluation"},
            "rem": {"rem"},
        }
        if scenario not in allowed.get(job["kind"], set()):
            raise CoreError("COMPANION_MODEL_SCOPE_REQUIRED", 403)
    elif scenario not in {
        "memory_extract",
        "memory_review",
        "diary",
        "reflection",
        "social_autonomy",
        "watch_review",
        "style_distill",
        "jargon",
    }:
        raise CoreError("COMPANION_BACKGROUND_SCOPE_REQUIRED", 403)
    return view


def check_model(store, settings, clock, request_id, *, yield_to_chat=True):
    """Recheck a reserved admission; historical references never renew an execution lease."""
    if not store.in_transaction:
        return store.read_or_write(lambda: check_model(
            store, settings, clock, request_id, yield_to_chat=yield_to_chat,
        ))
    row = store.one(
        "SELECT a.request_id AS request_id, a.logical_request_id AS "
        "logical_request_id, a.attempt_id AS attempt_id, a.attempt_number AS attempt_number, "
        "a.window_id AS window_id, a.contract_sha256 AS contract_sha256, a.payload_sha256 AS "
        "payload_sha256, a.snapshot_json AS snapshot_json, a.reserved_micro_usd AS "
        "reserved_micro_usd, a.input_bound AS input_bound, a.output_bound AS output_bound, "
        "a.lease_token AS lease_token, a.lease_until AS lease_until, a.io_started_at AS "
        "io_started_at, a.journal_path AS journal_path, a.journal_id AS journal_id, "
        "a.measurement_json AS measurement_json, a.authority_json AS authority_json, m.job_id AS "
        "job_id, m.scenario AS scenario, m.state AS state FROM model_admissions AS a JOIN "
        "model_usage AS m ON a.request_id = m.request_id WHERE COALESCE(a.request_id, "
        "m.request_id) = %s",
        (request_id,),
    )
    if not row or row["state"] != "RESERVED":
        raise CoreError("OWNER_AUTHORITY_MODEL_ADMISSION_REQUIRED", 403)
    view, reads = _model_view(
        store,
        settings,
        clock,
        row["job_id"],
        purpose=model_purpose(store, row["scenario"], row["job_id"]),
        authority=json.loads(row["authority_json"]),
    )
    _admit_model(store, settings, clock, row["job_id"], row["scenario"], view,
                  yield_to_chat=yield_to_chat, reads=reads)
    deadlines = [datetime.fromisoformat(row["lease_until"])]
    if view.policy.expires_at:
        deadlines.append(view.policy.expires_at)
    if row["job_id"] and row["scenario"] not in {
        "content_vision",
        "content_video",
        "content_video_preview",
    }:
        deadlines.append(datetime.fromisoformat(reads.job["lease_until"]))
    deadline = min(deadlines)
    if deadline <= datetime.fromisoformat(clock()):
        raise CoreError("JOB_LEASE_LOST", 409)
    return {"lease_until": deadline.isoformat()}


def preview(store, settings, clock, request):
    from companion import paid_budget

    if settings.owner_runtime.mode != "ENABLED":
        raise CoreError("OWNER_AUTHORITY_DISABLED", 403)
    policy = request.policy
    _check_policy(settings, policy)
    if len(encode(policy.model_dump(mode="json")).encode("utf-8")) > 65536:
        raise CoreError("OWNER_AUTHORITY_POLICY_TOO_LARGE", 400)
    if policy.owner_qq_id != settings.owner_qq_id:
        raise CoreError("OWNER_AUTHORITY_IDENTITY_CHANGED", 403)
    paid_budget.contract(settings, clock())
    if policy.paid_contract_sha256 != _sha(paid_budget.snapshot(settings)):
        raise CoreError("OWNER_AUTHORITY_PAID_POLICY_CHANGED", 409)
    if policy.expires_at is not None and policy.expires_at <= datetime.fromisoformat(clock()):
        raise CoreError("OWNER_AUTHORITY_EXPIRED", 403)
    previous = _latest(store)
    if request.expected_revision != (previous["revision"] if previous else 0):
        raise CoreError("OWNER_AUTHORITY_REVISION_CHANGED", 409)
    if previous and not previous['policy_redacted'] and (
            policy.native_devices != OwnerGrantPolicy.model_validate_json(
                previous['policy_json']).native_devices):
        raise CoreError('NATIVE_DEVICE_REGISTRY_REQUIRED', 409)
    # Permission-only revisions use the same paid/carry approval and must prove
    # stopped custody at preview as well as in the activation transaction.
    if policy.unknown_carry_sha256 is not None:
        from companion import model_carry

        view = custody(store, settings, settlement=True)
        saved = view["model_carries"].get(policy.unknown_carry_sha256)
        if saved and saved["successor_policy_sha256"] != _sha(policy.model_dump(mode="json")):
            model_carry.activation(store, settings, policy)
    value = {
        "policy": policy.model_dump(mode="json"),
        "expected_revision": request.expected_revision,
        "predecessor_sha256": previous["record_sha256"] if previous else None,
        "restore_generation": _meta(store, GENERATION),
    }
    return {"preview_sha256": _sha(value), **value}


def _operation(store, operation_id, request_hash):
    row = store.one(
        "SELECT owner_authority_revisions.grant_id AS grant_id, "
        "owner_authority_revisions.revision AS revision, owner_authority_revisions.operation_id AS "
        "operation_id, owner_authority_revisions.request_sha256 AS request_sha256, "
        "owner_authority_revisions.state AS state, owner_authority_revisions.policy_json AS "
        "policy_json, owner_authority_revisions.policy_sha256 AS policy_sha256, "
        "owner_authority_revisions.policy_redacted AS policy_redacted, "
        "owner_authority_revisions.restore_generation AS restore_generation, "
        "owner_authority_revisions.predecessor_sha256 AS predecessor_sha256, "
        "owner_authority_revisions.record_sha256 AS record_sha256, "
        "owner_authority_revisions.journal_id AS journal_id, "
        "owner_authority_revisions.journal_path AS journal_path, "
        "owner_authority_revisions.created_at AS created_at FROM owner_authority_revisions AS "
        "owner_authority_revisions WHERE owner_authority_revisions.operation_id = "
        "%s",
        (operation_id,),
    )
    if row and row["request_sha256"] != request_hash:
        raise CoreError("OWNER_AUTHORITY_OPERATION_CONFLICT", 409)
    return row


def _reply(row):
    return {
        "authority": reference(row).as_dict(),
        "state": row["state"],
        "record_sha256": row["record_sha256"],
        "admission_fenced": row["state"] != "ACTIVE",
        "quiescence_proven": False,
    }


def capability_hashes(settings):
    """Reuse each domain's concrete policy fingerprint, never a programmable rule engine."""
    from companion.meme_service import policy_hash as meme_policy_hash

    paid = settings.paid_model
    return {
        "image": _sha(paid.image_input.model_dump(mode="json"))
        if paid and paid.image_input
        else None,
        "meme": meme_policy_hash(settings),
        "file": _sha(settings.private_files.model_dump(mode="json"))
        if settings.private_files.enabled
        else None,
        "poke": _sha(settings.poke_policy.model_dump(mode="json"))
        if settings.poke_policy.enabled
        else None,
        "voice": settings.voice.authority_sha256() if settings.voice.enabled else None,
        "account_actions": settings.social_autonomy.authorization_sha256
        if settings.social_autonomy.enabled
        else None,
        "qzone_publication": _sha(settings.social_autonomy.model_dump(mode="json"))
        if settings.social_autonomy.enabled
        and settings.social_autonomy.qzone_enabled
        and settings.social_autonomy.qzone_public_enabled
        else None,
        "bili_video": _sha(settings.bili_video.model_dump(mode="json"))
        if settings.bili_video.enabled
        else None,
        "rem": _sha(settings.rem.model_dump(mode="json")) if settings.rem.enabled else None,
    }


def policy_problem(settings, policy):
    """The error `current()` would raise for this policy under this code and config, or None.

    Release planning uses it to tell whether new code keeps the stored policy valid.
    """
    from companion import paid_budget

    try:
        _check_policy(settings, policy)
        if settings.paid_model is None or policy.paid_contract_sha256 != _sha(
            paid_budget.snapshot(settings)
        ):
            raise CoreError("OWNER_AUTHORITY_PAID_POLICY_CHANGED", 409)
        if policy.owner_qq_id != settings.owner_qq_id:
            raise CoreError("OWNER_AUTHORITY_IDENTITY_CHANGED", 403)
    except CoreError as error:
        return error
    return None


def stored_policy_problem(store, settings):
    """Configuration compatibility for display; this never authorizes execution."""
    row = _latest(store)
    if row is None or row["policy_redacted"]:
        return None
    try:
        policy = OwnerGrantPolicy.model_validate_json(row["policy_json"])
    except ValueError:
        return CoreError("OWNER_AUTHORITY_POLICY_INVALID", 409)
    return policy_problem(settings, policy)


def _check_policy(settings, policy):
    if policy.capture and policy.capture.identity_sha256 != _sha(
        [settings.owner_qq_id, settings.bot_qq_id]
    ):
        raise CoreError("OWNER_AUTHORITY_CAPTURE_IDENTITY_CHANGED", 403)
    hashes = capability_hashes(settings)
    if any(hashes[key] != value for key, value in policy.capability_policies.items()):
        raise CoreError("OWNER_AUTHORITY_CAPABILITY_CHANGED", 403)
    if policy.source_retention_days > settings.raw_event_retention_days:
        raise CoreError("OWNER_AUTHORITY_RETENTION_SCOPE_REQUIRED", 403)


def erase_sources(store, event_ids):
    """Existing erasure transaction scrubs referenced policies without rewriting finance."""
    if not event_ids or not store.one(
        "SELECT 1 FROM pg_catalog.pg_class WHERE relnamespace=current_schema()::regnamespace AND "
        "relname='owner_authority_revisions' AND relkind IN ('r','p')"
    ):
        return
    for row in store.rows(
        "SELECT owner_authority_revisions.grant_id AS grant_id, "
        "owner_authority_revisions.revision AS revision, owner_authority_revisions.operation_id AS "
        "operation_id, owner_authority_revisions.request_sha256 AS request_sha256, "
        "owner_authority_revisions.state AS state, owner_authority_revisions.policy_json AS "
        "policy_json, owner_authority_revisions.policy_sha256 AS policy_sha256, "
        "owner_authority_revisions.policy_redacted AS policy_redacted, "
        "owner_authority_revisions.restore_generation AS restore_generation, "
        "owner_authority_revisions.predecessor_sha256 AS predecessor_sha256, "
        "owner_authority_revisions.record_sha256 AS record_sha256, "
        "owner_authority_revisions.journal_id AS journal_id, "
        "owner_authority_revisions.journal_path AS journal_path, "
        "owner_authority_revisions.created_at AS created_at FROM owner_authority_revisions AS "
        "owner_authority_revisions WHERE owner_authority_revisions.policy_redacted = 0"
    ):
        policy = json.loads(row["policy_json"])
        shadow = policy.get("life_shadow") or {}
        if set(shadow.get("source_event_ids", ())) & set(event_ids):
            store.execute(
                "UPDATE owner_authority_revisions SET policy_json = '{}', "
                "policy_redacted = 1 WHERE grant_id = %s AND revision = "
                "%s",
                (row["grant_id"], row["revision"]),
            )
            if _meta(store, CURRENT) == row["record_sha256"]:
                _put(store, MODE, "OFF")


def _append(store, settings, clock, operation, request_hash, policy, state, previous):
    from companion import paid_budget

    authority = {
        "grant_id": previous["grant_id"] if previous else uid("grant"),
        "revision": previous["revision"] + 1 if previous else 1,
        "policy_sha256": _sha(policy),
        "restore_generation": _meta(store, GENERATION),
    }
    approval = (
        SimpleNamespace(journal_path=previous["journal_path"]) if previous else settings.paid_model
    )
    record = {
        "kind": RECORD_KIND,
        "version": 2,
        **authority,
        "operation_id": operation,
        "request_sha256": request_hash,
        "state": state,
        "predecessor_sha256": previous["record_sha256"] if previous else None,
        "at": clock(),
    }
    result = paid_budget.journal(store, approval, record, allow_settlement=state == "STOPPED")
    store.insert(
        "owner_authority_revisions",
        **authority,
        operation_id=operation,
        request_sha256=request_hash,
        state=state,
        policy_json=encode(policy),
        predecessor_sha256=record["predecessor_sha256"],
        record_sha256=result["head_sha256"],
        journal_path=str(Path(approval.journal_path).resolve()),
        journal_id=_meta(store, "model_budget_journal_id"),
        created_at=record["at"],
    )
    _put(store, CURRENT, result["head_sha256"])
    _put(store, MODE, "ENABLED" if state == "ACTIVE" else "OFF")
    if previous is None and state == 'ACTIVE':
        from companion.native_devices import seed_legacy

        seed_legacy(store)
    store.audit(
        "owner_authority." + state.lower(),
        authority["grant_id"],
        operation,
        record["at"],
        revision=authority["revision"],
        policy_sha256=authority["policy_sha256"],
    )
    return _latest(store)


def activate(store, settings, clock, request):
    from companion import cumulative, live_text

    with store.transaction(control_write=True):
        request_hash = _sha(request.model_dump(mode="json"))
        if existing := _operation(store, request.operation_id, request_hash):
            custody(store, settings, settlement=True)
            return _reply(existing)
        expected = preview(store, settings, clock, request)
        if request.preview_sha256 != expected["preview_sha256"]:
            raise CoreError("OWNER_AUTHORITY_PREVIEW_CHANGED", 409)
        # Active work and pending sends still require quiescence; cost UNKNOWN is advisory.
        from companion import model_carry

        if model_carry.active(settings) and request.policy.unknown_carry_sha256 is not None:
            model_carry.activation(store, settings, request.policy)
        else:
            if request.policy.unknown_carry_sha256 is not None:
                raise CoreError("OWNER_MODEL_CARRY_REQUIRED", 403)
            if custody(store, settings, settlement=True)["model_carries"]:
                raise CoreError("OWNER_MODEL_CARRY_REQUIRED", 403)
            live_text._idle(store)
        old = live_text._meta(store, live_text.BINDING)
        if old and not live_text.stopped(store, old["plan_sha256"]):
            raise CoreError("OWNER_AUTHORITY_LEGACY_STOP_REQUIRED", 409)
        if settings.paid_model.cumulative or _meta(store, cumulative.PROJECTION):
            # The existing quota approval pins its pre-append journal cutoff.
            # Accept it before appending the authority revision, as native open did.
            cumulative.activate(store, settings, clock())
            cumulative.check(store, settings, clock())
        previous = _latest(store)
        row = _append(
            store,
            settings,
            clock,
            request.operation_id,
            request_hash,
            request.policy.model_dump(mode="json"),
            "ACTIVE",
            previous,
        )
        from companion.native_stream import withdraw

        withdraw(store)
        return _reply(row)


def stop(store, settings, clock, request):
    from companion import private_life

    with store.transaction(control_write=True):
        request_hash = _sha(request.model_dump(mode="json"))
        if existing := _operation(store, request.operation_id, request_hash):
            custody(store, settings, settlement=True)
            return _reply(existing)
        previous = _latest(store)
        if previous is None or reference(previous) != AuthorityRef.from_dict(request.authority):
            raise CoreError("OWNER_AUTHORITY_REVISION_CHANGED", 409)
        row = _append(
            store,
            settings,
            clock,
            request.operation_id,
            request_hash,
            json.loads(previous["policy_json"]),
            "STOPPED",
            previous,
        )
        private_life.stop_work(store, clock())
        return _reply(row)


def restore(store):
    """Called only by controlled backup restore, after newest erasure replay."""
    from companion.native_stream import withdraw

    withdraw(store)
    _put(store, GENERATION, uid("restore"))
    _put(store, MODE, "OFF")


def status(store, settings, clock):
    try:
        view = store.read_or_write(lambda: current(store, settings, clock))
        return {"state": "ACTIVE", "authority": view.authority.as_dict()}
    except CoreError as error:
        return {"state": "OFF", "code": error.code}
