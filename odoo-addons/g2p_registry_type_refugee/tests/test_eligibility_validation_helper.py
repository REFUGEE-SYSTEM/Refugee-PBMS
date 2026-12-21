import importlib.util
import pathlib
import unittest


def _load_helper():
    path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "models"
        / "eligibility_validation_helper.py"
    )
    spec = importlib.util.spec_from_file_location("eligibility_validation_helper", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_helper = _load_helper()
validate_eligibility_domain = _helper.validate_eligibility_domain
validate_program_benefit_codes = _helper.validate_program_benefit_codes
validate_program_eligibility_rules = _helper.validate_program_eligibility_rules


class TestEligibilityValidationHelper(unittest.TestCase):
    def test_program_without_rules_rejected_when_non_draft(self):
        for status in ("ACTIVE", "PAUSED", "CLOSED", "SUSPENDED", "COMPLETED", ""):
            with self.assertRaises(ValueError):
                validate_program_eligibility_rules(status, [])
            with self.assertRaises(ValueError):
                validate_program_eligibility_rules(status, None)

    def test_program_without_rules_allowed_for_draft(self):
        validate_program_eligibility_rules("DRAFT", [])
        validate_program_eligibility_rules("DRAFT", None)

    def test_program_with_one_valid_rule_accepted(self):
        validate_program_eligibility_rules(
            "ACTIVE",
            [{"mnemonic": "RULE_1", "pbms_domain": "[('gender', '=', 'FEMALE')]"}],
        )

    def test_program_with_multiple_valid_rules_accepted(self):
        validate_program_eligibility_rules(
            "ACTIVE",
            [
                {"mnemonic": "RULE_1", "pbms_domain": "[('gender', '=', 'FEMALE')]"},
                {"mnemonic": "RULE_2", "pbms_domain": "['&', ('age', '>=', 18), ('legal_status', '=', 'RECOGNISED_REFUGEE')]"},
            ],
        )

    def test_invalid_or_empty_domain_rejected(self):
        for bad in (None, "", "   ", "[]", "()", "not-python", "[('gender')]", "[('', '=', 'F')]", "[('gender', '', 'F')]", "['XOR', ('age', '>', 1)]"):
            with self.assertRaises(ValueError, msg=f"Should reject domain: {bad!r}"):
                validate_eligibility_domain(bad)
            with self.assertRaises(ValueError):
                validate_program_eligibility_rules(
                    "ACTIVE",
                    [{"mnemonic": "BAD_RULE", "pbms_domain": bad}],
                )

    def test_missing_mnemonic_rejected(self):
        with self.assertRaises(ValueError):
            validate_program_eligibility_rules(
                "ACTIVE",
                [{"mnemonic": "   ", "pbms_domain": "[('gender', '=', 'FEMALE')]"}],
            )

    def test_benefit_code_required_when_non_draft(self):
        for status in ("ACTIVE", "PAUSED", "CLOSED", "SUSPENDED", "COMPLETED", ""):
            with self.assertRaises(ValueError):
                validate_program_benefit_codes(status, [])
            with self.assertRaises(ValueError):
                validate_program_benefit_codes(status, None)

    def test_benefit_code_optional_for_draft(self):
        validate_program_benefit_codes("DRAFT", [])
        validate_program_benefit_codes("DRAFT", None)

    def test_valid_benefit_code_accepted(self):
        validate_program_benefit_codes(
            "ACTIVE",
            [{"benefit_code_id": 1, "max_quantity": 100.0}],
        )

    def test_invalid_benefit_code_or_quantity_rejected(self):
        with self.assertRaises(ValueError):
            validate_program_benefit_codes("ACTIVE", [{"benefit_code_id": None, "max_quantity": 10}])
        with self.assertRaises(ValueError):
            validate_program_benefit_codes("ACTIVE", [{"benefit_code_id": 1, "max_quantity": 0}])
        with self.assertRaises(ValueError):
            validate_program_benefit_codes("ACTIVE", [{"benefit_code_id": 1, "max_quantity": -5}])


if __name__ == "__main__":
    unittest.main()
