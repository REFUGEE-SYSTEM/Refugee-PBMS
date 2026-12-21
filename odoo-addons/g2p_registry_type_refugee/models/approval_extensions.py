from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


def _is_system_super_user(env):
    """True only for Odoo internal technical superuser (__system__ uid=1 with su)."""
    return bool(env.su and env.user.id == 1)


def _log_audit(env, event_type, outcome, **kwargs):
    if "g2p.pbms.audit.log" in env:
        env["g2p.pbms.audit.log"].log_event(event_type, outcome, **kwargs)


def _check_program_active_for_cycle_creation(
    env, program, action_name="create_cycle", list_stage=""
):
    """Block creating new cycles/lists unless the programme is Active."""
    if not program or not program.exists():
        return
    status = (program.program_status or "").strip().upper()
    if program.active and status == "ACTIVE":
        return
    status_label = (
        _("Inactive")
        if not program.active
        else (program.program_status or _("Not Active")).replace("_", " ").title()
    )
    msg = _(
        "Cannot create a new cycle or list because programme '%(name)s' is %(status)s (not Active). "
        "Only Active programmes allow new cycle creation."
    ) % {
        "name": program.program_mnemonic or program.display_name,
        "status": status_label,
    }
    _log_audit(
        env,
        "access_denied",
        "DENIED",
        target_model="g2p.program.definition",
        target_res_id=program.id,
        action_name=action_name,
        reason=msg,
        program_mnemonic=program.program_mnemonic or "",
        list_stage=list_stage or "",
        persist_on_rollback=True,
    )
    raise UserError(msg)


class G2PWorkflowStageHistoryRefugee(models.Model):
    _inherit = "g2p.workflow.stage.history"

    program_id = fields.Many2one(
        "g2p.program.definition",
        related="list_id.program_id",
        string="Programme",
        store=True,
        readonly=True,
    )
    program_mnemonic = fields.Char(
        related="list_id.program_id.program_mnemonic",
        string="Programme Name",
        store=True,
        readonly=True,
    )
    cycle_name = fields.Char(
        string="Cycle #",
        compute="_compute_cycle_and_list_summary",
        store=False,
    )
    list_number = fields.Integer(
        related="list_id.list_number",
        string="List #",
        store=False,
    )
    number_of_registrants = fields.Integer(
        related="list_id.number_of_registrants",
        string="# Beneficiaries",
        store=False,
    )

    @api.depends(
        "list_id.enrollment_cycle_id.cycle_name",
        "list_id.disbursement_cycle_id.cycle_name",
    )
    def _compute_cycle_and_list_summary(self):
        for rec in self:
            cycle = rec.list_id.enrollment_cycle_id or rec.list_id.disbursement_cycle_id
            rec.cycle_name = cycle.cycle_name if cycle else "-"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            prog_id = vals.get("program_id")
            if not prog_id and vals.get("enrollment_cycle_id"):
                cyc = self.env["g2p.enrollment.cycle"].sudo().browse(vals["enrollment_cycle_id"])
                prog_id = cyc.program_id.id if cyc.exists() else False
            if not prog_id and vals.get("disbursement_cycle_id"):
                cyc = self.env["g2p.disbursement.cycle"].sudo().browse(vals["disbursement_cycle_id"])
                prog_id = cyc.program_id.id if cyc.exists() else False
            if prog_id:
                prog = self.env["g2p.program.definition"].sudo().browse(prog_id)
                _check_program_active_for_cycle_creation(
                    self.env,
                    prog,
                    action_name="create_beneficiary_list",
                    list_stage=vals.get("list_stage") or "",
                )
        if not _is_system_super_user(self.env) and not self.env.context.get(
            "_pbms_approval_transition"
        ):
            for vals in vals_list:
                if vals.get("status") in ("APPROVED", "REJECTED"):
                    msg = _(
                        "Direct creation of approval or rejection history records is not permitted."
                    )
                    _log_audit(
                        self.env,
                        "access_denied",
                        "DENIED",
                        target_model=self._name,
                        action_name="create",
                        reason=msg,
                        persist_on_rollback=True,
                    )
                    raise AccessError(msg)
        return super().create(vals_list)

    def write(self, vals):
        if (
            not _is_system_super_user(self.env)
            and not self.env.context.get("_pbms_approval_transition")
            and any(k in vals for k in ("status", "acted_by", "acted_at"))
        ):
            msg = _(
                "Direct modification of approval history decisions is not permitted."
            )
            _log_audit(
                self.env,
                "access_denied",
                "DENIED",
                target_model=self._name,
                target_res_id=self[:1].id if self else 0,
                action_name="write",
                reason=msg,
                persist_on_rollback=True,
            )
            raise AccessError(msg)
        return super().write(vals)


