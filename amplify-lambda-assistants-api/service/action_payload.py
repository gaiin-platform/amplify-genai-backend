from datetime import date
from fractions import Fraction
import re

from jsonschema import Draft7Validator, FormatChecker, ValidationError, validators
from referencing import Registry


class ActionPayloadError(ValueError):
    """The supplied payload does not match the registered action."""


_formats = FormatChecker()
_date = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
_date_time = re.compile(
    rf"({_date})T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
    re.IGNORECASE,
)


@_formats.checks("date", raises=ValueError)
def _valid_date(value):
    if not isinstance(value, str):
        return True
    return bool(re.fullmatch(_date, value) and date.fromisoformat(value))


@_formats.checks("date-time", raises=ValueError)
def _valid_date_time(value):
    if not isinstance(value, str):
        return True
    match = _date_time.fullmatch(value)
    return bool(match and _valid_date(match[1]))


@_formats.checks("email")
def _valid_email(value):
    return not isinstance(value, str) or bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value))


def _multiple_of(validator, divisor, value, schema):
    if validator.is_type(value, "number"):
        try:
            valid = Fraction(str(value)) % Fraction(str(divisor)) == 0
        except (ValueError, ZeroDivisionError):
            valid = False
        if not valid:
            yield ValidationError("Value must be a multiple of the configured divisor.")


_PayloadValidator = validators.extend(Draft7Validator, {"multipleOf": _multiple_of})
_schema_registry = Registry()


def validate_action_payload(payload, op_definition):
    if not isinstance(payload, dict):
        raise ActionPayloadError("Action payload must be an object.")

    schema = op_definition.get("parameters") or op_definition.get("schema")
    if not schema:
        return

    validator = _PayloadValidator(schema, format_checker=_formats, registry=_schema_registry)
    error = next(validator.iter_errors(payload), None)
    if error is None:
        return

    field = error.json_path.removeprefix("$.") if error.path else "Action payload"
    if error.validator == "required":
        missing = next(name for name in error.validator_value if name not in error.instance)
        raise ActionPayloadError(f"{field} is missing required parameter '{missing}'.")

    messages = {
        "enum": f"must be one of {error.validator_value}",
        "minimum": f"must be at least {error.validator_value}",
        "maximum": f"must be at most {error.validator_value}",
        "exclusiveMinimum": f"must be greater than {error.validator_value}",
        "exclusiveMaximum": f"must be less than {error.validator_value}",
        "multipleOf": f"must be a multiple of {error.validator_value}",
        "format": f"must use {error.validator_value} format",
        "type": f"must be of type {error.validator_value}",
        "pattern": f"must match the configured pattern {error.validator_value}",
        "minLength": f"must have at least {error.validator_value} characters",
        "maxLength": f"must have at most {error.validator_value} characters",
        "minItems": f"must contain at least {error.validator_value} items",
        "maxItems": f"must contain at most {error.validator_value} items",
    }
    message = messages.get(error.validator, f"does not satisfy the {error.validator} constraint")
    raise ActionPayloadError(f"{field} {message}.")
