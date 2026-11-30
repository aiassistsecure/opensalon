"""Provider-agnostic payment interface for checkout.

Core never depends on any external payment service: it speaks only
this interface. A salon that wants an external service supplies its
own adapter implementing :class:`PaymentProvider`, and that adapter
lives outside core. The implementations shipped here move no money
themselves: cash taken at the till, tenders settled entirely
outside OpenSalon (for example on a standalone terminal the salon
already owns), and GoDaddy — settled in the GoDaddy Commerce app
and confirmed after the fact by the reconciler in
``checkout.godaddy``.
"""
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class PaymentResult:
    """Outcome of a charge or refund attempt."""

    success: bool
    status: str
    amount: Decimal
    reference: str = ""
    message: str = ""


def _validate_amount(amount):
    amount = Decimal(amount)
    if amount <= 0:
        raise ValueError("amount must be positive")
    return amount


class PaymentProvider(ABC):
    """Contract every payment adapter must implement.

    ``name`` is a short slug recorded on payments taken through the
    provider; it identifies the tender route, never a vendor.
    """

    name = ""

    @abstractmethod
    def charge(self, amount, reference=""):
        """Take ``amount``; ``reference`` is the caller's id for the sale."""
        raise NotImplementedError

    @abstractmethod
    def refund(self, payment, amount):
        """Refund ``amount`` against a previous ``payment``.

        ``payment`` is any object with a ``provider_reference``
        attribute (in practice a ``checkout.Payment``).
        """
        raise NotImplementedError

    def _result(self, kind, amount, reference):
        ref = reference or f"{self.name}-{uuid.uuid4().hex[:16]}"
        return PaymentResult(
            success=True, status=kind, amount=amount, reference=ref
        )


class CashProvider(PaymentProvider):
    """Cash handed over at the till; settled immediately, in person."""

    name = "cash"

    def charge(self, amount, reference=""):
        return self._result("completed", _validate_amount(amount), reference)

    def refund(self, payment, amount):
        amount = _validate_amount(amount)
        return self._result(
            "refunded", amount, getattr(payment, "provider_reference", "")
        )


class ExternalTenderProvider(PaymentProvider):
    """A tender settled outside OpenSalon, recorded here for the books.

    OpenSalon does not move the money: the salon settles on whatever
    external arrangement it already has, and this provider simply
    records a completed charge or refund against its reference.
    """

    name = "external"

    def charge(self, amount, reference=""):
        return self._result("completed", _validate_amount(amount), reference)

    def refund(self, payment, amount):
        amount = _validate_amount(amount)
        return self._result(
            "refunded", amount, getattr(payment, "provider_reference", "")
        )


class GoDaddyProvider(PaymentProvider):
    """GoDaddy Tap to Pay, taken in the GoDaddy Commerce app.

    The charge cannot happen here: GoDaddy's API creates no
    transaction, and an API-created order cannot be converted into
    one — a charge is born only inside GoDaddy's own app flow. So
    this tender is two-phase. ``charge`` records the intent and
    returns a *pending* result carrying the exact amount staff key
    into the Commerce app; the ticket waits in that state until
    ``checkout.godaddy.reconcile_godaddy`` matches the completed
    transaction GoDaddy reports and settles the ticket with the
    real transaction id. Never settle a sale synchronously through
    this provider — use ``checkout.godaddy.begin_godaddy_payment``.

    A refund is likewise taken in the GoDaddy app; core records it
    against the settled payment's transaction id.
    """

    name = "godaddy"

    def charge(self, amount, reference=""):
        return self._result("pending", _validate_amount(amount), reference)

    def refund(self, payment, amount):
        amount = _validate_amount(amount)
        return self._result(
            "refunded", amount, getattr(payment, "provider_reference", "")
        )

