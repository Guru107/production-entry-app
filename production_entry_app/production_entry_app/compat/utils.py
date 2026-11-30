"""Compatibility utilities for Frappe/ERPNext v15 and v16."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import frappe
from frappe.model.document import Document

from production_entry_app.production_entry_app.compat import IS_V15


def frappe_in_test() -> bool:
	"""Check if Frappe is running in test mode.

	Works across v15 (frappe.flags.in_test) and v16+ (frappe.in_test) by
	honoring whichever marker is set.
	"""
	return bool(getattr(frappe.flags, "in_test", False) or getattr(frappe, "in_test", False))


@contextmanager
def frappe_test_mode() -> Iterator[None]:
	"""Turn on both test-mode markers, then put back what was there before.

	`frappe.in_test` is a module attribute, so leaving it on would make every later
	request in the same web worker look like a test run.
	"""
	had_flag = "in_test" in frappe.flags
	previous_flag = frappe.flags.get("in_test")
	had_attr = hasattr(frappe, "in_test")
	previous_attr = getattr(frappe, "in_test", None)
	frappe.flags.in_test = True
	frappe.in_test = True
	try:
		yield
	finally:
		if had_flag:
			frappe.flags.in_test = previous_flag
		else:
			frappe.flags.pop("in_test", None)
		if had_attr:
			frappe.in_test = previous_attr
		elif hasattr(frappe, "in_test"):
			delattr(frappe, "in_test")


def has_permission_strict(
	doc: str | dict[str, Any] | Document,
	ptype: str = "read",
	user: str | None = None,
) -> bool:
	"""Strict permission check required in v16.

	v16 requires has_permission hooks to return exactly True (not just truthy).
	This helper wraps frappe.has_permission with explicit boolean return.

	Args:
		doc: DocType name string or document object
		ptype: Permission type ("read", "write", "create", "delete", "submit", etc.)
		user: User name (defaults to session user)

	Returns:
		True if permission is explicitly granted, False otherwise
	"""
	result = frappe.has_permission(doc, ptype=ptype, user=user)
	# v15 may return truthy-but-not-exactly-True values (e.g., 1); normalize
	# v16 permission hooks are expected to return the boolean True exactly.
	# Keep the strict identity check so non-bool truthy values do not mask hook bugs.
	return bool(result) if IS_V15 else result is True
