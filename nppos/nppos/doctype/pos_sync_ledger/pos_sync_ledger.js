// Copyright (c) 2026, Navari Limited and contributors
// For license information, please see license.txt

// Admin actions on a mobile transaction that could not post. The outcome
// reaches the agent's device on its next sync.
const ADMIN_ROLES = ["System Manager", "Non Profit Admin"];

frappe.ui.form.on("POS Sync Ledger", {
	refresh(frm) {
		frm.disable_save();
		set_intro(frm);

		const is_admin = ADMIN_ROLES.some((r) => frappe.user.has_role(r));
		if (!is_admin || !["Needs Review", "Pending"].includes(frm.doc.status)) return;

		frm.add_custom_button(__("Retry"), () => retry(frm), __("Resolve"));
		frm.add_custom_button(__("Force post"), () => force_post(frm), __("Resolve"));
		frm.add_custom_button(__("Reject"), () => reject(frm), __("Resolve"));
	},
});

function set_intro(frm) {
	const intros = {
		"Needs Review": [
			__(
				"This transaction could not be posted. Fix the cause and <b>Retry</b>, <b>Force post</b> to override the voucher rules, or <b>Reject</b> it.",
			),
			"orange",
		],
		Pending: [
			__("Received but not posted yet — the device retries automatically after a temporary server error."),
			"yellow",
		],
		Rejected: [
			frm.doc.resolved_by
				? __("Rejected by {0}. Nothing was posted.", [frm.doc.resolved_by])
				: __("Refused when the device tried to open the shift — the device rolled it back. Nothing was posted and nothing needs resolving."),
			"red",
		],
		"Force Posted": [__("Force posted by {0}, overriding the voucher rules.", [frm.doc.resolved_by]), "blue"],
	};
	const intro = intros[frm.doc.status];
	if (intro) frm.set_intro(intro[0], intro[1]);
}

function after(frm, r, done_msg) {
	frm.reload_doc();
	const out = r.message || {};
	if (out.status === "Needs Review") {
		frappe.msgprint({
			title: __("Still cannot post"),
			indicator: "orange",
			message: frappe.utils.escape_html(out.error || ""),
		});
	} else {
		frappe.show_alert({ message: done_msg, indicator: "green" });
	}
}

function retry(frm) {
	frappe.confirm(
		__("Post this transaction again with the normal rules? Fix the cause first (e.g. stock, settings, the voucher)."),
		() =>
			frappe.call({
				method: "nppos.sync_ledger.retry",
				args: { name: frm.doc.name },
				freeze: true,
				callback: (r) => after(frm, r, __("Posted")),
			}),
	);
}

function ask_reason(title, description, primary, method, done_msg, frm) {
	const d = new frappe.ui.Dialog({
		title,
		fields: [
			{ fieldtype: "HTML", options: `<p class="text-muted">${description}</p>` },
			{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
		],
		primary_action_label: primary,
		primary_action({ reason }) {
			d.hide();
			frappe.call({
				method,
				args: { name: frm.doc.name, reason },
				freeze: true,
				callback: (r) => after(frm, r, done_msg),
			});
		},
	});
	d.show();
}

function force_post(frm) {
	ask_reason(
		__("Force post"),
		__(
			"Posts the transaction ignoring the voucher's status, use limit and validity dates. Accounting and stock checks (payment proof, agent balance, stock levels, disbursement cycle) still apply — those must be fixed and retried.",
		),
		__("Force post"),
		"nppos.sync_ledger.force_post",
		__("Force posted"),
		frm,
	);
}

function reject(frm) {
	ask_reason(
		__("Reject"),
		__("Nothing is posted. The agent's device shows the transaction as rejected and the voucher's uses are given back."),
		__("Reject"),
		"nppos.sync_ledger.reject",
		__("Rejected"),
		frm,
	);
}