class G2PBeneficiaryListApprovalRefugee(models.Model):
    _inherit = "g2p.beneficiary.list"

    def _get_sod_and_permission_issue(self, pending=None):
        """Return descriptive blocking reason if current user violates RBAC or SoD, else None."""
        self.ensure_one()
        user = self.env.user
        if _is_system_super_user(self.env):
            return None

        if self.list_stage == "enrollment":
            if not user.has_group("g2p_pbms.group_enrolment_approver"):
                return _("You must hold the Enrolment Approver role to act on enrolment lists.")
        elif self.list_stage == "disbursement":
            if not user.has_group("g2p_pbms.group_disbursement_approver"):
                return _("You must hold the Disbursement Approver role to act on disbursement lists.")
        else:
            return _("Role-based access check: unrecognized list stage for approval.")

        stage = pending.current_stage_id if pending else self.pending_stage_ids[:1].current_stage_id
        if stage and stage.group_id and stage.group_id not in user.groups_id:
            return _(
                "Role-based access check: stage '%(stage)s' requires group '%(group)s'."
            ) % {"stage": stage.stage_name, "group": stage.group_id.display_name}

        cycle = self.enrollment_cycle_id or self.disbursement_cycle_id
        if self.create_uid and self.create_uid.id == user.id:
            return _(
                "Separation of duties: you cannot approve or reject a beneficiary list you created."
            )
        if cycle and cycle.create_uid and cycle.create_uid.id == user.id:
            return _(
                "Separation of duties: the cycle creator cannot approve or reject lists in this cycle."
            )
        prior_acted = self.stage_history_ids.filtered(
            lambda h: h.status in ("APPROVED", "REJECTED") and h.acted_by.id == user.id
        )
        if prior_acted:
            return _(
                "Separation of duties: you have already reviewed a previous stage of this beneficiary list."
            )
        return None

    def _check_approval_permissions_and_sod(self, pending=None, action_name="approval"):
        self.ensure_one()
        issue = self._get_sod_and_permission_issue(pending=pending)
        if issue:
            is_rbac = "Role-based access" in issue or "role to act" in issue
            _log_audit(
                self.env,
                "access_denied" if is_rbac else "sod_blocked",
                "DENIED",
                target_model=self._name,
                target_res_id=self.id,
                action_name=action_name,
                reason=issue,
                program_mnemonic=self.program_id.program_mnemonic if self.program_id else "",
                list_stage=self.list_stage or "",
                persist_on_rollback=True,
            )
            if is_rbac:
                raise AccessError(issue)
            raise UserError(issue)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            prog_id = vals.get("program_id")
            if not prog_id and vals.get("enrollment_cycle_id"):
                cyc = self.env["g2p.enrollment.cycle"].sudo().browse(vals["enrollment_cycle_id"])
                prog_id = cyc.program_id.id if cyc.exists() else False
            if not prog_id and vals.get("disbursement_cycle_id"):
                cyc = self.env["g2p.disbursement.cycle"].sudo().browse(vals["disbursement_cycle_id"])
                prog_id = cyc.program_id.id if cyc.exists() else False
            if prog_id:
                prog = self.env["g2p.program.definition"].sudo().browse(prog_id)
                _check_program_active_for_cycle_creation(
                    self.env,
                    prog,
                    action_name="create_beneficiary_list",
                    list_stage=vals.get("list_stage") or "",
                )
        if not _is_system_super_user(self.env) and not self.env.context.get(
            "_pbms_approval_transition"
        ):
            for vals in vals_list:
                if vals.get("workflow_approval_status") in ("APPROVED", "REJECTED") or vals.get(
                    "list_workflow_status"
                ) in ("approved_final_enrolment", "approved_for_disbursement"):
                    msg = _(
                        "Direct creation of approved or rejected beneficiary lists is not permitted."
                    )
                    _log_audit(
                        self.env,
                        "access_denied",
                        "DENIED",
                        target_model=self._name,
                        action_name="create",
                        reason=msg,
                        list_stage=vals.get("list_stage") or "",
                        persist_on_rollback=True,
                    )
                    raise AccessError(msg)
        records = super().create(vals_list)
        for rec in records:
            _log_audit(
                self.env,
                "cycle_lifecycle",
                "ALLOWED",
                target_model=self._name,
                target_res_id=rec.id,
                action_name="create_beneficiary_list",
                reason=f"Created {rec.list_stage or 'cycle'} list '{rec.mnemonic or 'Version 1'}' (uuid={rec.beneficiary_list_id or '-'})",
                program_mnemonic=rec.program_id.program_mnemonic if rec.program_id else "",
                list_stage=rec.list_stage or "",
            )
        return records

    def write(self, vals):
        protected = {"workflow_approval_status", "list_workflow_status", "approval_date"}
        touched = set(vals.keys()) & protected
        if (
            touched
            and not _is_system_super_user(self.env)
            and not self.env.context.get("_pbms_approval_transition")
        ):
            initializing_pending = (
                vals.get("workflow_approval_status") in (None, "PENDING")
                and vals.get("list_workflow_status") in (None, "initiated")
                and "approval_date" not in vals
                and all(rec.workflow_approval_status in (False, "PENDING") for rec in self)
            )
            if not initializing_pending:
                msg = _(
                    "Direct modification of approval status fields is not permitted. "
                    "Use the approval workflow."
                )
                _log_audit(
                    self.env,
                    "access_denied",
                    "DENIED",
                    target_model=self._name,
                    target_res_id=self[:1].id if self else 0,
                    action_name="write",
                    reason=f"{msg} (fields={sorted(touched)})",
                    program_mnemonic=self[:1].program_id.program_mnemonic
                    if self and self[:1].program_id
                    else "",
                    list_stage=self[:1].list_stage if self else "",
                    persist_on_rollback=True,
                )
                raise AccessError(msg)
        return super().write(vals)

    def action_open_summary_wizard(self):
        program = self.program_id
        auto_enrol = bool(
            self.list_stage == "enrollment"
            and program
            and getattr(program, "auto_approve_enrolment", False)
            and getattr(program, "verifications_for_enrolment", 0) == 0
        )
        auto_disb = bool(
            self.list_stage == "disbursement"
            and program
            and getattr(program, "auto_approve_disbursement", False)
            and getattr(program, "verifications_for_disbursement", 0) == 0
        )
        target = self.with_context(_pbms_approval_transition=True) if (auto_enrol or auto_disb) else self
        res = super(G2PBeneficiaryListApprovalRefugee, target).action_open_summary_wizard()
        if (
            isinstance(res, dict)
            and res.get("res_model") == "g2p.bgtask.summary.wizard"
            and res.get("res_id")
            and not _is_system_super_user(self.env)
            and not self.env.user.has_group("g2p_pbms.group_beneficiary_list_editor")
        ):
            self.env["g2p.bgtask.summary.wizard"].sudo().browse(res["res_id"]).write(
                {"can_create_list": False}
            )
        return res

    def action_approve_stage(self, reason=None):
        res = True
        for rec in self:
            pending = rec.pending_stage_ids[:1]
            rec._check_approval_permissions_and_sod(
                pending=pending, action_name="action_approve_stage"
            )
            res = super(
                G2PBeneficiaryListApprovalRefugee,
                rec.with_context(_pbms_approval_transition=True),
            ).action_approve_stage(reason=reason)
            _log_audit(
                self.env,
                "approval",
                "ALLOWED",
                target_model=rec._name,
                target_res_id=rec.id,
                action_name="action_approve_stage",
                reason=reason or "Approved",
                program_mnemonic=rec.program_id.program_mnemonic if rec.program_id else "",
                list_stage=rec.list_stage or "",
            )
        return res

    def action_reject_stage(self, reason=None):
        res = True
        for rec in self:
            if not (reason or "").strip():
                raise ValidationError(
                    _("A rejection reason is required when rejecting a beneficiary list.")
                )
            pending = rec.pending_stage_ids[:1]
            rec._check_approval_permissions_and_sod(
                pending=pending, action_name="action_reject_stage"
            )
            res = super(
                G2PBeneficiaryListApprovalRefugee,
                rec.with_context(_pbms_approval_transition=True),
            ).action_reject_stage(reason=reason)
            _log_audit(
                self.env,
                "rejection",
                "ALLOWED",
                target_model=rec._name,
                target_res_id=rec.id,
                action_name="action_reject_stage",
                reason=reason,
                program_mnemonic=rec.program_id.program_mnemonic if rec.program_id else "",
                list_stage=rec.list_stage or "",
            )
        return res


