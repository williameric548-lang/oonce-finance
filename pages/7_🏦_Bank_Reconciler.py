import io
import re
import zipfile
from typing import List, Tuple

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
import pandas as pd
import pdfplumber
import streamlit as st


def clean_fnb_amount(raw_str: str) -> Tuple[float, bool]:
    if not raw_str:
        return 0.0, False
    text = str(raw_str).strip()
    is_cr = text.upper().endswith("CR")
    digits = re.sub(r"[^0-9]", "", text)
    if not digits:
        return 0.0, is_cr
    return round(int(digits) / 100.0, 2), is_cr


def parse_fnb_pdf(pdf_file) -> pd.DataFrame:
    records = []
    date_pattern = re.compile(r"^([0-9]{1,2}[ ]+[A-Za-z]{3}|[A-Za-z]{3}[ ]+[0-9]{1,2})\$")
    amt_token_pattern = re.compile(r"^[0-9][0-9,.]*[.][0-9]{2}(?:Cr|Dr)?\$", re.IGNORECASE)

    with pdfplumber.open(pdf_file) as pdf:
        for page_num, page in enumerate(pdf.pages, start=1):
            words = page.extract_words(keep_blank_chars=False, use_text_flow=True)
            if not words:
                continue

            words_sorted = sorted(words, key=lambda w: (round(w["top"] / 3.5), w["x0"]))
            lines = []
            current_line = []
            current_top = None

            for w in words_sorted:
                if current_top is None or abs(w["top"] - current_top) <= 3.5:
                    current_line.append(w)
                    if current_top is None:
                        current_top = w["top"]
                else:
                    lines.append(sorted(current_line, key=lambda x: x["x0"]))
                    current_line = [w]
                    current_top = w["top"]
            if current_line:
                lines.append(sorted(current_line, key=lambda x: x["x0"]))

            in_tx_table = False
            current_tx = None

            for line_words in lines:
                line_text = " ".join(w["text"] for w in line_words)

                if "Date" in line_text and "Description" in line_text and "Amount" in line_text:
                    in_tx_table = True
                    continue

                if any(
                    stop_kw in line_text
                    for stop_kw in [
                        "Closing Balance",
                        "Turnover for Statement Period",
                        "Page ",
                        "Delivery Method",
                        "Branch Number",
                    ]
                ):
                    if current_tx:
                        records.append(current_tx)
                        current_tx = None
                    if "Closing Balance" in line_text or "Turnover for Statement Period" in line_text:
                        in_tx_table = False
                    continue

                if not in_tx_table:
                    continue

                date_parts = [w["text"] for w in line_words if w["x0"] < 95]
                desc_parts = [w["text"] for w in line_words if 95 <= w["x0"] < 375]
                amt_parts = [w["text"] for w in line_words if 375 <= w["x0"] < 475]
                bal_parts = [w["text"] for w in line_words if 475 <= w["x0"] < 555]
                chg_parts = [w["text"] for w in line_words if w["x0"] >= 555]

                date_str = " ".join(date_parts).strip()
                desc_str = " ".join(desc_parts).strip()
                amt_str = "".join(amt_parts).strip()
                bal_str = "".join(bal_parts).strip()
                chg_str = "".join(chg_parts).strip()

                has_valid_amt = bool(amt_str and amt_token_pattern.match(amt_str))
                has_valid_date = bool(date_str and date_pattern.match(date_str))

                if has_valid_date or has_valid_amt:
                    if current_tx:
                        records.append(current_tx)

                    amount_val, is_cr = clean_fnb_amount(amt_str)
                    current_tx = {
                        "源PDF文件": pdf_file.name,
                        "页码": page_num,
                        "日期": date_str,
                        "Description_原始描述": desc_str,
                        "原始金额文本": amt_str,
                        "支出金额(Debit)": 0.0 if is_cr else amount_val,
                        "收入金额(Credit)": amount_val if is_cr else 0.0,
                        "余额(Balance)": bal_str,
                        "Accrued_Charges": chg_str,
                        "收支方向": "Cr(收入)" if is_cr else "Dr(支出)",
                    }
                else:
                    if current_tx is not None:
                        if date_str:
                            current_tx["日期"] = f"{current_tx['日期']} {date_str}".strip()
                        if desc_str:
                            current_tx["Description_原始描述"] = f"{current_tx['Description_原始描述']} {desc_str}".strip()
                        if chg_str:
                            current_tx["Accrued_Charges"] = f"{current_tx['Accrued_Charges']} {chg_str}".strip()

            if current_tx:
                records.append(current_tx)

    df = pd.DataFrame(records)
    if not df.empty:
        df.insert(0, "对账单序号", range(1, len(df) + 1))
    return df


