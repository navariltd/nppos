// Copyright (c) 2026, Navari Limited and contributors
// For license information, please see license.txt

frappe.listview_settings["POS Sync Ledger"] = {
	add_fields: ["status", "kind"],
	get_indicator(doc) {
		const colors = {
			Pending: "yellow",
			Posted: "green",
			"Needs Review": "orange",
			"Force Posted": "blue",
			Rejected: "red",
		};
		return [__(doc.status), colors[doc.status] || "gray", "status,=," + doc.status];
	},
	onload(listview) {
		// Land on the work queue: the rows an admin has to act on.
		if (!frappe.route_options || !Object.keys(frappe.route_options).length) {
			listview.filter_area.add([["POS Sync Ledger", "status", "=", "Needs Review"]]);
		}
	},
};