class G2PWorkflowPendingStageRefugee(models.Model):
    _inherit = "g2p.workflow.pending.stage"

    list_created_by = fields.Many2one(
        "res.users",
        related="list_id.create_uid",
        string="Submitted By",
        readonly=True,
    )
    can_current_user_act = fields.Boolean(
        string="Can Approve / Reject",
        compute="_compute_user_approval_eligibility",
        store=False,
    )
    sod_block_reason = fields.Char(
        string="Approval Restriction Notice",
        compute="_compute_user_approval_eligibility",
        store=False,
    )

    @api.model
    def _has_approver_access(self):
        return (
            _is_system_super_user(self.env)
            or self.env.user.has_group("g2p_pbms.group_enrolment_approver")
            or self.env.user.has_group("g2p_pbms.group_disbursement_approver")
        )

    @api.model
    def check_approvals_access(self, action_name="approvals_access"):
        if not self._has_approver_access():
            msg = _(
                "Access denied: you must hold an Enrolment or Disbursement Approver role to access Approvals."
            )
            _log_audit(
                self.env,
                "access_denied",
                "DENIED",
                target_model=self._name,
                action_name=action_name,
                reason=msg,
                persist_on_rollback=True,
            )
            raise AccessError(msg)
        return True

    @api.depends(
        "list_id",
        "list_id.create_uid",
        "list_id.stage_history_ids.acted_by",
        "current_stage_id.group_id",
    )
    @api.depends_context("uid")
    def _compute_user_approval_eligibility(self):
        for rec in self:
            if not rec.list_id:
                rec.can_current_user_act = False
                rec.sod_block_reason = False
                continue
            issue = rec.list_id._get_sod_and_permission_issue(pending=rec)
            rec.can_current_user_act = not bool(issue)
            rec.sod_block_reason = issue or False

    @api.model
    def _get_approval_queue_stage_ids(self):
        if not self._has_approver_access():
            return []
        user = self.env.user
        is_su = _is_system_super_user(self.env)
        can_enrol = is_su or user.has_group("g2p_pbms.group_enrolment_approver")
        can_disb = is_su or user.has_group("g2p_pbms.group_disbursement_approver")
        all_stages = self.env["g2p.workflow.stage.definition"].search([])
        allowed_ids = []
        for stage in all_stages:
            if not is_su and stage.group_id not in user.groups_id:
                continue
            if stage.cycle_type == "ENROLMENT" and not can_enrol:
                continue
            if stage.cycle_type == "DISBURSEMENT" and not can_disb:
                continue
            allowed_ids.append(stage.id)
        return allowed_ids

    @api.model
    def get_approval_queue_domain(self):
        self.check_approvals_access(action_name="get_approval_queue_domain")
        return super().get_approval_queue_domain()

    def action_open_form(self):
        self.ensure_one()
        self.check_approvals_access(action_name="action_open_form")
        return super().action_open_form()

    def action_approve(self):
        self.ensure_one()
        self.list_id._check_approval_permissions_and_sod(
            pending=self, action_name="action_approve"
        )
        return super().action_approve()

    def action_reject(self):
        self.ensure_one()
        self.list_id._check_approval_permissions_and_sod(
            pending=self, action_name="action_reject"
        )
        return super().action_reject()

    def write(self, vals):
        if (
            not _is_system_super_user(self.env)
            and not self.env.context.get("_pbms_approval_transition")
            and not self.env.context.get("deleting_parent_program")
            and not self._has_approver_access()
        ):
            msg = _("Only authorized approvers can modify pending approval queue records.")
            _log_audit(
                self.env,
                "access_denied",
                "DENIED",
                target_model=self._name,
                target_res_id=self[:1].id if self else 0,
                action_name="write",
                reason=msg,
                persist_on_rollback=True,
            )
            raise AccessError(msg)
        return super().write(vals)

    def unlink(self):
        if (
            not _is_system_super_user(self.env)
            and not self.env.context.get("_pbms_approval_transition")
            and not self.env.context.get("deleting_parent_program")
            and not self._has_approver_access()
        ):
            msg = _("Only authorized approvers can remove pending approval queue records.")
            _log_audit(
                self.env,
                "access_denied",
                "DENIED",
                target_model=self._name,
                target_res_id=self[:1].id if self else 0,
                action_name="unlink",
                reason=msg,
                persist_on_rollback=True,
            )
            raise AccessError(msg)
        return super().unlink()

    @api.model
    def get_approval_overview_stats(self):
        """Return queue & history counts across pending, approved, and rejected workflow records."""
        self.check_approvals_access(action_name="get_approval_overview_stats")
        queue_domain = self.get_approval_queue_domain()
        pending_count = self.search_count(queue_domain)
        History = self.env["g2p.workflow.stage.history"]
        user = self.env.user
        allowed_types = []
        if _is_system_super_user(self.env) or user.has_group("g2p_pbms.group_enrolment_approver"):
            allowed_types.append("ENROLMENT")
        if _is_system_super_user(self.env) or user.has_group("g2p_pbms.group_disbursement_approver"):
            allowed_types.append("DISBURSEMENT")
        type_domain = [("list_type", "in", allowed_types)] if allowed_types else [("id", "=", False)]
        approved_count = History.search_count([("status", "=", "APPROVED")] + type_domain)
        rejected_count = History.search_count([("status", "=", "REJECTED")] + type_domain)
        return {
            "pending": pending_count,
            "approved": approved_count,
            "rejected": rejected_count,
            "all_history": approved_count + rejected_count,
        }


