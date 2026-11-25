"""Public whitelisted endpoints the offline-first React Native app talks to.

  POST /api/method/nppos.sync_api.login       {email, password}
  POST /api/method/nppos.sync_api.sync_pull   {cursors}
  POST /api/method/nppos.sync_api.sync_push   {client_ref, created_at, payload}

Design notes:
  * Idempotency is load-bearing — a lost response makes the device re-push the
    same row. Entitlement Redemption and Stock Entry carry the device's
    client_ref in a unique Data field (nppos/install.py) and a re-push returns
    the existing document. POS Opening/Closing Entry need no field: the shift is
    its own key (one cashier + profile + start time → one opening; one opening →
    one closing). See sync_handlers for both paths.
  * Every push is recorded in the POS Sync Ledger (``sync_ledger``) BEFORE it
    is attempted, and the ledger row — keyed by client_ref — is the idempotency
    check for every kind. A push answers (HTTP 200) with one of:
      {"status": "accepted", server_name, related, ledger}
      {"status": "needs_review", reason, ledger}  — any failure, parked in the
          desk for an admin to Retry / Force post / Reject
      {"status": "rejected", reason, ledger}      — an admin rejected it (final)
    Only transient DB failures (deadlock, lock timeout) bubble as 5xx so the
    device backs off and retries.
  * Only voucher flows exist: cash_payment and goods_issue are ALWAYS
    Entitlement Redemptions. There is no beneficiary/DO/project pull — the agent
    works vouchers, grouped by the agent-scoped ADA (assignments).

Heavy lifting lives in the sibling modules: ``sync_pull`` builds the delta-pull
payload and ``sync_handlers`` applies the push transactions; ``sync_utils``
holds the shared helpers.
"""

import frappe
from frappe import _

from . import sync_ledger
from .sync_pull import build_pull_payload
from .sync_utils import (
    ADMIN_ROLES,
    agent_pos_profiles,
    employee_for,
    parse,
)


@frappe.whitelist(allow_guest=True)
def login(email=None, password=None):
    """Validate credentials, (re)issue an API key/secret, return the agent
    profile and their distribution-enabled POS profiles.

    Args:
        email: user email.
        password: user password.

    Returns:
        dict: token (api_key:api_secret), agent profile and pos_profiles.

    Raises:
        frappe.AuthenticationError: invalid/disabled credentials.
    """
    from frappe.utils.password import check_password

    if not email or not password:
        raise frappe.AuthenticationError(_("Email and password are required."))

    try:
        check_password(email, password)
    except frappe.AuthenticationError:
        raise frappe.AuthenticationError(_("Invalid email or password."))

    user = frappe.get_doc("User", email)
    if not user.enabled:
        raise frappe.AuthenticationError(_("This account is disabled."))

    # (Re)issue keys. generate_keys() core helper requires System Manager, so we
    # replicate its logic and save with ignore_permissions.
    if not user.api_key:
        user.api_key = frappe.generate_hash(length=15)
    api_secret = frappe.generate_hash(length=15)
    user.api_secret = api_secret
    user.save(ignore_permissions=True)
    frappe.db.commit()

    roles = set(frappe.get_roles(email))
    role = "admin" if roles & ADMIN_ROLES else "agent"

    employee = employee_for(email)
    pos_profiles = agent_pos_profiles(email, employee)
    warehouse_code = pos_profiles[0]["warehouse"] if len(pos_profiles) == 1 else ""

    return {
        "token": f"{user.api_key}:{api_secret}",
        "agent": {
            "id": employee or email,
            "name": user.full_name or email,
            "email": email,
            "warehouse_code": warehouse_code,
            "role": role,
            "region": (
                frappe.db.get_value("Employee", employee, "branch") or ""
                if employee
                else ""
            ),
        },
        "pos_profiles": pos_profiles,
    }


@frappe.whitelist()
def sync_pull(cursors=None, client=None):
    """Delta-pull the authenticated agent's slice (vouchers, stock, profiles).

    Args:
        cursors: dict of collection → last-sync timestamp (optional).
        client: "mobile" for the React Native app — skips the full voucher
            document the nppos web POS needs but the mobile app never reads.

    Returns:
        dict: assignments, vouchers, hampers, agent_stock, pos_profiles, cursors.
    """
    cursors = parse(cursors)
    return build_pull_payload(cursors, include_doc=client != "mobile")


@frappe.whitelist()
def sync_push(client_ref=None, created_at=None, payload=None):
    """Apply one queued business transaction from the device outbox.

    Args:
        client_ref: idempotency key carried by every pushed doc.
        created_at: device ISO-8601 timestamp for the transaction.
        payload: dict/JSON-string describing the transaction (`kind` dispatches).

    Returns:
        dict: {"status": "accepted" | "needs_review" | "rejected", ...} — see
        the module docstring.

    Raises:
        frappe.ValidationError: no client_ref (nothing to key the ledger on).
    """
    if not client_ref:
        frappe.throw(_("client_ref is required."))
    return sync_ledger.push(client_ref, created_at, parse(payload))
