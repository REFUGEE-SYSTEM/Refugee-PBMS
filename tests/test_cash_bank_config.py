import re
import unittest


def extract(tag, data):
    if not data or f"#{tag}#" not in data:
        return None
    m = re.search(rf"#{tag}#([^#]*)", data)
    return m.group(1) if m else None


def build_additional_info(account_number: str, branch_code: str, account_type: str) -> str:
    if not account_number or not branch_code or not account_type:
        raise ValueError("account_number, branch_code, and account_type are required")
    return f"#ACCOUNT#{account_number}#BRANCH#{branch_code}#TYPE#{account_type}"


def validate_parsed_config(info: str, warehouse_mnemonic: str):
    if not info:
        raise ValueError("additional_info is empty")
    acct = extract("ACCOUNT", info)
    branch = extract("BRANCH", info)
    atype = extract("TYPE", info)
    if not acct or not branch or not atype or not warehouse_mnemonic:
        raise ValueError("Missing required SponsorBankConfiguration fields")
    return {
        "program_account_number": acct,
        "program_account_branch_code": branch,
        "program_account_type": atype,
        "sponsor_bank_code": warehouse_mnemonic,
    }


class CashBankConfigTests(unittest.TestCase):
    def test_valid_additional_info_passes(self):
        info = build_additional_info("1000000001", "MAIN", "CHECKING")
        parsed = validate_parsed_config(info, "EXAMPLE-BANK")
        self.assertEqual(parsed["program_account_number"], "1000000001")
        self.assertEqual(parsed["program_account_branch_code"], "MAIN")
        self.assertEqual(parsed["program_account_type"], "CHECKING")
        self.assertEqual(parsed["sponsor_bank_code"], "EXAMPLE-BANK")

    def test_empty_additional_info_fails(self):
        with self.assertRaises(ValueError):
            validate_parsed_config("", "BANK_STANBIC_UG")
        with self.assertRaises(ValueError):
            validate_parsed_config(None, "BANK_STANBIC_UG")

    def test_malformed_additional_info_fails(self):
        with self.assertRaises(ValueError):
            validate_parsed_config("#ACCOUNT#1000000001#TYPE#CHECKING", "EXAMPLE-BANK")
        with self.assertRaises(ValueError):
            validate_parsed_config("ACCOUNT=1000000001", "EXAMPLE-BANK")

    def test_fix_script_target_info_has_no_asterisks_and_matches_default_config(self):
        import pathlib

        addon_text = (
            pathlib.Path(__file__).resolve().parents[1]
            / "odoo-addons"
            / "g2p_registry_type_refugee"
            / "models"
            / "pbms_extensions.py"
        ).read_text()
        m = re.search(r'DEFAULT_SPONSOR_BANK_INFO\s*=\s*"([^"]+)"', addon_text)
        self.assertIsNotNone(m)
        info = m.group(1)
        self.assertNotIn("*", info)
        parsed = validate_parsed_config(info, "EXAMPLE-BANK")
        self.assertTrue(parsed["program_account_number"].endswith("0001"))
        self.assertEqual(parsed["program_account_branch_code"], "MAIN")
        self.assertEqual(parsed["program_account_type"], "CHECKING")


if __name__ == "__main__":
    unittest.main()
