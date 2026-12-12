"""Generate docs/VALIDATION_RULES.md directly from the live validation rule registry."""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.validation import RULE_REGISTRY  # noqa: E402


def render_validation_rules_markdown() -> str:
    """Build Markdown documentation table and examples from RULE_REGISTRY."""
    lines = [
        "# GST Validation Rules",
        "",
        "_Auto-generated from `app.validation.RULE_REGISTRY` via "
        "`scripts/gen_rules_doc.py`. Do not edit manually._",
        "",
        "| Code | Severity | Field | What It Checks | Example Message |",
        "| --- | --- | --- | --- | --- |",
    ]
    for spec in RULE_REGISTRY.values():
        desc = spec.description.replace("|", "\\|")
        example = spec.example_message.replace("|", "\\|")
        lines.append(
            f"| `{spec.code}` | `{spec.severity.value}` | `{spec.field}` | "
            f"{desc} | {example} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    """Write docs/VALIDATION_RULES.md from the registered rule metadata."""
    output_path = REPO_ROOT / "docs" / "VALIDATION_RULES.md"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    content = render_validation_rules_markdown()
    output_path.write_text(content, encoding="utf-8")
    print(f"Wrote {len(RULE_REGISTRY)} rules to {output_path}")


if __name__ == "__main__":
    main()
