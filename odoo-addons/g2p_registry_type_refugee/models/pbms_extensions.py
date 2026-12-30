import base64
from datetime import datetime, timezone
import json
import logging
import re
import requests
import time

from odoo import _, api, fields, models
from odoo.addons.g2p_pbms_program_access.models.program_definition import (
    G2PProgramDefinition as ProgramAccessDefinition,
)
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools.safe_eval import safe_eval

from .cycle_tabs_and_status_helper import (
    build_disbursement_list_rows,
    build_processing_scorecard,
    compute_bank_details_summary,
    format_process_status_label,
    format_workflow_status_label,
    parse_batch_items,
)
from .process_monitoring_helper import (
    build_monitoring_payload,
    classify_monitoring_failure,
    render_monitoring_html,
)
from .final_report_helper import build_final_report_payload
from .cycle_audit_logs_helper import (
    collect_cycle_audit_logs,
    export_audit_logs_csv,
    filter_audit_entries,
    render_audit_logs_html,
)

_MONITORING_CACHE = {}
_MONITORING_CACHE_TTL_SEC = 5.0
from .enrolment_management_helper import (
    detect_duplicate_beneficiaries,
    evaluate_beneficiary_eligibility,
    export_beneficiaries_to_csv,
)
from .program_enhancements_helper import (
    build_program_summary_html,
    build_unique_copy_mnemonic,
    normalize_program_status_label,
)
from .eligibility_validation_helper import (
    validate_eligibility_domain,
    validate_program_benefit_codes,
    validate_program_eligibility_rules,
)
from .approval_extensions import _check_program_active_for_cycle_creation
from .registry_type import G2PRegistryType

_logger = logging.getLogger(__name__)

PROGRAM_CREATOR_GROUPS = (
    "g2p_pbms.group_program_editor",
    "g2p_pbms.group_program_administration",
    "g2p_pbms.group_program_super_administration",
)
ENROLMENT_CYCLE_CREATOR_GROUPS = (
    "g2p_pbms.group_enrolment_editor",
    "g2p_pbms.group_enrolment_operation",
    "g2p_pbms.group_program_administration",
    "g2p_pbms.group_program_super_administration",
)
DISBURSEMENT_CYCLE_CREATOR_GROUPS = (
    "g2p_pbms.group_disbursement_editor",
    "g2p_pbms.group_disbursement_operation",
    "g2p_pbms.group_program_administration",
    "g2p_pbms.group_program_super_administration",
)
LIST_CREATOR_GROUPS = (
    "g2p_pbms.group_beneficiary_list_editor",
    "g2p_pbms.group_program_administration",
    "g2p_pbms.group_program_super_administration",
)


_PROGRAM_MNEMONIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]*$")
_RULE_MNEMONIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]*$")
_MAX_APPROVED_AGE = 120


def _validate_mnemonic_value(value, pattern, error_message):
    """Validate that a mnemonic string matches the configured naming pattern."""
    cleaned = (value or "").strip()
    if not cleaned or not pattern.match(cleaned):
        raise ValidationError(error_message)


def _validate_domain_age(domain_str):
    """Reject zero, negative, or out-of-range age conditions in PBMS rule domains."""
    if not domain_str:
        return
    try:
        domain = safe_eval(domain_str)
    except Exception:
        return
    if not isinstance(domain, (list, tuple)):
        return
    for item in domain:
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            continue
        field_name, _op, val = item
        if field_name != "age":
            continue
        values = val if isinstance(val, (list, tuple)) else [val]
        for v in values:
            num = None
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                num = v
            elif isinstance(v, str):
                try:
                    num = float(v.strip())
                except ValueError:
                    num = None
            if num is not None:
                if num <= 0:
                    raise ValidationError(
                        _("No negative and zero age are applicable. Age must be greater than zero.")
                    )
                if num > _MAX_APPROVED_AGE:
                    raise ValidationError(
                        _("Age must be within the business-approved range (1 to %s).") % _MAX_APPROVED_AGE
                    )


def _check_any_pbms_group(env, group_xmlids, message, action_name="pbms_action", target_model="g2p.program.definition"):
    """Raise AccessError unless running as system superuser or holding at least one group."""
    if env.su and env.user.id == 1:
        return
    user = env.user
    if not any(user.has_group(xmlid) for xmlid in group_xmlids):
        if "g2p.pbms.audit.log" in env:
            env["g2p.pbms.audit.log"].log_event(
                "access_denied",
                "DENIED",
                target_model=target_model,
                action_name=action_name,
                reason=message,
                persist_on_rollback=True,
            )
        raise AccessError(message)


