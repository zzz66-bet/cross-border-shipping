"""跨境单（顺丰国际）路由。

订单主干复用 orders 表（courier_type=INTL_SF），跨境申报明细存 cross_border_declarations。
审批 / 费用归属 / 钉钉通知 / 状态 / 轨迹 / 账单匹配全部沿用现有 orders 链路。
"""
import json
import hashlib
from threading import Lock
from tempfile import NamedTemporaryFile
from decimal import Decimal, ROUND_HALF_UP
import uuid
import datetime as dt
import os
from pathlib import Path
from typing import Optional, List, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, BackgroundTasks
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database.connection import get_db
from api.auth_middleware import require_local_cross_border_admin
from database import models
from utils.approval_policy import approve_level, assign_approval, reject_level, requires_manual_approval
from utils.approval_notifications import (
    queue_approval_notification, queue_approval_progress_notification,
    queue_approval_result_notification,
)
from utils.sender_addresses import assert_sender_address_allowed
from utils.regions import request_region, get_config
from utils.order_status import order_status_display, preferred_track_status
from utils.order_failure import extract_order_failure
from urllib.parse import quote

router = APIRouter()

COURIER_TYPE = "INTL_SF"
XFT_ORG_PREFIX = "XFT:"
DEPARTMENT_BUDGET_PRESET = "departmentExpressDelivery"
PROJECT_BUDGET_PRESET = "projectExpressDelivery"
_project_directory_lock = Lock()
_project_directory_progress = {"status": "idle"}
PROJECT_DIRECTORY_PATH = Path(__file__).resolve().parents[2] / ".runtime" / "shipping-projects.json"


def _request_auth_enabled(request: Request) -> bool:
    return bool(getattr(request.state, "auth_enabled", False))


def _current_user(request: Request):
    return getattr(request.state, "current_user", None)


def _is_admin(request: Request) -> bool:
    user = _current_user(request) or {}
    return str(user.get("role") or "employee") == "admin"


def _current_user_id(request: Request) -> Optional[int]:
    user = _current_user(request) or {}
    return int(user["id"]) if user.get("id") is not None else None


class PackageItem(BaseModel):
    boxNo: Optional[str] = None
    chineseName: Optional[str] = None
    englishName: Optional[str] = None
    chineseMaterial: Optional[str] = None
    englishMaterial: Optional[str] = None
    customsCode: Optional[str] = None
    brand: Optional[str] = None
    model: Optional[str] = None
    purpose: Optional[str] = None
    packageLong: Optional[float] = None
    packageWidth: Optional[float] = None
    packageHigh: Optional[float] = None
    packageWeight: Optional[float] = None
    netWeight: Optional[float] = None
    numberOfBoxes: Optional[int] = None
    declaredValue: Optional[float] = None


class CrossBorderCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)
    # 寄件人（国内，走标准省市区）
    sender_name: str
    sender_phone: str
    sender_company: Optional[str] = None
    sender_province: str
    sender_city: str
    sender_district: str
    sender_address: str
    # 收件人（境外，自由文本）
    receiver_name: str
    receiver_phone: str
    receiver_company: Optional[str] = None
    receiver_country: str
    country_code: str
    receiver_state: Optional[str] = None
    receiver_city: Optional[str] = None
    receiver_postcode: Optional[str] = None
    receiver_address: str
    # 货物与申报
    item_name: str
    item_name_en: Optional[str] = None
    item_weight: float = Field(gt=0)
    item_volume: Optional[float] = None
    parcel_count: int = Field(default=1, ge=1, le=307)
    item_remark: Optional[str] = None
    cargo_type: str = "1"
    product_type: str = "2"
    customs_type: str = "agent_declear"
    tax_contain_type: str = "2"
    declared_value: float = Field(gt=0)
    declared_value_code: Literal["CNY", "USD", "HKD", "EUR"]
    insurance_value: float = Field(default=0, ge=0)
    settlement_type_code: str = "2"
    receiver_type: str = "2"
    warehouse_code: Optional[str] = None
    terminal_carrier_code: Optional[str] = None
    depart_code: Optional[str] = None
    shipping_code: Optional[str] = None
    packages: Optional[List[PackageItem]] = None
    # 通用
    pickup_time_mode: Literal["immediate", "appointment"] = "immediate"
    pickup_start_time: Optional[str] = None
    pickup_end_time: Optional[str] = None
    estimated_freight: Optional[float] = None
    shipping_reason: str = Field(min_length=1, max_length=2000)
    cost_type: Literal["department", "project"]
    dept_code: str = Field(min_length=1, max_length=50)
    dept_name: Optional[str] = None
    project_code: Optional[str] = Field(default=None, max_length=50)
    project_name: Optional[str] = None
    debug_region_code: Optional[str] = None

    @field_validator("sender_name", "sender_province", "sender_city", "sender_district",
                     "sender_address", "receiver_name", "receiver_country",
                     "receiver_address", "item_name", "dept_code", "shipping_reason")
    @classmethod
    def require_text(cls, value):
        if not value.strip():
            raise ValueError("必填字段不能为空")
        return value.strip()

    @field_validator("sender_phone", "receiver_phone", mode="before")
    @classmethod
    def validate_contact_phone(cls, value):
        from utils.contact import normalize_contact_number
        return normalize_contact_number(value)

    @field_validator("country_code", "declared_value_code", mode="before")
    @classmethod
    def upper_country(cls, value):
        return str(value or "").strip().upper()


class CrossBorderQuoteQuery(BaseModel):
    """运费时效查询入参：与寄件表单字段保持一致。"""
    sender_province: Optional[str] = None
    sender_city: Optional[str] = None
    sender_district: Optional[str] = None
    sender_address: Optional[str] = None
    country_code: str = "HK"
    receiver_state: Optional[str] = None
    receiver_city: Optional[str] = None
    receiver_address: Optional[str] = None
    item_name: Optional[str] = None
    item_weight: Optional[float] = None
    item_volume: Optional[float] = None
    parcel_count: int = 1
    insurance_amount: float = 0
    product_type: str = "2"
    pickup_start_time: Optional[str] = None
    pickup_end_time: Optional[str] = None
    debug_region_code: Optional[str] = None


class CrossBorderPreviewQuery(CrossBorderQuoteQuery):
    sender_name: Optional[str] = None
    sender_phone: Optional[str] = None
    receiver_name: Optional[str] = None
    receiver_phone: Optional[str] = None
    item_remark: Optional[str] = None
    declared_value: float = Field(gt=0, allow_inf_nan=False)
    declared_value_code: Literal["CNY", "USD", "HKD", "EUR"]


