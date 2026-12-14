"""Oracle generator for the Rust/Python inspection parity test.

Runs the Python connector (the authoritative engine) over every fixture directory
and writes one JSON object per fixture to ``expected/``. Regenerate with:

    python3 v2/collector/crates/ac-skills/tests/python_oracle.py

The Rust test compares its own inspection output to these files byte-for-byte at
the JSON-value level (object key order is irrelevant).
"""

import json
import sys
from pathlib import Path


_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[4]  # repository root

sys.path.insert(0, str(_ROOT))

from connector.skill_inspection import inspect_skill_dir  # noqa: E402
from connector.skill_inventory import package_digest  # noqa: E402


def main() -> None:
    out = _HERE / "expected"
    out.mkdir(exist_ok=True)
    for skill_dir in sorted((_HERE / "fixtures").iterdir()):
        if not skill_dir.is_dir():
            continue
        digest = package_digest(skill_dir) or ""
        result = inspect_skill_dir(skill_dir, digest, digest_fn=package_digest)
        sec = result["security"]
        findings = [(f["rule_id"], f["severity"], f["file"], f["start_line"]) for f in sec.get("findings", [])]
        print(
            f"{skill_dir.name}: status={sec['status']} risk={sec.get('risk', '-')} "
            f"count={sec.get('finding_count', '-')} reasons={sec.get('uninspected_reasons', '-')}"
        )
        for f in findings:
            print(f"    {f}")
        (out / f"{skill_dir.name}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    main()
