"""Push handlers for the NPPOS offline sync API.

Each handler applies a single queued business transaction from the device
outbox, and every handler is safe to call twice — the device re-pushes the same
row whenever a response is lost after the server already committed.
"""

import frappe
from frappe import _
from frappe.utils import nowdate

from .sync_utils import (
    accepted,
    agent_pos_profiles,
    default_company,
    default_mode_of_payment,
    employee_for,
    existing,
    rejected,
    server_dt,
)


def _close_stale_openings(pos_profile, user):
    """ERPNext refuses a new POS Opening Entry while one is still Open for the
    same profile OR user (POSOpeningEntry.check_open_pos_exists /
    check_user_already_assigned).

    Only THIS user's Open entries are orphans we may close: an agent can't hold
    two sessions at once, so one still Open is left over from a previous run
    (e.g. the device wiped its local session before the close synced). We CLOSE
    those with a proper POS Closing Entry (preserving the audit trail) so the new
    opening can submit; cancelling is only a last-ditch fallback.

    Another user's Open entry on the same profile is THEIR live shift and is
    never touched — the opening is refused instead, naming who holds it."""
    for name in frappe.get_all(
        "POS Opening Entry", filters={"user": user, "status": "Open"}, pluck="name"
    ):
        _auto_close_orphan(name)

    held = frappe.db.get_value(
        "POS Opening Entry",
        {"pos_profile": pos_profile, "status": "Open", "user": ["!=", user]},
        ["name", "user"],
        as_dict=True,
    )
    if held:
        frappe.throw(
            _(
                "POS Profile {0} already has an open session by {1} ({2}). "
                "They must close it before another session can open on this profile."
            ).format(pos_profile, held.user, held.name),
            title=_("POS Profile In Use"),
        )


def _auto_close_orphan(opening_name):
    """Close an abandoned session at its opening float (no counted-cash info is
    available for an orphan, so expected == closing == opening, difference 0)."""
    opening = frappe.get_doc("POS Opening Entry", opening_name)
    doc = frappe.new_doc("POS Closing Entry")
    doc.pos_opening_entry = opening_name
    doc.pos_profile = opening.pos_profile
    doc.company = opening.company
    doc.user = opening.user
    doc.period_start_date = opening.period_start_date
    doc.period_end_date = frappe.utils.now_datetime()
    doc.posting_date = nowdate()
    for bd in opening.balance_details:
        amt = bd.opening_amount or 0
        doc.append(
            "payment_reconciliation",
            {
                "mode_of_payment": bd.mode_of_payment,
                "opening_amount": amt,
                "expected_amount": amt,
                "closing_amount": amt,
                "difference": 0,
            },
        )
    try:
        doc.insert(ignore_permissions=True)
        doc.submit()  # on_submit flips the opening to "Closed"
    except Exception:
        # NEVER cancel a real opening — that destroys the shift's audit trail.
        frappe.db.set_value("POS Opening Entry", opening_name, "status", "Closed")


def _opening_from_same_push(payload, created_at):
    """The POS Opening Entry this exact push already created, or None."""
    return frappe.db.get_value(
        "POS Opening Entry",
        {
            "pos_profile": payload["posProfile"],
            "user": frappe.session.user,
            "period_start_date": server_dt(created_at),
            "docstatus": 1,
        },
        "name",
    )


def push_pos_opening(client_ref, created_at, payload):
    """Create + submit a POS Opening Entry from the device. Return the entry it already created on a retry."""
    already = _opening_from_same_push(payload, created_at)
    if already:
        return accepted(already)

    profile_name = payload["posProfile"]
    # Only a profile this user is assigned to — the exact set the device is
    # given at login/pull (agent_pos_profiles: distribution-enabled, not
    # disabled, and the user on its applicable-users table when it has one).
    # ERPNext's own checks don't cover this, so a profile left on a shared
    # device by another user could otherwise be opened.
    user = frappe.session.user
    if profile_name not in {p["id"] for p in agent_pos_profiles(user, employee_for(user))}:
        frappe.throw(
            _("You are not assigned to POS Profile {0}.").format(profile_name),
            title=_("POS Profile Not Assigned"),
        )
    pos_profile = frappe.get_doc("POS Profile", profile_name)
    _close_stale_openings(profile_name, frappe.session.user)
    doc = frappe.new_doc("POS Opening Entry")
    doc.pos_profile = profile_name
    doc.company = pos_profile.company
    doc.user = frappe.session.user
    doc.enable_entitlement_distribution = (
        pos_profile.get("enable_entitlement_distribution") or 0
    )
    doc.period_start_date = server_dt(created_at)
    doc.posting_date = nowdate()
    doc.append(
        "balance_details",
        {
            "mode_of_payment": default_mode_of_payment(profile_name),
            "opening_amount": payload.get("openingFloat") or 0,
        },
    )
    doc.insert(ignore_permissions=True)
    doc.submit()
    return accepted(doc.name)


