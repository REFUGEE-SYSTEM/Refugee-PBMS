import ast
from typing import Any, Dict, Iterable, List, Optional


def validate_eligibility_domain(domain_str: Optional[str]) -> List[Any]:
    """Validate that a PBMS eligibility domain is a non-empty, syntactically valid Odoo domain."""
    text = (domain_str or "").strip()
    if not text:
        raise ValueError("Eligibility rule domain cannot be empty.")
    try:
        parsed = ast.literal_eval(text)
    except (ValueError, SyntaxError) as exc:
        raise ValueError(f"Eligibility rule domain has invalid syntax: {exc}") from exc

    if not isinstance(parsed, (list, tuple)) or len(parsed) == 0:
        raise ValueError("Eligibility rule must define at least one condition (domain cannot be empty).")

    for item in parsed:
        if isinstance(item, str):
            if item not in ("&", "|", "!"):
                raise ValueError(f"Unsupported logical operator '{item}' in eligibility rule domain.")
            continue
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise ValueError("Each eligibility rule condition must be a 3-element (field, operator, value) tuple.")
        field_name, operator, _value = item
        if not isinstance(field_name, str) or not field_name.strip():
            raise ValueError("Eligibility rule condition field name must be a non-empty string.")
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError("Eligibility rule condition operator must be a non-empty string.")

    return list(parsed)


def validate_program_eligibility_rules(
    program_status: Optional[str],
    rules: Optional[Iterable[Dict[str, Any]]],
    allow_draft: bool = True,
) -> None:
    """Ensure non-draft programs have at least one valid eligibility rule."""
    status = (program_status or "").strip().upper()
    rule_list = list(rules or [])
    if allow_draft and status == "DRAFT":
        for rule in rule_list:
            if rule.get("pbms_domain") is not None:
                validate_eligibility_domain(rule.get("pbms_domain"))
        return

    if not rule_list:
        raise ValueError(
            "At least one eligibility rule is required to create or save a non-draft program."
        )

    for rule in rule_list:
        mnemonic = (rule.get("mnemonic") or "").strip()
        if not mnemonic:
            raise ValueError("Each eligibility rule must have a valid Rule Mnemonic.")
        validate_eligibility_domain(rule.get("pbms_domain"))


def validate_program_benefit_codes(
    program_status: Optional[str],
    benefit_codes: Optional[Iterable[Dict[str, Any]]],
    allow_draft: bool = True,
) -> None:
    """Ensure non-draft programs have at least one valid Benefit Code configured."""
    status = (program_status or "").strip().upper()
    code_list = list(benefit_codes or [])
    if allow_draft and status == "DRAFT":
        return

    if not code_list:
        raise ValueError(
            "Benefit Code is required. At least one Benefit Code must be selected to create or save a non-draft program."
        )

    for entry in code_list:
        if not entry.get("benefit_code_id"):
            raise ValueError("Benefit Code is required for each Program Benefit Code entry.")
        max_qty = entry.get("max_quantity")
        if max_qty is not None and float(max_qty) <= 0:
            raise ValueError("Maximum Quantity must be greater than zero for Benefit Code.")
