"""Small, deterministic formatting helpers for FHIR values."""

from __future__ import annotations

import base64
import binascii
import html
import json
import re
from html.parser import HTMLParser
from typing import ClassVar, cast

from fhir_extractor.records import JsonObject


def as_dict(value: object) -> JsonObject | None:
    return cast(JsonObject, value) if isinstance(value, dict) else None


def as_list(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def as_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def codeable_text(value: object) -> str:
    concept = as_dict(value)
    if concept is None:
        return ""
    text = as_string(concept.get("text"))
    if text:
        return text
    for coding in as_list(concept.get("coding")):
        coding_dict = as_dict(coding)
        if coding_dict is None:
            continue
        display = as_string(coding_dict.get("display"))
        if display:
            return display
        code = as_string(coding_dict.get("code"))
        if code:
            return code
    return ""


def format_coding(value: object) -> str:
    coding = as_dict(value)
    if coding is None:
        return ""
    parts = [
        as_string(coding.get("display")),
        as_string(coding.get("code")),
        as_string(coding.get("system")),
    ]
    return " | ".join(part for part in parts if part)


def format_quantity(value: object) -> str:
    quantity = as_dict(value)
    if quantity is None:
        return ""
    comparator = as_string(quantity.get("comparator")) or ""
    amount = quantity.get("value")
    amount_text = _scalar_text(amount) if amount is not None else ""
    unit = as_string(quantity.get("unit")) or as_string(quantity.get("code")) or ""
    return f"{comparator}{amount_text} {unit}".strip()


def format_range(value: object) -> str:
    range_value = as_dict(value)
    if range_value is None:
        return ""
    parts: list[str] = []
    low = format_quantity(range_value.get("low"))
    high = format_quantity(range_value.get("high"))
    if low:
        parts.append(f"Low: {low}")
    if high:
        parts.append(f"High: {high}")
    return "; ".join(parts)


def format_age(value: object) -> str:
    return format_quantity(value)


def format_reference(value: object) -> str:
    reference = as_dict(value)
    if reference is None:
        return ""
    display = as_string(reference.get("display"))
    target = as_string(reference.get("reference"))
    identifier = as_dict(reference.get("identifier"))
    if display and target:
        return f"{display} ({target})"
    if display:
        return display
    if target:
        return target
    if identifier is not None:
        return " ".join(
            part
            for part in (
                as_string(identifier.get("system")),
                as_string(identifier.get("value")),
            )
            if part
        )
    return ""


def format_period(value: object) -> str:
    period = as_dict(value)
    if period is None:
        return ""
    start = as_string(period.get("start"))
    end = as_string(period.get("end"))
    if start and end:
        return f"{start} to {end}"
    if start:
        return f"From {start}"
    if end:
        return f"Until {end}"
    return ""


def format_human_name(value: object) -> str:
    name = as_dict(value)
    if name is None:
        return ""
    text = as_string(name.get("text"))
    if text:
        return text
    parts = [
        *(_string_list(name.get("prefix"))),
        *(_string_list(name.get("given"))),
        as_string(name.get("family")),
        *(_string_list(name.get("suffix"))),
    ]
    return " ".join(part for part in parts if part)


def format_address(value: object) -> str:
    address = as_dict(value)
    if address is None:
        return ""
    text = as_string(address.get("text"))
    if text:
        return text
    locality = " ".join(
        part
        for part in (
            as_string(address.get("city")),
            as_string(address.get("state")),
            as_string(address.get("postalCode")),
        )
        if part
    )
    parts = [
        *(_string_list(address.get("line"))),
        locality,
        as_string(address.get("country")),
    ]
    return ", ".join(part for part in parts if part)


def format_contact_point(value: object) -> str:
    contact = as_dict(value)
    if contact is None:
        return ""
    system = as_string(contact.get("system"))
    actual_value = as_string(contact.get("value"))
    use = as_string(contact.get("use"))
    label = " ".join(part for part in (system, use) if part)
    if label and actual_value:
        return f"{label}: {actual_value}"
    return actual_value or ""


def format_value(value: object) -> str:
    """Format a FHIR primitive or complex value without discarding its coding data."""

    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, list):
        return "; ".join(format_value(item) for item in value if format_value(item))
    value_dict = as_dict(value)
    if value_dict is None:
        return str(value)
    if "coding" in value_dict or "text" in value_dict:
        text = codeable_text(value_dict)
        if text:
            return text
    if "value" in value_dict and ("unit" in value_dict or "code" in value_dict):
        return format_quantity(value_dict)
    if "low" in value_dict or "high" in value_dict:
        return format_range(value_dict)
    if "start" in value_dict or "end" in value_dict:
        return format_period(value_dict)
    if "reference" in value_dict or "identifier" in value_dict:
        return format_reference(value_dict)
    return json.dumps(value_dict, ensure_ascii=False, sort_keys=True)


def table_cell(value: object) -> str:
    """Escape a value for use inside a Markdown table cell."""

    raw = format_value(value)
    cleaned = "".join(
        character for character in raw if ord(character) >= 32 or character in "\n\r\t"
    )
    text = html.escape(cleaned, quote=False)
    text = text.replace("|", r"\|")
    return text.replace("\r\n", "<br>").replace("\n", "<br>")


