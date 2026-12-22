#!/usr/bin/env python3
"""
Automated RBAC, Separation-of-Duties, Envelope-Line ACL, Audit Logging,
and Keycloak OIDC Verification Suite for OpenG2P PBMS (Odoo 17).

Runs against:
  1. Live PBMS Odoo HTTP XML-RPC / JSON-RPC (http://localhost:8369, db=pbmsdb)
  2. Live Keycloak OIDC Token Endpoint (http://localhost:8280/realms/refugee)
  3. Live Odoo ORM environment inside container (refugee-pbms-pbms-odoo-1) for
     direct model/view/menu verification on admin, admin@refugee.local, and
     alex.carter@refugee.local with clean transaction rollback.
"""

import base64
import json
import os
import subprocess
import sys
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xmlrpc.client


ODOO_URL = os.getenv("PBMS_ODOO_URL", "http://127.0.0.1:8369")
ODOO_DB = os.getenv("PBMS_ODOO_DB", "pbmsdb")
ADMIN_LOGIN = "admin"
ADMIN_PASSWORD = os.getenv("PBMS_ODOO_ADMIN_PASSWORD", "admin")
KEYCLOAK_TOKEN_URL = os.getenv(
    "PBMS_KEYCLOAK_TOKEN_URL",
    "http://127.0.0.1:8280/realms/refugee/protocol/openid-connect/token",
)
KEYCLOAK_CLIENT_ID = "portal-hub"
ODOO_CONTAINER = os.getenv("PBMS_ODOO_CONTAINER", "refugee-pbms-pbms-odoo-1")


def _decode_jwt_payload(token):
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8"))


class RpcClient:
    """Lightweight Odoo JSON-RPC + XML-RPC client."""

    def __init__(self, base_url, db, login, password):
        self.base_url = base_url.rstrip("/")
        self.db = db
        self.login = login
        self.password = password
        self.common = xmlrpc.client.ServerProxy(f"{self.base_url}/xmlrpc/2/common")
        self.models = xmlrpc.client.ServerProxy(f"{self.base_url}/xmlrpc/2/object")
        self.uid = self.common.authenticate(self.db, self.login, self.password, {})
        if not self.uid:
            raise RuntimeError(f"Failed XML-RPC authentication for {self.login}")
        self.session_cookie = None

    def authenticate_http(self):
        url = f"{self.base_url}/web/session/authenticate"
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "call",
                "params": {"db": self.db, "login": self.login, "password": self.password},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            for part in resp.headers.get("Set-Cookie", "").split(";"):
                if "session_id=" in part:
                    self.session_cookie = part.strip()
                    break
            data = json.loads(resp.read().decode("utf-8"))
        if not self.session_cookie or "error" in data:
            raise RuntimeError(f"HTTP session auth failed for {self.login}: {data}")
        return data.get("result")

    def xmlrpc(self, model, method, *args, **kwargs):
        return self.models.execute_kw(
            self.db, self.uid, self.password, model, method, list(args), kwargs
        )

    def jsonrpc(self, model, method, args=None, kwargs=None):
        if not self.session_cookie:
            self.authenticate_http()
        url = f"{self.base_url}/web/dataset/call_kw/{model}/{method}"
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "call",
                "params": {
                    "model": model,
                    "method": method,
                    "args": args or [],
                    "kwargs": kwargs or {},
                },
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Cookie": self.session_cookie,
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if "error" in data:
            raise RuntimeError(json.dumps(data["error"]))
        return data.get("result")


class TestPbmsRbacLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_rpc = RpcClient(ODOO_URL, ODOO_DB, ADMIN_LOGIN, ADMIN_PASSWORD)
        cls.admin_rpc.authenticate_http()
        cls.cleanup_records = []

        # Create a temporary disbursement-approver RPC user cloned from Alex's role
        # to exercise live HTTP JSON-RPC / XML-RPC checks over the network, while
        # TestPbmsRbacOdooContainer below also verifies Alex Carter (id=15) directly.
        suffix = uuid.uuid4().hex[:6]
        cls.temp_approver_login = f"_test_disb_approver_{suffix}@refugee.local"
        cls.temp_approver_pass = f"TestPass_{suffix}!"
        disb_group_xmlids = [
            "base.group_user",
            "g2p_pbms.group_disbursement_approval",
            "g2p_pbms.group_disbursement_1",
            "g2p_pbms.group_disbursement_2",
        ]
        group_ids = []
        for xmlid in disb_group_xmlids:
            mod, name = xmlid.split(".", 1)
            imd = cls.admin_rpc.xmlrpc(
                "ir.model.data",
                "search_read",
                [("module", "=", mod), ("name", "=", name)],
                fields=["res_id"],
            )
            assert imd, f"Group not found: {xmlid}"
            group_ids.append(imd[0]["res_id"])
        cls.temp_approver_uid = cls.admin_rpc.xmlrpc(
            "res.users",
            "create",
            {
                "name": f"Temp Disb Approver {suffix}",
                "login": cls.temp_approver_login,
                "email": cls.temp_approver_login,
                "password": cls.temp_approver_pass,
                "groups_id": [(6, 0, group_ids)],
            },
        )
        cls.approver_rpc = RpcClient(
            ODOO_URL, ODOO_DB, cls.temp_approver_login, cls.temp_approver_pass
        )
        cls.approver_rpc.authenticate_http()

    @classmethod
    def tearDownClass(cls):
        # Archive/clean temporary synthetic records via Odoo ORM inside container
        prog_ids = [r[1] for r in cls.cleanup_records if r[0] == "program"]
        bc_ids = [r[1] for r in cls.cleanup_records if r[0] == "benefit_code"]
        cleanup_script = f"""
for pid in {prog_ids}:
    prog = env['g2p.program.definition'].sudo().browse(pid)
    if prog.exists():
        env['g2p.bgtask.summary.wizard'].sudo().search([('program_id', '=', pid)]).unlink()
        prog.unlink()
for bid in {bc_ids}:
    bc = env['g2p.benefit.codes'].sudo().browse(bid)
    if bc.exists():
        bc.unlink()
u = env['res.users'].sudo().browse({cls.temp_approver_uid})
if u.exists():
    env['g2p.bgtask.summary.wizard'].sudo().search([('create_uid', '=', u.id)]).unlink()
    partner = u.partner_id
    u.unlink()
    if partner.exists():
        partner.unlink()
env.cr.commit()
"""
        subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                ODOO_CONTAINER,
                "odoo",
                "shell",
                "-c",
                "/etc/odoo/odoo.conf",
                "-d",
                ODOO_DB,
                "--no-http",
            ],
            input=cleanup_script.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def _keycloak_token_claims(self, username, password):
        body = urllib.parse.urlencode(
            {
                "client_id": KEYCLOAK_CLIENT_ID,
                "grant_type": "password",
                "username": username,
                "password": password,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            KEYCLOAK_TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            token_data = json.loads(resp.read().decode("utf-8"))
        return _decode_jwt_payload(token_data["access_token"])

    def test_01_keycloak_oidc_claims(self):
        admin_claims = self._keycloak_token_claims("admin", "admin")
        admin_roles = set((admin_claims.get("realm_access") or {}).get("roles") or [])
        self.assertIn("portal_pbms", admin_roles)
        self.assertIn("pbms_admin", admin_roles)
        self.assertNotIn("pbms_approver", admin_roles)
        self.assertNotIn("pbms_disbursement_approver", admin_roles)

        proc = subprocess.run(
            [
                "docker",
                "exec",
                "refugee-registry-keycloak-1",
                "/opt/keycloak/bin/kcadm.sh",
                "get-roles",
                "-r",
                "refugee",
                "--uusername",
                "alex.carter",
                "--fields",
                "name",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=True,
        )
        alex_roles = {item["name"] for item in json.loads(proc.stdout)}
        self.assertIn("portal_pbms", alex_roles)
        self.assertIn("pbms_approver", alex_roles)
        self.assertNotIn("pbms_admin", alex_roles)

    def test_02_live_http_rpc_admin_vs_approver(self):
        # 1. Admin CAN create program, benefit code, workflow stage, cycles, list, config read
        suffix = uuid.uuid4().hex[:6].upper()
        bc_id = self.admin_rpc.xmlrpc(
            "g2p.benefit.codes",
            "create",
            {
                "benefit_mnemonic": f"RBAC_BC_{suffix}",
                "benefit_type": "CASH_DIGITAL",
                "benefit_description": "RBAC Test Cash Benefit",
                "measurement_unit": "UGX",
                "decimal_places": 0,
            },
        )
        self.cleanup_records.append(("benefit_code", bc_id))

        prog_id = self.admin_rpc.xmlrpc(
            "g2p.program.definition",
            "create",
            {
                "program_mnemonic": f"RBAC_PROG_{suffix}",
                "description": "RBAC Automated Test Programme",
                "target_registry": "refugees",
                "program_status": "ACTIVE",
                "program_benefit_code_ids": [
                    (0, 0, {"benefit_code_id": bc_id, "max_quantity": 100.0})
                ],
                "eligibility_rule_ids": [
                    (
                        0,
                        0,
                        {
                            "mnemonic": f"RBAC_RULE_{suffix}",
                            "target_registry": "refugees",
                            "pbms_domain": "[('gender', '=', 'FEMALE')]",
                        },
                    )
                ],
            },
        )
        self.cleanup_records.append(("program", prog_id))

        disb_app_grp = self.admin_rpc.xmlrpc(
            "ir.model.data",
            "search_read",
            [("module", "=", "g2p_pbms"), ("name", "=", "group_disbursement_approval")],
            fields=["res_id"],
        )[0]["res_id"]
        enrol_app_grp = self.admin_rpc.xmlrpc(
            "ir.model.data",
            "search_read",
            [("module", "=", "g2p_pbms"), ("name", "=", "group_enrolment_approval")],
            fields=["res_id"],
        )[0]["res_id"]

        self.admin_rpc.xmlrpc(
            "g2p.workflow.stage.definition",
            "create",
            {
                "program_id": prog_id,
                "cycle_type": "ENROLMENT",
                "stage_number": 1,
                "stage_name": "Enrolment Approval",
                "group_id": enrol_app_grp,
            },
        )
        self.admin_rpc.xmlrpc(
            "g2p.workflow.stage.definition",
            "create",
            {
                "program_id": prog_id,
                "cycle_type": "DISBURSEMENT",
                "stage_number": 1,
                "stage_name": "Disbursement Approval",
                "group_id": disb_app_grp,
            },
        )

        # Admin creates enrolment & disbursement cycles + lists
        ec_id = self.admin_rpc.xmlrpc(
            "g2p.enrollment.cycle",
            "create",
            {"program_id": prog_id, "cycle_name": "Cycle 1", "cycle_number": 1},
        )
        enrol_bl_id = self.admin_rpc.xmlrpc(
            "g2p.beneficiary.list",
            "create",
            {
                "mnemonic": f"ENROL_{suffix}",
                "enrollment_cycle_id": ec_id,
                "list_stage": "enrollment",
                "eligibility_process_status": "complete",
                "number_of_registrants": 2,
            },
        )
        dc_id = self.admin_rpc.xmlrpc(
            "g2p.disbursement.cycle",
            "create",
            {"program_id": prog_id, "cycle_number": 1},
        )
        disb_bl_id = self.admin_rpc.xmlrpc(
            "g2p.beneficiary.list",
            "create",
            {
                "mnemonic": f"DISB_{suffix}",
                "disbursement_cycle_id": dc_id,
                "list_stage": "disbursement",
                "eligibility_process_status": "complete",
                "entitlement_process_status": "complete",
                "number_of_registrants": 2,
                "number_of_entitlements_processed": 2,
            },
        )

        # 2. Admin CANNOT see Approvals menu
        admin_menus = self.admin_rpc.jsonrpc("ir.ui.menu", "load_menus", [False])
        approvals_menu_imd = self.admin_rpc.xmlrpc(
            "ir.model.data",
            "search_read",
            [("module", "=", "g2p_pbms"), ("name", "=", "menu_g2p_approval_queue")],
            fields=["res_id"],
        )[0]["res_id"]
        self.assertNotIn(str(approvals_menu_imd), admin_menus)

        # 3. Admin CANNOT access Approvals RPC endpoints or approve/reject disbursements
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.workflow.pending.stage", "get_approval_queue_domain"
            )
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.workflow.pending.stage", "get_approval_overview_stats"
            )
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.beneficiary.list",
                "action_approve_stage",
                [[disb_bl_id]],
                {"reason": "Unauthorized admin attempt"},
            )
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.beneficiary.list",
                "action_reject_stage",
                [[disb_bl_id]],
                {"reason": "Unauthorized admin reject"},
            )
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.beneficiary.list",
                "write",
                [[disb_bl_id], {"workflow_approval_status": "APPROVED"}],
            )
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.disbursement.cycle",
                "write",
                [[dc_id], {"approved_for_disbursement": True}],
            )

        # 4. Approver CAN see Approvals menu, open disbursement cycle wizard
        #    (no program_editor error on g2p.api.disbursement.envelope.line), and approve!
        approver_menus = self.approver_rpc.jsonrpc("ir.ui.menu", "load_menus", [False])
        self.assertIn(str(approvals_menu_imd), approver_menus)

        domain = self.approver_rpc.jsonrpc(
            "g2p.workflow.pending.stage", "get_approval_queue_domain"
        )
        self.assertIsInstance(domain, list)
        stats = self.approver_rpc.jsonrpc(
            "g2p.workflow.pending.stage", "get_approval_overview_stats"
        )
        self.assertIn("pending", stats)

        # Open summary wizard as approver (triggers g2p.api.disbursement.envelope.line compute)
        wiz_action = self.approver_rpc.jsonrpc(
            "g2p.beneficiary.list", "action_open_summary_wizard", [[disb_bl_id]]
        )
        self.assertEqual(wiz_action["res_model"], "g2p.bgtask.summary.wizard")
        wiz_read = self.approver_rpc.jsonrpc(
            "g2p.bgtask.summary.wizard",
            "read",
            [[wiz_action["res_id"]], ["disbursement_envelope_line_ids", "can_create_list"]],
        )
        self.assertFalse(wiz_read[0]["can_create_list"])

        # Approver CANNOT approve enrolment list
        with self.assertRaises(Exception):
            self.approver_rpc.jsonrpc(
                "g2p.beneficiary.list",
                "action_approve_stage",
                [[enrol_bl_id]],
                {"reason": "Unauthorized enrolment attempt"},
            )

        # Approver CANNOT manage system config, users, roles, or programs
        with self.assertRaises(Exception):
            self.approver_rpc.jsonrpc(
                "res.config.settings", "create", [{"g2p_pbms_staff_portal_api_url": "http://x"}]
            )
        with self.assertRaises(Exception):
            self.approver_rpc.jsonrpc(
                "res.users", "write", [[self.temp_approver_uid], {"groups_id": [(4, disb_app_grp)]}]
            )
        with self.assertRaises(Exception):
            self.approver_rpc.jsonrpc(
                "res.users", "create", [{"name": "Rogue", "login": "rogue_u"}]
            )
        with self.assertRaises(Exception):
            self.approver_rpc.jsonrpc(
                "res.groups", "create", [{"name": "RogueGroup"}]
            )
        with self.assertRaises(Exception):
            self.approver_rpc.jsonrpc(
                "g2p.program.definition", "write", [[prog_id], {"description": "Tampered"}]
            )

        # Approver CAN approve the authorized disbursement list created by Admin
        self.approver_rpc.jsonrpc(
            "g2p.beneficiary.list",
            "action_approve_stage",
            [[disb_bl_id]],
            {"reason": "Approved via live RPC RBAC test"},
        )
        bl_after = self.admin_rpc.xmlrpc(
            "g2p.beneficiary.list",
            "read",
            [disb_bl_id],
            fields=["workflow_approval_status", "list_workflow_status"],
        )[0]
        self.assertEqual(bl_after["workflow_approval_status"], "APPROVED")
        self.assertEqual(bl_after["list_workflow_status"], "approved_for_disbursement")

        # Admin CANNOT call approve_for_disbursement or action_wizard_approve on summary wizard
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.bgtask.summary.wizard",
                "approve_for_disbursement",
                [[wiz_action["res_id"]]],
            )
        with self.assertRaises(Exception):
            self.admin_rpc.jsonrpc(
                "g2p.bgtask.summary.wizard",
                "action_wizard_approve",
                [[wiz_action["res_id"]]],
            )

    def test_03_container_orm_alex_carter_and_admin_rbac_sod(self):
        """Run comprehensive ORM tests inside Odoo container directly on real admin & alex.carter users."""
        container_script = """
import uuid
from odoo.exceptions import AccessError, UserError, ValidationError

admin = env['res.users'].search([('login', '=', 'admin')], limit=1)
admin_oidc = env['res.users'].search([('login', '=', 'admin@refugee.local')], limit=1)
alex = env['res.users'].search([('login', '=', 'alex.carter@refugee.local')], limit=1)
assert admin and admin_oidc and alex, "Expected users missing"

# 1. Verify group separation on actual accounts
for adm in (admin, admin_oidc):
    assert not adm.has_group('g2p_pbms.group_program_super_administration'), f"{adm.login} still has super_administration"
    assert not adm.has_group('g2p_pbms.group_disbursement_approver'), f"{adm.login} has disbursement_approver"
    assert not adm.has_group('g2p_pbms.group_enrolment_approver'), f"{adm.login} has enrolment_approver"
    assert adm.has_group('base.group_system'), f"{adm.login} missing base.group_system"
    assert adm.has_group('base.group_erp_manager'), f"{adm.login} missing base.group_erp_manager"
    assert adm.has_group('g2p_pbms.group_program_administration'), f"{adm.login} missing group_program_administration"

assert alex.has_group('g2p_pbms.group_disbursement_approver'), "Alex missing disbursement_approver"
assert alex.has_group('g2p_pbms.group_disbursement_approval'), "Alex missing disbursement_approval"
assert alex.has_group('g2p_pbms.group_enrolment_approver'), "Alex missing enrolment_approver"
assert alex.has_group('g2p_pbms.group_enrolment_approval'), "Alex missing enrolment_approval"
assert not alex.has_group('g2p_pbms.group_program_editor'), "Alex must not have program_editor"
assert not alex.has_group('base.group_system'), "Alex must not have base.group_system"
assert not alex.has_group('base.group_erp_manager'), "Alex must not have base.group_erp_manager"

# Verify RWCNSP pending Enrolment cycle is visible in Alex's Approval Queue
alex_queue_dom = env['g2p.workflow.pending.stage'].with_user(alex).get_approval_queue_domain()
alex_queue_recs = env['g2p.workflow.pending.stage'].with_user(alex).search(alex_queue_dom)
print("ALEX_LIVE_QUEUE:", [(r.id, r.program_mnemonic, r.list_stage, r.current_stage_name) for r in alex_queue_recs])

# 2. Verify menu visibility (Approvals hidden for Admin, active for Alex; Settings active for Admin, hidden for Alex)
approvals_menu_id = env.ref('g2p_pbms.menu_g2p_approval_queue').id
settings_menu_id = env.ref('base.menu_administration').id
admin_menus = env['ir.ui.menu'].with_user(admin).load_menus(False)
admin_oidc_menus = env['ir.ui.menu'].with_user(admin_oidc).load_menus(False)
alex_menus = env['ir.ui.menu'].with_user(alex).load_menus(False)
assert approvals_menu_id not in admin_menus, "Approvals menu visible to admin!"
assert approvals_menu_id not in admin_oidc_menus, "Approvals menu visible to admin@refugee.local!"
assert approvals_menu_id in alex_menus, "Approvals menu hidden from Alex Carter!"
assert settings_menu_id in admin_menus and settings_menu_id in admin_oidc_menus, "Settings hidden from Admin!"
assert settings_menu_id not in alex_menus, "Settings visible to Alex Carter!"

# 3. Create synthetic programme + stages + lists as admin (in uncommitted txn)
suffix = uuid.uuid4().hex[:6].upper()
bc = env['g2p.benefit.codes'].with_user(admin).create({
    'benefit_mnemonic': f'ORM_BC_{suffix}',
    'benefit_type': 'CASH',
    'measurement_unit': 'UGX',
})
prog = env['g2p.program.definition'].with_user(admin).create({
    'program_mnemonic': f'ORM_RBAC_{suffix}',
    'description': 'ORM RBAC Test',
    'target_registry': 'refugees',
    'program_status': 'ACTIVE',
    'program_benefit_code_ids': [(0, 0, {'benefit_code_id': bc.id, 'max_quantity': 100.0})],
    'eligibility_rule_ids': [(0, 0, {
        'mnemonic': f'ORM_RULE_{suffix}',
        'target_registry': 'refugees',
        'pbms_domain': "[('gender', '=', 'FEMALE')]",
    })],
})
disb_grp = env.ref('g2p_pbms.group_disbursement_approval')
enrol_grp = env.ref('g2p_pbms.group_enrolment_approval')
stage_disb_other = env.ref('g2p_pbms.group_enrolment_operation')

env['g2p.workflow.stage.definition'].with_user(admin).create({
    'program_id': prog.id, 'cycle_type': 'ENROLMENT', 'stage_number': 1,
    'stage_name': 'Enrol Stage', 'group_id': enrol_grp.id,
})
env['g2p.workflow.stage.definition'].with_user(admin).create({
    'program_id': prog.id, 'cycle_type': 'DISBURSEMENT', 'stage_number': 1,
    'stage_name': 'Disb Stage', 'group_id': disb_grp.id,
})

ec = env['g2p.enrollment.cycle'].with_user(admin).create({'program_id': prog.id, 'cycle_name': 'C1', 'cycle_number': 1})
enrol_bl = env['g2p.beneficiary.list'].with_user(admin).create({
    'mnemonic': f'E_{suffix}', 'enrollment_cycle_id': ec.id, 'list_stage': 'enrollment',
})
dc1 = env['g2p.disbursement.cycle'].with_user(admin).create({'program_id': prog.id, 'cycle_number': 1})
disb_bl1 = env['g2p.beneficiary.list'].with_user(admin).create({
    'mnemonic': f'D1_{suffix}', 'disbursement_cycle_id': dc1.id, 'list_stage': 'disbursement',
})
dc2 = env['g2p.disbursement.cycle'].with_user(admin).create({'program_id': prog.id, 'cycle_number': 2})
disb_bl2 = env['g2p.beneficiary.list'].with_user(admin).create({
    'mnemonic': f'D2_{suffix}', 'disbursement_cycle_id': dc2.id, 'list_stage': 'disbursement',
})

# 4. Admin blocked on all approval / queue / direct write paths
for fn in (
    lambda: env['g2p.workflow.pending.stage'].with_user(admin).get_approval_queue_domain(),
    lambda: env['g2p.workflow.pending.stage'].with_user(admin).get_approval_overview_stats(),
    lambda: disb_bl1.with_user(admin).action_approve_stage(reason='nope'),
    lambda: disb_bl1.with_user(admin).action_reject_stage(reason='nope'),
    lambda: disb_bl1.pending_stage_ids[:1].with_user(admin).action_approve(),
    lambda: disb_bl1.pending_stage_ids[:1].with_user(admin).action_reject(),
    lambda: disb_bl1.with_user(admin).write({'workflow_approval_status': 'APPROVED'}),
    lambda: dc1.with_user(admin).write({'approved_for_disbursement': True}),
    lambda: env['g2p.workflow.stage.history'].with_user(admin).create({
        'list_id': disb_bl1.id, 'list_type': 'DISBURSEMENT',
        'stage_id': prog.disbursement_workflow_stage_ids[:1].id, 'status': 'APPROVED',
    }),
):
    raised = False
    try:
        fn()
    except AccessError:
        raised = True
    assert raised, "Expected AccessError for admin!"

# 5. Alex Carter can open summary wizard + envelope line transient model WITHOUT program_editor error
wiz_act = disb_bl1.with_user(alex).action_open_summary_wizard()
wiz = env['g2p.bgtask.summary.wizard'].with_user(alex).browse(wiz_act['res_id'])
_ = wiz.disbursement_envelope_line_ids
# Also test direct transient envelope line create/unlink as Alex (verifies ACL fix)
env_line = env['g2p.api.disbursement.envelope.line'].with_user(alex).create({
    'wizard_id': wiz.id, 'disbursement_envelope_id': f'ENV_{suffix}',
})
assert env_line.exists()
env_line.unlink()

# 6. Alex Carter approves BOTH enrolment list and disb_bl1, and rejects disb_bl2 (with mandatory reason check)
enrol_bl.with_user(alex).action_approve_stage(reason='Enrolment approved by Alex')
assert enrol_bl.workflow_approval_status == 'APPROVED'
assert enrol_bl.list_workflow_status == 'approved_final_enrolment'

disb_bl1.with_user(alex).action_approve_stage(reason='Approved by Alex')
assert disb_bl1.workflow_approval_status == 'APPROVED'
assert disb_bl1.list_workflow_status == 'approved_for_disbursement'

rej_empty = False
try:
    disb_bl2.with_user(alex).action_reject_stage(reason='   ')
except ValidationError:
    rej_empty = True
assert rej_empty, "Empty rejection reason must raise ValidationError"

disb_bl2.with_user(alex).action_reject_stage(reason='Rejected due to mismatch')
assert disb_bl2.workflow_approval_status == 'REJECTED'

# 7. Alex Carter blocked from wrong stage group (e.g., stage assigned to group_enrolment_operation) & system config / user / role / program edits
dc_wrong = env['g2p.disbursement.cycle'].sudo().create({'program_id': prog.id, 'cycle_number': 4})
prog_wrong_stage = env['g2p.workflow.stage.definition'].sudo().create({
    'program_id': prog.id, 'cycle_type': 'DISBURSEMENT', 'stage_number': 99,
    'stage_name': 'Restricted Stage', 'group_id': stage_disb_other.id,
})
wrong_bl = env['g2p.beneficiary.list'].sudo().create({
    'mnemonic': f'W_{suffix}', 'disbursement_cycle_id': dc_wrong.id, 'list_stage': 'disbursement',
})
wrong_bl.pending_stage_ids[:1].sudo().with_context(_pbms_approval_transition=True).write({'current_stage_id': prog_wrong_stage.id})
for fn in (
    lambda: wrong_bl.with_user(alex).action_approve_stage(reason='nope'),
    lambda: env['res.config.settings'].with_user(alex).create({}),
    lambda: env['res.users'].with_user(alex).browse(admin.id).write({'name': 'Hacked'}),
    lambda: env['res.users'].with_user(alex).browse(alex.id).write({'groups_id': [(4, env.ref('base.group_system').id)]}),
    lambda: env['res.groups'].with_user(alex).create({'name': 'rogue_group'}),
    lambda: prog.with_user(alex).write({'description': 'Hacked'}),
):
    raised = False
    try:
        fn()
    except AccessError:
        raised = True
    assert raised, "Expected AccessError for Alex Carter!"

# 8. Separation of Duties: self-approval blocked even for a user who holds Disbursement Approver
dc3 = env['g2p.disbursement.cycle'].sudo().create({'program_id': prog.id, 'cycle_number': 3})
disb_bl3 = env['g2p.beneficiary.list'].sudo().create({
    'mnemonic': f'D3_{suffix}', 'disbursement_cycle_id': dc3.id, 'list_stage': 'disbursement',
})
# Simulate Alex as creator on disb_bl3
env.cr.execute("UPDATE g2p_beneficiary_list SET create_uid = %s WHERE id = %s", (alex.id, disb_bl3.id))
disb_bl3.invalidate_recordset()
sod_blocked = False
try:
    disb_bl3.with_user(alex).action_approve_stage(reason='Self approve attempt')
except UserError:
    sod_blocked = True
assert sod_blocked, "Self-approval must raise UserError!"

# 9. Audit log entries created and immutable
audit = env['g2p.pbms.audit.log'].with_user(admin).search([], limit=5)
assert len(audit) >= 1, "Audit log should be readable by admin"
imm_err = False
try:
    audit[0].sudo().write({'reason': 'tamper'})
except AccessError:
    imm_err = True
assert imm_err, "Audit log must be immutable"

env.cr.rollback()
print("ALL_ORM_RBAC_ASSERTIONS_PASSED")
"""
        proc = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                ODOO_CONTAINER,
                "odoo",
                "shell",
                "-c",
                "/etc/odoo/odoo.conf",
                "-d",
                ODOO_DB,
                "--no-http",
            ],
            input=container_script,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, f"Container script failed:\n{proc.stdout}")
        self.assertIn("ALL_ORM_RBAC_ASSERTIONS_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
