from decimal import Decimal, ROUND_HALF_UP

from schemas import CrossBorderBudgetQuery

XFT_ORG_PREFIX = "XFT:"


def review_budget(body, client, lookup, audit):
    code = body.project_code if body.cost_type == "project" else body.dept_code
    if not body.cost_type or not code:
        return "unverified", "缺少可核验的费用归属编码"
    result = lookup(CrossBorderBudgetQuery(cost_type=body.cost_type, cost_code=code))
    if result["demo"] and not client.is_mock:
        return "unverified", "模拟预算仅用于本地演示"
    budget = result["budget"]
    if not budget:
        return "rejected", "所选费用归属没有当前期预算"
    audit.update({"org_id": budget["orgId"], "subject": budget["subjectName"],
                  "period_start": budget["startDate"], "period_end": budget["endDate"],
                  "balance": budget["remainQuota"], "budget_mock": result["demo"]})
    if body.cost_type == "department" and code.startswith(XFT_ORG_PREFIX):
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
