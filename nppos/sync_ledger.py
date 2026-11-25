"""POS Sync Ledger — every transaction a mobile POS device pushes, and its fate.

Flow for one push (``record`` → ``process``):

1. The ledger row is created (or found) by the device's ``client_ref`` and
   COMMITTED before anything is attempted, so the desk sees the transaction
   even if posting it crashes the request.
2. A row that already settled answers the device straight from the ledger —
   that is the idempotency check for every kind (a re-push after a lost
   response never runs a handler twice).
3. Otherwise the kind's handler runs inside a savepoint:
   - success                  → Posted (or Force Posted), linked to its docs;
   - transient DB failure     → stays Pending, attempt counted, error re-raised
                                (5xx) so the device backs off and retries;
   - ANY other failure        → rolled back to the savepoint and parked as
                                Needs Review with the error and traceback.
     Nothing is lost: the payload stays on the row for an admin to Retry,
     Force post or Reject from the desk.
4. The device learns the outcome from the push response and, for later admin
   decisions, from the ``transactions`` collection of its next pull.

Force post bypasses ONLY the voucher rules (status, use limit, validity — see
EntitlementRedemption.update_voucher_status_on_submit). Accounting and stock
truths (payment proof, agent balance, negative stock, disbursement-cycle guard,
permissions) are never bypassed: fix the data, then Retry.
"""

import base64
import json

import frappe
from frappe import _
from frappe.utils import now_datetime

from .sync_handlers import HANDLERS
from .sync_utils import ADMIN_ROLES, employee_for, server_dt

DOCTYPE = "POS Sync Ledger"
SETTLED = ("Posted", "Force Posted", "Rejected")

# Primary business document per kind (what "Posted As" links to).
REFERENCE_DOCTYPE = {
    "cash_payment": "Entitlement Redemption",
    "goods_issue": "Entitlement Redemption",
    "stock_return": "Stock Entry",
    "stock_damaged": "Stock Entry",
    "pos_opening": "POS Opening Entry",
    "pos_closing": "POS Closing Entry",
}

TRANSIENT = (frappe.QueryDeadlockError, frappe.QueryTimeoutError, frappe.InReadOnlyMode)


def _is_transient(e):
    if isinstance(e, TRANSIENT):
        return True
    try:
        return bool(frappe.db.is_deadlocked(e) or frappe.db.is_timedout(e))
    except Exception:
        return False


# ---------------------------------------------------------------- recording


def _context(payload):
    """Denormalised context columns, for list filters and reports. Best-effort:
    a payload naming a voucher that doesn't exist must still be recorded."""
    ctx = {
        "entitlement_voucher": payload.get("voucherNo"),
        "warehouse": payload.get("warehouse"),
        "pos_profile": payload.get("posProfile"),
        "pos_opening_entry": payload.get("posSession") or payload.get("session"),
        "amount": payload.get("amount") or payload.get("expectedCash"),
        "qty": payload.get("qty"),
    }
    if ctx["entitlement_voucher"]:
        ev = frappe.db.get_value(
            "Entitlement Voucher",
            ctx["entitlement_voucher"],
            ["project", "warehouse", "amount"]
            + (["disbursement_order"] if _has_field("Entitlement Voucher", "disbursement_order") else []),
            as_dict=True,
        )
        if ev:
            ctx["project"] = ev.project
            ctx["warehouse"] = ctx["warehouse"] or ev.warehouse
            ctx["disbursement_order"] = ev.get("disbursement_order")
    if ctx["pos_opening_entry"] and not ctx["pos_profile"]:
        ctx["pos_profile"] = frappe.db.get_value(
            "POS Opening Entry", ctx["pos_opening_entry"], "pos_profile"
        )
    if ctx["pos_profile"] and not ctx["warehouse"]:
        ctx["warehouse"] = frappe.db.get_value("POS Profile", ctx["pos_profile"], "warehouse")
    return {k: v for k, v in ctx.items() if v not in (None, "")}


def _has_field(doctype, fieldname):
    return frappe.get_meta(doctype).has_field(fieldname)


def _split_photo(payload):
    """The close-out photo is base64 — keep it out of the JSON column and
    attach it to the ledger row instead, so Retry can still send it."""
    photo = payload.get("photo")
    if not (isinstance(photo, dict) and photo.get("data")):
        return payload, None
    stored = dict(payload)
    stored["photo"] = {k: v for k, v in photo.items() if k != "data"}
    stored["photo"]["stored_on_ledger"] = 1
    return stored, photo


