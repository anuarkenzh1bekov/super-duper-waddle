"""Turn failed tests from a JUnit file into GitHub annotations (visible without downloading logs)."""

import sys
import xml.etree.ElementTree as ET


def esc(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(path: str) -> None:
    root = ET.parse(path).getroot()
    shown = 0
    for case in root.iter("testcase"):
        for bad in list(case.findall("failure")) + list(case.findall("error")):
            if shown >= 40:
                return
            shown += 1
            body = (bad.get("message") or "") + "\n" + (bad.text or "")
            print(f"::error title={esc(case.get('classname', '') + '::' + case.get('name', ''))}::{esc(body[-2500:])}")


if __name__ == "__main__":
    main(sys.argv[1])