class G2PApprovalReasonWizardRefugee(models.TransientModel):
    _inherit = "g2p.approval.reason.wizard"

    program_mnemonic = fields.Char(
        related="pending_stage_id.program_mnemonic",
        string="Programme",
        readonly=True,
    )
    cycle_name = fields.Char(
        related="pending_stage_id.cycle_name",
        string="Cycle",
        readonly=True,
    )
    list_number = fields.Integer(
        related="pending_stage_id.list_number",
        string="List #",
        readonly=True,
    )
    list_stage = fields.Selection(
        related="pending_stage_id.list_stage",
        string="Type",
        readonly=True,
    )
    current_stage_name = fields.Char(
        related="pending_stage_id.current_stage_name",
        string="Stage",
        readonly=True,
    )
    number_of_registrants = fields.Integer(
        related="pending_stage_id.number_of_registrants",
        string="# Beneficiaries",
        readonly=True,
    )
    confirmation_message = fields.Char(
        string="Confirmation",
        compute="_compute_confirmation_message",
        store=False,
    )

    @api.depends(
        "action_type",
        "program_mnemonic",
        "cycle_name",
        "list_number",
        "current_stage_name",
        "number_of_registrants",
    )
    def _compute_confirmation_message(self):
        for rec in self:
            verb = "APPROVE" if rec.action_type == "approve" else "REJECT"
            rec.confirmation_message = _(
                "Confirm %(verb)s: %(prog)s / %(cycle)s / List #%(list_num)s "
                "(%(count)s beneficiaries) at stage '%(stage)s'."
            ) % {
                "verb": verb,
                "prog": rec.program_mnemonic or "-",
                "cycle": rec.cycle_name or "-",
                "list_num": rec.list_number or 1,
                "count": rec.number_of_registrants or 0,
                "stage": rec.current_stage_name or "-",
            }

    @api.model_create_multi
    def create(self, vals_list):
        self.env["g2p.workflow.pending.stage"].check_approvals_access(
            action_name="approval_reason_wizard_create"
        )
        Pending = self.env["g2p.workflow.pending.stage"]
        for vals in vals_list:
            pending_id = vals.get("pending_stage_id")
            if pending_id:
                pending = Pending.browse(pending_id)
                if pending.exists() and pending.list_id:
                    pending.list_id._check_approval_permissions_and_sod(
                        pending=pending, action_name="approval_reason_wizard_create"
                    )
        return super().create(vals_list)

    def action_confirm(self):
        self.ensure_one()
        if self.action_type == "reject" and not (self.reason or "").strip():
            raise ValidationError(_("A non-empty rejection reason is required."))
        pending = self.pending_stage_id
        if pending and pending.list_id:
            pending.list_id._check_approval_permissions_and_sod(
                pending=pending, action_name="approval_reason_wizard_confirm"
            )
        else:
            self.env["g2p.workflow.pending.stage"].check_approvals_access(
                action_name="approval_reason_wizard_confirm"
            )
        return super().action_confirm()


