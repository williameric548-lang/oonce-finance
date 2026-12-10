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
    date_pattern = re.compile(r"^([0-9]{1,2}[ ]+[A-Za-z]{3}|[A-Za-z]{3}[ ]+[0-9]{1,2})$")
    amt_token_pattern = re.compile(r"^[0-9][0-9,.]*[.][0-9]{2}(?:Cr|Dr)?$", re.IGNORECASE)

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
        df["_标准发票号"] = df[col_inv].apply(normalize_inv_token)
        df["_含税金额数值"] = pd.to_numeric(df[col_gross], errors="coerce").fillna(0.0).round(2)
        df["_已付累计"] = 0.0
        df["_关联银行流水"] = ""
        df["_匹配状态"] = "未付款"

        df = df[df["_标准发票号"] != ""].copy()
        all_dfs.append(df)

    if not all_dfs:
        return pd.DataFrame()
    master_df = pd.concat(all_dfs, ignore_index=True)
    master_df["_全局ID"] = master_df.index
    return master_df


def reconcile_transactions(
    bank_df: pd.DataFrame,
    inv_df: pd.DataFrame,
    current_period_tag: str,
    tolerance: float = 0.05,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    bank_res = bank_df.copy()
    inv_res = inv_df.copy()

    known_inv_set = set(inv_res["_标准发票号"].unique())

    annotations = []
    extracted_invs_col = []
    match_status_col = []

    for _, row in bank_res.iterrows():
        direction = row["收支方向"]
        debit_amt = float(row["支出金额(Debit)"])
        desc = str(row["Description_原始描述"])

        if direction == "Cr(收入)" or debit_amt <= 0 or is_bank_charge_or_non_supplier(desc):
            annotations.append("")
            extracted_invs_col.append("")
            match_status_col.append("自行处理(收入/手续费)")
            continue

        cand_invs, pay_type = extract_invoice_candidates(desc, known_inv_set)
        extracted_invs_col.append(", ".join(cand_invs))

        if not cand_invs:
            annotations.append("INVOICE TO FOLLOW")
            match_status_col.append("INVOICE TO FOLLOW")
            continue

        matched_rows = inv_res[inv_res["_标准发票号"].isin(cand_invs)]

        if matched_rows.empty:
            annotations.append("INVOICE TO FOLLOW")
            match_status_col.append("INVOICE TO FOLLOW")
            continue

        total_gross = round(matched_rows["_含税金额数值"].sum(), 2)
        total_paid_before = round(matched_rows["_已付累计"].sum(), 2)

        periods = matched_rows["_所属期"].unique().tolist()
        line_nos = matched_rows["_原始行序号"].tolist()
        base_line_str = format_line_label(line_nos)

        if len(periods) == 1 and current_period_tag and periods[0] != current_period_tag:
            prefix_ref = f"REFER TO SUMMARY{periods[0]} {base_line_str}"
        else:
            prefix_ref = base_line_str

        if total_paid_before == 0 and abs(debit_amt - total_gross) <= tolerance:
            for m_idx in matched_rows.index:
                inv_res.at[m_idx, "_已付累计"] = inv_res.at[m_idx, "_含税金额数值"]
                inv_res.at[m_idx, "_匹配状态"] = "全额匹配"
                prev_note = inv_res.at[m_idx, "_关联银行流水"]
                new_note = f"{row['日期']} 付 {debit_amt:,.2f} (全额结清)"
                inv_res.at[m_idx, "_关联银行流水"] = f"{prev_note}; {new_note}".strip("; ")

            annotations.append(prefix_ref)
            match_status_col.append("精准全额匹配")
        else:
            amt_to_allocate = debit_amt
            for m_idx in matched_rows.index:
                row_gross = inv_res.at[m_idx, "_含税金额数值"]
                row_paid = inv_res.at[m_idx, "_已付累计"]
                row_need = round(row_gross - row_paid, 2)

                if row_need > 0 and amt_to_allocate > 0:
                    alloc = min(amt_to_allocate, row_need)
                    inv_res.at[m_idx, "_已付累计"] = round(row_paid + alloc, 2)
                    amt_to_allocate = round(amt_to_allocate - alloc, 2)
                elif amt_to_allocate > 0 and m_idx == matched_rows.index[-1]:
                    inv_res.at[m_idx, "_已付累计"] = round(row_paid + amt_to_allocate, 2)
                    amt_to_allocate = 0.0

                new_paid = inv_res.at[m_idx, "_已付累计"]
                if abs(new_paid - row_gross) <= tolerance:
                    inv_res.at[m_idx, "_匹配状态"] = "分批已结清"
                elif new_paid > row_gross + tolerance:
                    inv_res.at[m_idx, "_匹配状态"] = "超付预警"
                else:
                    inv_res.at[m_idx, "_匹配状态"] = "部分付款"

                prev_note = inv_res.at[m_idx, "_关联银行流水"]
                tag_txt = pay_type if pay_type != "NORMAL" else "分批"
                new_note = f"{row['日期']} {tag_txt} {debit_amt:,.2f} (累计已付 {new_paid:,.2f}/{row_gross:,.2f})"
                inv_res.at[m_idx, "_关联银行流水"] = f"{prev_note}; {new_note}".strip("; ")

            new_total_paid = round(inv_res.loc[matched_rows.index, "_已付累计"].sum(), 2)
            if abs(new_total_paid - total_gross) <= tolerance:
                suffix = "BALANCE" if pay_type in ("BALANCE", "NORMAL") else pay_type
                annotations.append(f"{prefix_ref} {suffix} (已结清)")
                match_status_col.append("分批已结清")
            else:
                suffix = "UPFRONT" if pay_type in ("UPFRONT", "NORMAL") else pay_type
                rem = round(total_gross - new_total_paid, 2)
                annotations.append(f"{prefix_ref} {suffix} (余 {rem:,.2f})")
                match_status_col.append("部分付款")

    bank_res["系统提取发票号"] = extracted_invs_col
    bank_res["对账标注(LINE号/状态)"] = annotations
    bank_res["核销状态分类"] = match_status_col

    return bank_res, inv_res


def export_styled_bank_excel(bank_df: pd.DataFrame) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "FNB银行对账单核销结果"

    headers = list(bank_df.columns)
    ws.append(headers)

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    fill_exact = PatternFill(start_color="92D050", end_color="92D050", fill_type="solid")
    fill_partial = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
    fill_follow = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")

    for r_idx, row in enumerate(bank_df.itertuples(index=False), start=2):
        ws.append(list(row))
        status_val = getattr(row, "核销状态分类")

        row_fill = None
        if status_val in ("精准全额匹配", "分批已结清"):
            row_fill = fill_exact
        elif status_val == "部分付款":
            row_fill = fill_partial
        elif status_val == "INVOICE TO FOLLOW":
            row_fill = fill_follow

        if row_fill:
            for c_idx in range(1, len(headers) + 1):
                ws.cell(row=r_idx, column=c_idx).fill = row_fill

    for col in ws.columns:
        max_len = max((len(str(cell.value or "")) for cell in col), default=10)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 48)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_highlighted_invoice_excel(inv_sub_df: pd.DataFrame) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "发票汇总表核销高亮"

    internal_cols = {
        "_源文件", "_所属期", "_原始行序号", "_标准发票号",
        "_含税金额数值", "_已付累计", "_关联银行流水", "_匹配状态", "_全局ID"
    }
    orig_cols = [c for c in inv_sub_df.columns if c not in internal_cols]
    out_headers = orig_cols + ["核销状态", "累计已付金额", "未付余额", "关联银行对账单流水"]
    ws.append(out_headers)

    header_fill = PatternFill(start_color="2F5597", end_color="2F5597", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    for col_idx in range(1, len(out_headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font

    fill_full_green = PatternFill(start_color="92D050", end_color="92D050", fill_type="solid")
    fill_light_green = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")

    for r_idx, (_, row) in enumerate(inv_sub_df.iterrows(), start=2):
        gross = float(row["_含税金额数值"])
        paid = float(row["_已付累计"])
        rem = round(gross - paid, 2)
        status = row["_匹配状态"]
        note = row["_关联银行流水"]

        row_vals = [row[c] for c in orig_cols] + [status, paid, rem, note]
        ws.append(row_vals)

        row_fill = None
        if status in ("全额匹配", "分批已结清"):
            row_fill = fill_full_green
        elif status == "部分付款":
            row_fill = fill_light_green

        if row_fill:
            for c_idx in range(1, len(out_headers) + 1):
                ws.cell(row=r_idx, column=c_idx).fill = row_fill

    for col in ws.columns:
        max_len = max((len(str(cell.value or "")) for cell in col), default=10)
        ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 45)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


st.title("🏦 FNB 银行对账单与供货商发票自动核销系统")
st.info(
    "核心核销规则：1) 银行对账单完整保留所有流水，直接匹配标注 LINE X，无发票标注 INVOICE TO FOLLOW；"
    "2) 发票汇总表金额完全一致整行标准绿色高亮，预付款/尾款整行淡绿色高亮（付清后自动转标准绿色）。"
)

with st.sidebar:
    st.header("⚙️ 参数设置")
    tolerance = st.number_input("金额匹配容差 (ZAR)", min_value=0.0, max_value=10.0, value=0.05, step=0.01)
    current_period = st.text_input(
        "当前主核对月份标签 (如 202609)",
        value="202609",
        help="用于区分跨月发票：若匹配到非当前月份汇总表的发票，对账单将自动标注 REFER TO SUMMARYYYYYMM LINE X",
    )

col1, col2 = st.columns(2)
with col1:
    pdf_files = st.file_uploader(
        "1️⃣ 上传 FNB PDF 银行对账单（支持多月同时上传以追踪跨月分批付款）",
        type=["pdf"],
        accept_multiple_files=True,
    )

with col2:
    excel_files = st.file_uploader(
        "2️⃣ 上传《供货商发票汇总表》Excel（支持同时上传上月+本月汇总表）",
        type=["xlsx", "xls"],
        accept_multiple_files=True,
    )

if pdf_files and excel_files:
    if st.button("🚀 开始自动核对并生成高亮表格", type="primary", width="stretch"):
        with st.spinner("正在解析 FNB PDF 对账单并执行跨月发票匹配..."):
            bank_dfs = [parse_fnb_pdf(pf) for pf in pdf_files]
            bank_dfs = [d for d in bank_dfs if not d.empty]

            if not bank_dfs:
                st.error("未能从上传的 PDF 中提取到交易流水，请确认是否为 FNB 原生电子版对账单。")
                st.stop()

            combined_bank_df = pd.concat(bank_dfs, ignore_index=True)
            combined_bank_df["对账单序号"] = range(1, len(combined_bank_df) + 1)

            master_inv_df = load_invoice_sheets(excel_files)
            if master_inv_df.empty:
                st.error("未能从 Excel 汇总表中读取到有效发票数据，请检查前 7 列格式。")
                st.stop()

            res_bank_df, res_inv_df = reconcile_transactions(
                combined_bank_df, master_inv_df, current_period_tag=current_period.strip(), tolerance=tolerance
            )

            st.divider()
            k1, k2, k3, k4 = st.columns(4)
            k1.metric("提取对账单总流水", f"{len(res_bank_df)} 笔")
            k2.metric("精准全额 / 分批结清", f"{(res_bank_df['核销状态分类'].isin(['精准全额匹配', '分批已结清'])).sum()} 笔")
            k3.metric("部分付款 (淡绿高亮)", f"{(res_bank_df['核销状态分类'] == '部分付款').sum()} 笔")
            k4.metric("待补发票 (INVOICE TO FOLLOW)", f"{(res_bank_df['核销状态分类'] == 'INVOICE TO FOLLOW').sum()} 笔")

            tab1, tab2 = st.tabs(["📄 已标注 FNB 银行对账单预览", "📊 已高亮供货商发票汇总表预览"])
            with tab1:
                st.dataframe(res_bank_df, width="stretch", height=450)
            with tab2:
                display_cols = [c for c in res_inv_df.columns if not c.startswith("_")] + [
                    "_源文件", "_匹配状态", "_已付累计", "_关联银行流水"
                ]
                st.dataframe(res_inv_df[display_cols], width="stretch", height=450)

            bank_excel_bytes = export_styled_bank_excel(res_bank_df)

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("已标注_FNB银行对账单.xlsx", bank_excel_bytes)
                for src_name, grp_df in res_inv_df.groupby("_源文件", sort=False):
                    inv_bytes = export_highlighted_invoice_excel(grp_df)
                    zf.writestr(f"已高亮_{src_name}", inv_bytes)

            st.download_button(
                label="📥 一键下载全部结果压缩包 (.zip：含标注版对账单 + 各月高亮发票汇总表)",
                data=zip_buf.getvalue(),
                file_name=f"FNB_发票自动核销结果_{current_period}.zip",
                mime="application/zip",
                type="primary",
                width="stretch",
            )
else:
    st.info("👆 请先在上方上传 FNB PDF 银行对账单和《供货商发票汇总表》Excel 文件。")
