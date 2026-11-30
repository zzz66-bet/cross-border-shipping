"""顺丰港澳台（跨境小件）适配器。

业务：文件、办公用品等小件从大陆寄往中国香港 / 中国澳门 / 中国台湾。
接口：复用顺丰速运开放平台 EXP_RECE_CREATE_ORDER（大陆↔港澳台互寄），
      网关签名 Base64(MD5(msgData + timestamp + checkWord))，下单逻辑委托 SFCourier。
能力对齐：与国内顺丰寄件版块一致，接入以下丰桥服务码：
      EXP_RECE_QUERY_DELIVERTM   时效价格查询（填地址后自动试算，辅助填入预估运费）
      EXP_RECE_PRE_ORDER         预下单校验（提交审批前发送，不创建订单）
      EXP_RECE_CREATE_ORDER      正式下单（审批通过后发送）
      EXP_RECE_SEARCH_ORDER_RESP 订单结果查询（下单返回不确定时补偿）
      EXP_RECE_GET_SUB_MAILNO    子单号申请（多包裹时补号）
      EXP_RECE_SEARCH_ROUTES     路由轨迹查询
      EXP_RECE_QUERY_SFWAYBILL   清单运费查询（财务对账用，不自动覆盖预估运费）
      EXP_RECE_UPDATE_ORDER      取消订单
说明：FBA 大件跨境（FOP_RECE_IFOS_PLACE_ORDER）属跨境大件产品线，需单独授权，
      本适配器不再使用；真正的海外小件需顺丰国际 IUOP（另一套平台凭证）。
真实下单需 sf_intl_live_order_enabled=true 且凭证齐全，否则一律 mock。
"""
from datetime import datetime, timedelta

from .base import CourierClient
from .sf import SFCourier
from config.settings import settings


