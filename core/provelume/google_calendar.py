"""Google Calendar v3: read-only, bounded pagination and attributed event mapping."""

from __future__ import annotations

import json
import re
from datetime import datetime
from importlib.resources import files
from time import monotonic
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import tzdata.zoneinfo as shipped_zones

from .google_adapters import GoogleApiAdapter
from .google_contract import GoogleContractError, GoogleCursorInvalidated, GoogleLimits
from .google_oauth import GoogleOAuthTransport, resolve_google_credential
from .productivity_contract import (
    MAX_PAGE_BYTES,
    MAX_SESSION_BYTES,
    ProductivityError,
    ReadPage,
    fingerprint,
    require,
    temporal,
    text,
    validate_item,
)

ORIGIN = "https://www.googleapis.com/calendar/v3"


def _time(value, default_zone):
    require(type(value) is dict)
    if "date" in value:
        result = {"kind": "date", "value": value["date"], "time_zone": None}
    else:
        require(type(value.get("dateTime")) is str, "time_zone")
        name = value.get("timeZone", default_zone)
        text(name, 100)
        require(
            re.fullmatch(r"[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*", name)
            and all(part not in {"", ".", ".."} for part in name.split("/")),
            "time_zone",
        )
        try:
            with files(shipped_zones).joinpath(*name.split("/")).open("rb") as stream:
                zone = ZoneInfo.from_file(stream, key=name)
            instant = datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
            require(instant.tzinfo is not None, "time_zone")
            result = {
                "kind": "instant",
                "value": instant.astimezone(zone).isoformat(),
                "time_zone": name,
            }
        except (KeyError, ValueError, OSError, TypeError):
            raise ProductivityError("time_zone") from None
    temporal(result)
    return result


def map_calendar_event(value, calendar_id, time_zone):
    require(type(value) is dict)
    require(
        type(value.get("attendees", [])) is list
        and all(type(row) is dict for row in value.get("attendees", []))
    )
    identity = text(value.get("id"), 2048)
    state = value.get("status", "confirmed")
    require(type(state) is str and state in {"tentative", "confirmed", "cancelled"})
    missing_times = state == "cancelled" and "start" not in value
    original_start = value.get("originalStartTime")
    if original_start is not None:
        # Validate the original occurrence without substituting its current start.
        _time(original_start, time_zone)
    revision = value.get("etag")
    result = {
        "remote_id": identity,
        "revision": revision or fingerprint(value),
        "revision_kind": "etag" if revision else "content_sha256",
        "kind": "calendar_event",
        "title": value.get("summary", ""),
        "description": value.get("description", ""),
        "state": state,
        "due": None,
        "starts": None if missing_times else _time(value.get("start"), time_zone),
        "ends": None if missing_times else _time(value.get("end"), time_zone),
        "provenance": {
            "container_ids": [calendar_id],
            "parent_id": value.get("recurringEventId"),
            "assignees": [
                row["email"]
                for row in value.get("attendees", [])
                if type(row) is dict and "email" in row
            ],
            "links": [value["htmlLink"]] if value.get("htmlLink") else [],
            "comments": [],
            "uid": value.get("iCalUID"),
            "recurrence_id": json.dumps(original_start, sort_keys=True)
            if original_start is not None
            else None,
            "recurrence": value.get("recurrence", []),
        },
    }
    return validate_item(result)


