"""Delta-pull builder for the NPPOS offline sync API.

Builds the payload the agent's device receives from ``sync_pull``: assignments
(ADA), vouchers with folded entitlement state, hampers (BOM-expanded) and agent
stock levels, all scoped to the agent's distribution-enabled POS profile
warehouses. Idempotent — the device upserts what it receives.
"""

import frappe
import json

from frappe.utils import add_days, get_datetime, getdate, now, nowdate

from .sync_settings import max_uses_for, pos_settings
from .sync_utils import COLLECTIONS, WAREHOUSES_CURSOR, agent_pos_profiles, employee_for

# Ledger kinds that are device transactions (rows in the app's activity list).
# Session open/close are tracked in the ledger too, but the device keeps those
# in its own sessions table.
TRANSACTION_KINDS = ["cash_payment", "goods_issue", "stock_return", "stock_damaged"]
LEDGER_TO_DEVICE_STATUS = {
    "Pending": "pending",
    "Posted": "synced",
    "Force Posted": "synced",
    "Needs Review": "needs_review",
    "Rejected": "rejected",
}


def _voucher_status(v, is_goods, agg, max_uses):
    """Derive the app-facing status (active | partially_redeemed | redeemed |
    expired) from validity + redemptions.

    Entitlement Redemption DOES maintain the voucher's Select `status` on
    submit/cancel now, but the derived value is still what we send: it also
    folds in expiry (nothing flips a voucher to Expired on its valid_to) and the
    configured use limit, neither of which the stored status reflects."""
    from frappe.utils import getdate, nowdate

    if v.valid_to and getdate(v.valid_to) < getdate(nowdate()):
        return "expired"
    total = (v.qty or 0) if is_goods else (v.amount or 0)
    done = agg["qty"] if is_goods else agg["amount"]
    if agg["uses"] >= max_uses or (total and done >= total):
        return "redeemed"
    if agg["uses"] > 0:
        return "partially_redeemed"
    return "active"


def _default_bom(item_code):
    """The item's default active BOM, or None."""
    return frappe.db.get_value(
        "BOM", {"item": item_code, "is_default": 1, "is_active": 1}, "name"
    )


def _hamper_for(item_code):
    """Represent an item as a hamper. If it has a default BOM, expand its
    components; otherwise it's a single-line hamper (the item itself)."""
    item_name = frappe.db.get_value("Item", item_code, "item_name") or item_code
    bom = _default_bom(item_code)
    items = []
    if bom:
        for bi in frappe.get_all(
            "BOM Item",
            filters={"parent": bom},
            fields=["item_name", "stock_uom", "qty"],
            order_by="idx",
        ):
            items.append(
                {
                    "item_name": bi.item_name,
                    "unit": bi.stock_uom or "",
                    "qty_per_household": bi.qty or 0,
                }
            )
    if not items:
        items = [{"item_name": item_name, "unit": "", "qty_per_household": 1}]
    return {"id": item_code, "name": item_name, "items": items, "bom_id": bom}


def _bom_payload(bom_name):
    """A BOM and its components, as the device stores them.

    The voucher now names its own BOM (Entitlement Voucher.bom), so the hamper
    an agent hands over is the BOM's component list — NOT necessarily the item's
    default BOM. `quantity` is what the component quantities are stated per (a
    BOM that yields 1 hamper has quantity 1).
    """
    bom = frappe.db.get_value(
        "BOM", bom_name, ["name", "item", "item_name", "quantity", "uom"], as_dict=True
    )
    if not bom:
        return None
    items = frappe.get_all(
        "BOM Item",
        filters={"parent": bom.name},
        fields=["item_code", "item_name", "uom", "stock_uom", "qty"],
        order_by="idx",
    )
    return {
        "id": bom.name,
        "item_code": bom.item,
        "item_name": bom.item_name or bom.item,
        "quantity": bom.quantity or 1,
        "uom": bom.uom or "",
        "items": [
            {
                "item_code": i.item_code,
                "item_name": i.item_name or i.item_code,
                "unit": i.uom or i.stock_uom or "",
                "qty": i.qty or 0,
            }
            for i in items
        ],
    }


