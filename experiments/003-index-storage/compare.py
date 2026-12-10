"""Compare two storage formats for an offline Apple earnings evidence index."""

import argparse
import hashlib
import json
import re
from importlib.metadata import version
from pathlib import Path

import numpy as np
import pdfplumber
from sklearn.feature_extraction.text import TfidfVectorizer


SOURCE = "https://www.apple.com/newsroom/pdfs/fy2024-q4/FY24_Q4_Consolidated_Financial_Statements.pdf"
SHA256 = "af9646018330484238d357f1168ae74194fd768f4ea9921e4b2828c88309320c"
SECTIONS = {
    "Net sales:", "Cost of sales:", "Operating expenses:", "Earnings per share:",
    "Shares used in computing earnings per share:", "(1) Net sales by reportable segment:",
    "(1) Net sales by category:",
}
# These queries do not participate in vocabulary fitting. This is a deliberately
# small human-designed diagnostic on one report, not a held-out benchmark.
CASES = [
    ("Total net sales in fiscal 2024", "Total net sales"),
    ("How much did Apple spend on research and development?", "Research and development"),
    ("Net sales from iPhone", "iPhone"),
    ("Gross margin in fiscal 2024", "Gross margin"),
    ("Operating income in 2023", "Operating income"),
    ("Revenue from Greater China", "Greater China"),
    ("Income before provision for income taxes", "Income before provision for income taxes"),
    ("Net sales for Japan", "Japan"),
    ("Diluted earnings per share", "Earnings per share: / Diluted"),
    ("Bottom line after taxes", "Net income"),
    ("Top line for the entire company", "Total net sales"),
]


def read_evidence(path):
    if hashlib.sha256(path.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Unexpected PDF hash. Fetch the FY2024 Q4 statement with the companion fetch.py.")
    with pdfplumber.open(path) as pdf:
        first_page = pdf.pages[0].extract_text()
    header_end = first_page.index("Net sales:")
    records = []
    section = ""
    labels = set()
    for line in first_page[header_end:].splitlines():
        if line in SECTIONS:
            section = line
            continue
        normalized = re.sub(r"(\d)\s+,", r"\1,", line).replace("$", "").strip()
        row = re.fullmatch(r"(.+?)\s+(\(?[\d,.]+\)?(?:\s+\(?[\d,.]+\)?){3})", normalized)
        if row is None:
            raise ValueError(f"Unexpected statement row: {line}")
        label = row[1].removesuffix(" (1)").strip()
        identifier = f"{section} / {label}" if label in {"Products", "Services", "Basic", "Diluted"} else label
        if label == "Total net sales" and identifier in labels:
            continue
        labels.add(identifier)
        records.append({"label": identifier, "text": f"{section} {label} {row[2]}"})
        if label in {"Total cost of sales", "Total operating expenses"}:
            section = ""
    if any(expected not in labels for _, expected in CASES):
        raise ValueError("An expected evidence row is missing from page 1.")
    return records


def matrix_bytes(matrix):
    return matrix.data.nbytes + matrix.indices.nbytes + matrix.indptr.nbytes


def top_row(scores, records):
    if scores.max() <= 0:
        return None
    return records[int(np.argmax(scores))]["label"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", type=Path, required=True, help="Apple's original FY2024 Q4 financial statements")
    parser.add_argument("--output", type=Path, help="Optional path for the resulting JSON")
    args = parser.parse_args()
    rows = read_evidence(args.pdf)
    model = TfidfVectorizer(dtype=np.float32, stop_words="english")
    index = model.fit_transform([r["text"] for r in rows])
    quantized = index.copy()
    quantized.data = np.rint(255 * index.data).astype(np.uint8)
    restored = quantized.astype(np.float32) / np.float32(255)
    queries = model.transform([query for query, _ in CASES])
    original_scores = (queries @ index.T).toarray()
    restored_scores = (queries @ restored.T).toarray()
    checks = []
    for (query, expected), original, rounded in zip(CASES, original_scores, restored_scores):
        checks.append({"query": query, "expected": expected, "fp32": top_row(original, rows),
                       "u8": top_row(rounded, rows)})
    report = {
        "source": SOURCE, "page": 1, "sha256": SHA256,
        "versions": {pkg: version(pkg) for pkg in ("scikit-learn", "pdfplumber", "numpy", "scipy")},
        "rows": len(rows), "queries": len(CASES), "vocabulary_size": index.shape[1],
        "csr_arrays_bytes": {"fp32": matrix_bytes(index), "u8": matrix_bytes(quantized)},
        "value_array_bytes": {"fp32": index.data.nbytes, "u8": quantized.data.nbytes},
        "fp32_correct": sum(c["fp32"] == c["expected"] for c in checks),
        "u8_correct": sum(c["u8"] == c["expected"] for c in checks),
        "top1_changes": sum(c["fp32"] != c["u8"] for c in checks),
        "max_absolute_score_delta": float(np.abs(original_scores - restored_scores).max()),
        "checks": checks,
        "scope": "Storage of CSR data/indices/indptr only. Scoring restored float32 on CPU. Excludes vocabulary, IDF, Python overhead, process memory and latency. No LLM or training on queries.",
    }
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(output + "\n", encoding="utf8")
    print(output)


if __name__ == "__main__":
    main()