class G2PBgtaskSummaryWizardApprovalRefugee(models.TransientModel):
    _inherit = "g2p.bgtask.summary.wizard"

    @api.depends("pending_stage_id", "current_approval_status")
    @api.depends_context("uid")
    def _compute_show_approval_buttons(self):
        for rec in self:
            if not (rec.pending_stage_id and rec.current_approval_status == "PENDING"):
                rec.show_approval_buttons = False
                continue
            list_rec = rec.pending_stage_id.list_id
            if not list_rec:
                rec.show_approval_buttons = False
                continue
            issue = list_rec._get_sod_and_permission_issue(pending=rec.pending_stage_id)
            rec.show_approval_buttons = not bool(issue)

    def action_wizard_approve(self):
        self.ensure_one()
        if self.pending_stage_id and self.pending_stage_id.list_id:
            self.pending_stage_id.list_id._check_approval_permissions_and_sod(
                pending=self.pending_stage_id, action_name="action_wizard_approve"
            )
        else:
            self.env["g2p.workflow.pending.stage"].check_approvals_access(
                action_name="action_wizard_approve"
            )
        return super().action_wizard_approve()

    def action_wizard_reject(self):
        self.ensure_one()
        if self.pending_stage_id and self.pending_stage_id.list_id:
            self.pending_stage_id.list_id._check_approval_permissions_and_sod(
                pending=self.pending_stage_id, action_name="action_wizard_reject"
            )
        else:
            self.env["g2p.workflow.pending.stage"].check_approvals_access(
                action_name="action_wizard_reject"
            )
        return super().action_wizard_reject()

    def _check_direct_wizard_approval(self, expected_stage, action_name):
        self.ensure_one()
        if self.beneficiary_list_id:
            list_rec = self.env["g2p.beneficiary.list"].browse(self.beneficiary_list_id)
            if list_rec.exists():
                pending = list_rec.pending_stage_ids[:1]
                list_rec._check_approval_permissions_and_sod(
                    pending=pending, action_name=action_name
                )
                return
        required_group = (
            "g2p_pbms.group_enrolment_approver"
            if expected_stage == "enrollment"
            else "g2p_pbms.group_disbursement_approver"
        )
        if not _is_system_super_user(self.env) and not self.env.user.has_group(required_group):
            msg = _("You are not allowed to perform this approval action.")
            _log_audit(
                self.env,
                "access_denied",
                "DENIED",
                target_model=self._name,
                target_res_id=self.id,
                action_name=action_name,
                reason=msg,
                list_stage=expected_stage,
                persist_on_rollback=True,
            )
            raise AccessError(msg)

    def approve_final_enrollment(self):
        self._check_direct_wizard_approval("enrollment", "approve_final_enrollment")
        res = super(
            G2PBgtaskSummaryWizardApprovalRefugee,
            self.with_context(_pbms_approval_transition=True),
        ).approve_final_enrollment()
        _log_audit(
            self.env,
            "approval",
            "ALLOWED",
            target_model="g2p.beneficiary.list",
            target_res_id=self.beneficiary_list_id or 0,
            action_name="approve_final_enrollment",
            reason="Final enrollment approved",
            program_mnemonic=self.program_id.program_mnemonic if self.program_id else "",
            list_stage="enrollment",
        )
        return res

    def approve_for_disbursement(self):
        self._check_direct_wizard_approval("disbursement", "approve_for_disbursement")
        res = super(
            G2PBgtaskSummaryWizardApprovalRefugee,
            self.with_context(_pbms_approval_transition=True),
        ).approve_for_disbursement()
        _log_audit(
            self.env,
            "approval",
            "ALLOWED",
            target_model="g2p.beneficiary.list",
            target_res_id=self.beneficiary_list_id or 0,
            action_name="approve_for_disbursement",
            reason="Disbursement approved",
            program_mnemonic=self.program_id.program_mnemonic if self.program_id else "",
            list_stage="disbursement",
        )
        return res