def _beneficiaries(party_names):
    """The Beneficiary records behind the vouchers being returned.

    Agents need enough to confirm they're facing the right person at issue time
    (name, ID number, status) — never the full case file. Beneficiary lives in
    aigt_hdr, so a site without it simply gets an empty list.
    """
    if not party_names or not frappe.db.exists("DocType", "Beneficiary"):
        return []
    rows = frappe.get_all(
        "Beneficiary",
        filters={"name": ["in", list(party_names)]},
        fields=[
            "name",
            "full_name",
            "id_number",
            "status",
            "phone_number",
            "household_size",
            "beneficiary_type",
            "district",
        ],
    )
    return [
        {
            "id": r.name,
            "full_name": r.full_name or r.name,
            "id_number": r.id_number or None,
            "status": r.status or None,
            "phone": r.phone_number or None,
            "household_size": r.household_size or 0,
            "beneficiary_type": r.beneficiary_type or None,
            "district": r.district or None,
        }
        for r in rows
    ]


def _assignments(employee, cursor):
    """The agent-scoped ADA assignments — ALWAYS the full set.

    Every voucher in the pull carries ``assignment_id`` from the project→ADA map,
    which is built from all of the agent's ADAs, and on the device that column
    is a foreign key to ``assignments``. Returning only the delta broke that: a
    voucher sent for the first time (a full warehouse set, a ledger-referenced
    voucher) could name an ADA modified before the cursor that the device never
    received, and the deferred FK check then failed the whole pull at COMMIT
    ("Failed query: commit"). An agent has a handful of ADAs, so the full set is
    cheap — the same reasoning as agent_stock. ``cursor`` is kept for the
    signature only.
    """
    adas_all = []
    if frappe.db.exists("DocType", "Agent Disbursement Assignment"):
        adas_all = frappe.get_all(
            "Agent Disbursement Assignment",
            filters={"agent": employee, "docstatus": 1},
            fields=[
                "name",
                "disbursement_order",
                "project",
                "date",
                "amount_to_disburse",
                "modified",
            ],
        )
    adas = adas_all
    return [
        {
            "id": a.name,
            "agent_id": employee,
            "project": a.project or "",
            "disbursement_order": a.disbursement_order or None,
            "date": str(a.date) if a.date else None,
            "amount_to_disburse": a.amount_to_disburse or 0,
        }
        for a in adas
    ], {a.project: a.name for a in adas_all if a.project}


def _redeemed_totals(voucher_names, warehouses):
    """Aggregated redeemed amount/qty/uses per voucher across the warehouses."""
    redeemed = {}  # voucher name -> {"amount": x, "qty": y, "uses": n}
    if voucher_names:
        for r in frappe.get_all(
            "Entitlement Redemption",
            filters={
                "warehouse": ["in", warehouses],
                "docstatus": 1,
                "entitlement_voucher": ["in", list(voucher_names)],
            },
            fields=["entitlement_voucher", "amount", "qty"],
        ):
            agg = redeemed.setdefault(
                r.entitlement_voucher, {"amount": 0, "qty": 0, "uses": 0}
            )
            agg["amount"] += r.amount or 0
            agg["qty"] += r.qty or 0
            agg["uses"] += 1
    return redeemed