class G2PProgramDefinitionRefugee(models.Model):
    _inherit = "g2p.program.definition"

    active = fields.Boolean(string="Active", default=True)
    target_registry = fields.Selection(
        selection_add=[("refugees", "Refugees")],
        ondelete={"refugees": "cascade"},
    )
    program_status = fields.Selection(
        selection_add=[
            ("DRAFT", "Draft"),
            ("SUSPENDED", "Suspended"),
            ("COMPLETED", "Completed"),
        ],
        ondelete={
            "DRAFT": "set default",
            "SUSPENDED": "set default",
            "COMPLETED": "set default",
        },
        default="DRAFT",
    )
    last_draft_saved_at = fields.Datetime(
        string="Last Draft Saved",
        readonly=True,
        copy=False,
    )
    last_draft_saved_by = fields.Many2one(
        "res.users",
        string="Draft Saved By",
        readonly=True,
        copy=False,
    )
    draft_step_index = fields.Integer(
        string="Last Wizard Step",
        default=0,
        copy=False,
    )
    status_display_label = fields.Char(
        string="Status",
        compute="_compute_program_summary_fields",
        store=False,
    )
    benefit_code_count = fields.Integer(
        string="# Benefit Codes",
        compute="_compute_program_summary_fields",
        store=False,
    )
    eligibility_rule_count = fields.Integer(
        string="# Eligibility Rules",
        compute="_compute_program_summary_fields",
        store=False,
    )
    entitlement_rule_count = fields.Integer(
        string="# Entitlement Rules",
        compute="_compute_program_summary_fields",
        store=False,
    )
    enrollment_cycle_count = fields.Integer(
        string="# Enrolment Cycles",
        compute="_compute_program_summary_fields",
        store=False,
    )
    disbursement_cycle_count = fields.Integer(
        string="# Disbursement Cycles",
        compute="_compute_program_summary_fields",
        store=False,
    )
    summary_overview_html = fields.Html(
        string="Configuration Review & Summary",
        compute="_compute_program_summary_fields",
        sanitize=False,
        store=False,
    )

    @api.constrains("program_mnemonic")
    def _check_program_mnemonic(self):
        for rec in self:
            _validate_mnemonic_value(
                rec.program_mnemonic,
                _PROGRAM_MNEMONIC_RE,
                _(
                    "Special characters are not applicable. Program Mnemonic allows only letters, "
                    "numbers, spaces, underscores (_), and hyphens (-), starting with a letter or number."
                ),
            )

    @api.constrains("eligibility_rule_ids", "program_status")
    def _check_eligibility_rules_required(self):
        if self.env.context.get("pbms_allow_empty_eligibility_rules"):
            return
        for rec in self:
            try:
                validate_program_eligibility_rules(
                    rec.program_status,
                    [
                        {"mnemonic": r.mnemonic, "pbms_domain": r.pbms_domain}
                        for r in rec.eligibility_rule_ids
                    ],
                    allow_draft=True,
                )
            except ValueError as exc:
                raise ValidationError(_(str(exc))) from exc

    @api.constrains("program_benefit_code_ids", "program_status")
    def _check_benefit_codes_required(self):
        if self.env.context.get("pbms_allow_empty_benefit_codes"):
            return
        for rec in self:
            try:
                validate_program_benefit_codes(
                    rec.program_status,
                    [
                        {
                            "benefit_code_id": b.benefit_code_id.id,
                            "max_quantity": b.max_quantity,
                        }
                        for b in rec.program_benefit_code_ids
                    ],
                    allow_draft=True,
                )
            except ValueError as exc:
                raise ValidationError(_(str(exc))) from exc

    @api.depends(
        "program_mnemonic",
        "description",
        "target_registry",
        "program_status",
        "enrollment_frequency",
        "disbursement_frequency",
        "last_draft_saved_at",
        "program_benefit_code_ids",
        "eligibility_rule_ids",
        "entitlement_rule_ids",
        "enrollment_workflow_stage_ids",
        "disbursement_workflow_stage_ids",
        "enrollment_cycle_ids",
        "disbursement_cycle_ids",
    )
    def _compute_program_summary_fields(self):
        for rec in self:
            rec.status_display_label = normalize_program_status_label(rec.program_status)
            rec.benefit_code_count = len(rec.program_benefit_code_ids)
            rec.eligibility_rule_count = len(rec.eligibility_rule_ids)
            rec.entitlement_rule_count = len(rec.entitlement_rule_ids)
            rec.enrollment_cycle_count = len(rec.enrollment_cycle_ids)
            rec.disbursement_cycle_count = len(rec.disbursement_cycle_ids)

            draft_ts = (
                rec.last_draft_saved_at.strftime("%Y-%m-%d %H:%M:%S")
                if rec.last_draft_saved_at
                else "Not saved as draft"
            )
            benefit_labels = [
                f"{pbc.benefit_code_id.benefit_mnemonic or 'Code'}"
                + (
                    f" ({pbc.max_quantity})"
                    if getattr(pbc, "max_quantity", False)
                    else ""
                )
                for pbc in rec.program_benefit_code_ids
            ]
            elig_labels = [
                f"{r.mnemonic or r.description or f'Rule #{r.rule_number}'}: {r.pbms_domain or '[]'}"
                for r in rec.eligibility_rule_ids
            ]
            ent_labels = [
                f"{r.mnemonic or r.description or 'Rule'} -> {getattr(r.benefit_code_id, 'benefit_mnemonic', '') or '-'}"
                for r in rec.entitlement_rule_ids
            ]
            enrol_stages = [
                f"#{s.stage_number} {s.stage_name} ({s.group_id.name or '-'})"
                for s in rec.enrollment_workflow_stage_ids.sorted("stage_number")
            ]
            disb_stages = [
                f"#{s.stage_number} {s.stage_name} ({s.group_id.name or '-'})"
                for s in rec.disbursement_workflow_stage_ids.sorted("stage_number")
            ]
            rec.summary_overview_html = build_program_summary_html({
                "program_mnemonic": rec.program_mnemonic,
                "description": rec.description,
                "target_registry": dict(rec._fields["target_registry"].selection).get(
                    rec.target_registry, rec.target_registry
                )
                if rec.target_registry
                else "-",
                "program_status": rec.program_status,
                "enrollment_frequency": rec.enrollment_frequency,
                "disbursement_frequency": rec.disbursement_frequency,
                "last_draft_saved_at": draft_ts,
                "benefit_codes": benefit_labels,
                "eligibility_rules": elig_labels,
                "entitlement_rules": ent_labels,
                "enrolment_stages": enrol_stages,
                "disbursement_stages": disb_stages,
                "enrollment_cycle_count": rec.enrollment_cycle_count,
                "disbursement_cycle_count": rec.disbursement_cycle_count,
                "create_uid": rec.create_uid.name if rec.create_uid else "-",
                "create_date": rec.create_date.strftime("%Y-%m-%d %H:%M:%S")
                if rec.create_date
                else "-",
                "write_uid": rec.write_uid.name if rec.write_uid else "-",
                "write_date": rec.write_date.strftime("%Y-%m-%d %H:%M:%S")
                if rec.write_date
                else "-",
            })

    @api.model_create_multi
    def create(self, vals_list):
        _check_any_pbms_group(
            self.env,
            PROGRAM_CREATOR_GROUPS,
            _("You do not have permission to create programmes."),
        )
        if self.env.user.has_group("g2p_pbms.group_program_super_administration"):
            return super().create(vals_list)

        # Staff (Program Administration / Program Editor) can create programmes
        # without holding Program Super Administration (which implies approver roles).
        self.check_access_rights("create")
        records = self.browse()
        category = self.env.ref(
            "g2p_pbms_program_access.g2p_pbms_program_access",
            raise_if_not_found=False,
        )
        ResGroups = self.env["res.groups"].sudo()
        for vals in vals_list:
            rec = super(ProgramAccessDefinition, self).create(vals)
            if category and rec.program_mnemonic:
                if not ResGroups.search([("name", "=", rec.program_mnemonic)], limit=1):
                    ResGroups.create({
                        "name": rec.program_mnemonic,
                        "category_id": category.id,
                    })
            records |= rec
        return records

    def write(self, vals):
        if "program_mnemonic" in vals and not self.env.user.has_group(
            "g2p_pbms.group_program_super_administration"
        ):
            _check_any_pbms_group(
                self.env,
                PROGRAM_CREATOR_GROUPS,
                _("You do not have permission to update programmes."),
            )
            self.check_access_rights("write")
            self.check_access_rule("write")
            category = self.env.ref(
                "g2p_pbms_program_access.g2p_pbms_program_access",
                raise_if_not_found=False,
            )
            ResGroups = self.env["res.groups"].sudo()
            new_mnemonic = vals["program_mnemonic"]
            for record in self:
                if record.program_mnemonic and record.program_mnemonic != new_mnemonic:
                    old_group = ResGroups.search(
                        [("name", "=", record.program_mnemonic)], limit=1
                    )
                    if old_group:
                        old_group.unlink()
                    if category and new_mnemonic and not ResGroups.search(
                        [("name", "=", new_mnemonic)], limit=1
                    ):
                        ResGroups.create({
                            "name": new_mnemonic,
                            "category_id": category.id,
                        })
            return super(ProgramAccessDefinition, self).write(vals)
        return super().write(vals)

    def action_open_create_cycle_wizard(self):
        _check_any_pbms_group(
            self.env,
            ENROLMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create enrolment cycles."),
        )
        for rec in self:
            _check_program_active_for_cycle_creation(
                self.env,
                rec,
                action_name="action_open_create_cycle_wizard",
                list_stage="enrollment",
            )
        return super().action_open_create_cycle_wizard()

    def action_open_create_disbursement_cycle_wizard(self):
        _check_any_pbms_group(
            self.env,
            DISBURSEMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create disbursement cycles."),
        )
        for rec in self:
            _check_program_active_for_cycle_creation(
                self.env,
                rec,
                action_name="action_open_create_disbursement_cycle_wizard",
                list_stage="disbursement",
            )
        return super().action_open_create_disbursement_cycle_wizard()

    def copy(self, default=None):
        self.ensure_one()
        default = dict(default or {})
        existing = self.sudo().search([]).mapped("program_mnemonic")
        new_mnemonic = default.get("program_mnemonic") or build_unique_copy_mnemonic(
            self.program_mnemonic, existing
        )
        default.update({
            "program_mnemonic": new_mnemonic,
            "program_status": default.get("program_status", "DRAFT"),
            "last_draft_saved_at": fields.Datetime.now(),
            "last_draft_saved_by": self.env.user.id,
            "draft_step_index": 0,
        })
        new_prog = super().copy(default=default)

        # Clone configuration One2many lines cleanly (never clone runtime cycles/lists)
        for pbc in self.program_benefit_code_ids:
            pbc.copy({"program_id": new_prog.id})
        for rule in self.eligibility_rule_ids:
            rule.copy({"program_id": new_prog.id})
        for rule in self.entitlement_rule_ids:
            rule.copy({"program_id": new_prog.id})
        for stage in self.workflow_stage_ids:
            stage.copy({"program_id": new_prog.id})
        return new_prog

    def action_save_draft(self, step_index=None):
        """Persist current programme configuration as a resumable Draft with timestamp."""
        self.ensure_one()
        now = fields.Datetime.now()
        vals = {
            "last_draft_saved_at": now,
            "last_draft_saved_by": self.env.user.id,
        }
        if not self.program_status or self.program_status == "DRAFT":
            vals["program_status"] = "DRAFT"
        if step_index is not None:
            vals["draft_step_index"] = int(step_index or 0)
        self.write(vals)
        return {
            "last_draft_saved_at": fields.Datetime.to_string(now),
            "program_status": self.program_status,
            "draft_step_index": self.draft_step_index,
        }

    def action_resume_draft(self):
        """Open programme configuration wizard at the last saved draft step."""
        self.ensure_one()
        view_id = self.env.ref("g2p_pbms.view_g2p_programs_config_form").id
        return {
            "type": "ir.actions.act_window",
            "name": _("Resume Draft: %s") % (self.program_mnemonic or ""),
            "res_model": "g2p.program.definition",
            "res_id": self.id,
            "view_mode": "form",
            "view_id": view_id,
            "target": "current",
            "context": {
                "create": False,
                "program_form_edit": True,
                "program_form_create": False,
                "program_view_mode": "config",
                "resume_draft_step": self.draft_step_index or 0,
            },
        }

    def action_duplicate_program(self):
        """Duplicate this programme into a safe Draft copy and open it in Configuration view."""
        self.ensure_one()
        if not self.env.user.has_group("g2p_pbms.group_program_editor"):
            raise UserError(_("You do not have permission to duplicate programmes."))
        copied = self.copy()
        view_id = self.env.ref("g2p_pbms.view_g2p_programs_config_form").id
        return {
            "type": "ir.actions.act_window",
            "name": _("Duplicate Programme: %s") % copied.program_mnemonic,
            "res_model": "g2p.program.definition",
            "res_id": copied.id,
            "view_mode": "form",
            "view_id": view_id,
            "target": "current",
            "context": {
                "create": False,
                "program_form_edit": True,
                "program_form_create": False,
                "program_view_mode": "config",
            },
        }

    def action_open_program_summary(self):
        """Open a read-only configuration review and version summary dialog."""
        self.ensure_one()
        view_id = self.env.ref(
            "g2p_registry_type_refugee.view_g2p_program_summary_readonly_form"
        ).id
        return {
            "type": "ir.actions.act_window",
            "name": _("Programme Summary: %s") % (self.program_mnemonic or ""),
            "res_model": "g2p.program.definition",
            "res_id": self.id,
            "view_mode": "form",
            "view_id": view_id,
            "target": "new",
            "context": {
                "program_form_edit": False,
                "program_form_create": False,
            },
        }

    def unlink(self):
        """Cleanly remove programme child workflow/cycle/history records in FK-safe order."""
        if not self:
            return True
        self.check_access_rights("unlink")
        self.check_access_rule("unlink")

        prog_ids = self.ids
        stage_ids = self.env["g2p.workflow.stage.definition"].sudo().search(
            [("program_id", "in", prog_ids)]
        ).ids
        enrol_cycles = self.env["g2p.enrollment.cycle"].sudo().search(
            [("program_id", "in", prog_ids)]
        )
        disb_cycles = self.env["g2p.disbursement.cycle"].sudo().search(
            [("program_id", "in", prog_ids)]
        )

        # Clear cycle -> current_list_id & program -> label_for_beneficiary_list_id before unlinking lists
        self.sudo().write({"label_for_beneficiary_list_id": False})
        if enrol_cycles:
            enrol_cycles.write({"current_list_id": False})
        if disb_cycles:
            disb_cycles.write({"current_list_id": False})

        lists = self.env["g2p.beneficiary.list"].sudo().search(
            [
                "|",
                "|",
                ("program_id", "in", prog_ids),
                ("enrollment_cycle_id", "in", enrol_cycles.ids),
                ("disbursement_cycle_id", "in", disb_cycles.ids),
            ]
        )

        # 1. Remove pending stages & stage history (FK on stage_id / list_id has RESTRICT & perm_unlink=0)
        pending_domain = [("list_id", "in", lists.ids)] if lists else [("id", "=", False)]
        if stage_ids:
            pending_domain = ["|", ("current_stage_id", "in", stage_ids)] + pending_domain
        self.env["g2p.workflow.pending.stage"].sudo().with_context(
            _pbms_approval_transition=True, deleting_parent_program=True
        ).search(pending_domain).unlink()

        history_domain = [("program_id", "in", prog_ids)]
        if lists:
            history_domain = ["|", ("list_id", "in", lists.ids)] + history_domain
        if stage_ids:
            history_domain = ["|", ("stage_id", "in", stage_ids)] + history_domain
        self.env["g2p.workflow.stage.history"].sudo().with_context(
            _pbms_approval_transition=True, deleting_parent_program=True
        ).search(history_domain).unlink()

        # 2. Remove priority rules & list storage files
        prio_domain = [("program_id", "in", prog_ids)]
        if disb_cycles:
            prio_domain = ["|", ("disbursement_cycle_id", "in", disb_cycles.ids)] + prio_domain
        self.env["g2p.priority.rule.definition"].sudo().search(prio_domain).unlink()

        if lists:
            if "storage.file" in self.env and "beneficiary_list_id" in self.env["storage.file"]._fields:
                self.env["storage.file"].sudo().search(
                    [("beneficiary_list_id", "in", lists.ids)]
                ).unlink()
            lists.unlink()

        # 3. Remove cycles, rules, and agency/warehouse benefit code links
        if enrol_cycles:
            enrol_cycles.unlink()
        if disb_cycles:
            disb_cycles.unlink()
        self.env["g2p.eligibility.rule.definition"].sudo().search(
            [("program_id", "in", prog_ids)]
        ).unlink()
        self.env["g2p.entitlement.rule.definition"].sudo().search(
            [("program_id", "in", prog_ids)]
        ).unlink()
        for link_model in (
            "g2p.agency.program.benefit.codes",
            "g2p.warehouse.program.benefit.codes",
        ):
            if link_model in self.env:
                self.env[link_model].sudo().search([("program_id", "in", prog_ids)]).unlink()

        if self.env.user.has_group("g2p_pbms.group_program_super_administration"):
            return super(
                G2PProgramDefinitionRefugee,
                self.with_context(deleting_parent_program=True),
            ).unlink()

        ResGroups = self.env["res.groups"].sudo()
        for record in self:
            if record.program_mnemonic:
                group = ResGroups.search([("name", "=", record.program_mnemonic)], limit=1)
                if group:
                    group.unlink()
        return super(
            ProgramAccessDefinition,
            self.with_context(deleting_parent_program=True),
        ).unlink()


