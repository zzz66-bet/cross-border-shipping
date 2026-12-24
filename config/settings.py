from dataclasses import dataclass

@dataclass(frozen=True)
class MockSettings:
    sf_api_url: str = ""
    sf_customer_code: str = ""
    sf_check_word: str = ""
    sf_monthly_card: str = ""
    sf_api_timeout: int = 10
    courier_quote_timeout: int = 10
    sf_mock_mode: bool = True
    sf_live_order_enabled: bool = False
    sf_intl_api_url: str = ""
    sf_intl_customer_code: str = ""
    sf_intl_check_word: str = ""
    sf_intl_monthly_card: str = ""
    sf_intl_api_timeout: int = 10
    sf_intl_mock_mode: bool = True
    sf_intl_live_order_enabled: bool = False
    preview_safe_mode: bool = True
    sf_intl_live_in_local_preview: bool = False

settings = MockSettings()