def _vouchers(voucher_names, warehouses, redeemed, project_to_ada, settings, include_doc=True):
    """Serialize the vouchers being returned, folding entitlement state inline."""
    voucher_rows = (
        frappe.get_all(
            "Entitlement Voucher",
            filters={
                "name": ["in", list(voucher_names)],
                "warehouse": ["in", warehouses],
                "docstatus": 1,
            },
            fields=[
                "name",
                "entitlement_type",
                "status",
                "valid_from",
                "valid_to",
                "item",
                "bom",
                "qty",
                "uom",
                "rate",
                "amount",
                "project",
                "warehouse",
                "party_type",
                "party",
                "image",
                "agent",
            ],
        )
        if voucher_names
        else []
    )
    # Who each voucher is assigned to (Employee → name + login). A warehouse is
    # shared by every agent with a profile on it, so the device needs this to
    # tell an agent "assigned to X — only they can redeem it".
    agents = {}
    for emp in {v.agent for v in voucher_rows if v.agent}:
        row = frappe.db.get_value("Employee", emp, ["employee_name", "user_id"], as_dict=True)
        agents[emp] = row or {}
    goods_item_codes = set()
    bom_names = set()
    party_names = set()
    vouchers = []
    for v in voucher_rows:
        is_goods = v.entitlement_type == "Goods"
        agg = redeemed.get(v.name, {"amount": 0, "qty": 0, "uses": 0})
        # Cash and goods have their own configured limits (AIGT HDR Settings ›
        # POS App) — the same number the submit hook enforces.
        max_uses = max_uses_for("Goods" if is_goods else "Cash", settings)
        status = _voucher_status(v, is_goods, agg, max_uses)
        # Full doc so the offline-first web app can reconstruct every field
        # (company, cost_center, paid_from/to, bank_account, etc.) needed to
        # create a redemption locally.
        # (Skipped for the mobile app, which never reads it — it is the bulk of
        # the payload and a get_doc per voucher.)
        full_doc = (
            frappe.get_doc("Entitlement Voucher", v.name).as_dict() if include_doc else None
        )
        vouchers.append(
            {
                "id": v.name,
                "voucher_no": v.name,  # doc name == voucher_number
                "beneficiary_no": v.party or None,
                "entitlement_type": "hamper" if is_goods else "cash",
                "amount": v.amount or 0,
                "hamper_id": v.item if is_goods else None,
                "bom_id": v.bom if is_goods else None,
                "qty": v.qty if is_goods else None,
                "uom": v.uom if is_goods else None,
                "rate": v.rate if is_goods else None,
                "redeemed_amount": agg["amount"],
                "redeemed_qty": agg["qty"],
                "valid_from": str(v.valid_from) if v.valid_from else "",
                "valid_to": str(v.valid_to) if v.valid_to else "",
                "status": status,
                "uses_count": agg["uses"],
                "max_uses": max_uses,
                "project": v.project or "",
                "warehouse": v.warehouse or "",
                # Assigned agent (Employee); null = any agent on this warehouse.
                "agent_id": v.agent or None,
                "agent_name": (agents.get(v.agent) or {}).get("employee_name") or None,
                "agent_user": (agents.get(v.agent) or {}).get("user_id") or None,
                "assignment_id": project_to_ada.get(v.project),
                "image": v.image or None,
            }
        )
        if include_doc:
            vouchers[-1]["doc"] = full_doc  # full Entitlement Voucher document
        if is_goods and v.item:
            goods_item_codes.add(v.item)
        if is_goods and v.bom:
            bom_names.add(v.bom)
        if v.party and v.party_type == "Beneficiary":
            party_names.add(v.party)
    return vouchers, goods_item_codes, bom_names, party_names


def _agent_stock(warehouses, voucher_item_codes=()):
    """Bin levels across the POS-profile warehouses — a FULL snapshot.

    Never scoped to the vouchers in this pull's delta: adding stock in the desk
    touches only the Bin, so a voucher-derived item list starves this collection
    the moment no voucher has changed and the device never sees the new
    quantity. The agent's slice is tiny and the device upserts idempotently, so
    sending it in full every pull is cheap.

    Anything actually holding stock is included, plus the goods items the
    vouchers in this pull name even at zero on-hand — an agent expected to hand
    out an item needs to see that it has run out, not an absent row.
    """
    agent_stock = []
    if warehouses:
        rows = frappe.get_all(
            "Bin",
            filters={"warehouse": ["in", warehouses]},
            fields=["warehouse", "item_code", "actual_qty"],
        )
        wanted = set(voucher_item_codes)
        for bin_row in rows:
            if not (bin_row.actual_qty or 0) and bin_row.item_code not in wanted:
                continue
            agent_stock.append(
                {
                    "warehouse": bin_row.warehouse,
                    "hamper_id": bin_row.item_code,
                    "hamper_name": frappe.db.get_value(
                        "Item", bin_row.item_code, "item_name"
                    )
                    or bin_row.item_code,
                    "bom_id": _default_bom(bin_row.item_code),
                    "on_hand": bin_row.actual_qty or 0,
                    "issued_today": 0,
                    "damaged": 0,
                }
            )
    return agent_stock