class G2PEligibilityRuleDefinitionRefugee(models.Model):
    _inherit = "g2p.eligibility.rule.definition"

    target_registry = fields.Selection(
        selection_add=[("refugees", "Refugees")],
        ondelete={"refugees": "cascade"},
    )

    @api.constrains("mnemonic")
    def _check_rule_mnemonic(self):
        for rec in self:
            _validate_mnemonic_value(
                rec.mnemonic,
                _RULE_MNEMONIC_RE,
                _(
                    "Special characters are not applicable. Rule Mnemonic allows only letters, "
                    "numbers, spaces, underscores (_), and hyphens (-), starting with a letter or number."
                ),
            )

    @api.constrains("pbms_domain")
    def _check_domain_age(self):
        for rec in self:
            try:
                validate_eligibility_domain(rec.pbms_domain)
            except ValueError as exc:
                raise ValidationError(_(str(exc))) from exc
            _validate_domain_age(rec.pbms_domain)

    def unlink(self):
        if not self.env.context.get("deleting_parent_program") and not self.env.context.get(
            "pbms_allow_empty_eligibility_rules"
        ):
            for program in self.mapped("program_id"):
                if program.program_status and program.program_status != "DRAFT":
                    remaining = program.eligibility_rule_ids - self
                    if not remaining:
                        raise ValidationError(
                            _(
                                "Cannot remove the last eligibility rule from program '%s'. "
                                "At least one eligibility rule is required."
                            )
                            % (program.program_mnemonic or program.id)
                        )
        return super().unlink()


class G2PEntitlementRuleDefinitionRefugee(models.Model):
    _inherit = "g2p.entitlement.rule.definition"

    target_registry = fields.Selection(
        selection_add=[("refugees", "Refugees")],
        ondelete={"refugees": "cascade"},
    )

    @api.constrains("quantity")
    def _check_quantity_positive(self):
        for rec in self:
            if rec.quantity <= 0:
                raise ValidationError(
                    _("Zero and negative values are not allowed. Quantity must be greater than zero.")
                )

    @api.constrains("pbms_domain")
    def _check_domain_age(self):
        for rec in self:
            try:
                validate_eligibility_domain(rec.pbms_domain)
            except ValueError as exc:
                raise ValidationError(_(str(exc))) from exc
            _validate_domain_age(rec.pbms_domain)

    def unlink(self):
        if not self.env.context.get("deleting_parent_program") and not self.env.context.get(
            "pbms_allow_empty_eligibility_rules"
        ):
            for program in self.mapped("program_id"):
                if program.program_status and program.program_status != "DRAFT":
                    remaining = program.eligibility_rule_ids - self
                    if not remaining:
                        raise ValidationError(
                            _(
                                "Cannot remove the last eligibility rule from program '%s'. "
                                "At least one eligibility rule is required."
                            )
                            % (program.program_mnemonic or program.id)
                        )
        return super().unlink()


class G2PProgramBenefitCodesRefugee(models.Model):
    _inherit = "g2p.program.benefit.codes"

    DEFAULT_SPONSOR_BANK_INFO = "#ACCOUNT#1000000001#BRANCH#MAIN#TYPE#CHECKING"

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._ensure_default_program_links()
        return records

    def write(self, vals):
        res = super().write(vals)
        if "program_id" in vals or "benefit_code_id" in vals:
            self._ensure_default_program_links()
        return res

    def _ensure_default_program_links(self):
        Warehouse = self.env["g2p.warehouse"].sudo()
        WhLink = self.env["g2p.warehouse.program.benefit.codes"].sudo()
        Agency = self.env["g2p.agency"].sudo()
        AgLink = self.env["g2p.agency.program.benefit.codes"].sudo()

        for rec in self:
            if not rec.program_id or not rec.benefit_code_id:
                continue
            btype = (rec.benefit_code_id.benefit_type or "").strip().upper()
            p_id = rec.program_id.id
            bc_id = rec.benefit_code_id.id

            if btype == "CASH_DIGITAL":
                banks = Warehouse.search([("is_sponsor_bank", "=", True)])
                for bank in banks:
                    existing = WhLink.search(
                        [
                            ("program_id", "=", p_id),
                            ("benefit_code_id", "=", bc_id),
                            ("warehouse_id", "=", bank.id),
                        ],
                        limit=1,
                    )
                    if not existing:
                        WhLink.create(
                            {
                                "program_id": p_id,
                                "benefit_code_id": bc_id,
                                "warehouse_id": bank.id,
                                "additional_info": self.DEFAULT_SPONSOR_BANK_INFO,
                            }
                        )
                    elif not (existing.additional_info or "").strip():
                        existing.write({"additional_info": self.DEFAULT_SPONSOR_BANK_INFO})
            elif btype == "COMMODITY":
                warehouses = Warehouse.search([("is_sponsor_bank", "!=", True)])
                for wh in warehouses:
                    existing = WhLink.search(
                        [
                            ("program_id", "=", p_id),
                            ("benefit_code_id", "=", bc_id),
                            ("warehouse_id", "=", wh.id),
                        ],
                        limit=1,
                    )
                    if not existing:
                        WhLink.create(
                            {
                                "program_id": p_id,
                                "benefit_code_id": bc_id,
                                "warehouse_id": wh.id,
                            }
                        )
                agencies = Agency.search([])
                for ag in agencies:
                    existing = AgLink.search(
                        [
                            ("program_id", "=", p_id),
                            ("benefit_code_id", "=", bc_id),
                            ("agency_id", "=", ag.id),
                        ],
                        limit=1,
                    )
                    if not existing:
                        AgLink.create(
                            {
                                "program_id": p_id,
                                "benefit_code_id": bc_id,
                                "agency_id": ag.id,
                            }
                        )

    @api.model
    def _cron_ensure_default_program_links(self):
        self.sudo().search([])._ensure_default_program_links()

    @api.constrains("max_quantity")
    def _check_max_quantity_positive(self):
        for rec in self:
            if rec.max_quantity <= 0:
                raise ValidationError(
                    _("Zero and negative values are not allowed. Maximum Quantity must be greater than zero.")
                )

    def unlink(self):
        if not self.env.context.get("deleting_parent_program") and not self.env.context.get(
            "pbms_allow_empty_benefit_codes"
        ):
            for program in self.mapped("program_id"):
                if program.program_status and program.program_status != "DRAFT":
                    remaining = program.program_benefit_code_ids - self
                    if not remaining:
                        raise ValidationError(
                            _(
                                "Benefit Code is required. Cannot remove the last Benefit Code from program '%s'."
                            )
                            % (program.program_mnemonic or program.id)
                        )
        return super().unlink()


