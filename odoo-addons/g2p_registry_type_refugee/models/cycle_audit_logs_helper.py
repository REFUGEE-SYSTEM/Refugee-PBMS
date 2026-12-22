import csv
from datetime import datetime
from html import escape
import io
from typing import Any, Dict, List, Optional


def _fmt_ts(val: Any) -> str:
    """Format an actual source datetime or ISO string without inventing missing timestamps."""
    if not val:
        return "-"
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d %H:%M:%S")
    text = str(val).strip()
    if not text or text in ("-", "Not started", "Pending"):
        return "-"
    if len(text) > 11 and text[10] == "T" and text[:4].isdigit():
        text = (text[:10] + " " + text[11:]).split(".", 1)[0].rstrip("Z")
    return text


def _normalize_status(raw_status: Optional[str], has_error: bool = False) -> str:
    """Map raw system/workflow statuses to: Success, Failed, Pending, Rejected, Requires Verification."""
    s = (raw_status or "").strip().upper()
    if s in ("REJECTED",):
        return "Rejected"
    if s in ("DENIED", "FAILED", "ERROR", "BLOCKED", "SOD_BLOCKED", "FUNDS_NOT_AVAILABLE"):
        return "Failed"
    if s in ("REQUIRES VERIFICATION", "NEEDS ATTENTION", "WARNING"):
        return "Requires Verification"
    if has_error:
        return "Failed"
    if s in (
        "ALLOWED",
        "APPROVED",
        "DONE",
        "COMPLETE",
        "SUCCESS",
        "FUNDS_AVAILABLE",
        "FUNDS_BLOCK_SUCCESS",
    ):
        return "Success"
    if s in (
        "PENDING",
        "IN_PROGRESS",
        "PROCESSING",
        "CHECK_IN_PROGRESS",
        "PENDING_CHECK",
        "WAITING",
        "NOT STARTED",
        "NOT_STARTED",
    ):
        return "Pending"
    return "Pending"


def _status_badge_style(status: str) -> tuple[str, str, str]:
    """Return (bg_color, text_color, border_color) for normalized status badges."""
    return {
        "Success": ("#e6f4ea", "#137333", "#ceead6"),
        "Failed": ("#fce8e6", "#c5221f", "#f6aea9"),
        "Rejected": ("#fce8e6", "#a50e0e", "#f6aea9"),
        "Pending": ("#fef7e0", "#b06000", "#fde293"),
        "Requires Verification": ("#fff0e1", "#b84a00", "#f9c698"),
    }.get(status, ("#f1f3f4", "#3c4043", "#dadce0"))


def _resolve_user_role(user: Any) -> str:
    """Resolve human-readable PBMS role from an Odoo res.users record without inventing data."""
    if not user:
        return "-"
    try:
        rbac_role = (getattr(user, "pbms_rbac_role", "") or "").strip().lower()
        if rbac_role:
            return {
                "staff": "Staff",
                "approver": "Approver",
                "disbursement_approver": "Disbursement Approver",
                "admin": "Administrator",
                "auditor": "Auditor",
            }.get(rbac_role, rbac_role.replace("_", " ").title())
        if user.has_group("g2p_pbms.group_disbursement_approver") or user.has_group(
            "g2p_pbms.group_enrolment_approver"
        ):
            return "Approver"
        if user.has_group("g2p_pbms.group_disbursement_operation") or user.has_group(
            "g2p_pbms.group_enrolment_operation"
        ):
            return "Staff"
        if user.has_group("g2p_pbms.group_audit_operation"):
            return "Auditor"
        if user.has_group("base.group_system") or user.has_group("g2p_pbms.group_program_administration"):
            return "Administrator"
    except Exception:
        pass
    return "-"


def _format_actor(user: Any, fallback_login: str = "", fallback_name: str = "") -> str:
    if user:
        name = (user.name or "").strip()
        login = (user.login or "").strip()
        if name and login and name != login:
            return f"{name} ({login})"
        return name or login or "-"
    if fallback_name and fallback_login and fallback_name != fallback_login:
        return f"{fallback_name} ({fallback_login})"
    return fallback_name or fallback_login or "-"