class GoogleCalendarAdapter:
    """Uses the existing Google credential vault and per-capability authority.

    No calendar write, automatic token reset, page replay or retry is performed.
    A 410 is retained as cursor-invalidated until the explicit Source reset.
    """

    def __init__(self, connection, source_id, *, sync_token=None, api=None):
        self.connection = connection
        self.source_id = source_id
        self.sync_token = sync_token
        self.api = api
        self._active_token = None
        self._pages = 0
        self._items = 0
        self._received_bytes = 0
        self.network_used = False
        self.limits = GoogleLimits(max_items_per_page=100, max_json_bytes=2 * 1024 * 1024)
        self._initial = self.binding()

    def binding(self):
        instance, capability, source = self.connection.sources.effective_execution_context(
            self.source_id
        )
        require(source["capability"] == "calendar" and len(source["selectors"]) == 1, "unsupported")
        return {
            "identity_id": instance["connector_instance_id"],
            "selection_sha256": source["selection_sha256"],
            "capability_revision": capability["revision"],
            "capability_sha256": fingerprint(capability),
            "cursor_revision": source["cursor"]["revision"],
        }

    def recheck(self):
        require(self.binding() == self._initial, "stale")

    def _read_json(self, url, reference, check_active):
        api = self.api or GoogleApiAdapter(
            credential_resolver=lambda _reference: self._active_token
        )
        session_limit = min(self.limits.max_total_bytes_per_run, MAX_SESSION_BYTES)
        remaining = session_limit - self._received_bytes
        page_limit = min(self.limits.max_json_bytes, MAX_PAGE_BYTES)
        maximum = min(page_limit, remaining)
        require(maximum > 0, "limit")
        check_active()
        if self.api is None:
            self.network_used = True
        try:
            raw, media_type = api._request(
                url, credential_reference=reference, limits=self.limits, maximum=maximum
            )
        except GoogleContractError as error:
            if remaining < page_limit and error.code == "google_payload_limit_exceeded":
                raise ProductivityError("limit") from None
            raise
        check_active()
        require(len(raw) <= maximum, "limit")
        self._received_bytes += len(raw)
        require(media_type == "application/json", "response")

        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate response field")
                result[key] = value
            return result

        try:
            data = json.loads(raw, object_pairs_hook=unique)
        except (ValueError, UnicodeError):
            raise ProductivityError("response") from None
        require(type(data) is dict, "response")
        return raw, data

    def read_page(self, *, identity, source, cursor, credential, check_active=lambda: None):
        del credential
        self.recheck()
        require(self._pages < self.limits.max_pages_per_run, "limit")
        self._pages += 1
        require(
            source["id"] == self.source_id and identity["id"] == self._initial["identity_id"],
            "stale",
        )
        record = self.connection.sources.source_record(self.source_id, require_enabled=True)
        selected = record["selectors"][0]
        reference = self.connection._owned_reference(identity["id"], "calendar")
        require(reference is not None, "authorization_required")
        grant = self.connection.vault.read(reference["name"])
        instance_record = self.connection.sources._instance_record(identity["id"])
        require(
            isinstance(grant, dict)
            and grant.get("capability") == "calendar"
            and grant.get("account_binding_sha256")
            == instance_record.get("account_binding_sha256"),
            "authorization_required",
        )
        def before_refresh():
            check_active()
            if type(self.connection.transport) is GoogleOAuthTransport:
                self.network_used = True

        check_active()
        self._active_token = resolve_google_credential(
            reference, vault=self.connection.vault, transport=self.connection.transport,
            before_refresh=before_refresh,
        )
        try:
            params = {
                "maxResults": self.limits.max_items_per_page,
                "singleEvents": "false",
                "showDeleted": "true",
            }
            if cursor is not None:
                params["pageToken"] = cursor
            if self.sync_token is not None:
                params["syncToken"] = self.sync_token
            url = ORIGIN + "/calendars/" + quote(selected, safe="") + "/events?" + urlencode(params)
            raw, listing = self._read_json(url, reference, check_active)
            rows = listing.get("items", [])
            require(type(rows) is list, "response")
            require(len(rows) <= self.limits.max_items_per_page, "limit")
            require(
                all(type(row) is dict and type(row.get("start", {})) is dict for row in rows),
                "response",
            )
            zone = listing.get("timeZone")
            if not zone and any(type(row.get("start", {}).get("dateTime")) is str for row in rows):
                _, metadata = self._read_json(
                    ORIGIN + "/calendars/" + quote(selected, safe="") + "?fields=id,timeZone",
                    reference,
                    check_active,
                )
                zone = metadata.get("timeZone")
            items = tuple(map_calendar_event(row, selected, zone) for row in rows)
            self._items += len(items)
            require(self._items <= self.limits.max_items_per_run, "limit")
            next_page, checkpoint = listing.get("nextPageToken"), listing.get("nextSyncToken")
            require(next_page is not None or checkpoint is not None, "incomplete")
            self.recheck()
            return ReadPage(
                items,
                next_cursor=next_page,
                checkpoint=checkpoint,
                originals=tuple(raw for _ in items),
                response=raw,
                snapshot_mode="delta" if self.sync_token is not None else "full",
            ).validate()
        except GoogleCursorInvalidated:
            raise
        finally:
            self._active_token = None


