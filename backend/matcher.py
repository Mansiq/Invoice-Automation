"""
matcher.py
----------
Stage 2 of the pipeline: given extracted invoice fields, find the matching
Purchase Order, check vendor approval + duplicates, and apply tolerance
rules. This is deliberately split behind one interface with TWO
implementations:

  - LocalCSVMatcher    -> reads/writes sample_data/PO_Master.csv and
                          Invoice_Log.csv. Used for local development,
                          unit-testing the logic, and as an offline demo
                          fallback if Wi-Fi drops mid-interview.
  - AppsScriptMatcher  -> calls the deployed Google Apps Script Web App,
                          which does the exact same logic but reads/writes
                          the real Google Sheet (the actual "system of
                          record"). This is the production path and is what
                          satisfies the "automated Google Apps Script"
                          requirement.

Both return the same dict shape from `.process(...)` so decision_engine.py
and the Streamlit UI don't need to know which one is in use.
"""
import csv
import os
import json
from datetime import datetime
from rapidfuzz import fuzz

TOLERANCE_PCT = 0.02     # 2%
TOLERANCE_MIN = 50.00    # or $50, whichever is greater
FUZZY_VENDOR_THRESHOLD = 85  # rapidfuzz token_sort_ratio score (0-100)


def _tolerance_for(po_amount: float) -> float:
    return max(TOLERANCE_MIN, TOLERANCE_PCT * po_amount)


