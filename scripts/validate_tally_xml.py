"""CLI helper to validate a generated Tally XML file against schemas/tally_import.xsd."""

import argparse
import sys
from pathlib import Path

from lxml import etree

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.exports.tally_xml import TALLY_XSD_PATH, TallyExportError, validate_tally_xml_bytes  # noqa: E402


def main() -> int:
    """Validate an XML file against schemas/tally_import.xsd and print the result."""
    parser = argparse.ArgumentParser(
        description="Validate a Tally import XML file against schemas/tally_import.xsd."
    )
    parser.add_argument("xml_file", type=Path, help="Path to the Tally XML file to validate.")
    parser.add_argument(
        "--xsd",
        type=Path,
        default=TALLY_XSD_PATH,
        help="Optional custom XSD path (defaults to schemas/tally_import.xsd).",
    )
    args = parser.parse_args()

    if not args.xml_file.exists():
        print(f"ERROR: XML file not found: {args.xml_file}", file=sys.stderr)
        return 1

    try:
        validate_tally_xml_bytes(args.xml_file.read_bytes(), xsd_path=args.xsd)
    except (TallyExportError, etree.XMLSyntaxError) as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return 1

    print(f"VALID: {args.xml_file} conforms to {args.xsd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
