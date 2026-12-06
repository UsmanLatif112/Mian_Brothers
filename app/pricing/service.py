"""Correct a saved price and the sales that copied it."""
from datetime import datetime, time, timedelta

from app.models import (
    CreditSale, FuelPrice, ItemPurchaseLog, ItemPriceLog, MeterReading,
)
from app.tenancy import apply_agency_filter
from app.utils import _fuel_price_effective_at


def _near(a, b, eps=0.02):
    return abs(float(a or 0) - float(b or 0)) <= eps


def _next_moment(rows, this_at, skip_id):
    nxt = None
    for row in rows:
        if row.id == skip_id:
            continue
        at = _fuel_price_effective_at(row)
        if at and this_at and at > this_at and (nxt is None or at < nxt):
            nxt = at
    return nxt


def _apply_sale_amount(sale, new_rate):
    liters = float(sale.liters or 0)
    discount = float(sale.discount or 0)
    gross = round(liters * float(new_rate), 2)
    amount = round(max(gross - discount, 0.0), 2)
    paid = float(sale.amount_paid or 0)
    if paid > amount:
        sale.amount_paid = amount
        paid = amount
    sale.rate = new_rate
    sale.amount = amount
    if amount <= 0.009 or paid >= amount - 0.009:
        sale.payment_status = 'paid'
    elif paid > 0.009:
        sale.payment_status = 'partial'
    else:
        sale.payment_status = 'unpaid'


def retarget_fuel_price(record, old_rate, new_rate, start_date, end_date=None):
    """
    Move meters, fuel credit sales, and purchase sale prices that stored old_rate
    onto new_rate. Dates are inclusive. end_date None means no end.
    """
    if _near(old_rate, new_rate) or start_date is None:
        return {'meters': 0, 'sales': 0, 'purchases': 0, 'customers': set(), 'days': set()}

    meters = apply_agency_filter(
        MeterReading.query.filter(
            MeterReading.fuel_type_id == record.fuel_type_id,
            MeterReading.reading_date >= start_date,
        ),
        MeterReading,
    )
    sales = apply_agency_filter(
        CreditSale.query.filter(
            CreditSale.fuel_type_id == record.fuel_type_id,
            CreditSale.entry_type == 'sale',
            CreditSale.sale_date >= start_date,
        ),
        CreditSale,
    )
    purchases = apply_agency_filter(
        ItemPurchaseLog.query.filter(
            ItemPurchaseLog.category == 'fuel',
            ItemPurchaseLog.fuel_type_id == record.fuel_type_id,
            ItemPurchaseLog.entry_date >= datetime.combine(start_date, time.min),
        ),
        ItemPurchaseLog,
    )
    if end_date is not None:
        meters = meters.filter(MeterReading.reading_date <= end_date)
        sales = sales.filter(CreditSale.sale_date <= end_date)
        purchases = purchases.filter(
            ItemPurchaseLog.entry_date < datetime.combine(end_date + timedelta(days=1), time.min)
        )

    days = set()
    customers = set()
    meter_n = 0
    for reading in meters.all():
        if not _near(reading.sale_rate, old_rate):
            continue
        reading.sale_rate = new_rate
        if reading.reading_date:
            days.add(reading.reading_date)
        meter_n += 1

    sale_n = 0
    for sale in sales.all():
        if not _near(sale.rate, old_rate):
            continue
        _apply_sale_amount(sale, new_rate)
        if sale.sale_date:
            days.add(sale.sale_date)
        if sale.customer_id:
            customers.add(sale.customer_id)
        sale_n += 1

    purchase_n = 0
    for log in purchases.all():
        if log.id and not _near(log.sale_price, old_rate):
            continue
        log.sale_price = new_rate
        purchase_n += 1

    return {
        'meters': meter_n,
        'sales': sale_n,
        'purchases': purchase_n,
        'customers': customers,
        'days': days,
    }


def fuel_price_window_end(record):
    """Day of the next price for this fuel, or None."""
    others = apply_agency_filter(
        FuelPrice.query.filter(FuelPrice.fuel_type_id == record.fuel_type_id),
        FuelPrice,
    ).all()
    nxt = _next_moment(others, _fuel_price_effective_at(record), record.id)
    return nxt.date() if nxt else None


def retarget_item_price(log, old_rate, new_rate, start_date, end_date=None):
    """Move shop credit sales that stored this item price."""
    if _near(old_rate, new_rate) or start_date is None or not log.other_item_id:
        return {'sales': 0, 'customers': set(), 'days': set()}

    sales = apply_agency_filter(
        CreditSale.query.filter(
            CreditSale.other_item_id == log.other_item_id,
            CreditSale.entry_type == 'sale',
            CreditSale.sale_date >= start_date,
        ),
        CreditSale,
    )
    if end_date is not None:
        sales = sales.filter(CreditSale.sale_date <= end_date)

    days = set()
    customers = set()
    sale_n = 0
    for sale in sales.all():
        if not _near(sale.rate, old_rate):
            continue
        _apply_sale_amount(sale, new_rate)
        if sale.sale_date:
            days.add(sale.sale_date)
        if sale.customer_id:
            customers.add(sale.customer_id)
        sale_n += 1
    return {'sales': sale_n, 'customers': customers, 'days': days}


def item_price_window_end(log):
    rows = apply_agency_filter(
        ItemPriceLog.query.filter(ItemPriceLog.other_item_id == log.other_item_id),
        ItemPriceLog,
    ).order_by(ItemPriceLog.effective_date.asc(), ItemPriceLog.id.asc()).all()
    this_day = log.effective_date
    nxt = None
    for row in rows:
        if row.id == log.id or row.effective_date is None or this_day is None:
            continue
        if row.effective_date > this_day and (nxt is None or row.effective_date < nxt):
            nxt = row.effective_date
    return nxt


def refresh_customers_and_till(customers, days):
    from app.customers.service import recalculate_customer_balance
    from app.models import Customer
    from app.sales.routes import _refresh_till_chain

    for cid in customers:
        customer = Customer.query.get(cid)
        if customer is not None:
            recalculate_customer_balance(customer)
    if days:
        _refresh_till_chain(set(days))


def latest_item_price_log(item):
    return apply_agency_filter(
        ItemPriceLog.query.filter_by(other_item_id=item.id),
        ItemPriceLog,
    ).order_by(ItemPriceLog.created_at.desc(), ItemPriceLog.id.desc()).first()