class G2PEnrollmentCycleApprovalRefugee(models.Model):
    _inherit = "g2p.enrollment.cycle"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("program_id"):
                prog = self.env["g2p.program.definition"].sudo().browse(vals["program_id"])
                _check_program_active_for_cycle_creation(
                    self.env, prog, action_name="create_enrollment_cycle", list_stage="enrollment"
                )
        return super().create(vals_list)

    def action_create_new_list(self):
        for rec in self:
            _check_program_active_for_cycle_creation(
                self.env,
                rec.program_id,
                action_name="action_create_new_list",
                list_stage="enrollment",
            )
        return super().action_create_new_list()

    def write(self, vals):
        if (
            not _is_system_super_user(self.env)
            and not self.env.context.get("_pbms_approval_transition")
            and (vals.get("approved_for_enrollment") or vals.get("cycle_approved"))
        ):
            msg = _(
                "Direct modification of enrolment cycle approval state is not permitted."
            )
            _log_audit(
                self.env,
                "access_denied",
                "DENIED",
                target_model=self._name,
                target_res_id=self[:1].id if self else 0,
                action_name="write",
                reason=msg,
                list_stage="enrollment",
                persist_on_rollback=True,
            )
            raise AccessError(msg)
        return super().write(vals)


class G2PDisbursementCycleApprovalRefugee(models.Model):
    _inherit = "g2p.disbursement.cycle"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("program_id"):
                prog = self.env["g2p.program.definition"].sudo().browse(vals["program_id"])
                _check_program_active_for_cycle_creation(
                    self.env, prog, action_name="create_disbursement_cycle", list_stage="disbursement"
                )
        return super().create(vals_list)

    def action_create_new_list(self):
        for rec in self:
            _check_program_active_for_cycle_creation(
                self.env,
                rec.program_id,
                action_name="action_create_new_list",
                list_stage="disbursement",
            )
        return super().action_create_new_list()

    def write(self, vals):
        if (
            not _is_system_super_user(self.env)
            and not self.env.context.get("_pbms_approval_transition")
            and (vals.get("approved_for_disbursement") or vals.get("cycle_approved"))
        ):
            msg = _(
                "Direct modification of disbursement cycle approval state is not permitted."
            )
            _log_audit(
                self.env,
                "access_denied",
                "DENIED",
                target_model=self._name,
                target_res_id=self[:1].id if self else 0,
                action_name="write",
                reason=msg,
                list_stage="disbursement",
                persist_on_rollback=True,
            )
            raise AccessError(msg)
        return super().write(vals)


