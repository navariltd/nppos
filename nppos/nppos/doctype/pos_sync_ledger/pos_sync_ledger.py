# Copyright (c) 2026, Navari Limited and contributors
# For license information, please see license.txt

"""POS Sync Ledger — one row per transaction a mobile POS device pushed.

Written only by the sync API (``nppos.sync_ledger``), never by hand: the row
records what the device sent, how it posted, and — when it could not post —
why, so an admin can Retry, Force post or Reject it from the desk. The outcome
travels back to the device on its next pull (the ``transactions`` collection).
"""

from frappe.model.document import Document

# Final states: the device stops treating the row as open work.
SETTLED = ("Posted", "Force Posted", "Rejected")


class POSSyncLedger(Document):
    pass
