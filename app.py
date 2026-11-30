from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from budget import review_budget
from courier.sf_international import SFInternationalCourier
from schemas import CrossBorderCreate, CrossBorderQuoteQuery
from utils.contact import validate_cross_border_phone

app = FastAPI(title="Cross-border shipping demo")
carrier = SFInternationalCourier()
carrier.force_mock = True

DEMO_BALANCES = {"demo-normal": 1000, "demo-insufficient": 1}


@app.exception_handler(RequestValidationError)
async def validation_error(request, error):
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": item["loc"], "msg": item["msg"]} for item in error.errors()
    ]})


def demo_budget(query):
    balance = DEMO_BALANCES.get(query.cost_code)
    return {"demo": True, "budget": None if balance is None else {
        "orgId": query.cost_code, "orgName": "Demo organization",
        "subjectName": "Shipping", "startDate": "2026-01-01",
        "endDate": "2026-12-31", "remainQuota": balance,
    }}


@app.get("/api/cross-border/options")
def options():
    return {"mock": True, "countries": carrier.COUNTRIES,
            "products": carrier.PRODUCT_TYPES, "budget_codes": [*DEMO_BALANCES, "demo-missing"]}


@app.post("/api/cross-border/quotes")
def quote(body: CrossBorderQuoteQuery):
    return carrier.query_delivery_quotes(body.model_dump())


@app.post("/api/cross-border")
def submit(body: CrossBorderCreate):
    if body.country_code not in carrier.COUNTRIES:
        raise HTTPException(422, "请选择受支持的目的地")
    for field, region in (("sender_phone", "CN"), ("receiver_phone", body.country_code)):
        try:
            setattr(body, field, validate_cross_border_phone(getattr(body, field), region))
        except ValueError as error:
            raise HTTPException(422, [{"loc": ["body", field], "msg": str(error)}]) from None
    order_no = f"DEMO-{uuid4().hex}"
    precheck = carrier.precheck_order({**body.model_dump(), "order_no": order_no})
    if not precheck["success"]:
        raise HTTPException(422, precheck["message"])
    decision, reason = review_budget(body, carrier, demo_budget, {})
    if decision != "passed":
        return {"status": decision, "reason": reason, "mock": True}
    result = carrier.create_order({**body.model_dump(), "order_no": order_no})
    if not result["success"]:
        raise HTTPException(422, result["message"])
    return {"status": "submitted", "waybill": result.get("courier_order_no"), "mock": True}