@router.get("/options")
def cross_border_options(db: Session = Depends(get_db)):
    """枚举项供前端下拉框使用，避免把承运商字典硬编码在页面里。"""
    from courier import get_courier
    client = get_courier(COURIER_TYPE, db)
    return {
        "ok": True,
        "is_mock": client.is_mock,
        "countries": [{"code": k, "label": v} for k, v in client.COUNTRIES.items()],
        "product_types": [{"code": k, "label": v} for k, v in client.PRODUCT_TYPES.items()],
        "cargo_types": [{"code": k, "label": v} for k, v in client.CARGO_TYPES.items()],
        "customs_types": [{"code": k, "label": v} for k, v in client.CUSTOMS_TYPES.items()],
        "tax_types": [{"code": k, "label": v} for k, v in client.TAX_TYPES.items()],
        "currencies": [{"code": k, "label": v} for k, v in client.CURRENCIES.items()],
        "receiver_types": [{"code": k, "label": v} for k, v in client.RECEIVER_TYPES.items()],
        "terminal_carriers": [{"code": k, "label": v} for k, v in client.TERMINAL_CARRIERS.items()],
        "depart_codes": [{"code": k, "label": v} for k, v in client.DEPART_CODES.items()],
        "shipping_codes": [{"code": k, "label": v} for k, v in client.SHIPPING_CODES.items()],
    }


class CrossBorderBudgetQuery(BaseModel):
    cost_type: Literal["department", "project"]
    cost_code: str = Field(min_length=1, max_length=50)
    source_dept_code: str | None = None
    source_dept_name: str | None = None


def _xft_client():
    from xft_budget.xft_budget_query import BASE_DIR, XftClient, load_credentials

    credentials = Path(os.getenv("XFT_BUDGET_CREDENTIALS") or BASE_DIR / "credentials.txt")
    if not credentials.is_file():
        raise HTTPException(503, "请先配置薪福通开放平台凭证。")
    try:
        return XftClient(*load_credentials(credentials))
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(503, "薪福通凭证无法读取或格式无效。") from None


@router.get("/departments")
def cross_border_departments(db: Session = Depends(get_db)):
    from collections import Counter

    from api.shipping_budget_rules import active_rules, ancestors, matching_rules
    from utils.department_paths import build_department_path_map

    rules = active_rules(db)
    items = _xft_directory("dept", DEPARTMENT_BUDGET_PRESET, "部门")["items"]
    names = Counter(item["dept_name"] for item in items)
    departments = db.query(models.Department).all()
    by_id = {item.id: item for item in departments}
    paths = build_department_path_map(departments)
    local_names = Counter(item.dept_name for item in departments if item.enabled)
    mapped = []
    for item in departments:
        if not item.enabled:
            continue
        chain = ancestors(item, by_id)
        if matching_rules(rules, chain) or any(
            names[paths[parent.id]] == 1 or (names[parent.dept_name] == 1 and local_names[parent.dept_name] == 1)
            for parent in chain[1:] if parent.enabled
        ):
            mapped.append({"dept_code": item.dept_code, "dept_name": paths[item.id], "label": paths[item.id]})
    return {"items": mapped + items}


@router.get("/projects")
def cross_border_projects():
    try:
        return json.loads(PROJECT_DIRECTORY_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"items": [], "synced_at": None}


def refresh_shipping_projects():
    _start_shipping_project_refresh()
    return _complete_shipping_project_refresh()


def _start_shipping_project_refresh():
    global _project_directory_progress

    if not _project_directory_lock.acquire(blocking=False):
        raise HTTPException(409, "项目正在同步，请稍后查看。")
    _project_directory_progress = {"status": "running", "message": "正在同步薪福通项目…"}


def start_shipping_project_refresh(background_tasks: BackgroundTasks):
    _start_shipping_project_refresh()
    background_tasks.add_task(_complete_shipping_project_refresh, False)


def shipping_project_refresh_status():
    snapshot = cross_border_projects()
    return {**_project_directory_progress, "synced_at": snapshot["synced_at"], "count": len(snapshot["items"])}


def _complete_shipping_project_refresh(raise_on_error=True):
    global _project_directory_progress

    try:
        snapshot = _xft_directory("project", PROJECT_BUDGET_PRESET, "项目")
        snapshot["synced_at"] = models.china_now().isoformat()
        PROJECT_DIRECTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=PROJECT_DIRECTORY_PATH.parent,
                                delete=False) as stream:
            path = Path(stream.name)
            json.dump(snapshot, stream, ensure_ascii=False)
        try:
            path.replace(PROJECT_DIRECTORY_PATH)
        finally:
            path.unlink(missing_ok=True)
        _project_directory_progress = {"status": "done"}
        return snapshot
    except Exception as error:
        detail = error.detail if isinstance(error, HTTPException) else "项目同步失败，请稍后重试。"
        _project_directory_progress = {"status": "failed", "message": detail}
        if raise_on_error:
            raise
    finally:
        _project_directory_lock.release()


def _xft_directory(key, preset, label):
    from collections import Counter

    from xft_budget.xft_budget_query import BASE_DIR, current_quota, query_all

    client = _xft_client()
    try:
        config = json.loads((BASE_DIR / "query-config.json").read_text(encoding="utf-8-sig"))
        organizations = {}
        for row in query_all(client, config["queries"][preset]):
            org_id = str(row.get("orgId") or "").strip()
            name = str(row.get("orgName") or "").strip()
            if org_id and name and len(XFT_ORG_PREFIX + org_id) <= 50 and current_quota(row):
                organizations[org_id] = name
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(502, f"薪福通{label}加载失败，请刷新后重试。") from None
    name_counts = Counter(organizations.values())
    return {"items": [
        {
            f"{key}_code": XFT_ORG_PREFIX + org_id,
            f"{key}_name": name,
            "label": f"{name}（{org_id}）" if name_counts[name] > 1 else name,
        }
        for org_id, name in sorted(organizations.items(), key=lambda item: (item[1], item[0]))
    ]}


