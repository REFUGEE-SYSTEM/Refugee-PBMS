#!/usr/bin/env bash
set -euo pipefail

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
  cat <<'EOF'
Usage: ./scripts/seed-programs.sh

Idempotently seeds the two configured PBMS programs via Odoo JSON-RPC:
  1. Refugee Women & Children Nutrition Support Program (RWCNSP)
     - Benefit code: MATERNAL_KIT (COMMODITY, kit, max_quantity=1.0)
     - Eligibility: RWCNSP (gender = FEMALE)
     - Entitlement: RWCNSP_MATERNAL_ENT (marital_status = MARRIED, quantity=1.0)
  2. Refugee Individual Cash Assistance Program
     - Benefit code: INDIVIDUAL_CASH (CASH_DIGITAL, UGX, max_quantity=1000.0)
     - Eligibility: RICAP_ELIGIBLE (legal_status = RECOGNISED_REFUGEE)
     - Entitlement: RICAP_CASH_ENT (marital_status = SINGLE, quantity=1000.0)
EOF
  exit 0
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [[ ! -f .env ]]; then
  echo "ERROR: .env not found. Run ./scripts/init-env.sh first." >&2
  exit 1
fi

"$ROOT_DIR/scripts/seed-uganda-master-data.sh"

python3 - <<'PY'
import json
import os
import urllib.request

for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
    os.environ.pop(k, None)

env = {}
with open(".env") as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v

url = f"http://localhost:{env.get('PBMS_ODOO_PORT', '8369')}/jsonrpc"
db = env.get("PBMS_ODOO_DB", "pbmsdb")
pw = env["PBMS_ODOO_ADMIN_PASSWORD"]


def rpc(service, method, args):
    req = urllib.request.Request(
        url,
        data=json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "call",
                "params": {"service": service, "method": method, "args": args},
                "id": 1,
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode())
    if "error" in payload:
        raise RuntimeError(payload["error"])
    return payload["result"]


uid = rpc("common", "authenticate", [db, "admin", pw, {}])
if not isinstance(uid, int) or uid <= 0:
    raise RuntimeError("Failed to authenticate as Odoo admin")


def ensure_record(model, domain, vals):
    ids = rpc("object", "execute_kw", [db, uid, pw, model, "search", [domain]])
    if ids:
        return ids[0], False
    rec_id = rpc("object", "execute_kw", [db, uid, pw, model, "create", [vals]])
    return rec_id, True


def resolve_group_id(xml_id):
    ids = rpc(
        "object",
        "execute_kw",
        [db, uid, pw, "ir.model.data", "search_read", [[("module", "=", "g2p_pbms"), ("name", "=", xml_id)]], {"fields": ["res_id"], "limit": 1}],
    )
    if not ids:
        raise RuntimeError(f"Group XML ID g2p_pbms.{xml_id} not found")
    return ids[0]["res_id"]


VERIFIER_GROUP_ID = resolve_group_id("group_beneficiary_list_verifier")
APPROVER_GROUP_ID = resolve_group_id("group_disbursement_approver")

WORKFLOW_STAGES = [
    {
        "cycle_type": "ENROLMENT",
        "stage_number": 1,
        "stage_name": "Stage 1 Approver",
        "group_id": VERIFIER_GROUP_ID,
    },
    {
        "cycle_type": "DISBURSEMENT",
        "stage_number": 2,
        "stage_name": "Stage 2 Approver",
        "group_id": APPROVER_GROUP_ID,
    },
]


