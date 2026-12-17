"""Excel 导出。"""
from io import BytesIO
from urllib.parse import quote

from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

HEAD = Font(bold=True)
FILL = PatternFill("solid", fgColor="EEF2F7")
MONEY = "#,##0.00"


def _text(v):
    """文本单元格防公式注入：以 = + - @ 开头的文本前置单引号。

    项目编号、名称、说明等由用户录入，低权限账号也能写入；不处理的话，
    管理员用 Excel/WPS 打开导出文件时这些单元格会被当作公式执行。
    """
    if isinstance(v, str) and v[:1] in "=+-@":
        return "'" + v
    return v


def _sheet(ws, title, headers, rows):
    headers = [_text(h) for h in headers]
    ws.title = title[:31]
    ws.append(headers)
    for c in ws[1]:
        c.font, c.fill, c.alignment = HEAD, FILL, Alignment(horizontal="center")
    for r in rows:
        ws.append([float(v) if hasattr(v, "quantize") else _text(v) for v in r])
    for row in ws.iter_rows(min_row=2):
        for c in row:
            if isinstance(c.value, float):
                c.number_format = MONEY
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, len(str(h)) * 2 + 2)
    ws.freeze_panes = "B2"


def response(wb, filename):
    buf = BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return resp


def projects_workbook(data, by_stage=False):
    wb = Workbook()
    people = data["people"]
    headers = ["项目编号", "项目名称", "分配规则", "合同额", "居间费", "已到账"]
    for p in people:
        headers += [f"{p}-贡献收益", f"{p}-分红收益(参考)", f"{p}-合计"]
    rows = []
    for r in data["rows"]:
        prj = r["project"]
        row = [prj.code, prj.name, str(prj.rule), prj.contract_amount, prj.intermediary_fee, r["received"]]
        for c in r["cells"]:
            row += [c["contribution"], c["dividend_est"], c["total"]]
        rows.append(row)
    _sheet(wb.active, "项目汇总", headers, rows)

    if by_stage:  # 项目 × 阶段 × 每人
        headers = ["项目编号", "项目名称", "分配规则", "阶段", "阶段名称", "期间", "计划金额", "到账日期", "到账金额",
                   "分配基数", "额度内基数", "额度外基数", "待认领", "股东池"]
        for p in people:
            headers += [f"{p}-贡献收益", f"{p}-分红收益(参考)", f"{p}-合计"]
        rows = []
        for r in data["rows"]:
            prj = r["project"]
            for s in r["stages"]:
                st, bd = s["stage"], s["breakdown"]
                row = [prj.code, prj.name, str(prj.rule), f"第{st.seq}期", st.name, st.period_key,
                       st.planned_amount, st.received_date, st.received_amount, bd.base,
                       bd.within_base, bd.beyond_base, bd.pending_claim, bd.shareholder_pool]
                for c in s["cells"]:
                    row += [c["contribution"], c["dividend_est"], c["total"]]
                rows.append(row)
        _sheet(wb.create_sheet(), "分阶段汇总", headers, rows)

    ws = wb.create_sheet()
    rows = []
    from .services import project_report
    for r in data["rows"]:
        rep = project_report(r["project"])
        for s in rep["stages"]:
            st, bd = s["stage"], s["breakdown"]
            for rs in bd.roles:
                for p, amt in rs.partners:
                    rows.append([r["project"].code, f"第{st.seq}期 {st.name}", st.period_key, st.received_date,
                                 st.received_amount, bd.base, rs.role.name, rs.gross, rs.priority,
                                 rs.salary_deduct, str(p), amt])
    _sheet(ws, "阶段明细", ["项目编号", "阶段", "期间", "到账日期", "到账金额", "分配基数", "角色", "角色金额",
                          "其中额度内", "扣工资", "贡献人", "贡献收益"], rows)
    return wb


def people_workbook(data):
    """人员收益报表：行=人，列=每个项目（贡献收益、分红收益参考、合计）+ 末列合计。"""
    wb = Workbook()
    projects = data["projects"]
    headers = ["姓名", "身份"]
    for p in projects:
        headers += [f"{p.code}-贡献收益", f"{p.code}-分红收益(参考)", f"{p.code}-合计"]
    headers += ["贡献收益合计", "分红收益(参考)合计", "收益合计"]
    rows = []
    for r in data["rows"]:
        row = [str(r["partner"]), r["partner"].get_identity_display()]
        for c in r["cells"]:
            row += [c["contribution"], c["dividend_est"], c["total"]]
        row += [r["contribution"], r["dividend_est"], r["total"]]
        rows.append(row)
    _sheet(wb.active, "人员汇总", headers, rows)
    return wb


def ledger_workbook(partner, led):
    wb = Workbook()
    rows = [["", "期初余额", "", "", led["opening"]]]
    for r in led["rows"]:
        e = r["entry"]
        rows.append([e.date, e.get_kind_display(), e.note, e.amount, r["balance"]])
    _sheet(wb.active, f"{partner}账户流水", ["日期", "类型", "说明", "金额", "余额"], rows)
    return wb