def _lookup_budget(body: CrossBorderBudgetQuery, db: Session):
    from api.shipping_budget_rules import active_rules, ancestors, matching_rules
    from utils.department_paths import build_department_path_map
    from xft_budget.xft_budget_query import BASE_DIR, query_budget

    code = body.cost_code.strip()
    query_kind = body.cost_type
    rule = None
    query_override = None
    fallback_names = ()
    direct_org_id = ""
    preferred_name = ""
    ambiguous_local_name = False
    if code.startswith(XFT_ORG_PREFIX):
        direct_org_id = code[len(XFT_ORG_PREFIX):]
        if not direct_org_id:
            raise HTTPException(400, "缺少薪福通预算组织 ID。")
        row = ("",)
        preset = DEPARTMENT_BUDGET_PRESET if body.cost_type == "department" else PROJECT_BUDGET_PRESET
    elif body.cost_type == "department":
        model = models.Department
        department = db.query(model).filter(model.dept_code == code, model.enabled.is_(True)).first()
        row = (department.dept_name,) if department else None
        if department:
            departments = db.query(model).all()
            preferred_name = build_department_path_map(departments)[department.id]
            ambiguous_local_name = sum(
                item.enabled and item.dept_name.strip() == department.dept_name.strip()
                for item in departments
            ) > 1
        preset = DEPARTMENT_BUDGET_PRESET
    else:
        model = models.Project
        row = db.query(model.project_name).filter(model.project_code == code, model.enabled.is_(True)).first()
        preset = "projectOtherCost"
    if not row:
        raise HTTPException(404, "该费用归属不存在或已停用，请重新选择。")

    name = row[0]
    source_code = body.source_dept_code or (code if body.cost_type == "department" and not direct_org_id else "")
    rules = active_rules(db) if source_code else []
    if body.cost_type == "project":
        rules = [item for item in rules if item.kind == "special"]
    if source_code and (rules or (body.cost_type == "department" and not direct_org_id)):
        departments = db.query(models.Department).all()
        paths = build_department_path_map(departments)
        if source_code.startswith(XFT_ORG_PREFIX):
            source_name = body.source_dept_name or ""
            matches = [item for item in departments if item.enabled and paths[item.id] == source_name]
            if not matches:
                matches = [item for item in departments if item.enabled and item.dept_name == source_name]
        else:
            matches = [item for item in departments if item.enabled and item.dept_code == source_code]
        by_id = {item.id: item for item in departments}
        from collections import Counter

        enabled_names = Counter(item.dept_name for item in departments if item.enabled)

        def budget_names(chain):
            return tuple(dict.fromkeys(
                candidate for item in chain if item.enabled
                for candidate in (paths[item.id], item.dept_name)
                if candidate == paths[item.id] or enabled_names[candidate] == 1
            ))

        if len(matches) > 1 and any(matching_rules(rules, ancestors(item, by_id)) for item in matches):
            raise HTTPException(409, "来源部门存在同名，请管理员核对组织规则")
        source = matches[0] if len(matches) == 1 else None
        chain = ancestors(source, by_id)
        matches = matching_rules(rules, chain)
        if len(matches) > 1:
            raise HTTPException(409, "该部门命中多条同优先级预算规则，请人工核对")
        rule = matches[0] if matches else None
        if rule and (rule.kind == "special" or body.cost_type == "department"):
            query_kind = "department"
            preset = DEPARTMENT_BUDGET_PRESET
            direct_org_id = rule.target_org_id
            name = rule.target_name or source.dept_name
            preferred_name = ""
            ambiguous_local_name = False
            if rule.kind == "special":
                query_override = {"scope": query_kind, "budgetPlanId": rule.plan_id,
                                  "budgetPlanName": rule.plan_name, "subjectNames": [rule.subject]}
                if not direct_org_id and not rule.target_name:
                    match_index = next(index for index, item in enumerate(chain) if item.dept_code in rule.source_codes)
                    fallback_names = budget_names(chain[:match_index + 1])
                    # No plain-name default is safe when the local leaf name is ambiguous.
                    name = paths[source.id]
        else:
            rule = None
            if body.cost_type == "department" and len(chain) > 1 and not direct_org_id:
                fallback_names = budget_names(chain)
    demo = not rule and not direct_org_id and os.getenv("XFT_BUDGET_DEMO") == "1"
    if demo:
        from xft_budget.demo import DemoBudgetClient

        client = DemoBudgetClient(name, code)
    else:
        client = _xft_client()
    try:
        config_path = BASE_DIR / "query-config.json"
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
        org_id = direct_org_id or ("" if rule else config.get("courierOrgIds", {}).get(body.cost_type, {}).get(code, ""))
        result = query_budget(
            client, query_kind, name, org_id="" if demo else org_id,
            preset=preset, config_path=config_path,
            preferred_name=preferred_name if not demo else "",
            fallback_names=fallback_names if not demo else (),
            query_override=query_override,
        )
    except (OSError, ValueError, RuntimeError):
        raise HTTPException(502, "薪福通预算查询失败，请稍后重试。") from None

    if len({row["orgId"] for row in result["records"]}) > 1:
        raise HTTPException(409, "薪福通存在同名预算组织，无法确认余额。")
    if rule and not result["records"]:
        raise HTTPException(409, "匹配规则的目标组织或科目没有当前期预算记录，请人工核对。")
    if not demo and not org_id and ambiguous_local_name and (
        not result["records"] or result["requestedName"] == name or
        (result["requestedName"] != preferred_name and result["requestedName"] not in fallback_names)
    ):
        raise HTTPException(409, "该部门名称在多个路径下出现，请配置对应的薪福通组织 ID。")
    selected = result["selected"]
    if preset == PROJECT_BUDGET_PRESET and len(result["records"]) > 1:
        raise HTTPException(409, "当前项目科目存在多条预算，请人工核对。")
    if query_kind == "department":
        for subject in (query_override or config["queries"][preset])["subjectNames"]:
            candidates = [record for record in result["records"] if record["subjectName"] == subject]
            if candidates:
                if len(candidates) != 1:
                    raise HTTPException(409, "当前部门科目存在多条预算，请人工核对。")
                selected = candidates[0]
                break
    return {"demo": demo, "budget": selected, "rule": rule.name if rule else None,
            "plan_id": result.get("budgetPlanId")}


@router.post("/quotes")
def cross_border_quotes(
    q: CrossBorderQuoteQuery,
    request: Request,
    db: Session = Depends(get_db),
):
    """港澳台运费时效查询（EXP_RECE_QUERY_DELIVERTM）。

    与国内寄件页同源：填完地址后自动试算，查到的费用用于辅助填写“预估运费”，
    查不到不阻塞提交，最终费用仍以顺丰月结账单为准。
    """
    from courier import get_courier
    from utils.regions import request_region

    region_code = request_region(
        db, _current_user(request), q.debug_region_code,
        auth_enabled=_request_auth_enabled(request),
    )
    client = get_courier(COURIER_TYPE, db, region_code)
    code = str(q.country_code or "").strip().upper()
    state = str(q.receiver_state or "").strip() or client.COUNTRIES.get(code, code)
    data = q.model_dump()
    data.update({
        "country_code": code,
        "receiver_state": state,
        "receiver_city": str(q.receiver_city or "").strip() or state,
        "receiver_address": str(q.receiver_address or "").strip(),
        "weight": q.item_weight,
        "volume": q.item_volume,
    })
    result = client.query_delivery_quotes(data)
    return {"ok": bool(result["success"]), "is_mock": bool(client.is_mock),
            "items": result["items"], "error_code": result.get("error_code")}