def _ledger_transactions(user, cursor, cutoff):
    """This user's POS Sync Ledger rows changed since the cursor (or within the
    history window on a full pull) — the outcome of every transaction they
    pushed, including an admin's later Retry / Force post / Reject."""
    filters = {"user": user, "kind": ["in", TRANSACTION_KINDS]}
    filters["modified"] = [">", get_datetime(cursor)] if cursor else [">=", cutoff]
    rows = frappe.get_all(
        "POS Sync Ledger",
        filters=filters,
        fields=[
            "name", "kind", "status", "error", "resolution", "resolution_note",
            "resolved_by", "resolved_at", "reference_name", "related",
            "entitlement_voucher", "warehouse", "project", "amount", "qty",
            "device_created_at", "pos_opening_entry", "payload", "modified",
        ],
        order_by="modified asc",
    )
    out = []
    for r in rows:
        related = json.loads(r.related) if r.related else {}
        payload = json.loads(r.payload) if r.payload else {}
        out.append(
            {
                "client_ref": r.name,
                "kind": r.kind,
                "status": LEDGER_TO_DEVICE_STATUS.get(r.status, "needs_review"),
                "ledger_status": r.status,
                "reason": r.error,
                "resolution": r.resolution,
                "resolution_note": r.resolution_note,
                "resolved_by": r.resolved_by,
                "resolved_at": str(r.resolved_at) if r.resolved_at else None,
                "server_name": related.get("payment_entry")
                or related.get("stock_entry")
                or r.reference_name,
                "related": related,
                "voucher_no": r.entitlement_voucher,
                "hamper": payload.get("hamper"),
                "warehouse": r.warehouse,
                "project": r.project,
                "amount": r.amount,
                "qty": r.qty,
                "created_at": str(r.device_created_at) if r.device_created_at else None,
                "pos_opening_entry": r.pos_opening_entry,
            }
        )
    return out


def _full_voucher_names(warehouses, cutoff):
    """A full (cursorless) voucher set: every voucher not yet redeemed —
    INCLUDING expired ones, however old, so an agent who scans an expired
    voucher is told "expired on …" instead of "not found" — plus anything
    touched within the history window (recent redemptions). Fully redeemed
    and cancelled vouchers outside the window are what keeps this bounded."""
    if not warehouses:
        return set()
    base = {"warehouse": ["in", warehouses], "docstatus": 1}
    unredeemed = frappe.get_all(
        "Entitlement Voucher",
        # NOT IN the spent states rather than IN the live ones: vouchers
        # submitted before activate-on-submit still carry status "Draft".
        # "Expired" is NOT excluded — expired vouchers are sent on purpose.
        filters={**base, "status": ["not in", ["Redeemed", "Cancelled"]]},
        pluck="name",
    )
    recent = frappe.get_all(
        "Entitlement Voucher",
        filters={**base, "modified": [">=", cutoff]},
        pluck="name",
    )
    return set(unredeemed) | set(recent)