class G2PWorkflowStageDefinitionRefugee(models.Model):
    _inherit = "g2p.workflow.stage.definition"

    @api.model
    def default_get(self, fields_list):
        defaults = super().default_get(fields_list)
        if "stage_number" in fields_list and not defaults.get("stage_number"):
            defaults["stage_number"] = 1
        return defaults

    @api.constrains("stage_number")
    def _check_stage_number_positive(self):
        for stage in self:
            if stage.stage_number is None or stage.stage_number <= 0:
                raise ValidationError(
                    _("Negative or zero value is not applicable for Stage Number. Please enter a positive number (1 or greater).")
                )

    @api.onchange("stage_number")
    def _onchange_stage_number_positive(self):
        if self.stage_number is not False and self.stage_number is not None and self.stage_number <= 0:
            self.stage_number = 1
            return {
                "warning": {
                    "title": _("Invalid Stage Number"),
                    "message": _(
                        "Negative or zero value is not applicable for Stage Number. Please enter a positive number (1 or greater)."
                    ),
                }
            }

    def unlink(self):
        if not self.env.context.get("deleting_parent_program"):
            History = self.env["g2p.workflow.stage.history"].sudo()
            Pending = self.env["g2p.workflow.pending.stage"].sudo()
            for stage in self:
                if History.search_count([("stage_id", "=", stage.id)]) or Pending.search_count(
                    [("current_stage_id", "=", stage.id)]
                ):
                    raise UserError(
                        _(
                            "Cannot remove workflow stage '%s' because approval history or pending queue records already reference it. "
                            "Archive the programme or keep existing stages intact."
                        )
                        % (stage.stage_name or stage.stage_number)
                    )
        return super().unlink()
