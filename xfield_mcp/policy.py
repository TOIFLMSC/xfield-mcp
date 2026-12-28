import re
from dataclasses import dataclass
from decimal import Decimal

from .common import Fault

ACCOUNT_MAX = 4
OPERATIONS = ("image.generate", "image.edit", "video.generate")
MAX_UNITS = 10**12 - 1


def money_units(text):
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,10}(?:[.,][0-9]{1,2})?", text.strip()):
        raise Fault("INVALID_POLICY", "Введите сумму с точностью до сотых.")
    return int(Decimal(text.strip().replace(",", ".")) * 100)


@dataclass(frozen=True)
class Policy:
    revision: int = 0
    enabled: bool = False
    paused: bool = False
    daily: int = 0
    create: int = 0
    edit: int = 0
    video: int = 0
    currency: str = ""
    slots: int = 0
    wait: int = 600

    def validate(self):
        amounts = (self.daily, self.create, self.edit, self.video)
        if (any(type(x) is not int or not 0 <= x <= MAX_UNITS for x in amounts)
                or type(self.enabled) is not bool or type(self.paused) is not bool
                or type(self.slots) is not int or not 0 <= self.slots <= ACCOUNT_MAX
                or type(self.wait) is not int or not 2 <= self.wait <= 3600
                or not isinstance(self.currency, str) or not re.fullmatch(r"(?:[A-Z]{3})?", self.currency)
                or (self.enabled and (not self.currency or not self.slots or not self.daily))):
            raise Fault("INVALID_POLICY", "Проверьте валюту, суммы, параллельность и время ожидания.")

    def check(self, operation, amount, currency):
        if not self.enabled:
            raise Fault("PAYMENT_DISABLED", "Новые отправки выключены в настройках владельца.")
        if self.paused:
            raise Fault("PAUSED", "Новые отправки приостановлены.")
        if currency != self.currency:
            raise Fault("PRICE_UNAVAILABLE", "Валюта тарифа не совпадает с валютой настроек.")
        limit = (self.create, self.edit, self.video)[OPERATIONS.index(operation)]
        if not limit or amount > limit:
            raise Fault("PRICE_LIMIT", "Операция выключена или расчёт выше лимита владельца.")