class SFInternationalCourier(CourierClient):
    name = "顺丰港澳台"

    SVC_CREATE_ORDER = "EXP_RECE_CREATE_ORDER"
    SVC_PRE_ORDER = "EXP_RECE_PRE_ORDER"
    SVC_QUERY_TIMETM = "EXP_RECE_QUERY_DELIVERTM"
    SVC_SEARCH_ORDER = "EXP_RECE_SEARCH_ORDER_RESP"
    SVC_GET_SUB_MAILNO = "EXP_RECE_GET_SUB_MAILNO"
    SVC_QUERY_WAYBILL = "EXP_RECE_QUERY_SFWAYBILL"
    SVC_SEARCH_ROUTES = "EXP_RECE_SEARCH_ROUTES"
    SVC_UPDATE_ORDER = "EXP_RECE_UPDATE_ORDER"

    # 仅支持港澳台（大陆为寄件地，不作为收件目的地）
    COUNTRIES = {
        "HK": "中国香港", "MO": "中国澳门", "TW": "中国台湾",
    }
    # 顺丰速运产品类别（expressTypeId）
    PRODUCT_TYPES = {
        "1": "顺丰特快", "2": "顺丰标快", "6": "顺丰即日",
    }
    # 兼容早期 FBA 枚举：旧单回填时映射为标快，不参与新单展示
    LEGACY_PRODUCT_MAP = {
        "A100": "2", "A101": "2", "S100": "2", "S101": "2", "S103": "2",
        "L100": "2", "L101": "2", "T100": "2", "T101": "2", "T102": "2",
        "T103": "2", "S108": "2", "S109": "2",
    }
    CARGO_TYPES = {"1": "普货", "2": "带电货物"}
    CUSTOMS_TYPES = {"agent_declear": "无需报关", "customer_declear": "出口报关"}
    TAX_TYPES = {"1": "关税预付", "2": "关税不预付"}
    CURRENCIES = {"CNY": "人民币", "USD": "美元", "HKD": "港币", "EUR": "欧元"}
    RECEIVER_TYPES = {"2": "普通地址"}
    TERMINAL_CARRIERS = {"": "顺丰派送"}
    DEPART_CODES = {}
    SHIPPING_CODES = {}

    def __init__(self, partner_id=None, check_word=None, monthly_card=None, api_url=None):
        self.api_url = (api_url if api_url is not None else settings.sf_intl_api_url).strip()
        self.partner_id = (
            partner_id if partner_id is not None else settings.sf_intl_customer_code
        ).strip()
        self.check_word = (
            check_word if check_word is not None else settings.sf_intl_check_word
        ).strip()
        self.monthly_card = (
            monthly_card if monthly_card is not None else settings.sf_intl_monthly_card
        ).strip()
        self.timeout = settings.sf_intl_api_timeout
        self.force_mock = False
        # 下单/报价/查询报文构造与网关调用委托现有顺丰速运客户端，
        # 保持与国内单一致的签名、网关解析与超时补偿逻辑。
        self._sf = SFCourier(
            partner_id=self.partner_id,
            check_word=self.check_word,
            monthly_card=self.monthly_card,
        )
        self._sf.api_url = self.api_url
        self._sf.timeout = self.timeout

    @property
    def is_mock(self) -> bool:
        return (self.force_mock or (settings.preview_safe_mode and not settings.sf_intl_live_in_local_preview)
                or settings.sf_intl_mock_mode
                or not settings.sf_intl_live_order_enabled)

    def _configuration_error(self) -> str:
        missing = []
        if not self.api_url:
            missing.append("SF_INTL_API_URL")
        if not self.partner_id:
            missing.append("SF_INTL_CUSTOMER_CODE")
        if not self.check_word:
            missing.append("SF_INTL_CHECK_WORD")
        if not self.monthly_card:
            missing.append("SF_INTL_MONTHLY_CARD")
        return "顺丰港澳台配置缺失：" + "、".join(missing) if missing else ""

    def _required(self, d: dict, *names: str) -> str:
        missing = [n for n in names if not str(d.get(n) or "").strip()]
        return "寄件信息缺失：" + "、".join(missing) if missing else ""

    def normalize_product_type(self, value) -> str:
        code = str(value or "").strip()
        if code in self.PRODUCT_TYPES:
            return code
        return self.LEGACY_PRODUCT_MAP.get(code, "2")

    def _local_validate(self, d: dict) -> dict:
        """不调用承运商接口的本地校验，mock 与真实模式共用。"""
        error = self._required(
            d, "order_no", "sender_name", "sender_phone", "sender_province",
            "sender_city", "sender_district", "sender_address",
            "receiver_name", "receiver_phone", "receiver_address",
            "item_name", "item_weight",
        )
        if error:
            return {"success": False, "message": error, "error_code": "VALIDATION"}
        code = str(d.get("country_code") or "").upper()
        if code not in self.COUNTRIES:
            return {"success": False, "message": "目前仅支持寄往中国香港 / 中国澳门 / 中国台湾", "error_code": "COUNTRY"}
        try:
            if float(d.get("item_weight") or 0) <= 0:
                return {"success": False, "message": "重量必须大于 0", "error_code": "VALIDATION"}
        except (TypeError, ValueError):
            return {"success": False, "message": "重量格式不正确", "error_code": "VALIDATION"}
        try:
            value = float(d.get("declared_value") or 0)
            if value < 0:
                return {"success": False, "message": "申报价值不能为负", "error_code": "VALIDATION"}
        except (TypeError, ValueError):
            return {"success": False, "message": "申报价值格式不正确", "error_code": "VALIDATION"}
        return {"success": True, "message": "本地校验通过"}

    def precheck_order(self, d: dict, *args, **kwargs) -> dict:
        """提交审批前校验。

        - mock：只做本地校验，不占用真实接口次数。
        - 真实模式：先本地校验，再调用顺丰 EXP_RECE_PRE_ORDER（不创建订单）。
          明确属于填写错误时直接退回；网关或权限异常保留为 warning。
        """
        local = self._local_validate(d)
        if not local.get("success"):
            return local
        if self.is_mock:
            return {"success": True, "message": "预校验通过", "error_code": "OK", "mock": True}
        cfg_error = self._configuration_error()
        if cfg_error:
            return {"success": True, "message": cfg_error, "error_code": "CONFIGURATION",
                    "warning": cfg_error, "carrier_checked": False}
        mapped = self._build_order_for_sf(d)
        mapped["order_no"] = str(d.get("order_no") or "").strip()
        try:
            payload = self._sf._build_pre_order_payload(mapped)
        except (TypeError, ValueError) as exc:
            return {"success": False, "message": str(exc), "error_code": "VALIDATION",
                    "carrier_checked": False}
        response = self._sf._request(self.SVC_PRE_ORDER, payload)
        ok, message, data, code = self._sf._business_result(response)
        if ok:
            return {"success": True, "message": "顺丰预下单校验通过", "error_code": code,
                    "carrier_checked": True, "service_window": data, "raw_response": response}
        field_errors = {
            "8092": ("receiver_phone", "顺丰未通过收件人电话校验，请核对号码和区号"),
            "8194": ("declared_value", "请核对跨境申报价值和币别"),
            "8117": ("parcel_count", "包裹数不能超过 307 件"),
            "8096": ("pickup_start_time", "预约时间超出顺丰服务时段，请改选时间"),
        }
        if code in field_errors:
            field, reason = field_errors[code]
            return {"success": False, "field": field, "message": reason, "error_code": code}
        if code == "8196":
            return {"success": False, "message": "顺丰未通过联系电话校验，请核对寄件和收件电话", "error_code": code}
        warning = f"顺丰预下单提示：{message}"
        return {"success": True, "message": "本地校验通过", "error_code": code,
                "warning": warning, "carrier_checked": True, "raw_response": response}

    def _build_order_for_sf(self, d: dict) -> dict:
        """把跨境单字段映射为顺丰速运下单所需结构（港澳台按特殊区域处理）。"""
        code = str(d.get("country_code") or "HK").upper()
        country_label = self.COUNTRIES.get(code, code)
        state = str(d.get("receiver_state") or "").strip() or country_label
        city = str(d.get("receiver_city") or "").strip() or state
        district = city
        return {
            "order_no": str(d.get("order_no") or "").strip(),
            "sender_name": d.get("sender_name"), "sender_phone": d.get("sender_phone"),
            "sender_company": d.get("sender_company"),
            "sender_province": d.get("sender_province"), "sender_city": d.get("sender_city"),
            "sender_district": d.get("sender_district"), "sender_address": d.get("sender_address"),
            "receiver_name": d.get("receiver_name"), "receiver_phone": d.get("receiver_phone"),
            "receiver_company": d.get("receiver_company"),
            "receiver_province": state, "receiver_city": city, "receiver_district": district,
            "receiver_country_code": code,
            "receiver_postcode": d.get("receiver_postcode"),
            "declared_value": d.get("declared_value"),
            "declared_value_code": d.get("declared_value_code"),
            "receiver_address": str(d.get("receiver_address") or d.get("receiver_address_en") or "").strip(),
            "item_name": d.get("item_name"), "item_weight": d.get("item_weight"),
            "item_volume": d.get("item_volume"), "parcel_count": d.get("parcel_count") or 1,
            "item_remark": d.get("item_remark"),
            "express_type_id": int(self.normalize_product_type(d.get("product_type") or d.get("express_type"))),
            "monthly_card": str(d.get("billing_account_code") or d.get("monthly_card") or self.monthly_card or "").strip(),
            "insurance_amount": d.get("insurance_value") or d.get("insurance_amount") or 0,
            "pickup_time_mode": d.get("pickup_time_mode"),
            "pickup_start_time": d.get("pickup_start_time"), "pickup_end_time": d.get("pickup_end_time"),
        }

    # ---------- 时效价格查询（EXP_RECE_QUERY_DELIVERTM）----------
    def _mock_quotes(self, d: dict) -> dict:
        try:
            now = datetime.fromisoformat(
                str(d.get("pickup_start_time") or "").replace("Z", "+00:00")
            ).replace(tzinfo=None)
        except (TypeError, ValueError):
            now = datetime.now()
        items = [
            {"business_type": "2", "business_type_desc": "顺丰标快（港澳台）",
             "estimated_fee": 68.0, "estimated_delivery": (now + timedelta(days=3)).strftime("%Y-%m-%d 18:00:00"),
             "currency": "CNY"},
            {"business_type": "1", "business_type_desc": "顺丰特快（港澳台）",
             "estimated_fee": 92.0, "estimated_delivery": (now + timedelta(days=2)).strftime("%Y-%m-%d 18:00:00"),
             "currency": "CNY"},
            {"business_type": "6", "business_type_desc": "顺丰即日（港澳台）",
             "estimated_fee": 138.0, "estimated_delivery": now.replace(hour=23, minute=59, second=0).strftime("%Y-%m-%d %H:%M:%S"),
             "currency": "CNY"},
        ]
        return {"success": True, "message": "Mock 报价成功", "items": items,
                "request": {}, "raw_response": {"mock": True}, "mock": True}

    def query_delivery_quotes(self, order_data: dict) -> dict:
        """按当前收寄地址 + 重量查询顺丰港澳台可用产品的费用与时效。

        结果与国内寄件版块的 /api/courier/quotes 对齐：查到即填入“预估运费”，
        查不到时前端保留手工填写，不阻塞提交。
        """
        if self.is_mock:
            return self._mock_quotes(order_data)
        cfg_error = self._configuration_error()
        if cfg_error:
            return {"success": False, "message": cfg_error, "error_code": "CONFIGURATION",
                    "items": [], "request": {}}
        mapped = self._build_order_for_sf(order_data)
        mapped["weight"] = order_data.get("weight") or order_data.get("item_weight")
        mapped["volume"] = order_data.get("volume") or order_data.get("item_volume")
        try:
            payload = self._sf._build_delivery_quote_payload(mapped)
        except (TypeError, ValueError) as exc:
            return {"success": False, "message": str(exc), "error_code": "VALIDATION",
                    "items": [], "request": {}}
        response = self._sf._request(self.SVC_QUERY_TIMETM, payload)
        ok, message, data, code = self._sf._business_result(response)
        if not ok:
            return {"success": False, "message": message, "error_code": code,
                    "items": [], "request": payload, "raw_response": response}
        rows = data.get("deliverTmDto") or []
        if isinstance(rows, dict):
            rows = [rows]
        items = []
        for row in rows:
            fee = row.get("fee")
            try:
                fee = float(fee) if fee is not None and str(fee).strip() else None
                if fee is not None and fee <= 0:
                    fee = None
            except (TypeError, ValueError):
                fee = None
            items.append({
                "business_type": str(row.get("businessType") or ""),
                "business_type_desc": str(row.get("businessTypeDesc") or ""),
                "estimated_fee": fee,
                "estimated_delivery": self._sf._display_delivery_time(row.get("deliverTime")),
                "currency": row.get("currency") or "CNY",
            })
        return {"success": True, "message": "顺丰时效价格查询成功", "items": items,
                "request": payload, "raw_response": response}

    def create_order(self, order_data: dict) -> dict:
        config_error = self._configuration_error()
        if config_error and not self.is_mock:
            return {"success": False, "message": config_error, "error_code": "CONFIGURATION"}

        if self.is_mock:
            waybill = "SF" + str(int(datetime.now().timestamp() * 1000))[-11:]
            count = max(1, int(order_data.get("parcel_count") or 1))
            sub_waybills = [f"{waybill}-{i + 1}" for i in range(count - 1)]
            return {
                "success": True, "mock": True,
                "message": "模拟下单成功（未调用顺丰真实接口）",
                "courier_order_no": waybill,
                "courier_order_nos": [waybill, *sub_waybills],
                "sub_waybill_nos": sub_waybills,
                "freight": None,
                "product_name": f"{self.PRODUCT_TYPES.get(self.normalize_product_type(order_data.get('product_type')), '顺丰标快')}（Mock）",
                "dest_code": "MOCK",
                "raw_response": {"mock": True},
            }

        mapped = self._build_order_for_sf(order_data)
        try:
            payload = self._sf._build_create_order_payload(mapped)
        except (TypeError, ValueError) as exc:
            return {"success": False, "message": str(exc), "error_code": "VALIDATION"}
        response = self._sf._request(self.SVC_CREATE_ORDER, payload)
        ok, message, data, code = self._sf._business_result(response)

        # 网络超时补偿：下单请求可能已到达顺丰，先按 orderId 查询，避免重复下单。
        recovery = None
        uncertain = not ok and code in {"NETWORK", "INVALID_JSON", "EMPTY_DATA", "A1007"}
        if uncertain:
            recovery = self.query_order_result(str(order_data.get("order_no") or ""))
            if recovery.get("success") and recovery.get("courier_order_no"):
                ok, message, data, code = True, recovery.get("message", "成功"), recovery.get("data") or {}, "S0000"
        if not ok:
            return {"success": False, "message": message, "error_code": code,
                    "dispatch_uncertain": uncertain,
                    "raw_response": response}

        waybill, numbers = self._sf._extract_waybill_numbers(data)
        if not waybill and recovery is None:
            recovery = self.query_order_result(str(order_data.get("order_no") or ""))
            if recovery.get("success"):
                recovered_no, recovered_numbers = self._sf._extract_waybill_numbers(recovery.get("data") or {})
                waybill = recovered_no or waybill
                numbers = recovered_numbers or numbers
        filter_result = data.get("filterResult")
        try:
            filter_result = int(filter_result)
        except (TypeError, ValueError):
            filter_result = None
        if filter_result == 3:
            return {"success": False, "message": f"顺丰筛单结果：不可收派 {data.get('remark') or ''}".strip(),
                    "filter_result": filter_result, "raw_response": response}
        if filter_result == 4 or not waybill:
            return {"success": False, "dispatch_uncertain": True, "error_code": "WAYBILL_UNCONFIRMED",
                    "message": "顺丰结果尚未确认，请查询原单", "raw_response": response}

        # 多包裹补号：顺丰下单返回的运单号数量不足时按子单接口申请。
        requested_count = max(1, int(order_data.get("parcel_count") or 1))
        sub_warning = ""
        if waybill and requested_count > len(numbers):
            sub_result = self.get_sub_waybills(
                str(order_data.get("order_no") or ""), requested_count - len(numbers)
            )
            if sub_result.get("success"):
                for number in sub_result.get("waybill_numbers") or []:
                    if number and number not in numbers:
                        numbers.append(number)
            else:
                sub_warning = sub_result.get("message") or "子单号申请失败"

        sub_waybills = [n for n in numbers if n != waybill]
        route_labels = data.get("routeLabelInfo") or []
        label_data = route_labels[0].get("routeLabelData", {}) if route_labels else {}
        message = f"顺丰已受理，运单号 {waybill}" if waybill else "顺丰已受理"
        if sub_warning:
            message += f"；{sub_warning}"
        return {
            "success": True, "message": message,
            "warning": sub_warning or None,
            "courier_order_no": waybill or None,
            "courier_order_nos": numbers,
            "sub_waybill_nos": sub_waybills,
            "freight": None,  # 港澳台运费以顺丰月结账单为准，人工对账
            "product_name": label_data.get("proCode") or self.PRODUCT_TYPES.get(
                self.normalize_product_type(order_data.get("product_type")), "顺丰港澳台"),
            "dest_code": data.get("destCode") or data.get("destcode") or label_data.get("destRouteLabel", ""),
            "filter_result": filter_result,
            "estimated_delivery": data.get("sendStartTm") or "",
            "raw_response": response,
        }

    def query_order_result(self, order_id: str) -> dict:
        """EXP_RECE_SEARCH_ORDER_RESP：下单返回不确定时按 orderId 查询实际结果。"""
        if self.is_mock or not str(order_id or "").strip():
            return {"success": False, "message": "Mock 模式或缺少订单号，跳过订单结果查询"}
        response = self._sf._request(self.SVC_SEARCH_ORDER, {
            "searchType": "1", "orderId": order_id, "language": "zh-CN",
        })
        ok, message, data, code = self._sf._business_result(response)
        waybill_no, waybill_numbers = self._sf._extract_waybill_numbers(data)
        return {"success": ok, "message": message, "error_code": code,
                "courier_order_no": waybill_no, "waybill_numbers": waybill_numbers,
                "data": data, "raw_response": response}

    def get_sub_waybills(self, order_id: str, child_count: int) -> dict:
        if child_count <= 0:
            return {"success": True, "waybill_numbers": []}
        if self.is_mock:
            return {"success": True, "waybill_numbers": [], "mock": True}
        response = self._sf._request(self.SVC_GET_SUB_MAILNO, {
            "orderId": order_id, "parcelQty": int(child_count),
        })
        ok, message, data, code = self._sf._business_result(response)
        _, numbers = self._sf._extract_waybill_numbers(data)
        return {"success": ok, "message": message, "error_code": code,
                "waybill_numbers": numbers, "raw_response": response}

    def query_track(self, courier_order_no: str) -> list:
        if self.is_mock or not str(courier_order_no or "").strip():
            now = datetime.now()
            return [{"time": (now - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S"),
                     "status": "已下单", "detail": f"运单号 {courier_order_no}，等待揽收"}]
        payload = {"trackingType": "1", "trackingNumber": [courier_order_no], "methodType": "1"}
        response = self._sf._request(self.SVC_SEARCH_ROUTES, payload)
        ok, _message, data, _code = self._sf._business_result(response)
        if not ok:
            return []
        groups = data.get("routeResps") or data.get("routes") or []
        result = []
        for group in groups if isinstance(groups, list) else []:
            for node in (group.get("routes") or group.get("route") or []):
                if not isinstance(node, dict):
                    continue
                result.append({
                    "time": (node.get("acceptTime") or "").replace(" ", "T"),
                    "status": (node.get("secondaryStatusName") or node.get("firstStatusName")
                               or node.get("opCodeText") or node.get("opName") or ""),
                    "detail": node.get("remark") or "",
                })
        return result

    def query_actual_freight(self, courier_order_no: str) -> dict:
        """EXP_RECE_QUERY_SFWAYBILL：清单运费查询，供财务对账，不自动覆盖预估运费。"""
        if self.is_mock or not str(courier_order_no or "").strip():
            return {"success": False, "message": "模拟模式没有真实运费", "mock": True}
        response = self._sf._request(self.SVC_QUERY_WAYBILL, {
            "trackingType": "2", "trackingNum": courier_order_no,
        })
        ok, message, data, code = self._sf._business_result(response)
        if not ok:
            return {"success": False, "message": message, "error_code": code, "raw_response": response}
        fees = data.get("waybillFeeList") or data.get("WaybillFeeList") or []
        total = 0.0
        found = False
        for item in fees:
            try:
                total += float(item.get("value"))
                found = True
            except (TypeError, ValueError):
                continue
        return {
            "success": True, "freight": round(total, 2) if found else None,
            "fee_items": fees,
            "waybill_info": data.get("waybillInfo") or data.get("WaybillInfo"),
            "message": "顺丰清单运费查询成功" if found else "顺丰尚未返回清单费用",
            "raw_response": response,
        }

    def cancel_order(self, courier_order_no: str, order_no: str = "") -> dict:
        if self.is_mock:
            return {"success": True, "message": "模拟取消成功", "mock": True}
        if not order_no:
            return {"success": False, "message": "顺丰取消必须提供原始订单号"}
        payload = {"dealType": 2, "orderId": order_no, "language": "zh-CN"}
        if courier_order_no:
            payload["waybillNoInfoList"] = [{"waybillType": 1, "waybillNo": courier_order_no}]
        response = self._sf._request(self.SVC_UPDATE_ORDER, payload)
        ok, message, _data, code = self._sf._business_result(response)
        return {"success": ok, "message": "顺丰订单已取消" if ok else message,
                "error_code": code, "raw_response": response}

    def build_gateway_preview(self, service_code: str, msg_data: dict) -> dict:
        payload = dict(msg_data)
        if "monthlyCard" in payload:
            payload["monthlyCard"] = "<已配置>"
        preview = self._sf.build_gateway_preview(service_code, payload)
        if preview["form"]["partnerID"]:
            preview["form"]["partnerID"] = "<已配置>"
        return preview

    def query_fee(self, sender: dict, receiver: dict, weight: float) -> dict:
        return {"success": False, "message": "港澳台运费以顺丰实际账单为准，提交审批后确认",
                "mock": self.is_mock}