def markdown_text(value: str) -> str:
    """Escape untrusted text while preserving readable line and paragraph breaks."""

    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    escaped = html.escape(normalized, quote=False)
    paragraphs = re.split(r"\n{2,}", escaped)
    return "\n\n".join(paragraph.replace("\n", "  \n") for paragraph in paragraphs)


def heading_text(value: str) -> str:
    """Render an untrusted value as one safe Markdown heading or link label."""

    single_line = " ".join(value.splitlines())
    escaped = html.escape(single_line, quote=False)
    return re.sub(r"([\\`*_{}\[\]])", r"\\\1", escaped)


def normalize_markdown(value: str) -> str:
    """Add structural blank lines outside fenced code without changing note content."""

    output: list[str] = []
    in_fence = False
    fence_length = 0
    for line in value.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        fence_match = re.match(r"^(`{3,})", line)
        if in_fence:
            output.append(line)
            if (
                fence_match
                and len(fence_match.group(1)) >= fence_length
                and not line[fence_match.end() :].strip()
            ):
                in_fence = False
            continue
        if fence_match:
            in_fence = True
            fence_length = len(fence_match.group(1))
            if output and output[-1] != "":
                output.append("")
            output.append(line)
            continue

        if line == "" and output and output[-1] == "":
            continue
        is_heading = bool(re.match(r"^#{1,6} ", line))
        is_table = line.startswith("|")
        previous_is_table = bool(output and output[-1].startswith("|"))
        is_html_block = line.startswith(("<details>", "</details>"))
        needs_blank_before = (
            is_heading
            or is_html_block
            or (is_table and not previous_is_table)
            or (previous_is_table and not is_table)
        )
        if needs_blank_before and output and output[-1] != "":
            output.append("")
        output.append(line)
        if is_heading or line.startswith("<summary>"):
            output.append("")

    while output and output[-1] == "":
        output.pop()
    return "\n".join(output) + "\n"


def fenced_code(value: str, language: str = "") -> str:
    longest_run = max((len(match.group(0)) for match in re.finditer(r"`+", value)), default=0)
    fence = "`" * max(3, longest_run + 1)
    suffix = f"{fence}\n"
    return f"{fence}{language}\n{value.rstrip()}\n{suffix}"


def json_code(value: object) -> str:
    return fenced_code(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True), "json")


def decode_base64(value: str) -> bytes | None:
    try:
        return base64.b64decode("".join(value.split()), validate=True)
    except binascii.Error, ValueError:
        return None


def inline_attachment_text(attachment: JsonObject) -> str | None:
    """Decode textual inline attachments for the human-readable note body."""

    encoded = as_string(attachment.get("data"))
    if not encoded:
        return None
    decoded = decode_base64(encoded)
    if decoded is None:
        return None
    content_type = as_string(attachment.get("contentType")) or ""
    media_type = content_type.split(";", 1)[0].strip().lower()
    if not (
        media_type.startswith("text/")
        or media_type in {"application/json", "application/fhir+json", "application/xml"}
    ):
        return None
    charset = "utf-8"
    charset_match = re.search(r"charset=([^;]+)", content_type, flags=re.IGNORECASE)
    if charset_match:
        charset = charset_match.group(1).strip(" \"'")
    try:
        text = decoded.decode(charset)
    except LookupError, UnicodeDecodeError:
        text = decoded.decode("utf-8", errors="replace")
    if media_type in {"text/html", "application/xhtml+xml"}:
        return html_to_text(text)
    return text


def sanitize_resource_for_json_view(resource: JsonObject) -> JsonObject:
    """Remove binary payloads from cooked JSON while retaining their size in metadata."""

    def sanitize(value: object) -> object:
        if isinstance(value, dict):
            sanitized: JsonObject = {}
            binary_container = any(
                key in value for key in ("contentType", "url", "size", "hash", "title")
            )
            for nested_key, nested_value in value.items():
                if (
                    nested_key == "data"
                    and binary_container
                    and isinstance(nested_value, str)
                    and nested_value
                ):
                    sanitized[nested_key] = (
                        f"<{len(nested_value)} base64 characters; see the raw export>"
                    )
                else:
                    sanitized[nested_key] = sanitize(nested_value)
            return sanitized
        if isinstance(value, list):
            return [sanitize(item) for item in value]
        return value

    return cast(JsonObject, sanitize(resource))


def _string_list(value: object) -> list[str]:
    return [item for item in as_list(value) if isinstance(item, str)]


def _scalar_text(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class _HTMLTextExtractor(HTMLParser):
    _BLOCK_TAGS: ClassVar[set[str]] = {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "div",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "p",
        "section",
        "table",
        "tr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.skip_depth += 1
        if tag in self._BLOCK_TAGS:
            self.parts.append("\n")
        if tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.skip_depth:
            self.skip_depth -= 1
        if tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)


def html_to_text(value: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(value)
    parser.close()
    text = "".join(parser.parts)
    text = html.unescape(text).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    collapsed: list[str] = []
    for line in lines:
        if line or (collapsed and collapsed[-1]):
            collapsed.append(line)
    return "\n".join(collapsed).strip()