PROGRAMS = [
    {
        "program": {
            "program_mnemonic": "Refugee Women & Children Nutrition Support Program (RWCNSP)",
            "description": "Nutrition support for vulnerable refugee women, mothers and children",
            "target_registry": "refugees",
            "program_status": "ACTIVE",
            "enrollment_frequency": "OnDemand",
            "disbursement_frequency": "OnDemand",
            "beneficiary_list": "latest_always",
        },
        "benefit_code": {
            "benefit_mnemonic": "MATERNAL_KIT",
            "benefit_type": "COMMODITY",
            "measurement_unit": "kit",
        },
        "max_quantity": 1.0,
        "eligibility": {
            "mnemonic": "RWCNSP",
            "description": "Eligibility Rule",
            "target_registry": "refugees",
            "rule_number": 1,
            "set_operator": "NONE",
            "pbms_domain": '[("gender", "=", "FEMALE")]',
        },
        "entitlement": {
            "mnemonic": "RWCNSP_MATERNAL_ENT",
            "description": "One nutrition kit for each eligible pregnant woman or lactating mother",
            "target_registry": "refugees",
            "quantity": 1.0,
            "decimal_places": 0,
            "pbms_domain": '[("marital_status", "=", "MARRIED")]',
        },
    },
    {
        "program": {
            "program_mnemonic": "Refugee Individual Cash Assistance Program",
            "description": "Provide direct financial assistance to vulnerable registered refugees to support essential living expenses.",
            "target_registry": "refugees",
            "program_status": "ACTIVE",
            "enrollment_frequency": "OnDemand",
            "disbursement_frequency": "OnDemand",
            "beneficiary_list": "latest_always",
        },
        "benefit_code": {
            "benefit_mnemonic": "INDIVIDUAL_CASH",
            "benefit_type": "CASH_DIGITAL",
            "measurement_unit": "UGX",
        },
        "max_quantity": 1000.0,
        "eligibility": {
            "mnemonic": "RICAP_ELIGIBLE",
            "description": "Identifies active registered refugees aged 18 or above who meet vulnerability criteria",
            "target_registry": "refugees",
            "rule_number": 1,
            "set_operator": "NONE",
            "pbms_domain": '[("legal_status", "=", "RECOGNISED_REFUGEE")]',
        },
        "entitlement": {
            "mnemonic": "RICAP_CASH_ENT",
            "description": "individual cash program",
            "target_registry": "refugees",
            "quantity": 1000.0,
            "decimal_places": 0,
            "pbms_domain": '[("marital_status", "=", "SINGLE")]',
        },
    },
]

for spec in PROGRAMS:
    bc = spec["benefit_code"]
    benefit_id, created_bc = ensure_record(
        "g2p.benefit.codes",
        [("benefit_mnemonic", "=", bc["benefit_mnemonic"])],
        bc,
    )
    print(f"[seed-programs] Benefit code {bc['benefit_mnemonic']} id={benefit_id} (created={created_bc})")

    prog = dict(spec["program"])
    prog["program_benefit_code_ids"] = [
        (0, 0, {"benefit_code_id": benefit_id, "max_quantity": spec["max_quantity"]})
    ]
    prog["eligibility_rule_ids"] = [(0, 0, dict(spec["eligibility"]))]
    program_id, created_prog = ensure_record(
        "g2p.program.definition",
        [("program_mnemonic", "=", prog["program_mnemonic"])],
        prog,
    )
    print(f"[seed-programs] Program '{prog['program_mnemonic']}' id={program_id} (created={created_prog})")

    pbc_id, created_pbc = ensure_record(
        "g2p.program.benefit.codes",
        [("program_id", "=", program_id), ("benefit_code_id", "=", benefit_id)],
        {
            "program_id": program_id,
            "benefit_code_id": benefit_id,
            "max_quantity": spec["max_quantity"],
        },
    )
    print(f"[seed-programs] Program benefit code id={pbc_id} (created={created_pbc})")

    elig = dict(spec["eligibility"], program_id=program_id)
    elig_id, created_elig = ensure_record(
        "g2p.eligibility.rule.definition",
        [("mnemonic", "=", elig["mnemonic"]), ("program_id", "=", program_id)],
        elig,
    )
    print(f"[seed-programs] Eligibility rule {elig['mnemonic']} id={elig_id} (created={created_elig})")

    ent = dict(spec["entitlement"], program_id=program_id, benefit_code_id=benefit_id)
    ent_id, created_ent = ensure_record(
        "g2p.entitlement.rule.definition",
        [("mnemonic", "=", ent["mnemonic"]), ("program_id", "=", program_id)],
        ent,
    )
    print(f"[seed-programs] Entitlement rule {ent['mnemonic']} id={ent_id} (created={created_ent})")

    for st in WORKFLOW_STAGES:
        wf_vals = dict(st, program_id=program_id)
        wf_id, created_wf = ensure_record(
            "g2p.workflow.stage.definition",
            [("program_id", "=", program_id), ("cycle_type", "=", st["cycle_type"]), ("stage_number", "=", st["stage_number"])],
            wf_vals,
        )
        print(f"[seed-programs] Workflow stage {st['cycle_type']} #{st['stage_number']} ({st['stage_name']}) id={wf_id} (created={created_wf})")
PY

# Ensure Uganda sponsor bank links (g2p.warehouse.program.benefit.codes) are populated now that programmes exist.
"$ROOT_DIR/scripts/seed-uganda-master-data.sh"
