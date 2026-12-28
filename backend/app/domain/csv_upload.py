"""Reading an uploaded CSV file safely (plan step 2.5). Pure: bytes in, rows out, or a clear error."""
from __future__ import annotations

import csv
import io

MAX_BYTES = 35 * 1024 * 1024          # V2's upload limit
MAX_ROWS = 500_000


class CsvError(ValueError):
    pass


def parse_csv(data: bytes, required: tuple[str, ...], *, max_rows: int = MAX_ROWS) -> list[dict[str, str]]:
    """Rows as dicts with lower-cased, trimmed headers and trimmed values; blank lines are skipped.

    Excel and POS exports often start with a byte-order mark; that is accepted. Anything that is not UTF-8
    text, has no data, lacks a required column, has a row longer than its header, or is huge is refused.
    """
    if not data or not data.strip():
        raise CsvError("the file is empty")
    if len(data) > MAX_BYTES:
        raise CsvError(f"the file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CsvError("the file is not UTF-8 text; save it as 'CSV UTF-8'") from None
    if "\x00" in text:
        raise CsvError("the file contains binary data and is not a CSV")
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except (StopIteration, csv.Error):
        raise CsvError("the file has no header row") from None
    names = [h.strip().lower() for h in header]
    missing = [c for c in required if c not in names]
    if missing:
        raise CsvError("missing columns: " + ", ".join(missing))
    if len(set(names)) != len(names):
        raise CsvError("the header repeats a column name")
    rows: list[dict[str, str]] = []
    try:
        for number, record in enumerate(reader, start=2):
            if not any(cell.strip() for cell in record):
                continue
            if len(record) > len(names):
                raise CsvError(f"line {number} has more values than the header has columns")
            if len(rows) >= max_rows:
                raise CsvError(f"the file has more than {max_rows} rows")
            rows.append({n: (record[i].strip() if i < len(record) else "") for i, n in enumerate(names)})
    except csv.Error as exc:
        raise CsvError(f"the file is not valid CSV: {exc}") from None
    if not rows:
        raise CsvError("the file has a header but no data rows")
    return rows