def build_pull_payload(cursors=None, include_doc=True):
    """Build the delta-pull payload for the authenticated agent.

    Most collections are returned in full (the agent's slice is tiny) and the
    device upserts idempotently. Vouchers are delta-filtered per warehouse:

    - a warehouse the device already pulled for → vouchers modified since its
      cursor, plus any voucher touched by a redemption or a ledger decision;
    - a warehouse it has NOT pulled for (first pull, a different user on the
      device, a user newly added to a POS profile) → the bounded full set
      (usable + touched within ``history_days``). Without this, a voucher
      created before the device's cursor would never reach it.

    ``transactions`` carries this user's POS Sync Ledger rows back, so an
    admin's decision on a parked transaction reconciles on the device.

    Args:
        cursors: dict of collection → last-sync timestamp (optional), plus
            ``warehouses`` (the comma-joined set the device last pulled for).
        include_doc: send each voucher's full document (the web POS needs it;
            the mobile app doesn't).

    Returns:
        dict: assignments, vouchers, hampers, agent_stock, pos_profiles,
        beneficiaries, transactions, pos_settings, cursors.
    """
    cursors = cursors or {}
    user = frappe.session.user
    employee = employee_for(user)
    stamp = now()
    settings = pos_settings()
    cutoff = add_days(nowdate(), -max(1, int(settings.get("history_days") or 30)))

    t_cursor = cursors.get("transactions")
    transactions = _ledger_transactions(user, t_cursor, cutoff)

    pos_profiles = agent_pos_profiles(user, employee)
    # Filter data by the POS profile's warehouse(s) — NOT by user/employee.
    warehouses = sorted({p["warehouse"] for p in pos_profiles if p["warehouse"]})
    out_cursors = {k: stamp for k in COLLECTIONS}
    out_cursors[WAREHOUSES_CURSOR] = ",".join(warehouses)

    empty = {
        "assignments": [],
        "vouchers": [],
        "boms": [],
        "hampers": [],
        "agent_stock": [],
        "pos_profiles": [],
        "beneficiaries": [],
        "transactions": transactions,
        "pos_settings": settings,
        "cursors": out_cursors,
    }
    # If the user has no distribution-enabled profile/warehouse, return empty
    if not warehouses:
        return empty

    # ---- assignments (ADA) ----
    assignments, project_to_ada = _assignments(employee, cursors.get("assignments"))

    # ---- which vouchers to return ----
    v_cursor = cursors.get("vouchers")
    # A device that never reported its warehouse set (older build, or first
    # pull) is treated as knowing none of them — one bounded full pull heals a
    # cursor inherited from a different user.
    known = set(filter(None, (cursors.get(WAREHOUSES_CURSOR) or "").split(",")))
    delta_wh = [w for w in warehouses if v_cursor and w in known]
    full_wh = [w for w in warehouses if w not in delta_wh]

    voucher_names = _full_voucher_names(full_wh, cutoff)
    if delta_wh:
        since = get_datetime(v_cursor)
        voucher_names |= set(
            frappe.get_all(
                "Entitlement Voucher",
                filters={"warehouse": ["in", delta_wh], "docstatus": 1, "modified": [">", since]},
                pluck="name",
            )
        )
        # A redemption changes redeemed totals on the voucher.
        for red_v in frappe.get_all(
            "Entitlement Redemption",
            filters={"warehouse": ["in", delta_wh], "docstatus": 1, "modified": [">", since]},
            pluck="entitlement_voucher",
        ):
            if red_v:
                voucher_names.add(red_v)
    # A ledger decision (Force Posted / Rejected) changes what the device must
    # show for the voucher — e.g. a rejected redemption gives its use back.
    for t in transactions:
        if t["voucher_no"]:
            voucher_names.add(t["voucher_no"])

    # ---- redeemed totals + vouchers ----
    redeemed = _redeemed_totals(voucher_names, warehouses)
    vouchers, goods_item_codes, bom_names, party_names = _vouchers(
        voucher_names, warehouses, redeemed, project_to_ada, settings, include_doc
    )

    # ---- hampers + agent stock ----
    agent_stock = _agent_stock(warehouses, goods_item_codes)
    stock_item_codes = {s["hamper_id"] for s in agent_stock if s["hamper_id"]}
    hampers = [_hamper_for(code) for code in sorted(goods_item_codes | stock_item_codes)]

    # ---- BOMs (voucher-named + the stock items' defaults) ----
    # Both are needed: a redemption shows the VOUCHER's BOM, the stock screen
    # shows what a unit sitting in the warehouse contains.
    bom_names |= {h["bom_id"] for h in hampers if h.get("bom_id")}
    bom_names |= {s["bom_id"] for s in agent_stock if s.get("bom_id")}
    boms = [b for b in (_bom_payload(n) for n in sorted(bom_names)) if b]

    return {
        "assignments": assignments,
        "vouchers": vouchers,
        "boms": boms,
        "hampers": hampers,
        "agent_stock": agent_stock,
        "pos_profiles": pos_profiles,
        "beneficiaries": _beneficiaries(party_names),
        "transactions": transactions,
        "pos_settings": settings,
        "cursors": out_cursors,
    }