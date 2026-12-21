import re
import unittest


PROGRAM_MNEMONIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]*$")
RULE_MNEMONIC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]*$")


class TestPBMSFieldValidations(unittest.TestCase):
    def test_program_mnemonic_accepts_valid_values(self):
        for val in [
            "UG_REF_CBI",
            "RWCNSP",
            "Refugee-Cash-2026",
            "Refugee Individual Cash Assistance Program",
        ]:
            self.assertIsNotNone(PROGRAM_MNEMONIC_RE.match(val.strip()), val)

    def test_program_mnemonic_rejects_special_chars(self):
        for val in ["PROG@123", "TEST<script>", "PROG#1", "PROG!", "PROG$", "PROG(1)", "PROG.1", "-PROG", "   "]:
            self.assertIsNone(PROGRAM_MNEMONIC_RE.match(val.strip()), val)

    def test_eligibility_rule_mnemonic_accepts_valid_values(self):
        for val in ["RWCNSP", "RICAP_ELIGIBLE", "ELIG-01-UG", "Active Refugees 2026"]:
            self.assertIsNotNone(RULE_MNEMONIC_RE.match(val.strip()), val)

    def test_eligibility_rule_mnemonic_rejects_special_chars(self):
        for val in ["ELIG@1", "ELIG#2", "ELIG<X>", "ELIG!$", "ELIG.1", "_ELIG", "   "]:
            self.assertIsNone(RULE_MNEMONIC_RE.match(val.strip()), val)


if __name__ == "__main__":
    unittest.main()