def _attach(ledger_name, photo):
    try:
        frappe.get_doc(
            {
                "doctype": "File",
                "file_name": photo.get("name") or f"{ledger_name}-close-out.jpg",
                "attached_to_doctype": DOCTYPE,
                "attached_to_name": ledger_name,
                "is_private": 1,
                "content": photo["data"],
                "decode": True,
            }
        ).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(title="NPPOS: ledger photo attach failed", message=frappe.get_traceback())


def _payload_for_run(ledger):
    """The payload as the handler expects it — photo data re-hydrated from the
    ledger's attachment when it was split off at record time."""
    payload = json.loads(ledger.payload) if isinstance(ledger.payload, str) else (ledger.payload or {})
    photo = payload.get("photo")
    if isinstance(photo, dict) and photo.get("stored_on_ledger") and not photo.get("data"):
        file_url = frappe.db.get_value(
            "File", {"attached_to_doctype": DOCTYPE, "attached_to_name": ledger.name}, "name"
        )
        if file_url:
            content = frappe.get_doc("File", file_url).get_content()
            if isinstance(content, str):
                content = content.encode()
            payload["photo"] = {
                "name": photo.get("name"),
                "mime": photo.get("mime"),
                "data": base64.b64encode(content).decode(),
            }
        else:
            payload.pop("photo", None)
    return payload


def record(client_ref, created_at, payload):
    """Get-or-create the ledger row for this push and COMMIT it, so the
    transaction is visible in the desk whatever happens next."""
    if frappe.db.exists(DOCTYPE, client_ref):
        return frappe.get_doc(DOCTYPE, client_ref)

    stored, photo = _split_photo(payload)
    user = frappe.session.user
    doc = frappe.new_doc(DOCTYPE)
    doc.update(
        {
            "client_ref": client_ref,
            "kind": payload.get("kind") if payload.get("kind") in REFERENCE_DOCTYPE else None,
            "status": "Pending",
            "user": user,
            "employee": employee_for(user),
            "device_created_at": server_dt(created_at),
            "received_at": now_datetime(),
            "attempts": 0,
            "payload": json.dumps(stored, indent=1, default=str),
            **_context(payload),
        }
    )
    # Record whatever the device sent, even if it names a voucher/profile
    # that doesn't exist — that is exactly the kind of row an admin must see.
    doc.flags.ignore_links = True
    doc.flags.ignore_permissions = True
    doc.insert()
    if photo:
        _attach(doc.name, photo)
    frappe.db.commit()
    return doc


# --------------------------------------------------------------- processing


def process(ledger, force=False):
    """Run the ledger row's handler once. Leaves the row Posted / Force Posted
    / Needs Review (or Pending + re-raise on a transient failure)."""
    payload = _payload_for_run(ledger)
    kind = payload.get("kind")
    handler = HANDLERS.get(kind)

    ledger.attempts = (ledger.attempts or 0) + 1
    ledger.last_attempt_at = now_datetime()

    if not handler:
        return _park(ledger, _("Unknown payload kind: {0}").format(kind), "UnknownKind")

    # Always run as the agent who recorded it: an admin's Retry must create the
    # POS Opening Entry for the agent, find the same duplicates, and hit the
    # same permission checks the original push did.
    caller = frappe.session.user
    if ledger.user and ledger.user != caller:
        frappe.set_user(ledger.user)

    frappe.flags.nppos_force_post = bool(force)
    frappe.flags.nppos_transaction_date = ledger.device_created_at
    frappe.db.savepoint("ledger_push")
    try:
        result = handler(ledger.client_ref, str(ledger.device_created_at or ""), payload)
    except Exception as e:
        frappe.db.rollback(save_point="ledger_push")
        frappe.local.message_log = []  # the failed attempt's popups aren't the answer
        _restore(caller)
        if _is_transient(e):
            ledger.error = str(e) or e.__class__.__name__
            ledger.error_type = e.__class__.__name__
            _save(ledger)
            frappe.db.commit()
            raise
        return _park(ledger, str(e) or _("Rejected by the server."), e.__class__.__name__, frappe.get_traceback())
    finally:
        frappe.flags.nppos_force_post = False
        frappe.flags.nppos_transaction_date = None
    _restore(caller)

    if result.get("status") != "accepted":
        # A handler's own refusal (missing voucher, unknown opening…).
        return _park(ledger, result.get("reason") or _("Rejected by the server."), "Refused")

    related = result.get("related") or {}
    ledger.status = "Force Posted" if force else "Posted"
    ledger.reference_doctype = REFERENCE_DOCTYPE.get(kind)
    ledger.reference_name = related.get("entitlement_redemption") or result.get("server_name")
    ledger.related = json.dumps(related) if related else None
    if kind == "pos_opening":
        ledger.pos_opening_entry = result.get("server_name")
    ledger.error = None
    ledger.error_type = None
    ledger.traceback = None
    _save(ledger)
    return response(ledger, server_name=result.get("server_name"), related=related)