def _attach_photo(doctype, name, photo):
    """Attach the shift's close-out photo (a signed sheet or fingerprint slip
    the agent captures on the device) to the closing entry.

    Never fatal: a bad image must not strand an agent who can't end their shift,
    and the closing entry is the record that matters. Skips if this doc already
    carries an attachment, so a re-push after a lost response doesn't duplicate.
    """
    if not photo or not photo.get("data"):
        return
    try:
        if frappe.db.exists(
            "File", {"attached_to_doctype": doctype, "attached_to_name": name}
        ):
            return
        frappe.get_doc(
            {
                "doctype": "File",
                "file_name": photo.get("name") or f"{name}-close-out.jpg",
                "attached_to_doctype": doctype,
                "attached_to_name": name,
                "is_private": 1,
                "content": photo["data"],  # base64 (data-URI prefix tolerated)
                "decode": True,
            }
        ).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(
            title="NPPOS: closing entry photo attach failed",
            message=frappe.get_traceback(),
        )


def push_pos_closing(client_ref, created_at, payload):
    """Create + submit a POS Closing Entry from the device. Return the entry it already created on a retry."""
    session = payload.get("session")
    opening_name = frappe.db.get_value("POS Opening Entry", session, "name")
    if not opening_name:
        return rejected(_("Opening entry not found for this session."))

    already = frappe.db.get_value(
        "POS Closing Entry",
        {"pos_opening_entry": opening_name, "docstatus": 1},
        "name",
    )
    if already:
        # A retry may be carrying the photo whose first push never landed.
        _attach_photo("POS Closing Entry", already, payload.get("photo"))
        return accepted(already)

    opening = frappe.get_doc("POS Opening Entry", opening_name)

    doc = frappe.new_doc("POS Closing Entry")
    doc.pos_opening_entry = opening_name
    doc.pos_profile = opening.pos_profile
    doc.company = opening.company
    doc.user = opening.user
    doc.period_start_date = opening.period_start_date
    doc.period_end_date = server_dt(created_at)
    doc.posting_date = nowdate()
    doc.append(
        "payment_reconciliation",
        {
            "mode_of_payment": default_mode_of_payment(opening.pos_profile),
            "opening_amount": payload.get("openingFloat") or 0,
            "expected_amount": payload.get("expectedCash") or 0,
            "closing_amount": payload.get("countedCash") or 0,
            "difference": payload.get("difference") or 0,
        },
    )
    doc.insert(ignore_permissions=True)
    _attach_photo(doc.doctype, doc.name, payload.get("photo"))
    doc.submit()
    return accepted(doc.name)


