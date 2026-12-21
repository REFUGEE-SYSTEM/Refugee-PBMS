import logging
import threading

from odoo import _, api, fields, models, tools
from odoo.exceptions import AccessError
from odoo.modules.registry import Registry

_logger = logging.getLogger(__name__)


class G2PPbmsAuditLog(models.Model):
    """Immutable audit trail for PBMS RBAC, approvals, rejections, and denied attempts."""

    _name = "g2p.pbms.audit.log"
    _description = "PBMS RBAC & Approval Audit Log"
    _order = "create_date desc, id desc"

    event_type = fields.Selection(
        [
            ("approval", "Approval Decision"),
            ("rejection", "Rejection Decision"),
            ("access_denied", "Unauthorized / Denied Attempt"),
            ("sod_blocked", "Separation of Duties Blocked"),
            ("role_sync", "OIDC / Role Sync"),
            ("program_admin", "Program / Config Action"),
            ("cycle_lifecycle", "Cycle / List Lifecycle"),
            ("export_action", "Export / Report Download"),
        ],
        string="Event Type",
        required=True,
        index=True,
    )
    outcome = fields.Selection(
        [("ALLOWED", "Allowed"), ("DENIED", "Denied")],
        string="Outcome",
        required=True,
        index=True,
    )
    actor_uid = fields.Integer(string="User ID", index=True)
    actor_login = fields.Char(string="User Login", index=True)
    actor_name = fields.Char(string="User Name")
    target_model = fields.Char(string="Target Model", index=True)
    target_res_id = fields.Integer(string="Target Record ID", index=True)
    action_name = fields.Char(string="Action / Method", index=True)
    reason = fields.Text(string="Reason / Details")
    program_mnemonic = fields.Char(string="Programme")
    list_stage = fields.Char(string="List Stage")

    @api.model
    def log_event(
        self,
        event_type,
        outcome,
        target_model=None,
        target_res_id=None,
        action_name=None,
        reason=None,
        program_mnemonic=None,
        list_stage=None,
        actor=None,
        persist_on_rollback=False,
    ):
        """Record an audit event in logs and DB (preserving denied records across rollbacks)."""
        user = actor or self.env.user
        vals = {
            "event_type": event_type,
            "outcome": outcome,
            "actor_uid": user.id if user else 0,
            "actor_login": (user.login if user else "") or "",
            "actor_name": (user.name if user else "") or "",
            "target_model": target_model or "",
            "target_res_id": int(target_res_id or 0),
            "action_name": action_name or "",
            "reason": reason or "",
            "program_mnemonic": program_mnemonic or "",
            "list_stage": list_stage or "",
        }
        log_fn = _logger.warning if outcome == "DENIED" else _logger.info
        log_fn(
            "PBMS_AUDIT [%s] event=%s user=%s(id=%s) model=%s res_id=%s action=%s stage=%s program=%s reason=%s",
            outcome,
            event_type,
            vals["actor_login"],
            vals["actor_uid"],
            vals["target_model"],
            vals["target_res_id"],
            vals["action_name"],
            vals["list_stage"],
            vals["program_mnemonic"],
            vals["reason"],
        )

        in_test_mode = bool(
            getattr(threading.current_thread(), "testing", False)
            or tools.config.get("test_enable")
        )
        if persist_on_rollback and not in_test_mode:
            try:
                reg = Registry(self.env.cr.dbname)
                with reg.cursor() as audit_cr:
                    audit_env = api.Environment(audit_cr, 1, {})
                    audit_env[self._name].sudo().create(vals)
                    audit_cr.commit()
                return True
            except Exception as exc:
                _logger.warning("Failed to persist audit log in independent cursor: %s", exc)
                return False

        try:
            self.env[self._name].sudo().create(vals)
        except Exception as exc:
            _logger.warning("Failed to write audit log record: %s", exc)
        return True

    def write(self, vals):
        raise AccessError(_("PBMS audit log entries are immutable and cannot be modified."))

    def unlink(self):
        raise AccessError(_("PBMS audit log entries are immutable and cannot be deleted."))