class G2PPriorityRuleDefinitionRefugee(models.Model):
    _inherit = "g2p.priority.rule.definition"

    target_registry = fields.Selection(
        selection_add=[("refugees", "Refugees")],
        ondelete={"refugees": "cascade"},
    )


class G2PRefugeeDisbursementListLine(models.TransientModel):
    _name = "g2p.refugee.disbursement.list.line"
    _description = "Refugee Disbursement List Line"

    wizard_id = fields.Many2one("g2p.bgtask.summary.wizard", string="Wizard", ondelete="cascade")
    functional_id = fields.Char(string="Functional ID")
    beneficiary_name = fields.Char(string="Name")
    entitlement_display = fields.Char(string="Entitlement")
    status_code = fields.Char(string="Status Code")
    status_display = fields.Char(string="Status")
    reason_note = fields.Char(string="Reason / Note")
    last_update_display = fields.Char(string="Last Update")


class G2PBgtaskSummaryWizardRefugee(models.TransientModel):
    _inherit = "g2p.bgtask.summary.wizard"

    @api.model
    def get_beneficiaries(self, wizard_id, page, page_size, odoo_domain):
        """Defensive override: guard against unpopulated beneficiary_list_uuid (Pydantic ValidationError)."""
        wizard = self.sudo().browse(wizard_id)
        if not wizard.exists() or not wizard.beneficiary_list_uuid:
            return {
                "response_body": {
                    "pagination_response": {
                        "number_of_items": 0,
                        "number_of_pages": 0,
                    },
                    "response_payload": {
                        "beneficiary_count": 0,
                        "beneficiaries": [],
                    },
                }
            }
        return super().get_beneficiaries(wizard_id, page, page_size, odoo_domain)

    target_registry = fields.Selection(
        selection=lambda self: G2PRegistryType.selection(),
        string="Registry Type",
        required=True,
    )

    # --- Part C: Display-only status labels & refresh timestamp ---
    workflow_status_display = fields.Char(
        string="Status",
        compute="_compute_status_displays",
        store=False,
    )
    resolution_status_display = fields.Char(
        string="Resolution Status",
        compute="_compute_status_displays",
        store=False,
    )
    computation_status_display = fields.Char(
        string="Computation Status",
        compute="_compute_status_displays",
        store=False,
    )
    envelope_status_display = fields.Char(
        string="Envelope Status",
        compute="_compute_status_displays",
        store=False,
    )
    batch_status_display = fields.Char(
        string="Batch Status",
        compute="_compute_status_displays",
        store=False,
    )
    as_of_display = fields.Char(
        string="As of",
        compute="_compute_status_displays",
        store=False,
    )
    processing_scorecard_summary = fields.Char(
        string="Progress",
        compute="_compute_status_displays",
        store=False,
    )
    processing_scorecard_html = fields.Html(
        string="Processing Scorecard",
        compute="_compute_status_displays",
        sanitize=False,
        store=False,
    )

    # --- Part B1: Bank Details tab fields ---
    is_inkind_program = fields.Boolean(
        string="Is In-Kind Programme",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_allocated_amount = fields.Char(
        string="Allocated for this cycle (envelope total)",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_selected_summary = fields.Char(
        string="Selected Beneficiaries",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_unselected_summary = fields.Char(
        string="Unselected Beneficiaries",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_sent_summary = fields.Char(
        string="Amount / Count Sent",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_not_sent_summary = fields.Char(
        string="Amount / Count Not Sent",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_funds_available_status = fields.Char(
        string="Funds Available Status",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_funds_blocked_display = fields.Char(
        string="Funds Blocked",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_reconciled_summary = fields.Char(
        string="Reconciled",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_reversed_summary = fields.Char(
        string="Reversed",
        compute="_compute_bank_details_fields",
        store=False,
    )
    bank_notes = fields.Text(
        string="Notes",
        compute="_compute_bank_details_fields",
        store=False,
    )

    # --- Monitoring tab fields (Step 7 of 8, replacing Bank Details) ---
    monitoring_html = fields.Html(
        string="Process Monitoring",
        compute="_compute_monitoring_fields",
        sanitize=False,
        store=False,
    )
    monitoring_last_updated = fields.Char(
        string="Monitoring Last Updated",
        compute="_compute_monitoring_fields",
        store=False,
    )

    # --- Audit & Logs tab fields ---
    audit_log_category_filter = fields.Selection(
        [
            ("all", "All Logs"),
            ("governance", "Governance Logs (User & Approvals)"),
            ("technical", "Technical Logs (System & Bridge)"),
            ("errors", "Issues & Exceptions Only"),
        ],
        string="Log Type",
        default="all",
    )
    audit_log_search = fields.Char(string="Search Audit & Logs")
    audit_logs_html = fields.Html(
        string="Audit & Logs",
        compute="_compute_audit_logs_html",
        sanitize=False,
        store=False,
    )

    # --- Part B2: Disbursement List tab fields ---
    is_inkind_program = fields.Boolean(
        string="Is In-Kind Program",
        compute="_compute_is_inkind_program",
        store=False,
    )
    is_program_active = fields.Boolean(
        string="Is Program Active",
        compute="_compute_is_program_active",
        store=False,
    )
    disbursement_list_status_filter = fields.Selection(
        [
            ("all", "All"),
            ("not_entitled", "Not entitled"),
            ("queued", "Queued (Overall only)"),
            ("sent", "Sent to bank (Overall only)"),
            ("reconciled", "Reconciled (Overall only)"),
            ("failed", "Failed (Overall only)"),
        ],
        string="Filter by Status",
        default="all",
        required=True,
    )
    disbursement_list_status_filter_inkind = fields.Selection(
        [
            ("all", "All"),
            ("not_entitled", "Not entitled"),
            ("queued", "Queued (Overall only)"),
            ("sent", "Dispatched to warehouse/agency"),
            ("reconciled", "Reconciled (Overall only)"),
            ("failed", "Failed (Overall only)"),
        ],
        string="Filter by Status",
        default="all",
        required=True,
    )
    disbursement_list_search = fields.Char(string="Search Name or ID")
    disbursement_list_counts_summary = fields.Char(
        string="Status Counts",
        compute="_compute_disbursement_list_lines",
        store=False,
    )
    refugee_disbursement_line_ids = fields.One2many(
        "g2p.refugee.disbursement.list.line",
        "wizard_id",
        string="Disbursement List",
    )

    def action_refresh_snapshot(self):
        """Recompute wizard snapshot in place without leaving the page."""
        self.ensure_one()
        if self.beneficiary_list_id:
            bl = self.env["g2p.beneficiary.list"].browse(self.beneficiary_list_id)
            if bl.exists():
                self.write({
                    "current_approval_status": bl.workflow_approval_status or self.current_approval_status,
                    "eligibility_process_status": bl.eligibility_process_status or self.eligibility_process_status,
                    "computation_status": bl.entitlement_process_status or self.computation_status,
                    "envelope_status": bl.envelope_creation_status or "pending",
                    "disbursement_batch_status": bl.disbursement_batch_creation_status or "pending",
                    "current_beneficiary_count": bl.number_of_registrants,
                    "total_entitlements": bl.number_of_entitlements_processed,
                })
        self._compute_disbursement_envelope_lines()
        self._compute_disbursement_batch_lines()
        self._compute_status_displays()
        self._compute_bank_details_fields()
        self._compute_monitoring_fields()
        self._compute_disbursement_list_lines()
        self._compute_audit_logs_html()
        return True

    def action_refresh_monitoring(self):
        """Force-refresh Monitoring tab payload (bypasses 5s server-side cache)."""
        self.ensure_one()
        self.get_monitoring_payload(force_refresh=True)
        self._compute_monitoring_fields()
        return True

    def _get_wizard_program(self):
        self.ensure_one()
        if self.beneficiary_list_id:
            bl = self.env["g2p.beneficiary.list"].sudo().browse(self.beneficiary_list_id)
            if bl.exists() and bl.program_id:
                return bl.program_id
        if self.enrollment_cycle_id:
            cyc = self.env["g2p.enrollment.cycle"].sudo().browse(self.enrollment_cycle_id)
            if cyc.exists() and cyc.program_id:
                return cyc.program_id
        if self.disbursement_cycle_id:
            cyc = self.env["g2p.disbursement.cycle"].sudo().browse(self.disbursement_cycle_id)
            if cyc.exists() and cyc.program_id:
                return cyc.program_id
        return self.env["g2p.program.definition"]

    @api.depends("beneficiary_list_id", "enrollment_cycle_id", "disbursement_cycle_id")
    def _compute_is_program_active(self):
        for rec in self:
            prog = rec._get_wizard_program()
            rec.is_program_active = bool(
                prog and prog.active and (prog.program_status or "").strip().upper() == "ACTIVE"
            )

    def action_create_new_version(self):
        self.ensure_one()
        prog = self._get_wizard_program()
        _check_program_active_for_cycle_creation(
            self.env,
            prog,
            action_name="action_create_new_version",
            list_stage=self.list_stage or "",
        )
        return super().action_create_new_version()

    def _get_filtered_audit_entries(self, force_refresh=False):
        self.ensure_one()
        if not self.beneficiary_list_id:
            return [], 0, None
        bl = self.env["g2p.beneficiary.list"].sudo().browse(self.beneficiary_list_id)
        if not bl.exists():
            return [], 0, None
        if not self.beneficiary_list_uuid and bl.beneficiary_list_id:
            self.beneficiary_list_uuid = bl.beneficiary_list_id
        monitoring_payload = None
        if (self.list_stage or "").lower() == "disbursement" and (
            self.current_approval_status or ""
        ).upper() == "APPROVED":
            try:
                if not self.disbursement_envelope_line_ids:
                    self._compute_disbursement_envelope_lines()
                monitoring_payload = self.get_monitoring_payload(force_refresh=force_refresh)
            except Exception as exc:
                _logger.debug("Audit tab monitoring payload fallback: %s", exc)
        all_entries, discrepancy_info = collect_cycle_audit_logs(
            self.env, bl, monitoring_payload=monitoring_payload, wizard=self
        )
        filtered = filter_audit_entries(
            all_entries,
            category=self.audit_log_category_filter or "all",
            search_text=self.audit_log_search or "",
        )
        return filtered, len(all_entries), discrepancy_info

    @api.depends(
        "beneficiary_list_id",
        "list_stage",
        "current_approval_status",
        "audit_log_category_filter",
        "audit_log_search",
    )
    def _compute_audit_logs_html(self):
        for rec in self:
            if (rec.list_stage or "").lower() != "disbursement":
                rec.audit_logs_html = ""
                continue
            filtered, total, discrepancy_info = rec._get_filtered_audit_entries(force_refresh=False)
            rec.audit_logs_html = render_audit_logs_html(
                filtered, total, discrepancy_info=discrepancy_info
            )

    def action_refresh_audit_logs(self):
        """Refresh Audit & Logs tab (including live Bridge monitoring status)."""
        self.ensure_one()
        filtered, total, discrepancy_info = self._get_filtered_audit_entries(force_refresh=True)
        self.audit_logs_html = render_audit_logs_html(
            filtered, total, discrepancy_info=discrepancy_info
        )
        return True

    def action_download_audit_logs_csv(self):
        """Export filtered Audit & Logs for this disbursement cycle as CSV."""
        self.ensure_one()
        filtered, _total, _discrepancy = self._get_filtered_audit_entries(force_refresh=False)
        csv_bytes = export_audit_logs_csv(filtered)
        filename = f"disbursement_audit_logs_list_{self.beneficiary_list_id or self.id}.csv"
        attachment = self.env["ir.attachment"].sudo().create({
            "name": filename,
            "type": "binary",
            "datas": base64.b64encode(csv_bytes),
            "mimetype": "text/csv",
            "res_model": self._name,
            "res_id": self.id,
        })
        if "g2p.pbms.audit.log" in self.env:
            bl = (
                self.env["g2p.beneficiary.list"].sudo().browse(self.beneficiary_list_id)
                if self.beneficiary_list_id
                else self.env["g2p.beneficiary.list"]
            )
            self.env["g2p.pbms.audit.log"].log_event(
                "export_action",
                "ALLOWED",
                target_model="g2p.beneficiary.list",
                target_res_id=bl.id if bl.exists() else 0,
                action_name="action_download_audit_logs_csv",
                reason=f"Exported {len(filtered)} audit/log entries to {filename}",
                program_mnemonic=bl.program_id.program_mnemonic if bl.exists() and bl.program_id else "",
                list_stage=self.list_stage or "",
            )
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{attachment.id}?download=true",
            "target": "self",
        }

    def action_retry_failed_tasks(self):
        """Reset failed background task flags so Celery re-runs them cleanly."""
        self.ensure_one()
        _check_any_pbms_group(
            self.env,
            ENROLMENT_CYCLE_CREATOR_GROUPS + DISBURSEMENT_CYCLE_CREATOR_GROUPS + LIST_CREATOR_GROUPS,
            _("You do not have permission to retry background tasks."),
            action_name="action_retry_failed_tasks",
            target_model=self._name,
        )
        if not self.beneficiary_list_id:
            return False
        bl = self.env["g2p.beneficiary.list"].sudo().browse(self.beneficiary_list_id)
        if not bl.exists():
            return False
        updates = {}
        if bl.eligibility_process_status == "failed":
            updates.update({
                "eligibility_process_status": "pending",
                "eligibility_number_of_attempts": 0,
                "eligibility_latest_error_code": False,
            })
        if bl.entitlement_process_status == "failed":
            updates.update({
                "entitlement_process_status": "pending",
                "entitlement_number_of_attempts": 0,
                "entitlement_latest_error_code": False,
            })
        if bl.envelope_creation_status == "failed":
            updates.update({
                "envelope_creation_status": "pending",
                "envelope_creation_number_of_attempts": 0,
                "envelope_creation_latest_error_code": False,
            })
        if bl.disbursement_batch_creation_status == "failed":
            updates.update({
                "disbursement_batch_creation_status": "pending",
                "dbc_number_of_attempts": 0,
                "dbc_latest_error_code": False,
            })
        if updates:
            bl.write(updates)
        return self.action_refresh_snapshot()

    @api.depends(
        "current_approval_status",
        "eligibility_process_status",
        "computation_status",
        "envelope_status",
        "disbursement_batch_status",
        "current_beneficiary_count",
        "total_entitlements",
        "disbursement_envelope_line_ids",
        "disbursement_batch_line_ids",
    )
    def _compute_status_displays(self):
        now_str = datetime.now().strftime("%H:%M:%S")
        for rec in self:
            bl = (
                self.env["g2p.beneficiary.list"].sudo().browse(rec.beneficiary_list_id)
                if rec.beneficiary_list_id
                else self.env["g2p.beneficiary.list"]
            )
            bl_ok = bool(bl and bl.exists())
            elig_status = (bl.eligibility_process_status if bl_ok else rec.eligibility_process_status) or "pending"
            elig_attempts = bl.eligibility_number_of_attempts if bl_ok else 0
            elig_error = bl.eligibility_latest_error_code if bl_ok else ""
            comp_status = (bl.entitlement_process_status if bl_ok else rec.computation_status) or "not_applicable"
            env_status = (bl.envelope_creation_status if bl_ok else rec.envelope_status) or "not_applicable"
            batch_status = (bl.disbursement_batch_creation_status if bl_ok else rec.disbursement_batch_status) or "not_applicable"
            approval_status = (bl.workflow_approval_status if bl_ok else rec.current_approval_status)
            bene_cnt = bl.number_of_registrants if bl_ok else rec.current_beneficiary_count
            ent_cnt = bl.number_of_entitlements_processed if bl_ok else rec.total_entitlements
            if comp_status == "complete" and (ent_cnt or 0) == 0 and rec.disbursement_batch_line_ids:
                b_items, saw_b = parse_batch_items([b.disbursements for b in rec.disbursement_batch_line_ids])
                if saw_b:
                    ent_cnt = sum(
                        1
                        for it in b_items
                        if float((it.get("entitlement") if it.get("entitlement") is not None else it.get("disbursement_quantity")) or 0) > 0
                    )

            rec.workflow_status_display = format_workflow_status_label(approval_status)
            rec.resolution_status_display = format_process_status_label(elig_status)
            rec.computation_status_display = format_process_status_label(
                comp_status,
                numerator=ent_cnt,
                denominator=bene_cnt,
            )
            rec.envelope_status_display = format_process_status_label(env_status)
            env_benes = sum(e.number_of_beneficiaries or 0 for e in rec.disbursement_envelope_line_ids)
            batch_disbs = sum(b.number_of_disbursements or 0 for b in rec.disbursement_batch_line_ids)
            rec.batch_status_display = format_process_status_label(
                batch_status,
                numerator=batch_disbs if env_benes > 0 else None,
                denominator=env_benes if env_benes > 0 else None,
            )
            has_approved_enrolment = False
            if rec.program_id:
                has_approved_enrolment = bool(
                    self.env["g2p.beneficiary.list"].sudo().search_count([
                        ("program_id", "=", rec.program_id.id),
                        ("list_stage", "=", "enrollment"),
                        ("list_workflow_status", "=", "approved_final_enrolment"),
                    ])
                )
            scorecard = build_processing_scorecard(
                list_stage=rec.list_stage,
                eligibility_status=elig_status,
                eligibility_attempts=elig_attempts,
                eligibility_error=elig_error,
                has_approved_enrolment=has_approved_enrolment,
                computation_status=comp_status,
                envelope_status=env_status,
                batch_status=batch_status,
                beneficiary_count=bene_cnt or 0,
                total_entitlements=ent_cnt or 0,
                envelope_count=len(rec.disbursement_envelope_line_ids),
                batch_count=len(rec.disbursement_batch_line_ids),
            )
            rec.processing_scorecard_summary = scorecard["summary"]
            rec.processing_scorecard_html = scorecard["html"]
            rec.as_of_display = now_str

    def _post_bridge_signed(self, path, envelope_id, timeout_seconds=3, request_id="pbms-monitoring"):
        api_url = self.env["ir.config_parameter"].sudo().get_param("g2p_pbms.g2p_bridge_api_url")
        sender_id = self.env["ir.config_parameter"].sudo().get_param("g2p_pbms.keymanager_sign_application_id")
        if not api_url:
            raise ValueError("Bridge API URL is not configured")
        endpoint = f"{api_url.rstrip('/')}/{path.lstrip('/')}"
        payload = {
            "request_header": {
                "sender_app_mnemonic": sender_id or "PBMS",
                "sender_app_url": "",
                "request_id": request_id,
                "request_timestamp": datetime.utcnow().isoformat(),
                "instance_id": "pbms",
            },
            "request_body": {"request_payload": envelope_id},
        }
        jwt_token = self.env["keymanager.provider"].jwt_sign_keymanager(
            json.dumps(payload, indent=None, separators=(",", ":"), sort_keys=True)
        )
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Signature": jwt_token,
        }
        resp = requests.post(endpoint, json=payload, headers=headers, timeout=timeout_seconds)
        resp.raise_for_status()
        body = resp.json().get("response_body") or {}
        return body.get("response_payload")

    def _fetch_bridge_envelope_statuses(self, timeout_seconds=3, return_errors=False):
        self.ensure_one()
        api_url = self.env["ir.config_parameter"].sudo().get_param("g2p_pbms.g2p_bridge_api_url")
        if not self.disbursement_envelope_line_ids:
            return ([], None) if return_errors else []
        if not api_url:
            reason = "Bridge API URL is not configured"
            return ([], reason) if return_errors else []
        statuses = []
        unavailable_reason = None
        for env_line in self.disbursement_envelope_line_ids:
            if not env_line.disbursement_envelope_id:
                continue
            try:
                rp = self._post_bridge_signed(
                    "/get_disbursement_envelope_status",
                    env_line.disbursement_envelope_id,
                    timeout_seconds=timeout_seconds,
                    request_id="pbms-bank-details",
                )
                if isinstance(rp, dict):
                    statuses.append(rp)
            except Exception as exc:
                _logger.warning(
                    "Bridge envelope status fetch failed for %s: %s",
                    env_line.disbursement_envelope_id,
                    exc,
                )
                unavailable_reason = (
                    classify_monitoring_failure(str(exc), "bridge")
                    or "Bridge status temporarily unavailable"
                )
        if return_errors:
            return statuses, unavailable_reason
        return statuses

    def _fetch_bridge_monitoring_summaries(self, timeout_seconds=3):
        self.ensure_one()
        api_url = self.env["ir.config_parameter"].sudo().get_param("g2p_pbms.g2p_bridge_api_url")
        if not self.disbursement_envelope_line_ids:
            return None, None
        if not api_url:
            return None, "Bridge API URL is not configured"
        summaries = []
        unavailable_reason = None
        for env_line in self.disbursement_envelope_line_ids:
            if not env_line.disbursement_envelope_id:
                continue
            try:
                rp = self._post_bridge_signed(
                    "/get_disbursement_monitoring_summary",
                    env_line.disbursement_envelope_id,
                    timeout_seconds=timeout_seconds,
                    request_id="pbms-monitoring-summary",
                )
                if isinstance(rp, dict):
                    summaries.append(rp)
            except Exception as exc:
                _logger.warning(
                    "Bridge monitoring summary fetch failed for %s: %s",
                    env_line.disbursement_envelope_id,
                    exc,
                )
                unavailable_reason = (
                    classify_monitoring_failure(str(exc), "bridge")
                    or "Bridge monitoring feed temporarily unavailable"
                )
        return (summaries[0] if summaries else None), unavailable_reason

    def _get_program_benefit_meta(self):
        env_lines = self.disbursement_envelope_line_ids
        benefit_type = env_lines[0].benefit_type if env_lines else False
        unit = env_lines[0].measurement_unit if env_lines else False
        mnemonic = env_lines[0].benefit_code_mnemonic if env_lines else False
        if not benefit_type and self.program_id:
            bc = getattr(self.program_id, "benefit_code_id", False)
            if bc:
                benefit_type = getattr(bc, "benefit_type", False)
                unit = unit or getattr(bc, "measurement_unit", False)
                mnemonic = mnemonic or getattr(bc, "benefit_mnemonic", False)
        return benefit_type, unit, mnemonic

    @api.depends(
        "list_stage",
        "program_id",
        "disbursement_envelope_line_ids",
        "disbursement_batch_line_ids",
    )
    def _compute_bank_details_fields(self):
        for rec in self:
            if (rec.list_stage or "").lower() != "disbursement":
                rec.is_inkind_program = False
                rec.bank_allocated_amount = ""
                rec.bank_selected_summary = ""
                rec.bank_unselected_summary = ""
                rec.bank_sent_summary = ""
                rec.bank_not_sent_summary = ""
                rec.bank_funds_available_status = ""
                rec.bank_funds_blocked_display = ""
                rec.bank_reconciled_summary = ""
                rec.bank_reversed_summary = ""
                rec.bank_notes = ""
                continue

            benefit_type, unit, _ = rec._get_program_benefit_meta()
            envelopes = [
                {
                    "number_of_beneficiaries": e.number_of_beneficiaries,
                    "total_disbursement_quantity": e.total_disbursement_quantity,
                }
                for e in rec.disbursement_envelope_line_ids
            ]
            batch_payloads = [b.disbursements for b in rec.disbursement_batch_line_ids]
            bridge_statuses = rec._fetch_bridge_envelope_statuses()
            summary = compute_bank_details_summary(
                benefit_type=benefit_type,
                measurement_unit=unit,
                envelopes=envelopes,
                batch_payloads=batch_payloads,
                bridge_statuses=bridge_statuses,
            )
            rec.is_inkind_program = summary["is_inkind"]
            rec.bank_allocated_amount = summary["allocated_amount"]
            rec.bank_selected_summary = summary["selected_summary"]
            rec.bank_unselected_summary = summary["unselected_summary"]
            rec.bank_sent_summary = summary["sent_summary"]
            rec.bank_not_sent_summary = summary["not_sent_summary"]
            rec.bank_funds_available_status = summary["funds_available_status"]
            rec.bank_funds_blocked_display = summary["funds_blocked_display"]
            rec.bank_reconciled_summary = summary["reconciled_summary"]
            rec.bank_reversed_summary = summary["reversed_summary"]
            rec.bank_notes = summary["notes"]

    def _get_sponsor_bank_info(self):
        self.ensure_one()
        if not self.program_id:
            return {"configured": False}
        try:
            links = (
                self.env["g2p.warehouse.program.benefit.codes"]
                .sudo()
                .search([("program_id", "=", self.program_id.id)])
            )
            for link in links:
                if link.warehouse_id and getattr(link.warehouse_id, "is_sponsor_bank", False):
                    add_info = (getattr(link, "additional_info", "") or "").strip()
                    acct_num = (getattr(link.warehouse_id, "account_number", "") or "").strip()
                    if add_info or acct_num:
                        return {
                            "configured": True,
                            "bank_name": link.warehouse_id.name,
                            "account_number": acct_num or add_info,
                        }
            return {"configured": False}
        except Exception:
            pass
        return {"configured": False}

    def get_monitoring_payload(self, force_refresh=False):
        self.ensure_one()
        cache_key = (self.env.cr.dbname, self.id)
        now_mono = time.monotonic()
        if not force_refresh:
            cached = _MONITORING_CACHE.get(cache_key)
            if cached and (now_mono - cached[0]) < _MONITORING_CACHE_TTL_SEC:
                return cached[1]

        benefit_type, unit, _ = self._get_program_benefit_meta()
        envelopes = [
            {
                "envelope_id": e.disbursement_envelope_id,
                "number_of_beneficiaries": e.number_of_beneficiaries,
                "total_disbursement_quantity": e.total_disbursement_quantity,
            }
            for e in self.disbursement_envelope_line_ids
        ]
        batch_payloads = [b.disbursements for b in self.disbursement_batch_line_ids]
        bridge_statuses, bridge_unavailable = self._fetch_bridge_envelope_statuses(
            timeout_seconds=3, return_errors=True
        )
        bridge_summary, summary_unavailable = self._fetch_bridge_monitoring_summaries(
            timeout_seconds=3
        )
        if summary_unavailable and not bridge_unavailable:
            bridge_unavailable = summary_unavailable
        # Enrich geo warehouse/agency mnemonics with PBMS display names (non-PII master data)
        try:
            wh_map = {
                w.warehouse_mnemonic: w.name
                for w in self.env["g2p.warehouse"].sudo().search([])
                if w.warehouse_mnemonic
            }
            ag_map = {
                a.agency_mnemonic: a.name
                for a in self.env["g2p.agency"].sudo().search([])
                if a.agency_mnemonic
            }
            for st in bridge_statuses:
                for g in st.get("disbursement_batch_control_geos") or []:
                    if g.get("warehouse_mnemonic") in wh_map:
                        g["warehouse_name"] = wh_map[g["warehouse_mnemonic"]]
                    if g.get("agency_mnemonic") in ag_map:
                        g["agency_name"] = ag_map[g["agency_mnemonic"]]
        except Exception:
            pass
        bl = (
            self.env["g2p.beneficiary.list"].browse(self.beneficiary_list_id)
            if self.beneficiary_list_id
            else False
        )
        cycle_meta = {
            "wizard_id": self.id,
            "cycle_id": getattr(self, "cycle_id", False) or self.id,
            "program_name": self.program_id.program_mnemonic if self.program_id else "Selected programme",
            "cycle_name": bl.mnemonic if bl and bl.exists() and getattr(bl, "mnemonic", False) else f"Cycle {getattr(self, 'cycle_id', self.id)}",
            "approval_status": self.current_approval_status,
            "eligibility_status": self.eligibility_process_status,
            "entitlement_status": self.computation_status,
            "envelope_status": self.envelope_status,
            "batch_status": self.disbursement_batch_status,
            "beneficiary_count": self.current_beneficiary_count,
            "entitlement_count": self.total_entitlements,
            "eligibility_error": bl.eligibility_latest_error_code if bl and bl.exists() else None,
            "entitlement_error": bl.entitlement_latest_error_code if bl and bl.exists() else None,
            "envelope_error": bl.envelope_creation_latest_error_code if bl and bl.exists() else None,
            "batch_error": bl.dbc_latest_error_code if bl and bl.exists() else None,
            "last_update": (
                bl.write_date.strftime("%Y-%m-%d %H:%M:%S")
                if bl and bl.exists() and bl.write_date
                else "-"
            ),
            "refreshed_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        }
        payload = build_monitoring_payload(
            benefit_type=benefit_type,
            measurement_unit=unit,
            cycle_meta=cycle_meta,
            envelopes=envelopes,
            batch_payloads=batch_payloads,
            bridge_statuses=bridge_statuses,
            bridge_unavailable_reason=bridge_unavailable,
            sponsor_bank_info=self._get_sponsor_bank_info(),
            bridge_monitoring_summary=bridge_summary,
            user_tz=self.env.user.tz or "Asia/Kolkata",
        )
        _MONITORING_CACHE[cache_key] = (now_mono, payload)
        return payload

    def get_final_report_payload(self, force_refresh=False):
        self.ensure_one()
        mon_payload = self.get_monitoring_payload(force_refresh=force_refresh)
        bl = (
            self.env["g2p.beneficiary.list"].browse(self.beneficiary_list_id)
            if self.beneficiary_list_id
            else False
        )
        created_on = (
            self.cycle_created_on.strftime("%Y-%m-%d %H:%M:%S")
            if getattr(self, "cycle_created_on", False)
            else (bl.create_date.strftime("%Y-%m-%d %H:%M:%S") if bl and bl.exists() and bl.create_date else None)
        )
        approved_on = None
        if getattr(self, "current_approval_status", "") == "APPROVED":
            if getattr(self, "current_acted_at", False):
                approved_on = self.current_acted_at.strftime("%Y-%m-%d %H:%M:%S")
            elif bl and bl.exists() and bl.write_date:
                approved_on = bl.write_date.strftime("%Y-%m-%d %H:%M:%S")
        cycle_meta = {
            "cycle_id": getattr(self, "cycle_id", False) or self.id,
            "program_name": self.program_id.program_mnemonic if self.program_id else "Selected programme",
            "cycle_name": getattr(self, "cycle_name", False)
            or (bl.mnemonic if bl and bl.exists() and getattr(bl, "mnemonic", False) else f"Cycle {getattr(self, 'cycle_id', self.id)}"),
            "created_on": created_on,
            "created_by": (self.cycle_created_by.name if getattr(self, "cycle_created_by", False) else (bl.create_uid.name if bl and bl.exists() and bl.create_uid else "Staff")),
            "approved_on": approved_on,
            "approval_status": self.current_approval_status,
            "beneficiary_count": self.current_beneficiary_count,
        }
        return build_final_report_payload(
            monitoring_payload=mon_payload,
            cycle_meta=cycle_meta,
            generated_by=self.env.user.name or "Staff",
            user_tz=self.env.user.tz or "Asia/Kolkata",
        )

    @api.depends(
        "list_stage",
        "program_id",
        "current_approval_status",
        "eligibility_process_status",
        "computation_status",
        "envelope_status",
        "disbursement_batch_status",
        "disbursement_envelope_line_ids",
        "disbursement_batch_line_ids",
    )
    def _compute_monitoring_fields(self):
        for rec in self:
            if (rec.list_stage or "").lower() != "disbursement":
                rec.monitoring_html = ""
                rec.monitoring_last_updated = ""
                continue
            payload = rec.get_monitoring_payload(force_refresh=False)
            rec.monitoring_html = render_monitoring_html(payload)
            rec.monitoring_last_updated = payload.get("last_updated") or "-"

    def _build_disbursement_list_data(self):
        self.ensure_one()
        if (self.list_stage or "").lower() != "disbursement":
            return "", []

        registrants = []
        if isinstance(self.id, int) and self.beneficiary_list_uuid:
            try:
                res = self.get_beneficiaries(self.id, 1, 500, "[]")
                rp = (res.get("response_body") or {}).get("response_payload") or {}
                registrants = rp.get("beneficiaries") or []
            except Exception as exc:
                _logger.warning("Disbursement list registrant fetch failed: %s", exc)

        benefit_type, unit, mnemonic = self._get_program_benefit_meta()
        bridge_statuses = self._fetch_bridge_envelope_statuses()
        overall = "queued"
        if (self.disbursement_batch_status or "").lower() == "failed" or (self.envelope_status or "").lower() == "failed":
            overall = "failed"
        elif bridge_statuses:
            shipped = sum(int(s.get("number_of_disbursements_shipped") or 0) for s in bridge_statuses)
            reconciled = sum(int(s.get("number_of_disbursements_reconciled") or 0) for s in bridge_statuses)
            declared = sum(int(s.get("number_of_disbursements_declared") or 0) for s in bridge_statuses)
            if declared > 0 and reconciled >= declared:
                overall = "reconciled"
            elif shipped > 0:
                overall = "sent"

        last_upd = self.current_acted_at.strftime("%Y-%m-%d %H:%M") if self.current_acted_at else ""
        rows, counts = build_disbursement_list_rows(
            registrants=registrants,
            batch_payloads=[b.disbursements for b in self.disbursement_batch_line_ids],
            measurement_unit=unit,
            benefit_type=benefit_type,
            benefit_code_mnemonic=mnemonic,
            overall_dispatch_status=overall,
            last_update=last_upd,
            status_filter=self.disbursement_list_status_filter or "all",
            search_query=self.disbursement_list_search or "",
        )
        summary = " | ".join(f"{k}: {v}" for k, v in counts.items()) if counts else "No records"
        return summary, rows

    @api.depends("program_id", "beneficiary_list_id")
    def _compute_is_inkind_program(self):
        for rec in self:
            benefit_type, _unit, _mnemonic = rec._get_program_benefit_meta()
            rec.is_inkind_program = (benefit_type or "").upper() == "COMMODITY"

    # Kept as inert unused fields so Odoo view validation succeeds while upgrading
    # databases that previously had plain_statistics_html/rules_applied_html in ir.ui.view.
    plain_statistics_html = fields.Html(string="Plain Statistics", store=False)
    rules_applied_html = fields.Html(string="Rules Applied", store=False)

    @api.depends(
        "list_stage",
        "beneficiary_list_uuid",
        "disbursement_envelope_line_ids",
        "disbursement_batch_line_ids",
        "disbursement_list_status_filter",
        "disbursement_list_status_filter_inkind",
        "disbursement_list_search",
    )
    def _compute_disbursement_list_lines(self):
        for rec in self:
            summary, _rows = rec._build_disbursement_list_data()
            rec.disbursement_list_counts_summary = summary

    @api.onchange("disbursement_list_status_filter_inkind")
    def _onchange_disbursement_list_filter_inkind(self):
        for rec in self:
            if rec.is_inkind_program:
                rec.disbursement_list_status_filter = rec.disbursement_list_status_filter_inkind or "all"

    @api.onchange("disbursement_list_status_filter", "disbursement_list_status_filter_inkind", "disbursement_list_search")
    def _onchange_disbursement_list_filters(self):
        for rec in self:
            if rec.is_inkind_program and rec.disbursement_list_status_filter_inkind:
                rec.disbursement_list_status_filter = rec.disbursement_list_status_filter_inkind
            summary, rows = rec._build_disbursement_list_data()
            rec.disbursement_list_counts_summary = summary
            rec.refugee_disbursement_line_ids = [(5, 0, 0)] + [(0, 0, row) for row in rows]

    def web_read(self, specification):
        if "refugee_disbursement_line_ids" in specification:
            LineModel = self.env["g2p.refugee.disbursement.list.line"].sudo()
            for rec in self:
                if isinstance(rec.id, int):
                    _, rows = rec._build_disbursement_list_data()
                    LineModel.search([("wizard_id", "=", rec.id)]).unlink()
                    if rows:
                        LineModel.create([{**row, "wizard_id": rec.id} for row in rows])
        return super().web_read(specification)

    def _get_eligibility_rules_payload(self):
        self.ensure_one()
        if not self.program_id:
            return []
        return [
            {
                "name": getattr(rule, "mnemonic", False)
                or getattr(rule, "description", False)
                or f"Rule #{idx + 1}",
                "pbms_domain": getattr(rule, "pbms_domain", "[]"),
            }
            for idx, rule in enumerate(self.program_id.eligibility_rule_ids)
        ]

    def _enrich_refugee_records(self, raw_records):
        """Attach eligibility validation & duplicate detection flags to registrant dicts."""
        self.ensure_one()
        normalized_raw = []
        for rec in raw_records:
            row = dict(rec)
            if not row.get("record_name"):
                parts = [
                    str(row.get(k) or "").strip()
                    for k in ("first_name", "middle_name", "last_name")
                ]
                row["record_name"] = " ".join(p for p in parts if p)
            normalized_raw.append(row)

        rules = self._get_eligibility_rules_payload()
        dup_map = detect_duplicate_beneficiaries(normalized_raw)

        enriched = []
        for idx, row in enumerate(normalized_raw):
            rec_key = str(row.get("internal_record_id") or row.get("functional_record_id") or idx)
            # Evaluate programme eligibility rules & registry checks independently of
            # disbursement allocation (0-entitlement belongs in Disbursement List, not Ineligible).
            elig = evaluate_beneficiary_eligibility(row, rules)
            dup = dup_map.get(rec_key, {"is_duplicate": False, "duplicate_reason": ""})
            row["eligibility_status"] = elig["status"]
            row["is_eligible"] = elig["eligible"]
            row["ineligibility_reasons"] = elig["reasons"]
            row["is_duplicate"] = dup["is_duplicate"]
            row["duplicate_reason"] = dup["duplicate_reason"]
            enriched.append(row)
        return enriched

    def _filter_refugee_records(self, records, payload):
        payload = payload or {}
        search_text = str(payload.get("search_text") or "").strip().lower()
        gender_filter = str(payload.get("gender") or "").strip().lower()
        legal_filter = str(payload.get("legal_status") or "").strip().lower()
        elig_filter = str(payload.get("eligibility_filter") or "all").strip().lower()

        filtered = []
        for rec in records:
            if search_text:
                haystack = " ".join([
                    str(rec.get("internal_record_id") or ""),
                    str(rec.get("functional_record_id") or ""),
                    str(rec.get("foundational_id") or ""),
                    str(rec.get("record_name") or ""),
                    str(rec.get("nationality") or ""),
                    str(rec.get("legal_status") or ""),
                ]).lower()
                if search_text not in haystack:
                    continue
            if gender_filter and str(rec.get("gender") or "").strip().lower() != gender_filter:
                continue
            if legal_filter and str(rec.get("legal_status") or "").strip().lower() != legal_filter:
                continue
            if elig_filter == "eligible" and not rec.get("is_eligible"):
                continue
            if elig_filter == "ineligible" and rec.get("is_eligible"):
                continue
            if elig_filter == "duplicates" and not rec.get("is_duplicate"):
                continue
            filtered.append(rec)
        return filtered

    def _fetch_all_enriched_refugees(self, odoo_domain="[]"):
        self.ensure_one()
        if not self.beneficiary_list_uuid:
            return []
        res = self.get_beneficiaries(self.id, 1, 500, odoo_domain or "[]")
        rp = (res.get("response_body") or {}).get("response_payload") or {}
        raw = rp.get("beneficiaries") or []
        return self._enrich_refugee_records(raw)

    @api.model
    def search_enrolment_beneficiaries(self, wizard_id, payload=None):
        """Enhanced search with quick text, attribute filters, eligibility reasons & duplicate checks."""
        payload = payload or {}
        wizard = self.sudo().browse(wizard_id)
        if not wizard.exists():
            return {
                "records": [],
                "total_count": 0,
                "total_pages": 1,
                "summary": {"total": 0, "eligible": 0, "ineligible": 0, "duplicates": 0},
                "filter_options": {"genders": [], "legal_statuses": []},
            }

        odoo_domain = payload.get("odoo_domain") or "[]"
        all_enriched = wizard._fetch_all_enriched_refugees(odoo_domain=odoo_domain)
        genders = sorted({str(r.get("gender")) for r in all_enriched if r.get("gender")})
        legal_statuses = sorted(
            {str(r.get("legal_status")) for r in all_enriched if r.get("legal_status")}
        )
        filtered = wizard._filter_refugee_records(all_enriched, payload)

        summary = {
            "total": len(filtered),
            "eligible": sum(1 for r in filtered if r.get("is_eligible")),
            "ineligible": sum(1 for r in filtered if not r.get("is_eligible")),
            "duplicates": sum(1 for r in filtered if r.get("is_duplicate")),
        }

        page = max(1, int(payload.get("page") or 1))
        page_size = max(1, int(payload.get("page_size") or 20))
        total_count = len(filtered)
        total_pages = max(1, (total_count + page_size - 1) // page_size)
        if page > total_pages:
            page = total_pages
        start = (page - 1) * page_size
        page_records = filtered[start : start + page_size]

        return {
            "records": page_records,
            "total_count": total_count,
            "page": page,
            "total_pages": total_pages,
            "summary": summary,
            "filter_options": {
                "genders": genders,
                "legal_statuses": legal_statuses,
            },
        }

    @api.model
    def validate_selected_beneficiaries(self, wizard_id, internal_record_ids=None):
        """Bulk validate eligibility & duplicate status for selected beneficiary IDs."""
        wizard = self.sudo().browse(wizard_id)
        if not wizard.exists():
            return {"checked_count": 0, "eligible_count": 0, "ineligible_count": 0, "duplicate_count": 0, "results": []}

        selected_set = {str(x) for x in (internal_record_ids or []) if x is not None}
        all_enriched = wizard._fetch_all_enriched_refugees("[]")
        target_rows = (
            [
                r
                for r in all_enriched
                if str(r.get("internal_record_id") or r.get("functional_record_id")) in selected_set
            ]
            if selected_set
            else all_enriched
        )

        results = [
            {
                "internal_record_id": r.get("internal_record_id"),
                "functional_record_id": r.get("functional_record_id"),
                "record_name": r.get("record_name"),
                "eligible": r.get("is_eligible"),
                "eligibility_status": r.get("eligibility_status"),
                "reasons": r.get("ineligibility_reasons") or [],
                "is_duplicate": r.get("is_duplicate"),
                "duplicate_reason": r.get("duplicate_reason") or "",
            }
            for r in target_rows
        ]
        return {
            "checked_count": len(results),
            "eligible_count": sum(1 for r in results if r["eligible"]),
            "ineligible_count": sum(1 for r in results if not r["eligible"]),
            "duplicate_count": sum(1 for r in results if r["is_duplicate"]),
            "results": results,
        }

    @api.model
    def export_enrolment_beneficiaries_csv(self, wizard_id, payload=None):
        """Export filtered or selected beneficiaries with eligibility & duplicate columns as CSV."""
        payload = payload or {}
        wizard = self.sudo().browse(wizard_id)
        if not wizard.exists():
            return {"filename": "beneficiaries.csv", "csv_content": "", "row_count": 0}

        all_enriched = wizard._fetch_all_enriched_refugees(odoo_domain=payload.get("odoo_domain") or "[]")
        selected_ids = {str(x) for x in (payload.get("selected_ids") or []) if x is not None}
        if selected_ids:
            rows = [
                r
                for r in all_enriched
                if str(r.get("internal_record_id") or r.get("functional_record_id")) in selected_ids
            ]
        else:
            rows = wizard._filter_refugee_records(all_enriched, payload)

        csv_text = export_beneficiaries_to_csv(rows)
        prog_name = wizard.program_id.program_mnemonic if wizard.program_id else ""
        mnemonic = (prog_name or "refugee_program").replace(" ", "_")
        return {
            "filename": f"{mnemonic}_beneficiaries.csv",
            "csv_content": csv_text,
            "row_count": len(rows),
        }


class G2PEnrollmentCycleRefugee(models.Model):
    _inherit = "g2p.enrollment.cycle"

    @api.model_create_multi
    def create(self, vals_list):
        _check_any_pbms_group(
            self.env,
            ENROLMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create enrolment cycles."),
        )
        return super().create(vals_list)

    def action_open_create_wizard(self):
        _check_any_pbms_group(
            self.env,
            ENROLMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create enrolment cycles."),
        )
        return super().action_open_create_wizard()

    def action_create_new_list(self):
        _check_any_pbms_group(
            self.env,
            ENROLMENT_CYCLE_CREATOR_GROUPS + LIST_CREATOR_GROUPS,
            _("You do not have permission to create enrolment lists."),
        )
        return super().action_create_new_list()

    def action_open_view(self):
        res = super().action_open_view()
        if (
            isinstance(res, dict)
            and res.get("res_model") == "g2p.bgtask.summary.wizard"
            and res.get("res_id")
            and not any(
                self.env.user.has_group(g)
                for g in (ENROLMENT_CYCLE_CREATOR_GROUPS + LIST_CREATOR_GROUPS)
            )
        ):
            self.env["g2p.bgtask.summary.wizard"].sudo().browse(res["res_id"]).write(
                {"can_create_list": False}
            )
        return res


class G2PDisbursementCycleRefugee(models.Model):
    _inherit = "g2p.disbursement.cycle"

    @api.model
    def create(self, vals):
        _check_any_pbms_group(
            self.env,
            DISBURSEMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create disbursement cycles."),
        )
        return super().create(vals)

    def action_open_create_wizard(self):
        _check_any_pbms_group(
            self.env,
            DISBURSEMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create disbursement cycles."),
        )
        return super().action_open_create_wizard()

    def action_create_new_list(self):
        _check_any_pbms_group(
            self.env,
            DISBURSEMENT_CYCLE_CREATOR_GROUPS + LIST_CREATOR_GROUPS,
            _("You do not have permission to create disbursement lists."),
        )
        return super().action_create_new_list()

    def action_open_view(self):
        res = super().action_open_view()
        if (
            isinstance(res, dict)
            and res.get("res_model") == "g2p.bgtask.summary.wizard"
            and res.get("res_id")
            and not any(
                self.env.user.has_group(g)
                for g in (DISBURSEMENT_CYCLE_CREATOR_GROUPS + LIST_CREATOR_GROUPS)
            )
        ):
            self.env["g2p.bgtask.summary.wizard"].sudo().browse(res["res_id"]).write(
                {"can_create_list": False}
            )
        return res


class G2PEnrollmentCycleCreateWizardRefugee(models.TransientModel):
    _inherit = "g2p.enrollment.cycle.create.wizard"

    def action_confirm(self):
        _check_any_pbms_group(
            self.env,
            ENROLMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create enrolment cycles."),
        )
        return super().action_confirm()


class G2PDisbursementCycleCreateWizardRefugee(models.TransientModel):
    _inherit = "g2p.disbursement.cycle.create.wizard"

    def action_confirm(self):
        """Require cycle creation permissions and at least one approved Enrolment Cycle."""
        self.ensure_one()
        _check_any_pbms_group(
            self.env,
            DISBURSEMENT_CYCLE_CREATOR_GROUPS,
            _("You do not have permission to create disbursement cycles."),
        )
        approved_enrol = self.env["g2p.beneficiary.list"].sudo().search_count([
            ("program_id", "=", self.program_id.id),
            ("list_stage", "=", "enrollment"),
            ("list_workflow_status", "=", "approved_final_enrolment"),
        ])
        if not approved_enrol:
            raise UserError(
                _(
                    "Cannot create a Disbursement Cycle for '%s' yet because no Enrolment Cycle has completed final approval. "
                    "Please approve an Enrolment Cycle first."
                )
                % (self.program_id.program_mnemonic or "")
            )
        # Keep immediate same-day schedules aligned with Bridge's UTC date when local TZ is ahead of UTC
        utc_today = datetime.now(timezone.utc).date()
        local_today = fields.Date.context_today(self)
        if (
            self.disbursement_schedule_date
            and self.disbursement_schedule_date > utc_today
            and self.disbursement_schedule_date <= local_today
        ):
            self.disbursement_schedule_date = utc_today
        return super().action_confirm()
