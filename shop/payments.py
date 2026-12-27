"""Payment providers.

test    The shop shows its own test page with "pay" / "cancel". No money moves.
stripe  NOT BUILT YET. Plan, so the rest of the shop already fits:
          1. start(): create a Stripe Checkout Session for the order total (currency CHF,
             payment methods card + TWINT), metadata {"order_no": ...},
             success_url = <shop>/#/bestellung/<order_no>/<token>,
             cancel_url  = <shop>/#/kasse.  Return session.url; the browser goes there.
          2. Webhook POST /api/stripe/webhook: verify the signature with the webhook secret,
             on "checkout.session.completed" (payment_status "paid") call
             store.pay(cfg, conn, order_no, success=True). Never trust the browser's return.
             store.pay ignores orders that are no longer pending: an unpaid order that held free
             prints is cancelled when the same account orders again (store.create_order). Expire
             its Checkout Session there, or refund, so nobody pays for a cancelled order.
          3. Keys come from environment variables (STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET),
             never from config.toml or the code.
"""
from __future__ import annotations

from autoprint.config import Config

PROVIDERS = ("test", "stripe")


def provider(cfg: Config) -> str:
    name = cfg.raw.get("payment", {}).get("provider", "test")
    if name not in PROVIDERS:
        raise ValueError(f"Unbekannter Zahlungsanbieter '{name}'")
    return name


def start(cfg: Config, order: dict) -> str:
    """Return the URL the browser opens to pay this order."""
    if provider(cfg) == "test":
        return f"#/zahlung/{order['order_no']}/{order['token']}"
    raise NotImplementedError("Stripe ist noch nicht angebunden (siehe shop/payments.py)")
