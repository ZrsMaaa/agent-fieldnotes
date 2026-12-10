"""Fetch Apple's FY2024 Q4 statements and verify the exact experiment input."""

import hashlib
import urllib.request
from pathlib import Path

URL = "https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf"
SHA256 = "af9646018330484238d357f1168ae74194fd768f4ea9921e4b2828c88309320c"
PATH = Path(__file__).resolve().with_name("statement.pdf")


def verify(data):
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError("The file differs from the financial statement used in this experiment.")


if __name__ == "__main__":
    if PATH.exists():
        verify(PATH.read_bytes())
    else:
        with urllib.request.urlopen(URL, timeout=30) as response:
            data = response.read(5_000_001)
        verify(data)
        PATH.write_bytes(data)
    print(f"{PATH.name} verified: {SHA256}")