@router.post("/request-preview")
def cross_border_request_preview(
    q: CrossBorderPreviewQuery,
    request: Request,
    db: Session = Depends(get_db),
):
    """本地生成港澳台顺丰各接口的签名请求结构，不调用真实网关。"""
    from courier import get_courier
    from utils.regions import normalize_region, request_region

    if q.debug_region_code:
        region_code = normalize_region(q.debug_region_code)
    else:
        region_code = request_region(
            db, _current_user(request), None,
            auth_enabled=_request_auth_enabled(request),
        )
    client = get_courier(COURIER_TYPE, db, region_code)
    code = str(q.country_code or "").strip().upper()
    state = str(q.receiver_state or "").strip() or client.COUNTRIES.get(code, code)
    city = str(q.receiver_city or "").strip() or state
    order_no = "CB<提交时由后端生成32位UUID>"
    data = q.model_dump()
    data.update({
        "order_no": order_no,
        "country_code": code,
        "receiver_state": state,
        "receiver_city": city,
        "receiver_address": str(q.receiver_address or "").strip(),
        "weight": q.item_weight,
        "volume": q.item_volume,
    })
    mapped = client._build_order_for_sf(data)
    try:
        quote_payload = client._sf._build_delivery_quote_payload(mapped)
        pre_payload = client._sf._build_pre_order_payload(mapped)
        create_payload = client._sf._build_create_order_payload(mapped)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc))
    return {
        "ok": True,
        "is_mock": bool(client.is_mock),
        "requests": [
            {"key": "quote", "title": "时效价格查询（填写地址后自动发送）",
             **client.build_gateway_preview(client.SVC_QUERY_TIMETM, quote_payload)},
            {"key": "pre_order", "title": "预下单校验（提交审批前发送）",
             **client.build_gateway_preview(client.SVC_PRE_ORDER, pre_payload)},
            {"key": "create_order", "title": "正式下单（审批通过后才发送）",
             **client.build_gateway_preview(client.SVC_CREATE_ORDER, create_payload)},
            {"key": "search_order", "title": "订单结果查询（下单返回不确定时）",
             **client.build_gateway_preview(client.SVC_SEARCH_ORDER, {
                 "searchType": "1", "orderId": order_no, "language": "zh-CN",
             })},
            {"key": "sub_mailno", "title": "子单号申请（缺少子单号时）",
             **client.build_gateway_preview(client.SVC_GET_SUB_MAILNO, {
                 "orderId": order_no, "parcelQty": max(1, int(q.parcel_count or 1) - 1),
             })},
            {"key": "waybill_fee", "title": "清单运费查询（财务对账用）",
             **client.build_gateway_preview(client.SVC_QUERY_WAYBILL, {
                 "trackingType": "2", "trackingNum": "SF<正式下单返回的运单号>",
             })},
            {"key": "routes", "title": "路由查询（运单进度）",
             **client.build_gateway_preview(client.SVC_SEARCH_ROUTES, {
                 "trackingType": "1", "trackingNumber": ["SF<正式下单返回的运单号>"], "methodType": "1",
             })},
            {"key": "cancel", "title": "取消订单（用户撤销时）",
             **client.build_gateway_preview(client.SVC_UPDATE_ORDER, {
                 "dealType": 2, "orderId": order_no, "language": "zh-CN",
             })},
        ],
    }


def automatic_approval_demo_enabled(client):
    from config.settings import settings

    return settings.preview_safe_mode and client.is_mock


def _review_budget(body, client, db, audit):
    code = body.project_code if body.cost_type == "project" else body.dept_code
    if not body.cost_type or not code:
        return "unverified", "缺少可核验的费用归属编码"
    result = _lookup_budget(CrossBorderBudgetQuery(
        cost_type=body.cost_type, cost_code=code, source_dept_code=body.dept_code,
        source_dept_name=body.dept_name,
    ), db)
    if result["demo"] and not automatic_approval_demo_enabled(client):
        return "unverified", "模拟预算仅用于本地演示"
    budget = result["budget"]
    if not budget:
        return "rejected", "所选费用归属没有当前期预算"
    audit.update({"org_id": budget["orgId"], "subject": budget["subjectName"],
                  "period_start": budget["startDate"], "period_end": budget["endDate"],
                  "balance": budget["remainQuota"], "budget_mock": result["demo"]})
    if result.get("rule"):
        audit.update(rule=result["rule"], budget_org_name=budget["orgName"], budget_plan_id=result.get("plan_id"))
    elif body.cost_type == "department" and code.startswith(XFT_ORG_PREFIX):
        body.dept_name = budget["orgName"]
    elif body.cost_type == "project" and code.startswith(XFT_ORG_PREFIX):
        body.project_name = budget["orgName"]
    balance = Decimal(str(budget["remainQuota"]))
    if not balance.is_finite():
        return "unverified", "预算数据无效"
    if balance <= 0:
        return "rejected", "当前无可用预算"
    quotes = client.query_delivery_quotes(body.model_dump())
    if not quotes.get("success"):
        return "unverified", "无法核验顺丰预估运费"
    quote_item = next((item for item in quotes.get("items", [])
                       if str(item.get("business_type")) == str(body.product_type)
                       and item.get("currency") == "CNY"), None)
    if not quote_item or quote_item.get("estimated_fee") is None:
        return "unverified", "所选产品缺少人民币报价"
    freight = Decimal(str(quote_item["estimated_fee"]))
    insured = Decimal(str(body.insurance_value))
    if not freight.is_finite() or not insured.is_finite() or freight <= 0:
        return "unverified", "报价数据无效"
    insurance_fee = (
        Decimal("0") if insured == 0 else Decimal("1") if insured <= 500
        else Decimal("2") if insured <= 1000 else insured * Decimal("0.005")
    )
    total = (freight + insurance_fee).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    audit["estimated_total"] = str(total)
    body.estimated_freight = float(freight)
    if balance < total:
        return "rejected", "预估费用超过当前可用预算"
    return "passed", "系统预算审核通过"


def _check_budget(body, client, db):
    audit = {"checked_at": models.china_now().isoformat(), "carrier_mock": client.is_mock}
    try:
        decision, message = _review_budget(body, client, db, audit)
    except HTTPException as exc:
        if exc.status_code not in {404, 409, 502, 503}:
            raise
        decision, message = "unverified", str(exc.detail)
    audit.update(decision=decision, passed=decision == "passed", message=message)
    return audit


def recheck_pending_budget(order, db):
    from api.order_dispatch import build_order_data
    from courier import get_courier_for_order

    data = build_order_data(order, db)
    body = CrossBorderCreate.model_construct(
        **data, cost_type=order.cost_type, dept_code=order.dept_code, dept_name=order.dept_name,
        project_code=order.project_code, estimated_freight=order.freight,
    )
    client = get_courier_for_order(order, db)
    audit = _check_budget(body, client, db)
    order.budget_review = json.dumps(audit, ensure_ascii=False)
    order.freight = body.estimated_freight
    return audit


def _budget_rejection_reason(order):
    prefix = "系统预算驳回："
    remark = order.approve_remark or ""
    return remark[len(prefix):] if order.status == "rejected" and remark.startswith(prefix) else None


def _submission_replay(order, fingerprint, is_mock):
    if order.source_id != fingerprint:
        raise HTTPException(409, "同一提交标识不能用于不同的寄件内容。")
    return {
        "ok": True, "id": order.id, "order_no": order.order_no, "is_mock": is_mock,
        "auto_approved": bool(order.approve_remark and "自动审批" in order.approve_remark),
        "dispatch_ok": bool(order.courier_order_no), "status": order.status,
        "budget_rejection_reason": _budget_rejection_reason(order),
        "replayed": True,
    }