class LocalCSVMatcher:
    """CSV-backed matcher — mirrors exactly what the Apps Script does against Sheets."""

    def __init__(self, po_csv, log_csv):
        self.po_csv = po_csv
        self.log_csv = log_csv

    def _read_pos(self):
        with open(self.po_csv, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _write_pos(self, rows, fieldnames):
        with open(self.po_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            w.writeheader()
            w.writerows(rows)

    def _read_log(self):
        with open(self.log_csv, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _append_log(self, row):
        file_exists = os.path.exists(self.log_csv)
        with open(self.log_csv, "a", newline="", encoding="utf-8") as f:
            fieldnames = ["Run_ID", "Timestamp", "Source_File", "Vendor_Name", "Invoice_Number",
                          "Invoice_Date", "PO_Number", "Invoice_Amount", "Doc_Type",
                          "Extraction_Confidence", "Decision", "Reasoning"]
            w = csv.DictWriter(f, fieldnames=fieldnames)
            if not file_exists or os.path.getsize(self.log_csv) == 0:
                w.writeheader()
            w.writerow(row)

    def check_duplicate(self, vendor_name, invoice_number):
        if not invoice_number:
            return False
        for row in self._read_log():
            if (row.get("Vendor_Name", "").strip().lower() == (vendor_name or "").strip().lower()
                    and row.get("Invoice_Number", "").strip().lower() == invoice_number.strip().lower()):
                return True
        return False

    def find_po(self, vendor_name, po_number):
        """
        Returns (po_row_or_None, candidate_rows, vendor_known_bool)
        - exact PO number lookup if provided
        - else fuzzy vendor-name match against all Open POs
        """
        pos = self._read_pos()
        vendor_known = any(
            fuzz.token_sort_ratio((vendor_name or "").lower(), r["Vendor_Name"].lower()) >= FUZZY_VENDOR_THRESHOLD
            and r["Approved_Vendor"].strip().upper() == "Y"
            for r in pos
        )

        if po_number:
            for r in pos:
                if r["PO_Number"].strip().upper() == po_number.strip().upper():
                    return r, [r], vendor_known
            return None, [], vendor_known  # PO number given but not found

        # No PO number extracted -> fuzzy match by vendor name among Open POs
        candidates = [
            r for r in pos
            if r["Status"].strip().lower() == "open"
            and fuzz.token_sort_ratio((vendor_name or "").lower(), r["Vendor_Name"].lower()) >= FUZZY_VENDOR_THRESHOLD
        ]
        return (candidates[0] if len(candidates) == 1 else None), candidates, vendor_known

    def commit(self, po_number, new_amount_invoiced, new_status):
        pos = self._read_pos()
        fieldnames = list(pos[0].keys())
        for r in pos:
            if r["PO_Number"].strip().upper() == po_number.strip().upper():
                r["Amount_Invoiced_To_Date"] = f"{new_amount_invoiced:.2f}"
                r["Status"] = new_status
        self._write_pos(pos, fieldnames)

    def log_run(self, run_id, extraction, decision, reasoning):
        self._append_log({
            "Run_ID": run_id,
            "Timestamp": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "Source_File": os.path.basename(extraction.get("source_file", "")),
            "Vendor_Name": extraction.get("vendor_name") or "",
            "Invoice_Number": extraction.get("invoice_number") or "",
            "Invoice_Date": extraction.get("invoice_date") or "",
            "PO_Number": extraction.get("po_number") or "",
            "Invoice_Amount": extraction.get("total_amount") or "",
            "Doc_Type": extraction.get("doc_type") or "",
            "Extraction_Confidence": extraction.get("extraction_confidence") or "",
            "Decision": decision,
            "Reasoning": " | ".join(reasoning),
        })

    def get_history(self):
        return self._read_log()

    # ------------------------------------------------------------------
    def process(self, vendor_name, po_number, invoice_number, invoice_amount):
        """
        Runs the full PO-matching logic and returns a result dict.
        NOTE: this method only *evaluates* - it does not commit the ledger
        update. decision_engine.py calls .commit(...) itself only after
        deciding the final verdict is an approval, so a HOLD/REJECT never
        mutates the PO ledger.
        """
        result = {
            "is_duplicate": self.check_duplicate(vendor_name, invoice_number),
            "po_found": False,
            "po_row": None,
            "vendor_known_and_approved": False,
            "candidates_ambiguous": False,
            "remaining_balance_before": None,
            "tolerance_amount": None,
            "match_status": None,   # "full" | "partial" | "exceeds" | "no_po" | "ambiguous"
        }

        po_row, candidates, vendor_known = self.find_po(vendor_name, po_number)
        result["vendor_known_and_approved"] = vendor_known

        if po_row is None and len(candidates) > 1:
            result["match_status"] = "ambiguous"
            result["candidates_ambiguous"] = True
            return result

        if po_row is None:
            result["match_status"] = "no_po"
            return result

        result["po_found"] = True
        result["po_row"] = po_row
        po_amount = float(po_row["PO_Amount"])
        invoiced_to_date = float(po_row["Amount_Invoiced_To_Date"])
        remaining = round(po_amount - invoiced_to_date, 2)
        tolerance = _tolerance_for(po_amount)
        result["remaining_balance_before"] = remaining
        result["tolerance_amount"] = round(tolerance, 2)

        diff = remaining - invoice_amount  # positive => invoice is less than remaining
        if abs(diff) <= tolerance:
            result["match_status"] = "full"
        elif diff > tolerance:
            result["match_status"] = "partial"
        else:
            result["match_status"] = "exceeds"

        result["new_amount_invoiced_if_approved"] = round(invoiced_to_date + invoice_amount, 2)
        result["new_status_if_approved"] = (
            "Closed" if result["match_status"] == "full" else "Open"
        )
        return result


class AppsScriptMatcher:
    """
    Calls the deployed Google Apps Script Web App. The Apps Script
    (see code/google_apps_script.gs) implements the identical logic against
    the real Google Sheet and returns the same JSON shape as LocalCSVMatcher.
    """

    def __init__(self, web_app_url):
        self.url = web_app_url

    def process(self, vendor_name, po_number, invoice_number, invoice_amount):
        import urllib.request
        payload = json.dumps({
            "action": "match",
            "vendor_name": vendor_name,
            "po_number": po_number,
            "invoice_number": invoice_number,
            "invoice_amount": invoice_amount,
        }).encode()
        req = urllib.request.Request(self.url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())

    def commit(self, po_number, new_amount_invoiced, new_status):
        import urllib.request
        payload = json.dumps({
            "action": "commit",
            "po_number": po_number,
            "new_amount_invoiced": new_amount_invoiced,
            "new_status": new_status,
        }).encode()
        req = urllib.request.Request(self.url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())

    def log_run(self, run_id, extraction, decision, reasoning):
        import urllib.request
        payload = json.dumps({
            "action": "log",
            "run_id": run_id,
            "extraction": {k: v for k, v in extraction.items() if k != "raw_text"},
            "decision": decision,
            "reasoning": reasoning,
        }).encode()
        req = urllib.request.Request(self.url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())

    def get_history(self):
        import urllib.request
        payload = json.dumps({"action": "history"}).encode()
        req = urllib.request.Request(self.url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json.loads(resp.read().decode())
            return result.get("rows", [])
