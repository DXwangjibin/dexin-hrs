"""界面显示用的模板过滤器：金额格式、比例、表单控件样式、图标。只影响显示，不参与计算。"""
import datetime as dt
from decimal import Decimal, InvalidOperation

from django import template
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from .icons import ICONS

register = template.Library()


def _dec(v):
    if v is None or v == "" or isinstance(v, bool):
        return None
    if isinstance(v, Decimal):
        return v
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None


@register.filter
def amount(v):
    """千分位 + 两位小数的纯文本，如 -12,345.60。"""
    d = _dec(v)
    if d is None:
        return v if v not in (None, "") else ""
    return f"{d:,.2f}"


@register.filter
def money(v):
    """金额：千分位、两位小数，负数标红。"""
    d = _dec(v)
    if d is None:
        return v if v not in (None, "") else "-"
    if d < 0:
        return format_html('<span class="amt-neg">{}</span>', f"{d:,.2f}")
    return f"{d:,.2f}"


@register.filter
def pct(v):
    """比例 0.2 → 20%。"""
    d = _dec(v)
    if d is None:
        return v
    s = f"{d * 100:.2f}".rstrip("0").rstrip(".")
    return f"{s}%"


@register.filter
def m0(v):
    """报表金额：0 显示为浅色短横，便于一眼看出有数的格子；其余同 money。"""
    d = _dec(v)
    if d is not None and d == 0:
        return mark_safe('<span class="zero">–</span>')
    return money(v)


@register.filter
def pct1(v):
    """占比 0.12345 → 12.3%（保留一位小数，排行用）。"""
    d = _dec(v)
    if d is None:
        return v
    return f"{d * 100:.1f}%"


@register.filter
def ratio(part, whole):
    """进度百分比（0-100 整数），用于进度条。"""
    p, w = _dec(part), _dec(whole)
    if not p or not w or w <= 0:
        return 0
    return max(0, min(100, int(p * 100 / w)))


@register.filter
def absval(v):
    d = _dec(v)
    return abs(d) if d is not None else v


@register.filter
def sub(a, b):
    """两数相减（金额用），如 合同额 - 已到账。"""
    x, y = _dec(a), _dec(b)
    if x is None or y is None:
        return ""
    return x - y


@register.filter
def cell(v, kind=""):
    """通用列表单元格：金额/比例/日期/勾选。"""
    if kind == "pct":
        return pct(v)
    if kind == "money":
        return money(v)
    if isinstance(v, dt.date):
        return v.strftime("%Y-%m-%d")
    if v == "✓":
        return mark_safe('<span class="badge bg-green-lt">是</span>')
    return v


@register.filter
def bs(field, extra=""):
    """给表单控件加上 Bootstrap 样式类。"""
    w = field.field.widget
    t = getattr(w, "input_type", "")
    if t == "checkbox":
        cls = "form-check-input"
    elif t == "select" or w.__class__.__name__ in ("Select", "SelectMultiple"):
        cls = "form-select"
    else:
        cls = "form-control"
    if field.errors:
        cls += " is-invalid"
    if extra:
        cls += " " + extra
    attrs = {"class": (w.attrs.get("class", "") + " " + cls).strip()}
    return field.as_widget(attrs=attrs)


@register.simple_tag
def icon(name, size=20, cls=""):
    return format_html(
        '<svg xmlns="http://www.w3.org/2000/svg" class="icon {}" width="{}" height="{}" viewBox="0 0 24 24" '
        'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">{}</svg>',
        cls, size, size, mark_safe(ICONS.get(name, "")),
    )