def _redeem_voucher(client_ref, payload, entitlement_type):
    """Voucher flow → Entitlement Redemption (insert+submit); its controller
    auto-creates the Payment Entry (Cash) or Stock Entry (Goods) — we do not
    create those separately. Idempotent on client_ref (unique field installed on
    Entitlement Redemption). Supports partial redemption: the device sends the
    actual amount/qty (≤ the voucher's)."""
    existing_doc = existing("Entitlement Redemption", client_ref)
    if existing_doc:
        return accepted(existing_doc, related={"entitlement_redemption": existing_doc})

    voucher_no = payload["voucherNo"]  # == Entitlement Voucher name
    ev = frappe.get_doc("Entitlement Voucher", voucher_no)

    # A voucher assigned to an agent is theirs alone — another agent working the
    # same warehouse must not redeem it (the device refuses too; this is the
    # server half, for an outdated device). Unassigned vouchers stay open to
    # any agent on the warehouse. An admin's Force post overrides it.
    if ev.agent and not frappe.flags.get("nppos_force_post"):
        me = employee_for(frappe.session.user)
        if me != ev.agent:
            frappe.throw(
                _("Entitlement Voucher {0} is assigned to {1}; only they can redeem it.").format(
                    voucher_no,
                    frappe.db.get_value("Employee", ev.agent, "employee_name") or ev.agent,
                ),
                title=_("Assigned To Another Agent"),
            )

    red = frappe.new_doc("Entitlement Redemption")
    red.entitlement_voucher = voucher_no
    red.entitlement_type = entitlement_type
    red.posting_date = nowdate()
    red.client_ref = client_ref
    red.sync_status = "Synced"  # created via the offline push flow
    # copy descriptive/accounting context from the voucher
    for field in (
        "party_type",
        "party",
        "company",
        "project",
        "cost_center",
        "currency",
        "agent",
        "merchant",
        "warehouse",
        "item",
        "bom",
        "uom",
        "rate",
        "paid_from",
        "paid_to",
        "bank_account",
        "party_bank_account",
    ):
        val = ev.get(field)
        if val:
            red.set(field, val)
    # Goods draw from the session profile's warehouse if the device sent one.
    if entitlement_type == "Goods" and payload.get("warehouse"):
        red.warehouse = payload["warehouse"]
    if payload.get("posSession"):
        # Both apps send the POS Opening Entry's document name (the device
        # resolves its local session id before pushing). Stamping the opening
        # entry itself is what makes the redemption addressable by shift — the
        # POS Closing Entry autofills its Linked Redemptions table from the
        # submitted redemptions sharing its pos_opening_entry
        # (nppos/overrides/pos_closing_entry.py), so without this the table
        # comes out empty.
        opening = frappe.db.get_value(
            "POS Opening Entry",
            payload["posSession"],
            ["name", "pos_profile"],
            as_dict=True,
        )
        if opening:
            red.pos_opening_entry = opening.name
            if opening.pos_profile:
                red.pos_profile = opening.pos_profile
    if entitlement_type == "Cash":
        red.amount = payload.get("amount") or ev.amount
    else:
        red.qty = payload.get("qty") or ev.qty
        if ev.qty and red.qty and red.qty != ev.qty:
            red.amount = (ev.rate or 0) * red.qty or (ev.amount or 0) * red.qty / ev.qty
        else:
            red.amount = ev.amount

    red.insert(ignore_permissions=True)
    red.submit()

    # The doc the controller spun off (Payment Entry or Stock Entry).
    spawn_dt = "Payment Entry" if entitlement_type == "Cash" else "Stock Entry"
    spawned = frappe.db.get_value(
        spawn_dt, {"entitlement_redemption": red.name}, "name"
    )
    related = {"entitlement_redemption": red.name}
    if spawned:
        related["payment_entry" if entitlement_type == "Cash" else "stock_entry"] = (
            spawned
        )
    return accepted(spawned or red.name, related=related)


def push_cash_payment(client_ref, created_at, payload):
    """Idempotently apply a cash entitlement redemption."""
    if not payload.get("voucherNo"):
        return rejected(_("Cash payment is missing a voucher."))
    return _redeem_voucher(client_ref, payload, entitlement_type="Cash")


def push_goods_issue(client_ref, created_at, payload):
    """Idempotently apply a goods entitlement redemption."""
    if not payload.get("voucherNo"):
        return rejected(_("Goods issue is missing a voucher."))
    return _redeem_voucher(client_ref, payload, entitlement_type="Goods")


def push_stock_adjustment(client_ref, created_at, payload):
    """Idempotently create + submit a Material Issue Stock Entry."""
    existing_doc = existing("Stock Entry", client_ref)
    if existing_doc:
        return accepted(existing_doc)

    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Material Issue"
    se.company = default_company()
    se.client_ref = client_ref
    se.append(
        "items",
        {
            "item_code": payload["hamper"],
            "qty": payload["qty"],
            "s_warehouse": payload["warehouse"],
            "allow_zero_valuation_rate": 1,
            "conversion_factor": 1,
        },
    )
    se.insert(ignore_permissions=True)
    se.submit()
    return accepted(se.name)


# Dispatch table for sync_push payload `kind`s.
HANDLERS = {
    "pos_opening": push_pos_opening,
    "pos_closing": push_pos_closing,
    "cash_payment": push_cash_payment,
    "goods_issue": push_goods_issue,
    "stock_return": push_stock_adjustment,
    "stock_damaged": push_stock_adjustment,
}