def _restore(caller):
    if frappe.session.user != caller:
        frappe.set_user(caller)


def _park(ledger, reason, error_type, traceback=None):
    ledger.error = reason
    ledger.error_type = error_type
    ledger.traceback = traceback
    if ledger.kind == "pos_opening":
        # Opening is online-only and immediate: on refusal the device rolls the
        # shift back on the spot and the agent opens a new one. Nothing is left
        # to resolve — a later Retry would only create an orphan Opening Entry —
        # so it is recorded as settled, with the reason, not queued for review.
        ledger.status = "Rejected"
    else:
        ledger.status = "Needs Review"
    _save(ledger)
    return response(ledger)


def _save(ledger):
    ledger.flags.ignore_links = True
    ledger.flags.ignore_permissions = True
    ledger.save()


def response(ledger, server_name=None, related=None):
    """The device-facing answer for a ledger row in its current state."""
    if ledger.status in ("Posted", "Force Posted"):
        if related is None and ledger.related:
            related = json.loads(ledger.related) if isinstance(ledger.related, str) else ledger.related
        related = related or {}
        server_name = server_name or (
            related.get("payment_entry") or related.get("stock_entry") or ledger.reference_name
        )
        out = {"status": "accepted", "server_name": server_name, "ledger": ledger.name}
        if related:
            out["related"] = related
        return out
    if ledger.status == "Rejected":
        return {
            "status": "rejected",
            "reason": ledger.resolution_note or ledger.error or _("Rejected by an admin."),
            "ledger": ledger.name,
        }
    return {
        "status": "needs_review",
        "reason": ledger.error or _("Waiting for admin review."),
        "ledger": ledger.name,
    }


def push(client_ref, created_at, payload):
    """sync_push entry point: record, then answer from the ledger or run once."""
    ledger = record(client_ref, created_at, payload)
    if ledger.status in SETTLED or ledger.status == "Needs Review":
        # Settled → idempotent replay. Needs Review → only an admin re-runs it.
        return response(ledger)
    return process(ledger)


# ------------------------------------------------------------ admin actions


def _admin_ledger(name, allowed=("Needs Review", "Pending")):
    frappe.only_for(list(ADMIN_ROLES))
    ledger = frappe.get_doc(DOCTYPE, name)
    if ledger.status not in allowed:
        frappe.throw(_("{0} is {1} — nothing to resolve.").format(name, ledger.status))
    return ledger


def _resolve(ledger, action, note):
    ledger.resolution = action
    ledger.resolution_note = note
    ledger.resolved_by = frappe.session.user
    ledger.resolved_at = now_datetime()


@frappe.whitelist()
def retry(name):
    """Re-run the transaction normally (after the admin fixed the data)."""
    ledger = _admin_ledger(name)
    _resolve(ledger, "Retry", None)
    out = process(ledger)
    return {"status": ledger.status, "error": ledger.error, "response": out}


@frappe.whitelist()
def force_post(name, reason):
    """Post it overriding the voucher rules (status, use limit, validity)."""
    if not (reason or "").strip():
        frappe.throw(_("A reason is required to force post."))
    ledger = _admin_ledger(name)
    _resolve(ledger, "Force Post", reason.strip())
    out = process(ledger, force=True)
    return {"status": ledger.status, "error": ledger.error, "response": out}


@frappe.whitelist()
def reject(name, reason):
    """Void it: nothing is posted; the device shows it as rejected and the
    voucher's uses are given back on its next pull."""
    if not (reason or "").strip():
        frappe.throw(_("A reason is required to reject."))
    ledger = _admin_ledger(name)
    _resolve(ledger, "Reject", reason.strip())
    ledger.status = "Rejected"
    _save(ledger)
    return {"status": ledger.status}
