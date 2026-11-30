from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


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


class CrossBorderBudgetQuery(BaseModel):
    cost_type: Literal["department", "project"]
    cost_code: str = Field(min_length=1, max_length=50)
