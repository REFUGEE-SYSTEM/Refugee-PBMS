/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";
import { ConfirmationDialog, AlertDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { Notebook } from "@web/core/notebook/notebook";
import { FormController } from "@web/views/form/form_controller";
import { FormRenderer } from "@web/views/form/form_renderer";
import { formView } from "@web/views/form/form_view";
import { onMounted, onWillStart, onWillUnmount, useState, useSubEnv } from "@odoo/owl";

const STAGE_NEXT_MENU_XMLID = {
    "g2p_pbms.menu_g2p_programs": "g2p_pbms.menu_g2p_enrollment_cycles",
    "g2p_pbms.menu_g2p_enrollment_cycles": "g2p_pbms.menu_g2p_disbursement_cycles",
    "g2p_pbms.menu_g2p_disbursement_cycles": "g2p_pbms.menu_g2p_approval_queue",
    "g2p_pbms.menu_g2p_approval_queue": "g2p_pbms.menu_g2p_enrollment_cycles",
};

function resolveNextConfiguredStage(menuService, currentMenuXmlId) {
    if (!menuService || !menuService.getAll) {
        return null;
    }
    const allMenus = menuService.getAll();
    const mappedXmlId = STAGE_NEXT_MENU_XMLID[currentMenuXmlId];
    if (mappedXmlId) {
        const target = allMenus.find((m) => m.xmlid === mappedXmlId);
        return target && target.actionID ? target : null;
    }
    const pbmsRoot =
        allMenus.find((m) => m.xmlid === "g2p_pbms.menu_g2p_root") ||
        (menuService.getCurrentApp && menuService.getCurrentApp());
    if (!pbmsRoot || !Array.isArray(pbmsRoot.children)) {
        return null;
    }
    const childMenus = pbmsRoot.children
        .map((id) => menuService.getMenu(id))
        .filter(Boolean);
    const currentIndex = childMenus.findIndex((m) => m.xmlid === currentMenuXmlId);
    if (currentIndex < 0) {
        return null;
    }
    for (let i = currentIndex + 1; i < childMenus.length; i++) {
        if (childMenus[i].actionID) {
            return childMenus[i];
        }
    }
    return null;
}

async function navigateOrShowComplete(menuService, dialogService, currentMenuXmlId) {
    const nextStage = resolveNextConfiguredStage(menuService, currentMenuXmlId);
    if (nextStage) {
        await menuService.selectMenu(nextStage);
        return;
    }
    dialogService.add(AlertDialog, {
        title: _t("Workflow Complete"),
        body: _t("All configured workflow stages are complete."),
        confirmLabel: _t("OK"),
        confirmClass: "btn-primary",
    });
}

export class ProgramStepNotebook extends Notebook {
    setup() {
        super.setup();
        this.navState = useState({
            busy: false,
            highestCompletedIndex: -1,
            errorStepIndex: null,
            validationStepLabel: "",
            validationError: "",
        });
        onMounted(() => {
            if (this.wizardNav && this.wizardNav.getInitialStepIndex) {
                const targetIdx = this.wizardNav.getInitialStepIndex();
                if (typeof targetIdx === "number" && targetIdx > 0 && targetIdx < this.navItems.length) {
                    this.navState.highestCompletedIndex = Math.max(
                        this.navState.highestCompletedIndex,
                        targetIdx - 1
                    );
                    super.activatePage(this.navItems[targetIdx][0]);
                }
            }
        });
    }

    get wizardNav() {
        return this.env.programWizardNav;
    }

    get currentStepIndex() {
        const idx = this.navItems.findIndex((item) => item[0] === this.state.currentPage);
        return idx >= 0 ? idx : 0;
    }

    get totalSteps() {
        return this.navItems.length;
    }

    get currentStepNumber() {
        return this.totalSteps > 0 ? this.currentStepIndex + 1 : 0;
    }

    get currentStepTitle() {
        const item = this.navItems[this.currentStepIndex];
        return item && item[1] ? item[1].title : "";
    }

    get showWizardNav() {
        return this.totalSteps > 1 && (!this.wizardNav || this.wizardNav.isActive());
    }

    get showWorkflowStepper() {
        return (
            this.showWizardNav &&
            Boolean(this.wizardNav && this.wizardNav.showWorkflowStepper && this.wizardNav.showWorkflowStepper())
        );
    }

    get isFirstStep() {
        return this.currentStepIndex <= 0;
    }

    get isLastStep() {
        return this.totalSteps > 0 && this.currentStepIndex >= this.totalSteps - 1;
    }

    get isSubmitMode() {
        return this.wizardNav ? this.wizardNav.isSubmitMode() : true;
    }

    get canSubmit() {
        return this.wizardNav ? this.wizardNav.canSubmit() : false;
    }

    get canSaveDraft() {
        return this.wizardNav && this.wizardNav.canSaveDraft ? this.wizardNav.canSaveDraft() : false;
    }

    get showSaveDraftButton() {
        return this.canSaveDraft && this.canSubmit;
    }

    get showNextButton() {
        return !this.isLastStep || !this.isSubmitMode;
    }

    get showSubmitButton() {
        return this.isLastStep && this.isSubmitMode && this.canSubmit;
    }

    get draftSavedTimestamp() {
        return this.wizardNav && this.wizardNav.getDraftSavedAt ? this.wizardNav.getDraftSavedAt() : "";
    }

    get stepperSteps() {
        const currentIdx = this.currentStepIndex;
        const completedCap = Math.max(this.navState.highestCompletedIndex, currentIdx - 1);
        return this.navItems
            .map((item, idx) => ({ item, idx }))
            .filter(({ item }) => item[1] && item[1].isVisible !== false)
            .map(({ item, idx }) => {
                const isCurrent = idx === currentIdx;
                const hasError = this.navState.errorStepIndex === idx;
                const isCompleted = !isCurrent && !hasError && idx <= completedCap;
                const canNavigate =
                    !item[1].isDisabled && (isCompleted || isCurrent || idx === currentIdx + 1 || idx < currentIdx);
                let statusClass = "is-pending";
                if (hasError) {
                    statusClass = "is-error";
                } else if (isCurrent) {
                    statusClass = "is-current";
                } else if (isCompleted) {
                    statusClass = "is-completed";
                }
                return {
                    id: item[0],
                    index: idx,
                    number: idx + 1,
                    title: item[1].title || `${_t("Step")} ${idx + 1}`,
                    isCurrent,
                    isCompleted,
                    hasError,
                    canNavigate,
                    statusClass,
                    tooltip: isCompleted
                        ? `${_t("Return to")} ${item[1].title}`
                        : item[1].title,
                };
            });
    }

    clearValidationBanner() {
        this.navState.errorStepIndex = null;
        this.navState.validationStepLabel = "";
        this.navState.validationError = "";
    }

    async _runValidationForStep(stepIdx) {
        if (!this.wizardNav) {
            return true;
        }
        const result = await this.wizardNav.validateBeforeForward(stepIdx, this.currentStepTitle);
        if (result && result.valid === false) {
            this.navState.errorStepIndex =
                typeof result.stepIndex === "number" ? result.stepIndex : stepIdx;
            this.navState.validationStepLabel = result.stepLabel || this.currentStepTitle || _t("Validation Error");
            this.navState.validationError =
                result.message || _t("Please complete all required fields before proceeding.");
            return false;
        }
        if (result === false) {
            this.navState.errorStepIndex = stepIdx;
            this.navState.validationStepLabel = this.currentStepTitle || _t("Validation Error");
            this.navState.validationError = _t("Please complete all required fields before proceeding.");
            return false;
        }
        this.clearValidationBanner();
        return true;
    }

    async activatePage(pageId) {
        if (this.disabledPages.includes(pageId) || this.navState.busy) {
            return;
        }
        const targetIndex = this.navItems.findIndex((item) => item[0] === pageId);
        if (targetIndex > this.currentStepIndex) {
            this.navState.busy = true;
            try {
                const ok = await this._runValidationForStep(this.currentStepIndex);
                if (!ok) {
                    return;
                }
                this.navState.highestCompletedIndex = Math.max(
                    this.navState.highestCompletedIndex,
                    this.currentStepIndex
                );
            } finally {
                this.navState.busy = false;
            }
        } else {
            this.clearValidationBanner();
        }
        super.activatePage(pageId);
    }

    async onStepperClick(step) {
        if (!step || this.navState.busy) {
            return;
        }
        if (step.index === this.currentStepIndex) {
            return;
        }
        await this.activatePage(step.id);
    }

    onBackClick() {
        if (this.isFirstStep || this.navState.busy) {
            return;
        }
        this.clearValidationBanner();
        const prevItem = this.navItems[this.currentStepIndex - 1];
        if (prevItem) {
            super.activatePage(prevItem[0]);
        }
    }

    async onNextClick() {
        if (this.navState.busy) {
            return;
        }
        this.navState.busy = true;
        try {
            const ok = await this._runValidationForStep(this.currentStepIndex);
            if (!ok) {
                return;
            }
            this.navState.highestCompletedIndex = Math.max(
                this.navState.highestCompletedIndex,
                this.currentStepIndex
            );
            if (this.isLastStep) {
                if (this.wizardNav && this.wizardNav.onFinalNext) {
                    await this.wizardNav.onFinalNext();
                }
                return;
            }
            const nextItem = this.navItems[this.currentStepIndex + 1];
            if (nextItem) {
                super.activatePage(nextItem[0]);
            }
        } finally {
            this.navState.busy = false;
        }
    }

    async onSaveDraftClick() {
        if (this.navState.busy || !this.wizardNav || !this.wizardNav.saveDraft) {
            return;
        }
        this.navState.busy = true;
        try {
            const ok = await this._runValidationForStep(this.currentStepIndex);
            if (!ok) {
                return;
            }
            await this.wizardNav.saveDraft(this.currentStepIndex);
        } finally {
            this.navState.busy = false;
        }
    }

    async onSubmitClick() {
        if (this.navState.busy || !this.wizardNav) {
            return;
        }
        this.navState.busy = true;
        try {
            const ok = await this._runValidationForStep(this.currentStepIndex);
            if (!ok) {
                return;
            }
            this.navState.highestCompletedIndex = Math.max(
                this.navState.highestCompletedIndex,
                this.currentStepIndex
            );
            await this.wizardNav.submitProgram();
        } finally {
            this.navState.busy = false;
        }
    }
}

ProgramStepNotebook.template = "g2p_registry_type_refugee.ProgramStepNotebook";

export class ProgramWizardFormRenderer extends FormRenderer { }
ProgramWizardFormRenderer.components = {
    ...FormRenderer.components,
    Notebook: ProgramStepNotebook,
};

class BaseStepWizardFormController extends FormController {
    setup() {
        super.setup();
        this.wizardDialog = useService("dialog");
        this.wizardMenu = useService("menu");
        this.wizardNotification = useService("notification");
        this.wizardOrm = useService("orm");
        this._skipLeaveGuard = false;
        this._savingDraft = false;
        useSubEnv({
            programWizardNav: {
                isActive: () => this.isWizardActive(),
                showWorkflowStepper: () => this.showWorkflowStepper(),
                isSubmitMode: () => this.isSubmitMode(),
                canSaveDraft: () => this.canSaveDraft(),
                getDraftSavedAt: () => this.getDraftSavedAt(),
                getInitialStepIndex: () => this.getInitialStepIndex(),
                validateBeforeForward: (stepIdx, stepLabel) =>
                    this.validateBeforeForward(stepIdx, stepLabel),
                saveDraft: (stepIdx) => this.saveDraft(stepIdx),
                submitProgram: () => this.submitProgram(),
                onFinalNext: () => this.onFinalNext(),
                canSubmit: () =>
                    (this.canEdit || (this.canCreate && this.model.root.isNew)) &&
                    this.model.root.isInEdition,
            },
        });
    }

    isWizardActive() {
        return true;
    }

    showWorkflowStepper() {
        return false;
    }

    isSubmitMode() {
        return true;
    }

    canSaveDraft() {
        return this.model.root.resModel === "g2p.program.definition";
    }

    getDraftSavedAt() {
        const dt = this.model.root.data && this.model.root.data.last_draft_saved_at;
        if (!dt) {
            return "";
        }
        if (typeof dt === "string") {
            return dt;
        }
        if (dt.toFormat) {
            return dt.toFormat("yyyy-MM-dd HH:mm");
        }
        return String(dt);
    }

    getInitialStepIndex() {
        const ctxStep = this.props.context && this.props.context.resume_draft_step;
        if (typeof ctxStep === "number") {
            return ctxStep;
        }
        return (this.model.root.data && this.model.root.data.draft_step_index) || 0;
    }

    getCurrentMenuXmlId() {
        return "g2p_pbms.menu_g2p_programs";
    }

    _collectInvalidFieldLabels() {
        const root = this.model.root;
        const missing = [];
        for (const [name, field] of Object.entries(root.fields || {})) {
            if (root.isInvalid && root.isInvalid(name)) {
                missing.push(field.string || name);
            }
        }
        return missing;
    }

    _getEligibilityRuleRecords() {
        const list = this.model?.root?.data?.eligibility_rule_ids;
        return Array.isArray(list?.records) ? list.records : [];
    }

    _getBenefitCodeRecords() {
        const list = this.model?.root?.data?.program_benefit_code_ids;
        return Array.isArray(list?.records) ? list.records : [];
    }

    _validateBenefitCodes() {
        if (this.model?.root?.resModel !== "g2p.program.definition") {
            return { valid: true };
        }
        const codes = this._getBenefitCodeRecords();
        if (!codes.length) {
            return {
                valid: false,
                message: _t("Benefit Code is required. Please select at least one Benefit Code before proceeding or saving this program."),
            };
        }
        for (const code of codes) {
            const data = code?.data || {};
            if (!data.benefit_code_id) {
                return {
                    valid: false,
                    message: _t("Benefit Code is required for each entry in Program Benefit Codes."),
                };
            }
            if (typeof data.max_quantity === "number" && data.max_quantity <= 0) {
                return {
                    valid: false,
                    message: _t("Maximum Quantity must be greater than zero for the selected Benefit Code."),
                };
            }
        }
        return { valid: true };
    }

    _validateEligibilityRules() {
        if (this.model?.root?.resModel !== "g2p.program.definition") {
            return { valid: true };
        }
        const rules = this._getEligibilityRuleRecords();
        if (!rules.length) {
            return {
                valid: false,
                message: _t("At least one eligibility rule is required before proceeding or saving this program."),
            };
        }
        for (const rule of rules) {
            const data = rule?.data || {};
            const mnemonic = String(data.mnemonic || "").trim();
            const domain = String(data.pbms_domain || "").trim();
            if (!mnemonic || !domain || domain === "[]" || domain === "()") {
                return {
                    valid: false,
                    message: _t("Each eligibility rule must have a valid Rule Mnemonic and non-empty Domain condition."),
                };
            }
        }
        return { valid: true };
    }

    async validateBeforeForward(stepIdx = undefined, stepLabel = "") {
        const valid = await this.model.root.checkValidity({ displayNotification: true });
        if (!valid) {
            const invalidLabels = this._collectInvalidFieldLabels();
            const details = invalidLabels.length
                ? `${_t("Missing or invalid required fields")}: ${invalidLabels.join(", ")}`
                : _t("Please fill in all required fields on this step before continuing.");
            return {
                valid: false,
                stepIndex: stepIdx,
                stepLabel: stepLabel || `${_t("Step")} ${(stepIdx ?? 0) + 1}`,
                message: details,
            };
        }
        const isBenefitCodeStep = String(stepLabel || "").toLowerCase().includes("benefit code");
        const isEligibilityStep = String(stepLabel || "").toLowerCase().includes("eligibility");
        const isSubmit = stepIdx === undefined;
        if (this.model?.root?.resModel === "g2p.program.definition" && (isBenefitCodeStep || isSubmit)) {
            const benefitCheck = this._validateBenefitCodes();
            if (!benefitCheck.valid) {
                return {
                    valid: false,
                    stepIndex: stepIdx,
                    stepLabel: stepLabel || _t("Program Benefit Codes"),
                    message: benefitCheck.message,
                };
            }
        }
        if (this.model?.root?.resModel === "g2p.program.definition" && (isEligibilityStep || isSubmit)) {
            const eligCheck = this._validateEligibilityRules();
            if (!eligCheck.valid) {
                return {
                    valid: false,
                    stepIndex: stepIdx,
                    stepLabel: stepLabel || _t("Eligibility Rules"),
                    message: eligCheck.message,
                };
            }
        }
        return { valid: true };
    }

    async saveButtonClicked(params) {
        if (
            !this._savingDraft &&
            this.model?.root?.resModel === "g2p.program.definition" &&
            this.model?.root?.data?.program_status !== "DRAFT"
        ) {
            const benefitCheck = this._validateBenefitCodes();
            if (!benefitCheck.valid) {
                this.wizardNotification.add(benefitCheck.message, { type: "danger" });
                return false;
            }
            const eligCheck = this._validateEligibilityRules();
            if (!eligCheck.valid) {
                this.wizardNotification.add(eligCheck.message, { type: "danger" });
                return false;
            }
        }
        return await super.saveButtonClicked(params);
    }

    async saveDraft(stepIdx = 0) {
        if (!this.canSaveDraft()) {
            return false;
        }
        this._skipLeaveGuard = true;
        this._savingDraft = true;
        try {
            if (!this.model.root.data.program_status || this.model.root.data.program_status === "DRAFT") {
                await this.model.root.update({
                    program_status: "DRAFT",
                    draft_step_index: stepIdx,
                });
            } else {
                await this.model.root.update({ draft_step_index: stepIdx });
            }
            const saved = await this.saveButtonClicked({ closable: false });
            if (saved && this.model.root.resId) {
                const info = await this.wizardOrm.call(
                    "g2p.program.definition",
                    "action_save_draft",
                    [[this.model.root.resId], stepIdx],
                    {}
                );
                await this.model.root.load();
                const savedAt = (info && info.last_draft_saved_at) || this.getDraftSavedAt();
                this.wizardNotification.add(
                    savedAt
                        ? `${_t("Draft saved at")} ${savedAt}`
                        : _t("Programme draft saved."),
                    { type: "success" }
                );
            }
            return saved;
        } finally {
            this._savingDraft = false;
            this._skipLeaveGuard = false;
        }
    }

    async beforeLeave() {
        if (
            this.model.root.resModel === "g2p.program.definition" &&
            this.model.root.dirty &&
            !this._skipLeaveGuard
        ) {
            return await new Promise((resolve) => {
                this.wizardDialog.add(ConfirmationDialog, {
                    title: _t("Unsaved Changes"),
                    body: _t("You have unsaved changes in this programme configuration. Discard changes and leave, or cancel to keep editing?"),
                    confirmLabel: _t("Discard & Leave"),
                    confirmClass: "btn-danger",
                    confirm: async () => {
                        await this.model.root.discard();
                        resolve(true);
                    },
                    cancelLabel: _t("Stay on Page"),
                    cancel: () => resolve(false),
                });
            });
        }
        return await super.beforeLeave();
    }

    async beforeUnload(ev) {
        if (
            this.model.root.resModel === "g2p.program.definition" &&
            this.model.root.dirty &&
            !this._skipLeaveGuard
        ) {
            ev.preventDefault();
            ev.returnValue = _t("You have unsaved changes in this programme configuration.");
            return;
        }
        return await super.beforeUnload(ev);
    }

    async onFinalNext() {
        await navigateOrShowComplete(
            this.wizardMenu,
            this.wizardDialog,
            this.getCurrentMenuXmlId()
        );
    }

    async submitProgram() {
        const validation = await this.validateBeforeForward();
        if (!validation.valid) {
            if (validation.message) {
                this.wizardNotification.add(validation.message, { type: "danger" });
            }
            return false;
        }
        this._skipLeaveGuard = true;
        let saved = false;
        try {
            saved = await this.saveButtonClicked({ closable: true });
        } finally {
            this._skipLeaveGuard = false;
        }
        if (saved && this.model.root.resId) {
            const nextStage = resolveNextConfiguredStage(
                this.wizardMenu,
                this.getCurrentMenuXmlId()
            );
            if (nextStage) {
                this.wizardDialog.add(ConfirmationDialog, {
                    title: _t("Success"),
                    body: _t("Program saved successfully."),
                    confirmLabel: `${_t("Next")}: ${nextStage.name}`,
                    confirmClass: "btn-primary",
                    confirm: () => this.wizardMenu.selectMenu(nextStage),
                    cancelLabel: _t("Stay Here"),
                    cancel: () => { },
                });
            } else {
                this.wizardDialog.add(AlertDialog, {
                    title: _t("Workflow Complete"),
                    body: _t("Program saved successfully. All configured workflow stages are complete."),
                    confirmLabel: _t("OK"),
                    confirmClass: "btn-primary",
                });
            }
        }
        return saved;
    }
}

export class ProgramWizardFormController extends BaseStepWizardFormController { }

export class CycleSummaryWizardFormController extends BaseStepWizardFormController {
    setup() {
        super.setup();
        this._pollTimer = null;
        this._pollingBusy = false;
        onMounted(() => this._startProcessingPollIfNeeded());
        onWillUnmount(() => this._stopProcessingPoll());
    }

    _hasActiveProcessing() {
        const d = (this.model && this.model.root && this.model.root.data) || {};
        const active = new Set(["pending", "processing"]);
        return (
            active.has((d.eligibility_process_status || "").toLowerCase()) ||
            (d.list_stage === "disbursement" &&
                (active.has((d.computation_status || "").toLowerCase()) ||
                    active.has((d.envelope_status || "").toLowerCase()) ||
                    active.has((d.disbursement_batch_status || "").toLowerCase())))
        );
    }

    _stopProcessingPoll() {
        if (this._pollTimer) {
            clearInterval(this._pollTimer);
            this._pollTimer = null;
        }
    }

    _startProcessingPollIfNeeded() {
        this._stopProcessingPoll();
        if (!this._hasActiveProcessing()) {
            return;
        }
        this._pollTimer = setInterval(async () => {
            if (this._pollingBusy || !this.model || !this.model.root || !this.model.root.resId) {
                return;
            }
            if (!this._hasActiveProcessing()) {
                this._stopProcessingPoll();
                return;
            }
            this._pollingBusy = true;
            try {
                await this.wizardOrm.call(
                    "g2p.bgtask.summary.wizard",
                    "action_refresh_snapshot",
                    [[this.model.root.resId]],
                    {}
                );
                await this.model.root.load();
                if (!this._hasActiveProcessing()) {
                    this._stopProcessingPoll();
                }
            } catch (_err) {
                // Keep manual Refresh available if polling RPC fails
            } finally {
                this._pollingBusy = false;
            }
        }, 5000);
    }

    isWizardActive() {
        return ["enrollment", "disbursement"].includes(this.model.root.data.list_stage);
    }

    isSubmitMode() {
        return false;
    }

    canSaveDraft() {
        return false;
    }

    getCurrentMenuXmlId() {
        return this.model.root.data.list_stage === "disbursement"
            ? "g2p_pbms.menu_g2p_disbursement_cycles"
            : "g2p_pbms.menu_g2p_enrollment_cycles";
    }
}

export class ApprovalDetailWizardFormController extends BaseStepWizardFormController {
    isSubmitMode() {
        return false;
    }

    canSaveDraft() {
        return false;
    }

    getCurrentMenuXmlId() {
        return "g2p_pbms.menu_g2p_approval_queue";
    }
}

function createWizardFormView(Controller) {
    return {
        ...formView,
        Controller,
        Renderer: ProgramWizardFormRenderer,
    };
}

registry.category("views").add("g2p_program_wizard_form", createWizardFormView(ProgramWizardFormController));
registry.category("views").add("g2p_cycle_summary_wizard_form", createWizardFormView(CycleSummaryWizardFormController));
registry.category("views").add("g2p_enrollment_cycle_wizard_form", createWizardFormView(CycleSummaryWizardFormController));
registry.category("views").add("g2p_approval_detail_wizard_form", createWizardFormView(ApprovalDetailWizardFormController));

const APPROVAL_TABS = [
    { id: "queue", title: _t("Approval Queue") },
    { id: "history", title: _t("Approval History") },
];

const ApprovalsAction = registry.category("actions").get("g2p_approvals_tabbed");
if (ApprovalsAction) {
    patch(ApprovalsAction.prototype, {
        setup() {
            super.setup();
            this.wizardMenu = useService("menu");
            this.wizardDialog = useService("dialog");
            this.approvalStats = useState({ pending: 0, approved: 0, rejected: 0 });
            this.historyState = useState({ statusFilter: "all" });
            this.rbacState = useState({ authorized: false, checked: false });

            onWillStart(async () => {
                const [canEnrolApprove, canDisbApprove] = await Promise.all([
                    this.user.hasGroup("g2p_pbms.group_enrolment_approver"),
                    this.user.hasGroup("g2p_pbms.group_disbursement_approver"),
                ]);
                this.rbacState.authorized = Boolean(canEnrolApprove || canDisbApprove);
                this.rbacState.checked = true;
                if (!this.rbacState.authorized) {
                    return;
                }
                try {
                    const stats = await this.rpc(
                        "/web/dataset/call_kw/g2p.workflow.pending.stage/get_approval_overview_stats",
                        {
                            model: "g2p.workflow.pending.stage",
                            method: "get_approval_overview_stats",
                            args: [],
                            kwargs: {},
                        }
                    );
                    if (stats) {
                        this.approvalStats.pending = stats.pending || 0;
                        this.approvalStats.approved = stats.approved || 0;
                        this.approvalStats.rejected = stats.rejected || 0;
                    }
                } catch (_err) {
                    // Preserve Approvals screen even if stats RPC fails
                }
            });
        },
        setHistoryStatusFilter(statusFilter) {
            this.historyState.statusFilter = statusFilter;
        },
        get historyViewProps() {
            const base = super.historyViewProps;
            const filter = this.historyState ? this.historyState.statusFilter : "all";
            let domain = [["status", "in", ["APPROVED", "REJECTED", "PENDING"]]];
            if (filter && filter !== "all") {
                domain = [["status", "=", filter]];
            }
            return {
                ...base,
                domain,
            };
        },
        get approvalTabs() {
            return APPROVAL_TABS;
        },
        get currentApprovalStepIndex() {
            const idx = APPROVAL_TABS.findIndex((t) => t.id === this.state.activeTab);
            return idx >= 0 ? idx : 0;
        },
        get isFirstApprovalStep() {
            return this.currentApprovalStepIndex <= 0;
        },
        get isLastApprovalStep() {
            return this.currentApprovalStepIndex >= APPROVAL_TABS.length - 1;
        },
        get currentApprovalStepTitle() {
            const tab = APPROVAL_TABS[this.currentApprovalStepIndex];
            return tab ? tab.title : "";
        },
        onApprovalBackClick() {
            if (!this.isFirstApprovalStep) {
                this.onTabClick(APPROVAL_TABS[this.currentApprovalStepIndex - 1].id);
            }
        },
        async onApprovalNextClick() {
            if (!this.isLastApprovalStep) {
                this.onTabClick(APPROVAL_TABS[this.currentApprovalStepIndex + 1].id);
                return;
            }
            await navigateOrShowComplete(
                this.wizardMenu,
                this.wizardDialog,
                "g2p_pbms.menu_g2p_approval_queue"
            );
        },
    });
}