def normalize_inv_token(token: str) -> str:
    if not token:
        return ""
    t = str(token).strip().upper()
    t = re.sub(r"[^A-Z0-9/_-]", "", t)
    return t


def extract_invoice_candidates(desc: str, known_inv_set: set) -> Tuple[List[str], str]:
    if not desc:
        return [], "NORMAL"

    upper_desc = desc.upper()
    pay_type = "NORMAL"
    if "UPFRONT" in upper_desc or "DEPOSIT" in upper_desc:
        pay_type = "UPFRONT"
    elif "BALANCE" in upper_desc or "FINAL" in upper_desc:
        pay_type = "BALANCE"

    cleaned = re.sub(r"REFER[ ]+TO[ ]+SUMMARY[0-9]+[ ]+LINE[ ]*[0-9+-]+", " ", upper_desc)
    cleaned = re.sub(r"LINE[ ]*[0-9+-]+(?:[ ]*(?:UPFRONT|BALANCE))?", " ", cleaned)

    plus_groups = re.findall(r"[A-Z0-9_-]+(?:[ ]*[+][ ]*[A-Z0-9_-]+)+", cleaned)
    extracted = []
    for grp in plus_groups:
        parts = [normalize_inv_token(p) for p in grp.split("+")]
        extracted.extend([p for p in parts if len(p) >= 3])

    tokens = re.findall(r"[A-Z0-9][A-Z0-9/_-]{2,}", cleaned)
    norm_tokens = [normalize_inv_token(t) for t in tokens]

    for nt in norm_tokens:
        if nt in known_inv_set and nt not in extracted:
            extracted.append(nt)

    if not extracted:
        stop_words = {
            "INTERNET", "PMT", "FNB", "APP", "PAYMENT", "EXPRESS", "RTC",
            "MAGTAPE", "DEBIT", "CREDIT", "UPFRONT", "BALANCE", "ENTRY",
            "INVOICE", "NOT", "YET", "WRONG", "PAID", "BACK", "YILONS",
            "ORDERS", "FOREX", "TRANSFER", "SWIFT", "COMMISSION", "CHARGES",
            "BANKING", "BANK", "FEE", "FEES", "MONTHLY", "ACCOUNT", "VALUE",
            "ADDED", "SERV", "BALALERT", "WEEKLY", "LOAN", "OTHER", "COMPANY",
            "CLIENT", "INWARD", "SUMMARY202608", "SUMMARY202609"
        }
        for nt in norm_tokens:
            if nt in stop_words:
                continue
            if (re.search(r"[A-Z]", nt) and re.search(r"[0-9]", nt) and len(nt) >= 4) or (
                nt.isdigit() and len(nt) >= 4
            ):
                if nt not in extracted:
                    extracted.append(nt)

    return extracted, pay_type


def is_bank_charge_or_non_supplier(desc: str) -> bool:
    u = desc.upper()
    charge_keywords = [
        "BANKING CHARGES",
        "BANK CHARGES",
        "#MONTHLY ACCOUNT FEE",
        "#VALUE ADDED SERV FEES",
        "BALALERT WEEKLY",
        "#FOREX INWARD FEE",
        "#FOREX FEE",
        "OVERSEAS BANK CHARGE",
        "SWIFT COMMISSION",
    ]
    return any(k in u for k in charge_keywords)


def format_line_label(line_nos: List[str]) -> str:
    if not line_nos:
        return ""
    if len(line_nos) == 1:
        return f"LINE {line_nos[0]}"
    try:
        nums = sorted(int(x) for x in line_nos)
        if nums == list(range(nums[0], nums[-1] + 1)) and len(nums) >= 3:
            return f"LINE {nums[0]}-{nums[-1]}"
        return "LINE " + "+".join(str(n) for n in nums)
    except ValueError:
        return "LINE " + "+".join(line_nos)


def load_invoice_sheets(uploaded_excels) -> pd.DataFrame:
    all_dfs = []
    for f in uploaded_excels:
        df = pd.read_excel(f)
        df = df.dropna(how="all").copy()
        cols = list(df.columns)
        if len(cols) < 7:
            st.error(f"文件 {f.name} 列数不足 7 列，请检查格式！")
            continue

        col_line = cols[0]
        col_inv = cols[2]
        col_gross = cols[4]

        m = re.search(r"(20[0-9]{2}[-_]?[0-9]{2})", f.name)
        period_tag = m.group(1).replace("-", "").replace("_", "") if m else f.name.rsplit(".", 1)[0]

        df["_源文件"] = f.name
        df["_所属期"] = period_tag
        df["_原始行序号"] = df[col_line].apply(
            lambda x: str(int(x)) if pd.notna(x) and str(x).replace(".0", "").isdigit() else str(x).strip()
        )
        df["_标准