def _get_envelope_id(bl: Any, wizard: Any = None) -> str:
    """Return actual disbursement envelope UUID from wizard lines if present, else '-'."""
    if wizard and getattr(wizard, "disbursement_envelope_line_ids", False):
        for line in wizard.disbursement_envelope_line_ids:
            env_id = getattr(line, "disbursement_envelope_id", None)
            if env_id:
                return str(env_id)
    return "-"


def collect_cycle_audit_logs(
    env: Any,
    beneficiary_list: Any,
    monitoring_payload: Optional[Dict[str, Any]] = None,
    wizard: Any = None,
) -> tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Aggregate governance logs and technical logs in chronological lifecycle order.
    Returns (entries, discrepancy_info). Never fabricates missing timestamps/IDs/amounts.
    """
    entries: List[Dict[str, Any]] = []
    if not beneficiary_list or not beneficiary_list.exists():
        return entries, None

    bl = beneficiary_list.sudo()
    list_id_str = str(bl.id)
    program_mnemonic = bl.program_id.program_mnemonic if bl.program_id else ""
    cycle = bl.disbursement_cycle_id or bl.enrollment_cycle_id
    envelope_id = _get_envelope_id(bl, wizard=wizard)

    def _add(
        *,
        stage_order: int,
        timestamp: Any,
        log_type: str,
        source: str,
        event: str,
        performed_by: str,
        user_role: str,
        tx_id: str,
        status: str,
        description: str,
        failure_reason: str = "-",
    ) -> None:
        entries.append({
            "stage_order": stage_order,
            "timestamp": _fmt_ts(timestamp),
            "log_type": log_type,  # "governance" | "technical"
            "source": source,
            "event": event,
            "performed_by": performed_by or "-",
            "user_role": user_role or "-",
            "list_id": list_id_str,
            "transaction_id": tx_id or "-",
            "status": status,
            "description": description,
            "failure_reason": failure_reason or "-",
        })

    # ------------------------------------------------------------------
    # 1. Disbursement List Created (Governance Log - user-initiated)
    # ------------------------------------------------------------------
    creator = bl.create_uid
    _add(
        stage_order=10,
        timestamp=bl.creation_date or bl.create_date,
        log_type="governance",
        source="PBMS Cycle",
        event="Disbursement List Created",
        performed_by=_format_actor(creator),
        user_role=_resolve_user_role(creator),
        tx_id=bl.beneficiary_list_id or "-",
        status="Success",
        description=(
            f"Disbursement list '{bl.mnemonic or 'Version 1'}' (ID {bl.id}) was created "
            f"for programme '{program_mnemonic or '-'}'."
        ),
    )

    # ------------------------------------------------------------------
    # 2. Eligibility Check (Technical Log)
    # ------------------------------------------------------------------
    elig_raw = bl.eligibility_process_status
    if elig_raw and elig_raw != "not_applicable":
        elig_status = _normalize_status(elig_raw, has_error=bool(bl.eligibility_latest_error_code))
        elig_desc = (
            f"Checked eligibility rules across {bl.number_of_registrants} beneficiaries "
            f"(attempts: {bl.eligibility_number_of_attempts or 0})."
            if elig_status == "Success"
            else f"Eligibility check status is '{elig_raw}' (attempts: {bl.eligibility_number_of_attempts or 0})."
        )
        _add(
            stage_order=20,
            timestamp=bl.eligibility_processed_date,
            log_type="technical",
            source="PBMS Eligibility Worker",
            event="Eligibility Check Completed" if elig_status == "Success" else "Eligibility Check",
            performed_by="pbms-celery-worker",
            user_role="System Worker",
            tx_id=bl.beneficiary_list_id or "-",
            status=elig_status,
            description=elig_desc,
            failure_reason=bl.eligibility_latest_error_code or "-",
        )

    # ------------------------------------------------------------------
    # 3. Entitlement Calculation (Technical Log)
    # ------------------------------------------------------------------
    ent_raw = bl.entitlement_process_status
    if ent_raw and ent_raw != "not_applicable":
        ent_status = _normalize_status(ent_raw, has_error=bool(bl.entitlement_latest_error_code))
        bridge_entitled = None
        bridge_amount_display = None
        if isinstance(monitoring_payload, dict):
            end_rep = monitoring_payload.get("end_report") or {}
            if end_rep.get("people_entitled") is not None:
                bridge_entitled = end_rep.get("people_entitled")
            if end_rep.get("quantity_display"):
                bridge_amount_display = end_rep.get("quantity_display")

        pbms_ent_count = int(bl.number_of_entitlements_processed or 0)
        if ent_status == "Success":
            if pbms_ent_count == 0 and bridge_entitled and int(bridge_entitled) > 0:
                ent_desc = (
                    f"PBMS entitlement worker completed for {bl.number_of_registrants} beneficiaries; "
                    f"PBMS records entitlements=0, while G2P Bridge reports {bridge_entitled} entitled "
                    f"beneficiaries ({bridge_amount_display or '-'})."
                )
            else:
                ent_desc = (
                    f"Entitlement calculation completed: {pbms_ent_count} entitlements processed "
                    f"for {bl.number_of_registrants} beneficiaries."
                )
        else:
            ent_desc = (
                f"Entitlement calculation status is '{ent_raw}' "
                f"(attempts: {bl.entitlement_number_of_attempts or 0})."
            )
        _add(
            stage_order=30,
            timestamp=bl.entitlement_processed_date or bl.processed_date,
            log_type="technical",
            source="PBMS Entitlement Worker",
            event="Entitlement Calculation Completed" if ent_status == "Success" else "Entitlement Calculation",
            performed_by="pbms-celery-worker",
            user_role="System Worker",
            tx_id=bl.beneficiary_list_id or "-",
            status=ent_status,
            description=ent_desc,
            failure_reason=bl.entitlement_latest_error_code or "-",
        )

    # ------------------------------------------------------------------
    # 4. Approval Workflow Queue & Decisions (Governance Logs)
    # ------------------------------------------------------------------
    for hist in bl.stage_history_ids.sudo().sorted(key=lambda h: (h.enqueued_at or h.create_date or datetime.min, h.id)):
        if hist.enqueued_at:
            submitter = hist.create_uid or creator
            _add(
                stage_order=40,
                timestamp=hist.enqueued_at,
                log_type="governance",
                source="PBMS Workflow",
                event="Disbursement Submitted for Approval",
                performed_by=_format_actor(submitter),
                user_role=_resolve_user_role(submitter),
                tx_id=bl.beneficiary_list_id or "-",
                status="Success",
                description=(
                    f"Submitted disbursement list for approval at stage '{hist.stage_name or 'Approval'}' "
                    f"(stage #{hist.stage_number})."
                ),
            )
        if hist.status == "PENDING" and not hist.acted_at:
            _add(
                stage_order=45,
                timestamp=hist.enqueued_at,
                log_type="governance",
                source="PBMS Approval",
                event="Awaiting Approval Decision",
                performed_by="-",
                user_role="Approver",
                tx_id=bl.beneficiary_list_id or "-",
                status="Pending",
                description=f"Pending review at stage '{hist.stage_name or 'Approval'}'.",
            )
        elif hist.acted_at or hist.status in ("APPROVED", "REJECTED"):
            actor_user = hist.acted_by
            norm_status = _normalize_status(hist.status)
            if hist.status == "APPROVED":
                ev_name = "Disbursement Approved"
                desc = (
                    f"Approved stage '{hist.stage_name or 'Approval'}' "
                    f"for disbursement list ID {bl.id}."
                )
                fail_reason = "-"
            elif hist.status == "REJECTED":
                ev_name = "Approval Rejected"
                desc = f"Rejected stage '{hist.stage_name or 'Approval'}' for disbursement list ID {bl.id}."
                fail_reason = hist.reason or "Rejected by approver (no reason recorded)"
            else:
                ev_name = f"Approval Stage {hist.status}"
                desc = hist.reason or f"Stage '{hist.stage_name}' updated to {hist.status}."
                fail_reason = "-"
            _add(
                stage_order=50,
                timestamp=hist.acted_at,
                log_type="governance",
                source="PBMS Approval",
                event=ev_name,
                performed_by=_format_actor(actor_user),
                user_role=_resolve_user_role(actor_user),
                tx_id=bl.beneficiary_list_id or "-",
                status=norm_status,
                description=desc,
                failure_reason=fail_reason,
            )

    # ------------------------------------------------------------------
    # 5. Immutable PBMS Audit Log entries (Denied/SoD/Exports/etc.)
    # ------------------------------------------------------------------
    if "g2p.pbms.audit.log" in env:
        domain = [
            "|",
            "&", ("target_model", "=", "g2p.beneficiary.list"), ("target_res_id", "=", bl.id),
            "|",
            "&", ("target_model", "=", cycle._name if cycle else "g2p.disbursement.cycle"),
                 ("target_res_id", "=", cycle.id if cycle else -1),
            "&", ("program_mnemonic", "=", program_mnemonic or "__none__"),
                 ("list_stage", "=", bl.list_stage or "__none__"),
        ]
        audit_recs = env["g2p.pbms.audit.log"].sudo().search(domain, order="create_date asc, id asc", limit=200)
        for rec in audit_recs:
            # Skip duplicate create/approval entries already represented cleanly above
            if rec.event_type in ("cycle_lifecycle", "approval", "rejection") and rec.action_name in (
                "create_beneficiary_list",
                "action_approve_stage",
                "action_reject_stage",
            ):
                continue
            actor_user = env["res.users"].sudo().browse(rec.actor_uid) if rec.actor_uid else None
            if actor_user and not actor_user.exists():
                actor_user = None
            norm_status = _normalize_status(rec.outcome)
            event_map = {
                "access_denied": "Unauthorized Access Blocked",
                "sod_blocked": "Separation of Duties Blocked",
                "export_action": "Audit Log Exported",
                "program_admin": "Program / Config Action",
                "approval": "Disbursement Approved",
                "rejection": "Approval Rejected",
            }
            _add(
                stage_order=95 if rec.event_type == "export_action" else 52,
                timestamp=rec.create_date,
                log_type="governance",
                source="PBMS Audit Log",
                event=event_map.get(rec.event_type, rec.event_type),
                performed_by=_format_actor(actor_user, rec.actor_login or "", rec.actor_name or ""),
                user_role=_resolve_user_role(actor_user),
                tx_id=bl.beneficiary_list_id or "-",
                status=norm_status,
                description=rec.reason or f"Action '{rec.action_name or '-'}' recorded.",
                failure_reason=rec.reason if norm_status == "Failed" else "-",
            )

    # ------------------------------------------------------------------
    # 6. Payment Envelope Generated & Batch Creation (Technical Logs)
    # ------------------------------------------------------------------
    env_raw = bl.envelope_creation_status
    if env_raw and env_raw != "not_applicable":
        env_status = _normalize_status(env_raw, has_error=bool(bl.envelope_creation_latest_error_code))
        _add(
            stage_order=60,
            timestamp=bl.envelope_creation_processed_date,
            log_type="technical",
            source="PBMS Envelope Worker",
            event="Payment Envelope Generated" if env_status == "Success" else "Payment Envelope Generation",
            performed_by="pbms-celery-worker",
            user_role="System Worker",
            tx_id=envelope_id,
            status=env_status,
            description=(
                f"Generated payment envelope for {bl.number_of_registrants} beneficiaries "
                f"and sent it to G2P Bridge (attempts: {bl.envelope_creation_number_of_attempts or 0})."
                if env_status == "Success"
                else f"Payment envelope generation status: '{env_raw}'."
            ),
            failure_reason=bl.envelope_creation_latest_error_code or "-",
        )

    dbc_raw = bl.disbursement_batch_creation_status
    if dbc_raw and dbc_raw != "not_applicable":
        dbc_status = _normalize_status(dbc_raw, has_error=bool(bl.dbc_latest_error_code))
        _add(
            stage_order=65,
            timestamp=bl.dbc_processed_date,
            log_type="technical",
            source="PBMS Batch Worker",
            event="Disbursement Batch Created" if dbc_status == "Success" else "Disbursement Batch Creation",
            performed_by="pbms-celery-worker",
            user_role="System Worker",
            tx_id=envelope_id,
            status=dbc_status,
            description=(
                f"Created disbursement batch for list ID {bl.id} "
                f"(attempts: {bl.dbc_number_of_attempts or 0})."
            ),
            failure_reason=bl.dbc_latest_error_code or "-",
        )

    # ------------------------------------------------------------------
    # 7. G2P Bridge / SPAR / Bank Steps + Exception Events
    # ------------------------------------------------------------------
    step_map = {
        "spar_lookup": (70, "SPAR Account Registry", "Bank Account Verification Completed"),
        "bank_reserve": (75, "Sponsor Bank", "Funds Check & Reservation Completed"),
        "bank_send": (80, "Sponsor Bank", "Payment Sent to Bank"),
        "reconciliation": (85, "Sponsor Bank / Bridge", "Payment Reconciliation Completed"),
    }
    if isinstance(monitoring_payload, dict):
        for step in monitoring_payload.get("steps") or []:
            key = step.get("key") or ""
            if key not in step_map:
                continue
            order_idx, src_name, friendly_title = step_map[key]
            raw_step_status = step.get("status") or "Not started"
            if raw_step_status == "Not started":
                continue
            err_detail = step.get("error_detail") or ""
            norm_step_status = _normalize_status(raw_step_status, has_error=bool(err_detail))
            step_ts = step.get("completed_at") or step.get("started_at")
            if not step_ts:
                td = str(step.get("time_display") or "").strip()
                if td and td not in ("-", "Not started", "Pending"):
                    step_ts = td.removeprefix("Completed ").strip()
            _add(
                stage_order=order_idx,
                timestamp=step_ts,
                log_type="technical",
                source=src_name,
                event=friendly_title,
                performed_by="bridge-celery-worker",
                user_role="System Worker",
                tx_id=envelope_id,
                status=norm_step_status,
                description=step.get("summary") or step.get("key_numbers") or friendly_title,
                failure_reason=err_detail or "-",
            )

        # Requirement 6: Explicit exception events for missing bank accounts, payment failures,
        # reversals, and reconciliation exceptions
        end_rep = monitoring_payload.get("end_report") or {}
        failed_cats = end_rep.get("failed_by_category") or {}
        for cat_name, cat_count in failed_cats.items():
            if not cat_count:
                continue
            low_cat = str(cat_name).lower()
            if "bank account" in low_cat or "spar" in low_cat:
                _add(
                    stage_order=72,
                    timestamp=None,
                    log_type="technical",
                    source="SPAR Account Registry",
                    event="Missing Bank Account Exception",
                    performed_by="bridge-celery-worker",
                    user_role="System Worker",
                    tx_id=envelope_id,
                    status="Requires Verification",
                    description=(
                        f"{cat_count} entitled beneficiaries do not have a registered bank account "
                        f"in SPAR and were excluded from bank payment."
                    ),
                    failure_reason=f"{cat_name} ({cat_count})",
                )
            else:
                _add(
                    stage_order=82,
                    timestamp=None,
                    log_type="technical",
                    source="G2P Bridge / Bank",
                    event="Payment Failure",
                    performed_by="bridge-celery-worker",
                    user_role="System Worker",
                    tx_id=envelope_id,
                    status="Failed",
                    description=f"{cat_count} payment(s) failed with category '{cat_name}'.",
                    failure_reason=f"{cat_name} ({cat_count})",
                )

        # Check reconciliation step for reversals or partial/exception settlement
        rec_step = next(
            (s for s in (monitoring_payload.get("steps") or []) if s.get("key") == "reconciliation"),
            None,
        )
        if rec_step:
            key_nums = str(rec_step.get("key_numbers") or "")
            # Look for non-zero reversed count e.g. "2 reversed"
            rev_val = 0
            for part in key_nums.split("·"):
                if "reversed" in part.lower():
                    digits = "".join(ch for ch in part if ch.isdigit())
                    if digits:
                        rev_val = int(digits)
            if rev_val > 0:
                _add(
                    stage_order=87,
                    timestamp=rec_step.get("completed_at") or rec_step.get("started_at"),
                    log_type="technical",
                    source="Sponsor Bank / Bridge",
                    event="Payment Reversal",
                    performed_by="bridge-celery-worker",
                    user_role="System Worker",
                    tx_id=envelope_id,
                    status="Requires Verification",
                    description=f"{rev_val} payment(s) were reversed by the sponsor bank on statement reconciliation.",
                    failure_reason=f"{rev_val} reversed payment(s)",
                )
            if rec_step.get("status") in ("Needs attention", "Failed") or rec_step.get("error_detail"):
                _add(
                    stage_order=88,
                    timestamp=rec_step.get("completed_at") or rec_step.get("started_at"),
                    log_type="technical",
                    source="Sponsor Bank / Bridge",
                    event="Reconciliation Exception",
                    performed_by="bridge-celery-worker",
                    user_role="System Worker",
                    tx_id=envelope_id,
                    status="Requires Verification",
                    description=rec_step.get("summary") or "Reconciliation reported an exception.",
                    failure_reason=rec_step.get("error_detail") or rec_step.get("status") or "-",
                )

    # ------------------------------------------------------------------
    # 8. Requirement 9: Discrepancy Detection (PBMS entitlements=0 vs Bridge)
    # ------------------------------------------------------------------
    discrepancy_info: Optional[Dict[str, Any]] = None
    pbms_entitlements = int(bl.number_of_entitlements_processed or 0)
    bridge_entitled = None
    bridge_amount = None
    if isinstance(monitoring_payload, dict):
        end_rep = monitoring_payload.get("end_report") or {}
        bridge_entitled = end_rep.get("people_entitled")
        bridge_amount = end_rep.get("quantity_display")

    if (
        (bl.entitlement_process_status or "") == "complete"
        and pbms_entitlements == 0
        and bridge_entitled is not None
        and int(bridge_entitled) > 0
    ):
        discrepancy_info = {
            "pbms_entitlements": pbms_entitlements,
            "bridge_entitled": int(bridge_entitled),
            "bridge_amount": bridge_amount or "-",
            "reason": (
                "PBMS g2p_beneficiary_list.number_of_entitlements_processed is 0 "
                "(entitlement_summary_worker updates total_disbursement_quantity in "
                "beneficiary_list_summary_refugee without updating number_of_entitlements_processed), "
                f"while G2P Bridge reports {int(bridge_entitled)} entitled beneficiaries ({bridge_amount or '-'})."
            ),
        }
        _add(
            stage_order=90,
            timestamp=bl.entitlement_processed_date,
            log_type="technical",
            source="PBMS / Bridge Cross-Check",
            event="Entitlement Count Discrepancy Detected",
            performed_by="audit-cross-check",
            user_role="System Check",
            tx_id=envelope_id,
            status="Requires Verification",
            description=(
                f"PBMS reports entitlements=0 on beneficiary list ID {bl.id}, "
                f"whereas G2P Bridge reports {int(bridge_entitled)} entitled beneficiaries "
                f"({bridge_amount or '-'}). Preserved without modifying source data."
            ),
            failure_reason="PBMS summary counter not updated by entitlement_summary_worker",
        )

    entries.sort(key=lambda e: (e["stage_order"], e["timestamp"] if e["timestamp"] != "-" else "9999"))
    return entries, discrepancy_info


def filter_audit_entries(
    entries: List[Dict[str, Any]],
    category: str = "all",
    search_text: str = "",
) -> List[Dict[str, Any]]:
    """Filter audit & log entries by log type / issues and free-text query."""
    cat = (category or "all").strip().lower()
    query = (search_text or "").strip().lower()

    out: List[Dict[str, Any]] = []
    for entry in entries:
        if cat == "governance" and entry.get("log_type") != "governance":
            continue
        if cat == "technical" and entry.get("log_type") != "technical":
            continue
        if cat == "errors" and entry.get("status") not in ("Failed", "Rejected", "Requires Verification"):
            continue
        if query:
            haystack = " ".join([
                str(entry.get("source") or ""),
                str(entry.get("event") or ""),
                str(entry.get("performed_by") or ""),
                str(entry.get("user_role") or ""),
                str(entry.get("list_id") or ""),
                str(entry.get("transaction_id") or ""),
                str(entry.get("status") or ""),
                str(entry.get("description") or ""),
                str(entry.get("failure_reason") or ""),
            ]).lower()
            if query not in haystack:
                continue
        out.append(entry)
    return out


def render_audit_logs_html(
    entries: List[Dict[str, Any]],
    total_count: int,
    discrepancy_info: Optional[Dict[str, Any]] = None,
) -> str:
    """Render discrepancy banner (if any), summary pills, and chronological 10-column audit table."""
    gov_count = sum(1 for e in entries if e.get("log_type") == "governance")
    tech_count = sum(1 for e in entries if e.get("log_type") == "technical")
    issue_count = sum(
        1 for e in entries if e.get("status") in ("Failed", "Rejected", "Requires Verification")
    )

    banner_html = ""
    if discrepancy_info:
        banner_html = (
            "<div class='alert alert-warning border mb-3' style='background:#fff4e5;border-color:#f9c698;color:#663c00;'>"
            "<strong>Data Discrepancy (Requires Verification):</strong> "
            f"{escape(discrepancy_info['reason'])}"
            "</div>"
        )

    pills = (
        "<div class='d-flex flex-wrap gap-2 mb-3 align-items-center'>"
        f"<span class='badge rounded-pill bg-secondary'>Showing {len(entries)} of {total_count}</span>"
        f"<span class='badge rounded-pill' style='background:#e8f0fe;color:#1967d2;'>Governance Logs: {gov_count}</span>"
        f"<span class='badge rounded-pill' style='background:#f1f3f4;color:#3c4043;'>Technical Logs: {tech_count}</span>"
        f"<span class='badge rounded-pill' style='background:#fff0e1;color:#b84a00;'>Issues / Verification: {issue_count}</span>"
        "</div>"
    )

    if not entries:
        return (
            f"<div class='p-2'>{banner_html}{pills}"
            "<div class='alert alert-light border text-muted mb-0'>"
            "No audit or log events match the current filter."
            "</div></div>"
        )

    rows_html: List[str] = []
    for entry in entries:
        status = entry.get("status") or "Pending"
        bg, fg, brd = _status_badge_style(status)
        is_gov = entry.get("log_type") == "governance"
        lt_label = "Governance Log" if is_gov else "Technical Log"
        lt_bg = "#e8f0fe" if is_gov else "#f1f3f4"
        lt_fg = "#1967d2" if is_gov else "#3c4043"
        rows_html.append(
            "<tr>"
            f"<td class='text-nowrap small text-muted'>{escape(str(entry.get('timestamp') or '-'))}</td>"
            f"<td><span class='badge' style='background:{lt_bg};color:{lt_fg};'>{lt_label}</span></td>"
            f"<td class='small fw-semibold'>{escape(str(entry.get('source') or '-'))}</td>"
            f"<td class='small fw-semibold'>{escape(str(entry.get('event') or '-'))}</td>"
            f"<td class='small'>{escape(str(entry.get('performed_by') or '-'))}</td>"
            f"<td class='small text-muted'>{escape(str(entry.get('user_role') or '-'))}</td>"
            f"<td class='small text-nowrap'>{escape(str(entry.get('list_id') or '-'))}</td>"
            f"<td class='small text-muted' style='max-width:160px;word-break:break-all;'>{escape(str(entry.get('transaction_id') or '-'))}</td>"
            f"<td><span class='badge' style='background:{bg};color:{fg};border:1px solid {brd};'>{escape(status)}</span></td>"
            f"<td class='small' style='min-width:220px;max-width:340px;word-break:break-word;'>{escape(str(entry.get('description') or '-'))}</td>"
            f"<td class='small text-danger' style='max-width:220px;word-break:break-word;'>{escape(str(entry.get('failure_reason') or '-'))}</td>"
            "</tr>"
        )

    return (
        f"<div class='p-1'>{banner_html}{pills}"
        "<div class='table-responsive border rounded'>"
        "<table class='table table-sm table-hover mb-0 align-middle'>"
        "<thead class='table-light'>"
        "<tr>"
        "<th>Date &amp; Time</th>"
        "<th>Log Type</th>"
        "<th>Module / Source</th>"
        "<th>Event</th>"
        "<th>Performed By</th>"
        "<th>User Role</th>"
        "<th>List ID</th>"
        "<th>Transaction / Envelope ID</th>"
        "<th>Status</th>"
        "<th>Description</th>"
        "<th>Failure Reason</th>"
        "</tr>"
        "</thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table>"
        "</div>"
        "</div>"
    )


def export_audit_logs_csv(entries: List[Dict[str, Any]]) -> bytes:
    """Serialize audit & log entries into UTF-8 CSV with all required columns."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Date and Time",
        "Log Type",
        "Module / Source",
        "Event",
        "Performed By",
        "User Role",
        "Disbursement List ID",
        "Transaction / Envelope ID",
        "Status",
        "Description",
        "Failure Reason",
    ])
    for entry in entries:
        writer.writerow([
            entry.get("timestamp") or "-",
            "Governance Log" if entry.get("log_type") == "governance" else "Technical Log",
            entry.get("source") or "-",
            entry.get("event") or "-",
            entry.get("performed_by") or "-",
            entry.get("user_role") or "-",
            entry.get("list_id") or "-",
            entry.get("transaction_id") or "-",
            entry.get("status") or "-",
            entry.get("description") or "-",
            entry.get("failure_reason") or "-",
        ])
    return buf.getvalue().encode("utf-8")