@router.post("")
def create_cross_border(
    body: CrossBorderCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    from api.budget_permission import may_skip_budget, resolve_exempt_cost_assignment, skipped_budget_review

    require_local_cross_border_admin(request)
    current_user = _current_user(request)
    region_code = request_region(
        db, current_user, body.debug_region_code,
        auth_enabled=_request_auth_enabled(request),
    )
    assert_sender_address_allowed(db, current_user, body.model_dump(), region_code)
    user_id = int(current_user["id"]) if current_user else None
    from courier import get_courier
    client = get_courier(COURIER_TYPE, db, region_code)
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    token = request.headers.get("Idempotency-Key")
    if token is not None and (not token.strip() or len(token) > 128):
        raise HTTPException(400, "提交标识无效。")
    order_no = "CB" + (
        uuid.uuid5(uuid.NAMESPACE_URL, f"{user_id}:{region_code}:{token}").hex.upper()
        if token else uuid.uuid4().hex.upper()
    )
    existing = db.query(models.Order).filter_by(order_no=order_no).first()
    if existing:
        from courier import get_courier_for_order
        return _submission_replay(existing, fingerprint, get_courier_for_order(existing, db).is_mock)
    from utils.contact import validate_cross_border_phone

    if body.country_code not in client.COUNTRIES:
        raise HTTPException(422, [{"loc": ["body", "country_code"], "msg": "请选择中国香港、澳门或台湾"}])
    for field, region in (("sender_phone", "CN"), ("receiver_phone", body.country_code)):
        try:
            setattr(body, field, validate_cross_border_phone(getattr(body, field), region))
        except ValueError as exc:
            raise HTTPException(422, [{"loc": ["body", field], "msg": str(exc)}]) from None
    if not client.is_mock and (configuration_error := client._configuration_error()):
        raise HTTPException(503, configuration_error)
    skip_budget = may_skip_budget(db, user_id)
    if skip_budget:
        resolve_exempt_cost_assignment(db, body)
    else:
        department = next((item for item in cross_border_departments(db)["items"]
                           if item["dept_code"] == body.dept_code), None)
        if department is None:
            raise HTTPException(422, "所选部门已无当前期快递费预算，请刷新后重新选择。")
        body.dept_name = department["dept_name"]
        if body.cost_type == "project":
            if not body.project_code or not body.project_code.startswith(XFT_ORG_PREFIX) or body.project_code == XFT_ORG_PREFIX:
                raise HTTPException(422, "请选择薪福通中的项目。")
            body.project_name = next((item["project_name"] for item in cross_border_projects()["items"]
                                      if item["project_code"] == body.project_code), None)
    if body.cost_type != "project":
        body.project_code = body.project_name = None

    # 基础校验
    if body.item_weight <= 0:
        raise HTTPException(400, "预估重量必须大于 0")
    if body.parcel_count < 1 or body.parcel_count > 307:
        raise HTTPException(400, "包裹数量必须是1至307之间的整数")
    # 寄件地址仍按国内标准省市区校验。
    from api.address_validation import validate_division
    division_error = validate_division(
        body.sender_province, body.sender_city, body.sender_district
    )
    if division_error:
        raise HTTPException(400, f"寄件地址无效：{division_error}，请从标准省市区中重新选择")

    # 生成订单号；UUID 保证随机，DB 唯一索引兜底。
    billing = get_config(db, region_code, "sf_intl_monthly_card", "") or None
    packages = [p.model_dump() for p in (body.packages or [])]
    packages_json = json.dumps(packages, ensure_ascii=False) if packages else None

    # 预约上门时间：与国内寄件一致，immediate 不指定时间；appointment 需解析时段。
    pickup_start = pickup_end = None
    if body.pickup_time_mode == "appointment":
        if not body.pickup_start_time:
            raise HTTPException(422, "预约寄件必须填写上门时间。")
        try:
            pickup_start = dt.datetime.fromisoformat(str(body.pickup_start_time).replace("Z", "+00:00"))
            if body.pickup_end_time:
                pickup_end = dt.datetime.fromisoformat(str(body.pickup_end_time).replace("Z", "+00:00"))
            else:
                pickup_end = pickup_start + dt.timedelta(hours=2)
            china = dt.timezone(dt.timedelta(hours=8))
            if pickup_start.tzinfo is not None:
                pickup_start = pickup_start.astimezone(china).replace(tzinfo=None)
            if pickup_end.tzinfo is not None:
                pickup_end = pickup_end.astimezone(china).replace(tzinfo=None)
        except (TypeError, ValueError):
            raise HTTPException(422, "预约时间格式无效。") from None
        if pickup_end <= pickup_start or pickup_start <= models.china_now():
            raise HTTPException(422, "预约时间必须在未来，结束时间必须晚于开始时间。")

    precheck = client.precheck_order({**body.model_dump(), "order_no": order_no})
    if not precheck.get("success"):
        message = precheck["message"]
        if precheck.get("field"):
            raise HTTPException(422, [{"loc": ["body", precheck["field"]], "msg": message}])
        raise HTTPException(422, message)
    precheck_warning = str(precheck.get("warning") or "").strip()

    audit = skipped_budget_review() if skip_budget else _check_budget(body, client, db)
    decision, review_message, budget_passed = audit["decision"], audit["message"], audit["passed"]
    if body.cost_type == "project" and not body.project_name:
        if decision == "unverified":
            raise HTTPException(503, "暂无法核验所选项目，请稍后重试。")
        raise HTTPException(422, "所选项目已无当前期其他成本预算，请刷新后重新选择。")
    order = models.Order(
        order_no=order_no,
        courier_type=COURIER_TYPE,
        region_code=region_code,
        billing_account_code=billing,
        # 收件人字段保留原始输入，境外地址不强制走省市区级联。
        sender_name=body.sender_name, sender_phone=body.sender_phone,
        sender_company=body.sender_company, sender_province=body.sender_province,
        sender_city=body.sender_city, sender_district=body.sender_district,
        sender_address=body.sender_address,
        receiver_name=body.receiver_name, receiver_phone=body.receiver_phone,
        receiver_company=body.receiver_company,
        receiver_province=body.receiver_state or "",
        receiver_city=body.receiver_city or "",
        receiver_district="", receiver_address=body.receiver_address,
        item_name=body.item_name, item_weight=body.item_weight,
        item_volume=body.item_volume, parcel_count=body.parcel_count,
        insurance=body.insurance_value, freight=body.estimated_freight,
        item_remark=body.item_remark, shipping_reason=body.shipping_reason,
        pickup_time_mode=body.pickup_time_mode or "immediate",
        pickup_start_time=pickup_start, pickup_end_time=pickup_end,
        express_type=body.product_type,
        express_type_name=client.PRODUCT_TYPES.get(str(body.product_type), "顺丰标快"),
        cost_type=body.cost_type, dept_code=body.dept_code, dept_name=body.dept_name,
        project_code=body.project_code, project_name=body.project_name,
        status="pending", source="cross_border", source_id=fingerprint, created_by=user_id,
        budget_review=json.dumps(audit, ensure_ascii=False),
        order_response=json.dumps({
            "precheck": {"warning": precheck_warning, "error_code": precheck.get("error_code"),
                         "carrier_checked": bool(precheck.get("carrier_checked"))},
            "budget_review": {"passed": budget_passed, "message": review_message},
        }, ensure_ascii=False),
    )
    policy = assign_approval(order, db)
    auto_approved = budget_passed and not requires_manual_approval(policy) and not precheck_warning and (
        automatic_approval_demo_enabled(client)
        or (not client.is_mock and not audit.get("budget_mock") and precheck.get("carrier_checked"))
    )
    if decision == "rejected":
        order.approval_total_levels = order.approval_current_level = 1
        order.approval_level1_required = False
        order.approval_level1_user_id = order.approval_level2_user_id = None
        reject_level(order, None, "系统预算驳回：" + review_message)
        order.status = "rejected"
    elif auto_approved:
        order.approval_total_levels = order.approval_current_level = 1
        order.approval_level1_required = False
        order.approval_level1_user_id = order.approval_level2_user_id = None
        approve_level(order, None, ("本地模拟自动审批：" if client.is_mock else "系统自动审批：") + review_message)
        order.status = "approved"
    db.add(order)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.query(models.Order).filter_by(order_no=order_no).first()
        if existing is None:
            raise
        return _submission_replay(existing, fingerprint, client.is_mock)

    declaration = models.CrossBorderDeclaration(
        order_id=order.id,
        receiver_country=body.receiver_country,
        country_code=body.country_code,
        receiver_state=body.receiver_state,
        receiver_city_en=body.receiver_city,
        receiver_postcode=body.receiver_postcode,
        receiver_address_en=body.receiver_address,
        receiver_type=body.receiver_type,
        warehouse_code=body.warehouse_code,
        cargo_type=body.cargo_type,
        product_type=body.product_type,
        customs_type=body.customs_type,
        tax_contain_type=body.tax_contain_type,
        declared_value=body.declared_value,
        declared_value_code=body.declared_value_code,
        insurance_value=body.insurance_value,
        settlement_type_code=body.settlement_type_code,
        terminal_carrier_code=body.terminal_carrier_code,
        depart_code=body.depart_code,
        shipping_code=body.shipping_code,
        packages=packages_json,
    )
    db.add(declaration)
    db.commit()
    db.refresh(order)

    if decision == "rejected":
        queue_approval_result_notification(background_tasks, db, order, False, order.approve_remark, "order")
        return {"ok": True, "order_no": order_no, "id": order.id, "is_mock": bool(client.is_mock),
                "status": "rejected", "auto_approved": False, "budget_rejection_reason": review_message}

    if auto_approved:
        from api.routes.approval import _finalize_approved_order

        outcome = _finalize_approved_order(order, order.approve_remark, request, background_tasks, db)
        return {
            "ok": True, "order_no": order_no, "id": order.id, "is_mock": bool(client.is_mock),
            "auto_approved": True, "dispatch_ok": outcome["dispatch_ok"],
        }

    notification = queue_approval_notification(background_tasks, db, order, "order")
    applicant = queue_approval_progress_notification(
        background_tasks, db, order, "submitted", "order"
    )
    return {
        "ok": True, "order_no": order_no, "id": order.id,
        "is_mock": bool(client.is_mock),
        "notification": notification,
        "applicant_notification": applicant,
        "auto_approved": False,
    }


def _serialize(order, declaration=None, tracks=None):
    display = order_status_display(
        order.status, order.track_status or "", bool(order.courier_order_no)
    )
    item = {
        "id": order.id,
        "order_no": order.order_no,
        "courier_order_no": order.courier_order_no,
        "status": order.status,
        "status_category": display["status_category"],
        "status_label": display["status_label"],
        "receiver_name": order.receiver_name,
        "receiver_phone": order.receiver_phone,
        "item_name": order.item_name,
        "item_weight": order.item_weight,
        "freight": order.freight,
        "actual_freight": order.actual_freight,
        "estimated_delivery_time": order.estimated_delivery_time.isoformat() if order.estimated_delivery_time else None,
        "cost_type": order.cost_type,
        "dept_name": order.dept_name,
        "project_name": order.project_name,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "created_by": order.created_by,
        # —— 与国内寄件详情对齐：审批流程 / 下单结果 / 寄收件信息 ——
        "sender_name": order.sender_name,
        "sender_phone": order.sender_phone,
        "sender_company": order.sender_company,
        "sender_province": order.sender_province,
        "sender_city": order.sender_city,
        "sender_district": order.sender_district,
        "sender_address": order.sender_address,
        "receiver_company": order.receiver_company,
        "item_remark": order.item_remark,
        "shipping_reason": order.shipping_reason,
        "insurance": order.insurance,
        "pickup_time_mode": order.pickup_time_mode,
        "pickup_start_time": order.pickup_start_time.isoformat() if order.pickup_start_time else None,
        "pickup_end_time": order.pickup_end_time.isoformat() if order.pickup_end_time else None,
        "approve_time": order.approve_time.isoformat() if order.approve_time else None,
        "approve_remark": order.approve_remark,
        "budget_rejection_reason": _budget_rejection_reason(order),
        "approval_total_levels": order.approval_total_levels or 1,
        "approval_current_level": order.approval_current_level or 1,
        "approval_level1_required": order.approval_level1_required is not False,
        "approval_level1_time": order.approval_level1_time.isoformat() if order.approval_level1_time else None,
        "approval_level1_remark": order.approval_level1_remark,
        "approval_level2_time": order.approval_level2_time.isoformat() if order.approval_level2_time else None,
        "approval_level2_remark": order.approval_level2_remark,
        "order_time": order.order_time.isoformat() if order.order_time else None,
    }
    item["can_check_dispatch"] = _can_check_dispatch(order)
    if order.status == "failed":
        failure = extract_order_failure(order.order_response)
        item["dispatch_error_code"] = failure.get("code") or None
        item["dispatch_error_message"] = failure.get("message") or None
    if declaration:
        item.update({
            "receiver_country": declaration.receiver_country,
            "country_code": declaration.country_code,
            "declared_value": declaration.declared_value,
            "declared_value_code": declaration.declared_value_code,
            "product_type": declaration.product_type,
            "customs_type": declaration.customs_type,
            "sub_waybill_nos": json.loads(declaration.sub_waybill_nos) if declaration.sub_waybill_nos else [],
        })
    if tracks:
        item["tracks"] = [
            {"time": t.track_time.isoformat() if t.track_time else None,
             "status": t.track_status, "detail": t.track_detail}
            for t in tracks
        ]
    return item


@router.get("")
def list_cross_border(
    request: Request,
    status: Optional[str] = None,
    keyword: Optional[str] = None,
    limit: int = 100,
    db: Session = Depends(get_db),
):
    q = db.query(models.Order).filter(models.Order.courier_type == COURIER_TYPE)
    if _request_auth_enabled(request) and not _is_admin(request):
        q = q.filter(models.Order.created_by == _current_user_id(request))
    if status:
        q = q.filter(models.Order.status == status)
    if keyword:
        like = f"%{keyword}%"
        q = q.filter(
            models.Order.order_no.like(like)
            | models.Order.courier_order_no.like(like)
            | models.Order.receiver_name.like(like)
        )
    orders = q.order_by(models.Order.created_at.desc()).limit(min(limit, 200)).all()
    ids = [o.id for o in orders]
    declarations = {}
    if ids:
        for d in db.query(models.CrossBorderDeclaration).filter(
            models.CrossBorderDeclaration.order_id.in_(ids)
        ).all():
            declarations[d.order_id] = d
    return {
        "ok": True,
        "items": [_serialize(o, declarations.get(o.id)) for o in orders],
    }


@router.get("/status-snapshot")
def cross_border_status_snapshot(
    request: Request, order_ids: str = "", db: Session = Depends(get_db)
):
    """批量返回跨境单当前状态，供列表页定时同步（只读本地库，不调用顺丰）。"""
    ids = []
    for part in str(order_ids or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    if not ids:
        return {"ok": True, "items": []}
    q = db.query(models.Order).filter(
        models.Order.courier_type == COURIER_TYPE, models.Order.id.in_(ids[:200])
    )
    if _request_auth_enabled(request) and not _is_admin(request):
        q = q.filter(models.Order.created_by == _current_user_id(request))
    items = []
    for o in q.all():
        display = order_status_display(o.status, o.track_status or "", bool(o.courier_order_no))
        items.append({
            "id": o.id, "status": o.status,
            "status_category": display["status_category"],
            "status_label": display["status_label"],
            "courier_order_no": o.courier_order_no,
        })
    return {"ok": True, "items": items}


@router.get("/export")
def export_cross_border(request: Request, db: Session = Depends(get_db)):
    """跨境单导出为 CSV（UTF-8 BOM，Excel 可直接打开）。"""
    import csv
    import io
    q = db.query(models.Order).filter(models.Order.courier_type == COURIER_TYPE)
    if _request_auth_enabled(request) and not _is_admin(request):
        q = q.filter(models.Order.created_by == _current_user_id(request))
    orders = q.order_by(models.Order.created_at.desc()).all()
    ids = [o.id for o in orders]
    declarations = {}
    if ids:
        for d in db.query(models.CrossBorderDeclaration).filter(
            models.CrossBorderDeclaration.order_id.in_(ids)
        ).all():
            declarations[d.order_id] = d
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "订单号", "运单号", "状态", "收件人", "寄往地区", "地区代码", "申报价值",
        "币种", "产品类型", "预估运费(元)", "物品名称", "重量(kg)", "费用归属",
        "部门", "项目", "提交人ID", "下单时间", "备注",
    ])
    for o in orders:
        d = declarations.get(o.id)
        writer.writerow([
            o.order_no, o.courier_order_no or "", o.status,
            o.receiver_name, d.receiver_country if d else "", d.country_code if d else "",
            d.declared_value if d else "", d.declared_value_code if d else "",
            d.product_type if d else "", o.freight if o.freight is not None else "",
            o.item_name, o.item_weight, o.cost_type or "",
            o.dept_name or "", o.project_name or "", o.created_by or "",
            o.created_at.strftime("%Y-%m-%d %H:%M:%S") if o.created_at else "",
            o.item_remark or "",
        ])
    content = "\ufeff" + buffer.getvalue()
    filename = f"跨境单-{dt.datetime.now():%Y%m%d}.csv"
    return StreamingResponse(
        io.BytesIO(content.encode("utf-8")),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@router.get("/{order_id}")
def get_cross_border(order_id: int, request: Request, db: Session = Depends(get_db)):
    order = db.query(models.Order).filter(
        models.Order.id == order_id, models.Order.courier_type == COURIER_TYPE
    ).first()
    if not order:
        raise HTTPException(404, "跨境单不存在")
    if _request_auth_enabled(request) and not _is_admin(request):
        if _current_user_id(request) != order.created_by:
            allowed = {
                order.approver_id, order.approval_level1_user_id,
                order.approval_level2_user_id,
            }
            if _current_user_id(request) not in allowed:
                raise HTTPException(403, "无权查看该跨境单")
    declaration = db.query(models.CrossBorderDeclaration).filter(
        models.CrossBorderDeclaration.order_id == order.id
    ).first()
    tracks = db.query(models.CourierTrack).filter(
        models.CourierTrack.order_id == order.id
    ).order_by(models.CourierTrack.track_time.desc()).limit(50).all()
    item = _serialize(order, declaration, tracks)
    # 关联用户姓名（与国内寄件详情一致，用于审批流程时间线）
    user_ids = {uid for uid in (
        order.created_by, order.approver_id,
        order.approval_level1_user_id, order.approval_level2_user_id,
    ) if uid}
    if user_ids:
        users = {u.id: u.name for u in db.query(models.User).filter(models.User.id.in_(user_ids)).all()}
        item["created_by_name"] = users.get(order.created_by)
        item["created_by_department"] = getattr(order, "created_by_department", None)
        item["approver_name"] = users.get(order.approver_id)
        item["approval_level1_user_name"] = users.get(order.approval_level1_user_id)
        item["approval_level2_user_name"] = users.get(order.approval_level2_user_id)
    if declaration:
        item["declaration"] = {
            "receiver_country": declaration.receiver_country,
            "country_code": declaration.country_code,
            "receiver_state": declaration.receiver_state,
            "receiver_city_en": declaration.receiver_city_en,
            "receiver_postcode": declaration.receiver_postcode,
            "receiver_address_en": declaration.receiver_address_en,
            "receiver_type": declaration.receiver_type,
            "warehouse_code": declaration.warehouse_code,
            "cargo_type": declaration.cargo_type,
            "product_type": declaration.product_type,
            "customs_type": declaration.customs_type,
            "tax_contain_type": declaration.tax_contain_type,
            "declared_value": declaration.declared_value,
            "declared_value_code": declaration.declared_value_code,
            "insurance_value": declaration.insurance_value,
            "settlement_type_code": declaration.settlement_type_code,
            "terminal_carrier_code": declaration.terminal_carrier_code,
            "depart_code": declaration.depart_code,
            "shipping_code": declaration.shipping_code,
            "packages": json.loads(declaration.packages) if declaration.packages else [],
        }
    return {"ok": True, "item": item}


def _assert_owner_or_admin(order, request: Request) -> None:
    """只有提交人或管理员可以操作跨境单（免登录模式放行）。"""
    if not _request_auth_enabled(request) or _is_admin(request):
        return
    if _current_user_id(request) != getattr(order, "created_by", None):
        raise HTTPException(403, "无权操作该跨境单")


def _get_own_order(order_id: int, request: Request, db: Session):
    order = db.query(models.Order).filter(
        models.Order.id == order_id, models.Order.courier_type == COURIER_TYPE
    ).first()
    if not order:
        raise HTTPException(404, "跨境单不存在")
    _assert_owner_or_admin(order, request)
    return order


def _can_check_dispatch(order):
    if order.courier_order_no:
        return False
    if order.status in {"dispatch_uncertain", "ordered"}:
        return True
    if order.status == "dispatching":
        return bool(order.updated_at and order.updated_at <= models.china_now() - dt.timedelta(minutes=5))
    if order.status == "failed":
        code = extract_order_failure(order.order_response)["code"]
        return code in {"", "NETWORK", "INVALID_JSON", "EMPTY_DATA", "A1007", "LOCAL_EXCEPTION"}
    return False


@router.post("/{order_id}/check-dispatch")
def check_cross_border_dispatch(order_id: int, request: Request, db: Session = Depends(get_db)):
    from courier import get_courier_for_order

    require_local_cross_border_admin(request)
    order = _get_own_order(order_id, request, db)
    if not _can_check_dispatch(order):
        raise HTTPException(409, "当前订单无需核对，或正在等待顺丰返回")
    result = get_courier_for_order(order, db).query_order_result(order.order_no)
    if not result["success"] or not result.get("courier_order_no"):
        raise HTTPException(409, "顺丰尚未返回可确认的运单，请联系顺丰核对原订单号")
    order.status = "ordered"
    order.courier_order_no = result["courier_order_no"]
    order.courier_order_nos = json.dumps(result["waybill_numbers"], ensure_ascii=False)
    order.order_time = order.order_time or models.china_now()
    declaration = db.query(models.CrossBorderDeclaration).filter_by(order_id=order.id).first()
    if declaration:
        children = [number for number in result["waybill_numbers"] if number != order.courier_order_no]
        declaration.sub_waybill_nos = json.dumps(children, ensure_ascii=False)
    db.commit()
    return {"ok": True, "message": "已通过顺丰核对并补登运单号"}


@router.post("/{order_id}/cancel")
def cancel_cross_border(order_id: int, request: Request, db: Session = Depends(get_db)):
    """取消跨境单：未下单直接取消；已下单未揽收调用顺丰取消；已揽收需线下拦截。"""
    from courier import get_courier_for_order
    from utils.order_status import classify_order_status

    require_local_cross_border_admin(request)
    order = _get_own_order(order_id, request, db)
    if order.status == "dispatching" or _can_check_dispatch(order):
        raise HTTPException(409, "请先核对原单在顺丰的结果，再处理取消")
    if order.status == "cancelled":
        return {"ok": True, "message": "跨境单已经取消"}
    if order.status in {"delivered", "rejected"}:
        raise HTTPException(400, f"当前状态 {order.status} 不可取消")

    category = classify_order_status(
        order.status, order.track_status or "", bool(order.courier_order_no)
    )
    if category in {"picked", "transit", "delivering", "delivered"}:
        raise HTTPException(
            400, "包裹已揽收或进入运输环节，不能取消；请联系顺丰申请拦截或退回。"
        )

    if order.status == "pending":
        order.status = "cancelled"
        db.commit()
        return {"ok": True, "message": "寄件申请已取消"}

    if not order.courier_order_no and order.status != "failed":
        raise HTTPException(400, "快递公司已受理但尚无运单号，请先刷新轨迹后再操作")

    result = get_courier_for_order(order, db).cancel_order(
        order.courier_order_no or "", order.order_no
    )
    order.order_response = str(result.get("raw_response") or result)
    if not result.get("success"):
        db.commit()
        raise HTTPException(400, result.get("message") or "顺丰取消失败")
    order.status = "cancelled"
    db.commit()
    return {"ok": True, "message": result.get("message") or "顺丰订单已取消"}


@router.post("/{order_id}/refresh-track")
def refresh_cross_border_track(order_id: int, request: Request, db: Session = Depends(get_db)):
    """主动查询顺丰最新轨迹并入库（运费以人工对账为准，不自动刷新）。"""
    from api.routes.orders import _refresh_order_tracking, _serialize_unique_tracks

    order = _get_own_order(order_id, request, db)
    if not order.courier_order_no:
        raise HTTPException(400, "该跨境单尚无运单号，暂不能查询轨迹")
    try:
        result = _refresh_order_tracking(db, order, include_freight=False)
        db.commit()
        return {
            "ok": True,
            "tracks": _serialize_unique_tracks(result["tracks"], order.courier_type),
            "order_status": order.status,
            "new_track_count": len(result["inserted_tracks"]),
        }
    except Exception as exc:
        raise HTTPException(400, f"轨迹查询失败：{exc}")


@router.post("/{order_id}/query-actual-freight")
def query_cross_border_actual_freight(
    order_id: int, request: Request, db: Session = Depends(get_db)
):
    """查询顺丰清单运费（EXP_RECE_QUERY_SFWAYBILL）供财务对账。

    按既定规则不自动覆盖预估运费：结果只写入 actual_freight / actual_fee_detail，
    freight（预估运费）保持员工填报值，由财务线下核对。
    """
    from courier import get_courier_for_order

    order = _get_own_order(order_id, request, db)
    if not order.courier_order_no:
        raise HTTPException(400, "该跨境单尚无运单号，暂不能查询清单运费")
    result = get_courier_for_order(order, db).query_actual_freight(order.courier_order_no)
    if not result.get("success"):
        raise HTTPException(400, result.get("message") or "顺丰清单运费查询失败")
    if result.get("freight") is not None:
        order.actual_freight = result["freight"]
        fee_detail = result.get("fee_items") or result.get("fee_detail") or {}
        order.actual_fee_detail = json.dumps(fee_detail, ensure_ascii=False, default=str)
        db.commit()
    return {
        "ok": True,
        "actual_freight": order.actual_freight,
        "estimated_freight": order.freight,
        "fee_items": result.get("fee_items") or [],
        "message": result.get("message") or "顺丰清单运费查询成功",
    }


@router.post("/{order_id}/retry")
def retry_cross_border(order_id: int, request: Request, db: Session = Depends(get_db)):
    """对下单失败的跨境单重新调用顺丰下单。"""
    from api.budget_permission import may_skip_budget, was_budget_skipped
    from api.order_dispatch import dispatch_order

    require_local_cross_border_admin(request)
    order = _get_own_order(order_id, request, db)
    if _can_check_dispatch(order):
        raise HTTPException(409, "原单结果未确认，请先通过顺丰核对，避免重复下单")
    if order.status != "failed":
        raise HTTPException(400, "只有下单失败的跨境单可以重试")
    if was_budget_skipped(order) and not may_skip_budget(db, order.created_by):
        check = recheck_pending_budget(order, db)
        if not check["passed"]:
            db.rollback()
            raise HTTPException(409, "申请人的预算豁免已撤销：" + check["message"])
    result = dispatch_order(order, db)
    if not result.get("ok"):
        raise HTTPException(400, result.get("message") or "重试下单失败")
    return result
