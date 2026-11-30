"""Contact-number normalization shared by order and address endpoints."""

import re
from unicodedata import normalize


def normalize_contact_number(value) -> str:
    """Keep the supplied phone/landline text, requiring only a non-empty value."""
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError("请输入联系电话")
    return normalized


def validate_cross_border_phone(value: str, region: str) -> str:
    from phonenumbers import NumberParseException, is_valid_number, parse

    number = normalize("NFKC", value).strip()
    if len(number) > 40 or not re.fullmatch(r"\+?[0-9 .()\-]+", number):
        raise ValueError("请填写有效的手机号或带区号的座机号码")
    try:
        parsed = parse(number, region)
    except NumberParseException:
        raise ValueError("请填写有效的手机号或带区号的座机号码") from None
    if not is_valid_number(parsed):
        raise ValueError("号码格式不正确，请核对位数和区号；异地号码请填写国际区号")
    return number