def execute_calendar_job(manager, job, request, *, checkpoint=None):
    """One bounded scheduler slice; continuation is distinct from Source completion."""
    from dataclasses import replace

    from .google_connection import GoogleConnectionManager
    from .productivity_connectors import MAX_READ_SECONDS, ProductivityConnectors
    from .productivity_generations import ProductivityGenerations
    from .productivity_intake import ProductivityIntake
    from .storage import utc_now

    deadline = monotonic() + MAX_READ_SECONDS
    source_id, job_id = request["source_id"], job["id"]
    progress = {"processed": 0, "skipped": 0, "errors": 0}
    adapter = None

    def write_run(status, error_codes=()):
        manager._write_run(job_id, request, status=status, progress=progress,
                           error_codes=error_codes,
                           network_used=adapter is not None and adapter.network_used)

    def cancelled():
        return manager._cancel_requested(job_id)

    def check_active():
        require(not cancelled(), "cancelled")
        require(monotonic() < deadline, "deadline")

    try:
        connection = getattr(manager, "calendar_connection", None) or GoogleConnectionManager(
            manager.store
        )
        source = manager.sources.source_record(source_id, require_enabled=True)
        if source["cursor"].get("reset_origin") == "invalidated":
            raise GoogleCursorInvalidated()
        limits = GoogleLimits.from_mapping(request["limits"])
        page_size = source["cursor"].get("calendar_page_size", min(limits.max_items_per_page, 200))
        require(page_size <= limits.max_items_per_page, "limit")
        adapter = GoogleCalendarAdapter(
            connection, source_id, api=getattr(manager, "calendar_api", None)
        )
        adapter.limits = replace(
            limits,
            max_items_per_page=page_size,
            max_json_bytes=min(limits.max_json_bytes, MAX_PAGE_BYTES),
        )
        host, intake = ProductivityConnectors(manager.store), ProductivityIntake(manager.store)
        scheduled = job.get("reason") in {"scheduled", "coalesced", "catch_up"}
        authority = host.authority(source_id, "calendar_read", scheduled=scheduled)
        binding = {**adapter._initial, "authority_sha256": authority["sha256"]}
        generations = ProductivityGenerations(manager.store, source_id)
        state = generations.prepare(binding, page_size)
        adapter.sync_token = state["base_checkpoint"]
        write_run("running")
        for _page in range(limits.max_pages_per_run):
            check_active()
            if (
                _page
                and limits.max_items_per_run - progress["processed"] - progress["skipped"]
                < page_size
            ):
                break
            require(
                host.authority(source_id, "calendar_read", scheduled=scheduled) == authority,
                "stale",
            )
            identity = manager.store.read_canonical("connector-instances", authority["identity_id"])
            canonical_source = manager.store.read_canonical("sources", source_id)
            check_active()
            page = adapter.read_page(
                identity=identity,
                source=canonical_source,
                cursor=state["page_token"],
                credential=None,
                check_active=check_active,
            )
            check_active()
            preview = host.page_preview(
                source_id,
                "calendar_read",
                page,
                expected_authority=authority["sha256"],
                scheduled=scheduled,
            )
            generations.check_page(state, preview)
            check_active()
            # The ordinary scheduler owns the outer Instance lifecycle barrier.
            result = intake.import_page_locked(
                preview, cancelled=cancelled, recheck=adapter.recheck
            )
            progress["processed"] += sum(row["status"] == "imported" for row in result["results"])
            progress["skipped"] += sum(row["status"] == "unchanged" for row in result["results"])
            require(
                progress["processed"] + progress["skipped"] <= limits.max_items_per_run, "limit"
            )
            with host.connectors.policy_commit_guard(purpose="google-calendar-checkpoint"):
                require(not cancelled(), "cancelled")
                require(
                    host.authority(source_id, "calendar_read", scheduled=scheduled) == authority,
                    "stale",
                )
                adapter.recheck()
                current = manager.sources.source_record(source_id)
                now, complete = utc_now(), page.next_cursor is None
                updated = {
                    **current,
                    "cursor": {
                        **current["cursor"],
                        "provider_cursor": page.next_cursor,
                        "page_ordinal": 0 if complete else state["pages"] + 1,
                        "calendar_page_size": page_size,
                        "page_fingerprints": [],
                        "resync_required": False,
                        "reset_origin": None,
                        "last_attempt_at": now,
                        "last_success_at": now,
                        "last_status": "complete" if complete else "checkpointed",
                    },
                    "health": {
                        "status": "ready",
                        "code": "google_read_succeeded",
                        "checked_at": now,
                    },
                    "updated_at": now,
                }
                source_path = (
                    (manager.sources.sources / (source_id + ".json"))
                    .relative_to(manager.store.paths.root)
                    .as_posix()
                )
                state = generations.publish_page(
                    state, preview, result, metadata=[(source_path, updated)]
                )
            if checkpoint is not None:
                checkpoint(progress)
            if complete:
                break
        status = "completed" if state["status"] == "completed" else "continuation_available"
        write_run(status)
        return progress
    except ProductivityError as error:
        if error.code in {"cursor_invalidated", "cursor_loop"}:
            failure = GoogleCursorInvalidated()
        else:
            code = {
                "cancelled": "google_cancelled",
                "stale": "google_input_changed",
                "consent_required": "google_input_changed",
                "limit": "google_backfill_limit_exceeded",
                "deadline": "google_retryable_failure",
                "authorization_required": "google_authorization_required",
            }.get(error.code, "google_payload_invalid")
            failure = GoogleContractError(code, "Calendar read did not complete")
        write_run("failed", [failure.code])
        raise failure from None
    except GoogleContractError as error:
        write_run("failed", [error.code])
        raise
