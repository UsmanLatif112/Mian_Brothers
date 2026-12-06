"""Wipe every row saved on one day, and list each day's totals."""

from datetime import datetime, timedelta, date, time

from sqlalchemy import func, text

from app.models import (
    db, FuelPrice, Inventory, StockEntry, Machine, MeterReading, CreditSale,
    Expense, DailyCashCount, CashTaken, DailyTillBalance, DailyFuelStock,
    Customer, Sale, Payment, Vendor, VendorPayment, ShopCategory,
    ShopCategoryOption, OtherItem, ItemPurchaseLog, ItemPriceLog, StockBatch,
    StockBatchConsumption, InventoryLoss, DipChart, BackupLog,
)
from app.services.entries import delete_credit_sale, delete_payment, delete_expense
from app.services.stock_batches import (
    reverse_consumptions, sync_fuel_batches_to_stock, SOURCE_METER, SOURCE_CREDIT,
)
from app.vendors.service import (
    delete_purchase_log_cascade, delete_vendor_payment, recalculate_vendor_balance,
    is_expense_settle_payment,
)
from app.customers.service import recalculate_customer_balance

# created_at is stored in UTC. Station dates are Pakistan (UTC+5).
PKT = timedelta(hours=5)


def pkt_bounds(day):
    """UTC window [start, end) for a Pakistan calendar day."""
    start = datetime.combine(day, time.min) - PKT
    return start, start + timedelta(days=1)


def _as_date(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value[:10], '%Y-%m-%d').date()
        except ValueError:
            return None
    return None


def pkt_date(value):
    """Pakistan calendar day for a UTC timestamp."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value + PKT).date()
    return _as_date(value)


def _pkt_date_expr(column):
    """SQL expression: Pakistan date of a UTC timestamp."""
    dialect = db.engine.dialect.name
    if dialect == 'mysql':
        return func.date(func.date_add(column, text('INTERVAL 5 HOUR')))
    return func.date(column, '+5 hours')


def _dates_from(query):
    found = set()
    for (value,) in query:
        day = _as_date(value)
        if day is not None:
            found.add(day)
    return found


def _created_dates(model, agency_id):
    expr = _pkt_date_expr(model.created_at)
    q = db.session.query(expr).filter(model.created_at.isnot(None))
    if hasattr(model, 'agency_id'):
        q = q.filter(model.agency_id == agency_id)
    return _dates_from(q.distinct())


def _column_dates(model, column, agency_id, as_date=False):
    expr = column if as_date else func.date(column)
    q = db.session.query(expr).filter(column.isnot(None))
    if hasattr(model, 'agency_id'):
        q = q.filter(model.agency_id == agency_id)
    return _dates_from(q.distinct())


def listing_rows(agency_id):
    """One row per day, newest first. Figures match the daily cash books."""
    from collections import defaultdict
    from sqlalchemy.orm import joinedload
    from app.models import FuelType, FuelPrice
    from app.utils import build_fuel_rate_lookup, is_salary_payment_note, is_expense_settle_remark
    from app.vendors.service import payment_counts_toward_cash, payment_funding_source

    days = activity_dates(agency_id)
    if not days:
        return []
    open_days = revertable_days(agency_id, days)

    fuels = FuelType.query.filter(
        db.or_(FuelType.agency_id == agency_id, FuelType.agency_id.is_(None))
    ).all()
    rate_as_of = build_fuel_rate_lookup(FuelPrice)

    meters_by_day = defaultdict(list)
    for row in MeterReading.query.filter(
        MeterReading.agency_id == agency_id,
        MeterReading.closing_reading.isnot(None),
    ).all():
        meters_by_day[row.reading_date].append(row)

    sales_by_day = defaultdict(list)
    for row in CreditSale.query.options(
        joinedload(CreditSale.other_item),
        joinedload(CreditSale.fuel_type),
    ).filter(CreditSale.agency_id == agency_id).all():
        sales_by_day[row.sale_date].append(row)

    expenses_by_day = defaultdict(list)
    settles_by_day = defaultdict(list)
    for row in Expense.query.filter(Expense.agency_id == agency_id).all():
        expenses_by_day[row.expense_date].append(row)
        if row.settled_date and _expense_is_settled(row):
            settles_by_day[row.settled_date].append(row)

    payments_by_day = defaultdict(list)
    for row in Payment.query.filter(Payment.agency_id == agency_id).all():
        if is_salary_payment_note(row.note):
            continue
        payments_by_day[_as_date(row.payment_date)].append(row)

    vendor_pays_by_day = defaultdict(list)
    for row in VendorPayment.query.options(
        joinedload(VendorPayment.purchase_log),
        joinedload(VendorPayment.vendor),
    ).filter(VendorPayment.agency_id == agency_id).all():
        vendor_pays_by_day[_as_date(row.payment_date)].append(row)

    tills = (
        DailyTillBalance.query.filter(DailyTillBalance.agency_id == agency_id)
        .order_by(DailyTillBalance.balance_date.asc(), DailyTillBalance.id.asc())
        .all()
    )

    def previous_for(day):
        prior = None
        for till in tills:
            if till.balance_date < day:
                prior = till
            else:
                break
        prior_remaining = float(prior.remaining_balance or 0) if prior else 0.0
        current = next((t for t in tills if t.balance_date == day), None)
        if current is not None:
            stored = float(current.previous_balance or 0)
            if stored > 0 or prior is None:
                return stored
            return prior_remaining
        return prior_remaining

    rows = []
    for day in reversed(days):
        amount_by_fuel = defaultdict(float)
        liters_by_fuel = defaultdict(float)
        for reading in meters_by_day.get(day, []):
            liters = float(reading.liters_sold or 0)
            stored = reading.sale_rate
            rate = float(stored) if stored is not None else rate_as_of(reading.fuel_type_id, reading.reading_date)
            amount_by_fuel[reading.fuel_type_id] += liters * rate
            liters_by_fuel[reading.fuel_type_id] += liters
        petrol_sale = diesel_sale = 0.0
        petrol_liters = diesel_liters = 0.0
        for fuel in fuels:
            amount = amount_by_fuel.get(fuel.id, 0.0)
            liters = liters_by_fuel.get(fuel.id, 0.0)
            name = (fuel.name or '').lower()
            if 'petrol' in name:
                petrol_sale += amount
                petrol_liters += liters
            elif 'diesel' in name:
                diesel_sale += amount
                diesel_liters += liters

        other_cash = 0.0
        petrol_credit = diesel_credit = 0.0
        petrol_credit_gross = diesel_credit_gross = 0.0
        advances = loans = 0.0
        for entry in sales_by_day.get(day, []):
            amt = float(entry.amount or 0)
            paid = float(entry.amount_paid or 0)
            status = (entry.payment_status or 'unpaid').lower()
            if status == 'paid' and paid <= 0:
                paid = amt
            credit = max(amt - paid, 0.0)
            liters = float(entry.liters or 0)
            sale_rate = float(entry.rate or 0)
            credit_liters = 0.0 if amt <= 0 else liters * (credit / amt)
            kind = (entry.entry_type or 'sale').lower()
            if kind == 'salary':
                continue
            if kind == 'advance':
                advances += amt
                continue
            if kind == 'loan':
                if is_expense_settle_remark(entry.remarks):
                    continue
                loans += amt
                continue
            if kind == 'opening':
                continue
            if entry.other_item_id:
                other_cash += paid
            elif entry.fuel_type_id:
                fuel_name = (entry.fuel_type.name if entry.fuel_type else '').lower()
                credit_gross = credit_liters * sale_rate
                if 'petrol' in fuel_name:
                    petrol_credit += credit
                    petrol_credit_gross += credit_gross
                elif 'diesel' in fuel_name:
                    diesel_credit += credit
                    diesel_credit_gross += credit_gross

        petrol_cash = max(petrol_sale - petrol_credit_gross, 0.0)
        diesel_cash = max(diesel_sale - diesel_credit_gross, 0.0)
        expense_total = sum(float(row.amount or 0) for row in expenses_by_day.get(day, []))
        expense_return = sum(
            float(row.amount or 0) for row in settles_by_day.get(day, [])
            if _settle_method(row) == 'cash'
        )
        payments_total = sum(float(row.amount_paid or 0) for row in payments_by_day.get(day, []))
        vendor_till = sum(
            float(row.amount_paid or 0) for row in vendor_pays_by_day.get(day, [])
            if payment_counts_toward_cash(row) and payment_funding_source(row) == 'till'
        )
        # Same as Sales "Cash In Hand (No Exp / Prev)": sales and receiving only.
        cash_in_hand = (
            petrol_cash + diesel_cash + other_cash
            + advances + payments_total
            - loans
            - vendor_till
        )
        previous = previous_for(day)
        # Cash returns reduce the expense that left the till, matching Sales "Cash In Hand".
        expense_cash = expense_total - expense_return
        rows.append({
            'day': day,
            'iso': day.isoformat(),
            'label': day.strftime('%d %b %Y').lstrip('0'),
            'diesel_liters': diesel_liters,
            'petrol_liters': petrol_liters,
            'expense_total': expense_total,
            'cash_in_hand': cash_in_hand,
            'previous': previous,
            'total_cash_in_hand': cash_in_hand + previous - expense_cash,
            'can_revert': day in open_days,
        })
    return rows


def _expense_is_settled(row):
    if getattr(row, 'settled_date', None):
        return True
    flag = getattr(row, 'is_settled', False)
    return bool(flag) and str(flag).lower() not in ('0', 'false', 'none')


def _settle_method(row):
    method = (getattr(row, 'settle_method', None) or 'cash').strip().lower()
    if method == 'vendor_pay' or getattr(row, 'settle_vendor_payment_id', None):
        return 'vendor_pay'
    if (
        method == 'vendor'
        or getattr(row, 'settle_purchase_log_id', None)
        or getattr(row, 'settle_vendor_id', None)
    ):
        return 'vendor'
    if (
        method == 'credit'
        or getattr(row, 'settle_customer_id', None)
        or getattr(row, 'settle_credit_sale_id', None)
    ):
        return 'credit'
    return 'cash'


def activity_dates(agency_id):
    """Every day that still has a row revert can remove, oldest first.

    A customer, vendor, or machine added that day is included even when other
    rows still point at them, because revert removes those rows too. A meter
    saved that day is included even when its reading date is another day.
    """
    days = set()
    for model in (
        CreditSale, Expense, CashTaken, Customer, Vendor, Machine, ItemPriceLog,
        InventoryLoss, DipChart, BackupLog,
    ):
        days |= _created_dates(model, agency_id)
    cons_day = _pkt_date_expr(StockBatchConsumption.created_at)
    meter_alive = db.session.query(MeterReading.id).filter(
        MeterReading.id == StockBatchConsumption.source_id,
    ).exists()
    credit_alive = db.session.query(CreditSale.id).filter(
        CreditSale.id == StockBatchConsumption.source_id,
    ).exists()
    orphan_consumption = db.or_(
        db.and_(StockBatchConsumption.source_type == SOURCE_METER, ~meter_alive),
        db.and_(StockBatchConsumption.source_type == SOURCE_CREDIT, ~credit_alive),
        ~StockBatchConsumption.source_type.in_([SOURCE_METER, SOURCE_CREDIT]),
    )
    days |= _dates_from(
        db.session.query(cons_day).filter(
            StockBatchConsumption.agency_id == agency_id,
            StockBatchConsumption.created_at.isnot(None),
            orphan_consumption,
        ).distinct()
    )
    batch_day = _pkt_date_expr(StockBatch.created_at)
    batch_received = _pkt_date_expr(StockBatch.received_at)
    purchase_alive = db.session.query(ItemPurchaseLog.id).filter(
        ItemPurchaseLog.id == StockBatch.purchase_log_id,
    ).exists()
    days |= _dates_from(
        db.session.query(batch_day).filter(
            StockBatch.agency_id == agency_id,
            StockBatch.created_at.isnot(None),
            StockBatch.received_at.isnot(None),
            batch_day == batch_received,
            db.or_(StockBatch.purchase_log_id.is_(None), ~purchase_alive),
        ).distinct()
    )
    cat_day = _pkt_date_expr(ShopCategory.created_at)
    category_used = db.session.query(OtherItem.id).filter(
        OtherItem.agency_id == ShopCategory.agency_id,
        OtherItem.category == ShopCategory.key,
    ).exists()
    days |= _dates_from(
        db.session.query(cat_day).filter(
            ShopCategory.agency_id == agency_id,
            ShopCategory.created_at.isnot(None),
            ShopCategory.is_system.is_(False),
            ~category_used,
        ).distinct()
    )
    opt_day = _pkt_date_expr(ShopCategoryOption.created_at)
    option_skipped = db.and_(
        ShopCategory.is_system.is_(False),
        opt_day == cat_day,
        ~category_used,
    )
    days |= _dates_from(
        db.session.query(opt_day)
        .join(ShopCategory, ShopCategoryOption.category_id == ShopCategory.id)
        .filter(
            ShopCategory.agency_id == agency_id,
            ShopCategoryOption.created_at.isnot(None),
            ~option_skipped,
        ).distinct()
    )
    prices = FuelPrice.query.filter(
        FuelPrice.agency_id == agency_id,
        FuelPrice.created_at.isnot(None),
    ).all()
    for price in prices:
        day = pkt_date(price.created_at)
        if day is None:
            continue
        start, _end = pkt_bounds(day)
        for other in prices:
            if other.id == price.id or other.fuel_type_id != price.fuel_type_id:
                continue
            if (other.created_at is not None and other.created_at < start) or (
                other.effective_date is not None and other.effective_date < day
            ):
                days.add(day)
                break
    days |= _column_dates(MeterReading, MeterReading.reading_date, agency_id, as_date=True)
    days |= _dates_from(
        db.session.query(_pkt_date_expr(MeterReading.closed_at)).filter(
            MeterReading.agency_id == agency_id,
            MeterReading.closed_at.isnot(None),
        ).distinct()
    )
    days |= _column_dates(CreditSale, CreditSale.sale_date, agency_id, as_date=True)
    days |= _column_dates(Expense, Expense.expense_date, agency_id, as_date=True)
    days |= _column_dates(DailyCashCount, DailyCashCount.count_date, agency_id, as_date=True)
    days |= _column_dates(DailyTillBalance, DailyTillBalance.balance_date, agency_id, as_date=True)
    days |= _column_dates(DailyFuelStock, DailyFuelStock.stock_date, agency_id, as_date=True)
    days |= _column_dates(Sale, Sale.sale_date, agency_id)
    days |= _column_dates(Payment, Payment.payment_date, agency_id)
    days |= _column_dates(VendorPayment, VendorPayment.payment_date, agency_id)
    days |= _column_dates(StockEntry, StockEntry.entry_date, agency_id)
    days |= _column_dates(ItemPurchaseLog, ItemPurchaseLog.entry_date, agency_id)
    return sorted(days)


def revertable_days(agency_id, dates=None):
    """Latest day, plus any earlier day that holds entries saved on the latest day.

    A meter dated 4 Dec but saved on 5 Dec keeps Revert available on 4 Dec.
    """
    dates = list(dates) if dates is not None else activity_dates(agency_id)
    if not dates:
        return set()
    newest = dates[-1]
    allowed = {newest}
    start, end = pkt_bounds(newest)

    for reading in MeterReading.query.filter(
        MeterReading.agency_id == agency_id,
        MeterReading.closed_at.isnot(None),
        MeterReading.closed_at >= start,
        MeterReading.closed_at < end,
        MeterReading.reading_date.isnot(None),
    ):
        if reading.reading_date <= newest:
            allowed.add(reading.reading_date)

    def _keep(day):
        day = _as_date(day)
        if day is not None and day <= newest:
            allowed.add(day)

    for row in _created_on(CreditSale, agency_id, newest):
        _keep(row.sale_date)
    for row in _created_on(Expense, agency_id, newest):
        _keep(row.expense_date)
    for row in _created_on(CashTaken, agency_id, newest):
        _keep(row.taken_date)
    for customer in _created_on(Customer, agency_id, newest):
        for pay in Payment.query.filter_by(customer_id=customer.id):
            _keep(pay.payment_date)
        for sale in CreditSale.query.filter_by(customer_id=customer.id):
            _keep(sale.sale_date)
        for sale in Sale.query.filter_by(customer_id=customer.id):
            _keep(sale.sale_date)
    for vendor in _created_on(Vendor, agency_id, newest):
        for log in ItemPurchaseLog.query.filter_by(vendor_id=vendor.id):
            _keep(log.entry_date)
        for pay in VendorPayment.query.filter_by(vendor_id=vendor.id):
            _keep(pay.payment_date)
    return allowed


def _created_on(model, agency_id, day):
    start, end = pkt_bounds(day)
    q = model.query.filter(model.created_at >= start, model.created_at < end)
    if hasattr(model, 'agency_id'):
        q = q.filter(model.agency_id == agency_id)
    return q


def _dated_on(model, column, agency_id, day, is_date=False):
    q = model.query
    if hasattr(model, 'agency_id'):
        q = q.filter(model.agency_id == agency_id)
    if is_date:
        return q.filter(column == day)
    return q.filter(func.date(column) == day)


def _inventory(agency_id, fuel_type_id):
    return Inventory.query.filter_by(
        agency_id=agency_id, fuel_type_id=fuel_type_id,
    ).first()


def _detach_expense_sale(cs):
    for exp in Expense.query.filter_by(settle_credit_sale_id=cs.id).all():
        exp.settle_credit_sale_id = None
        exp.settle_customer_id = None
        exp.is_settled = False
        exp.settled_date = None
        exp.settle_note = None


def _detach_expense_purchase(log):
    for exp in Expense.query.filter_by(settle_purchase_log_id=log.id).all():
        exp.settle_purchase_log_id = None
        exp.settle_vendor_id = None
        exp.is_settled = False
        exp.settled_date = None
        exp.settle_note = None
        exp.settle_method = 'cash'


def _open_expense_payment(pay):
    """Drop a vendor payment and reopen the expense it settled, when one remains."""
    exp = Expense.query.filter_by(settle_vendor_payment_id=pay.id).first()
    if exp is not None:
        exp.settle_vendor_payment_id = None
        exp.settle_vendor_id = None
        exp.is_settled = False
        exp.settled_date = None
        exp.settle_note = None
        exp.settle_method = 'cash'
    db.session.delete(pay)


def _restore_item_prices(item_ids):
    for item_id in item_ids:
        item = db.session.get(OtherItem, item_id)
        if item is None:
            continue
        prev = (
            ItemPriceLog.query.filter_by(other_item_id=item_id)
            .order_by(ItemPriceLog.created_at.desc(), ItemPriceLog.id.desc())
            .first()
        )
        if prev is None:
            continue
        item.sale_price = prev.sale_price
        if prev.cost_price is not None:
            item.cost_price = prev.cost_price


def _wipe_meter(reading):
    """Put a meter's liters back and delete it. Safe to call twice."""
    if reading is None or db.session.get(MeterReading, reading.id) is None:
        return False
    reverse_consumptions(SOURCE_METER, reading.id)
    sold = float(reading.liters_sold or 0)
    if sold > 0 and reading.fuel_type_id:
        inv = _inventory(reading.agency_id, reading.fuel_type_id)
        if inv is not None:
            inv.current_stock_liters = float(inv.current_stock_liters or 0) + sold
    db.session.delete(reading)
    return True


def _sync_till(agency_id, day):
    """Rebuild this day's remaining from the rows still dated here.

    The opening previous stays. That figure came from the day before.
    """
    from types import SimpleNamespace
    from app.models import FuelType, FuelPrice
    from app.utils import compute_period_stats

    till = DailyTillBalance.query.filter_by(agency_id=agency_id, balance_date=day).first()
    if till is None:
        return
    old_remaining = float(till.remaining_balance or 0)
    models = SimpleNamespace(
        MeterReading=MeterReading,
        FuelType=FuelType,
        FuelPrice=FuelPrice,
        CreditSale=CreditSale,
        Expense=Expense,
        Payment=Payment,
        DailyCashCount=DailyCashCount,
        Customer=Customer,
    )
    stats = compute_period_stats(day, day, models, include_opening_credit=False)
    till.remaining_balance = float(stats.get('remaining_balance') or 0)
    nxt = DailyTillBalance.query.filter_by(
        agency_id=agency_id,
        balance_date=day + timedelta(days=1),
    ).first()
    if nxt is not None and abs(float(nxt.previous_balance or 0) - old_remaining) <= 0.05:
        nxt.previous_balance = float(till.remaining_balance or 0)


def _drop_reverted_till(agency_id, day):
    """Remove this day's till row without moving the previous day's opening.

    The next day, if it was carrying this remaining, opens from the day before.
    """
    till = DailyTillBalance.query.filter_by(agency_id=agency_id, balance_date=day).first()
    if till is None:
        return
    old_remaining = float(till.remaining_balance or 0)
    prior = (
        DailyTillBalance.query.filter(
            DailyTillBalance.agency_id == agency_id,
            DailyTillBalance.balance_date < day,
        )
        .order_by(DailyTillBalance.balance_date.desc())
        .first()
    )
    carry = float(prior.remaining_balance or 0) if prior else 0.0
    nxt = DailyTillBalance.query.filter_by(
        agency_id=agency_id,
        balance_date=day + timedelta(days=1),
    ).first()
    if nxt is not None and abs(float(nxt.previous_balance or 0) - old_remaining) <= 0.05:
        nxt.previous_balance = carry
    db.session.delete(till)


def _meters_for_day(agency_id, day):
    """Readings dated that day, plus readings saved that day onto another date."""
    found = {}
    for reading in _dated_on(
        MeterReading, MeterReading.reading_date, agency_id, day, is_date=True,
    ):
        found[reading.id] = reading
    start, end = pkt_bounds(day)
    saved = MeterReading.query.filter(
        MeterReading.agency_id == agency_id,
        MeterReading.closed_at.isnot(None),
        MeterReading.closed_at >= start,
        MeterReading.closed_at < end,
    ).all()
    for reading in saved:
        found[reading.id] = reading
    return list(found.values())


def _wipe_customer(customer):
    """Delete a customer and every sale or payment still attached to them."""
    if customer is None or db.session.get(Customer, customer.id) is None:
        return 0
    removed = 0
    for cs in list(CreditSale.query.filter_by(customer_id=customer.id).all()):
        if db.session.get(CreditSale, cs.id) is None:
            continue
        _detach_expense_sale(cs)
        delete_credit_sale(cs)
        removed += 1
    for pay in list(Payment.query.filter_by(customer_id=customer.id).all()):
        if db.session.get(Payment, pay.id) is None:
            continue
        delete_payment(pay)
        removed += 1
    for sale in list(Sale.query.filter_by(customer_id=customer.id).all()):
        if db.session.get(Sale, sale.id) is None:
            continue
        db.session.delete(sale)
        removed += 1
    for exp in list(Expense.query.filter_by(settle_customer_id=customer.id).all()):
        exp.settle_customer_id = None
        exp.settle_credit_sale_id = None
        exp.is_settled = False
        exp.settled_date = None
        exp.settle_note = None
    db.session.flush()
    db.session.delete(customer)
    return removed + 1


def _wipe_vendor(vendor):
    """Delete a vendor and every purchase or payment still attached to them."""
    if vendor is None or db.session.get(Vendor, vendor.id) is None:
        return 0
    removed = 0
    for log in list(ItemPurchaseLog.query.filter_by(vendor_id=vendor.id).all()):
        if db.session.get(ItemPurchaseLog, log.id) is None:
            continue
        _detach_expense_purchase(log)
        delete_purchase_log_cascade(log)
        removed += 1
    for pay in list(VendorPayment.query.filter_by(vendor_id=vendor.id).all()):
        if db.session.get(VendorPayment, pay.id) is None:
            continue
        if Expense.query.filter_by(settle_vendor_payment_id=pay.id).first() or is_expense_settle_payment(pay):
            _open_expense_payment(pay)
        else:
            delete_vendor_payment(pay)
        removed += 1
    for row in list(StockEntry.query.filter_by(vendor_id=vendor.id).all()):
        if db.session.get(StockEntry, row.id) is None:
            continue
        db.session.delete(row)
        removed += 1
    for exp in list(Expense.query.filter_by(settle_vendor_id=vendor.id).all()):
        exp.settle_vendor_id = None
        exp.settle_purchase_log_id = None
        exp.settle_vendor_payment_id = None
        exp.is_settled = False
        exp.settled_date = None
        exp.settle_note = None
        exp.settle_method = 'cash'
    db.session.flush()
    db.session.delete(vendor)
    return removed + 1


def _wipe_machine(machine):
    """Delete a machine, its meter readings, and sales rung on it."""
    if machine is None or db.session.get(Machine, machine.id) is None:
        return 0
    removed = 0
    for reading in list(MeterReading.query.filter_by(machine_id=machine.id).all()):
        if _wipe_meter(reading):
            removed += 1
    for cs in list(CreditSale.query.filter_by(machine_id=machine.id).all()):
        if db.session.get(CreditSale, cs.id) is None:
            continue
        _detach_expense_sale(cs)
        delete_credit_sale(cs)
        removed += 1
    db.session.flush()
    db.session.delete(machine)
    return removed + 1


def _item_still_used(item, agency_id, day):
    if CreditSale.query.filter_by(other_item_id=item.id).first():
        return True
    if ItemPriceLog.query.filter_by(other_item_id=item.id).first():
        return True
    if StockBatch.query.filter_by(other_item_id=item.id).first():
        return True
    older = ItemPurchaseLog.query.filter(
        ItemPurchaseLog.agency_id == agency_id,
        ItemPurchaseLog.item_name == item.name,
        func.date(ItemPurchaseLog.entry_date) < day,
    )
    if item.company:
        older = older.filter(ItemPurchaseLog.company == item.company)
    return older.first() is not None


def revert_day(agency_id, day):
    """
    Delete every row saved on `day` for this station and put stock back.

    Tables with created_at match Pakistan time. Tables without it match the
    date written on the entry. Login, fuel types, and tank records stay.
    Returns a small result dict. Raises on failure; caller rolls back.
    """
    dates = activity_dates(agency_id)
    if day not in revertable_days(agency_id, dates):
        raise ValueError('Clear the latest day before an older day.')

    removed = 0
    kept_prices = 0
    customer_ids = set()
    vendor_ids = set()
    affected_dates = set()

    for exp in list(_created_on(Expense, agency_id, day)) + list(_dated_on(
        Expense, Expense.expense_date, agency_id, day, is_date=True,
    )):
        if db.session.get(Expense, exp.id) is None:
            continue
        if exp.settle_customer_id:
            customer_ids.add(exp.settle_customer_id)
        if exp.settle_vendor_id:
            vendor_ids.add(exp.settle_vendor_id)
        business = exp.expense_date
        delete_expense(exp)
        removed += 1
        if business and business != day:
            affected_dates.add(business)

    for cs in list(_created_on(CreditSale, agency_id, day)):
        if db.session.get(CreditSale, cs.id) is None:
            continue
        if cs.customer_id:
            customer_ids.add(cs.customer_id)
        _detach_expense_sale(cs)
        business = cs.sale_date
        delete_credit_sale(cs)
        removed += 1
        if business and business != day:
            affected_dates.add(business)
    for cs in list(_dated_on(CreditSale, CreditSale.sale_date, agency_id, day, is_date=True)):
        if db.session.get(CreditSale, cs.id) is None:
            continue
        if cs.customer_id:
            customer_ids.add(cs.customer_id)
        _detach_expense_sale(cs)
        delete_credit_sale(cs)
        removed += 1

    # Meters before purchases so a purchase reversal cannot floor the tank at 0.
    # closed_at catches a reading saved that day with the date set to another day.
    for reading in _meters_for_day(agency_id, day):
        business_date = reading.reading_date
        if _wipe_meter(reading):
            removed += 1
            if business_date and business_date != day:
                affected_dates.add(business_date)
    db.session.flush()

    for log in list(_dated_on(ItemPurchaseLog, ItemPurchaseLog.entry_date, agency_id, day)):
        if log.vendor_id:
            vendor_ids.add(log.vendor_id)
        _detach_expense_purchase(log)
        delete_purchase_log_cascade(log)
        removed += 1

    for pay in list(_dated_on(Payment, Payment.payment_date, agency_id, day)):
        if pay.customer_id:
            customer_ids.add(pay.customer_id)
        delete_payment(pay)
        removed += 1

    for pay in list(_dated_on(VendorPayment, VendorPayment.payment_date, agency_id, day)):
        if pay.vendor_id:
            vendor_ids.add(pay.vendor_id)
        if Expense.query.filter_by(settle_vendor_payment_id=pay.id).first() or is_expense_settle_payment(pay):
            _open_expense_payment(pay)
        else:
            delete_vendor_payment(pay)
        removed += 1
    db.session.flush()

    for row in list(_created_on(CashTaken, agency_id, day)):
        db.session.delete(row)
        removed += 1
    for row in list(_dated_on(
        DailyCashCount, DailyCashCount.count_date, agency_id, day, is_date=True,
    )):
        db.session.delete(row)
        removed += 1
    for row in list(_dated_on(
        DailyFuelStock, DailyFuelStock.stock_date, agency_id, day, is_date=True,
    )):
        db.session.delete(row)
        removed += 1
    for row in list(_dated_on(Sale, Sale.sale_date, agency_id, day)):
        if row.customer_id:
            customer_ids.add(row.customer_id)
        db.session.delete(row)
        removed += 1

    # Purchase reversal already put the liters back. Drop any receipt row left behind.
    for row in list(_dated_on(StockEntry, StockEntry.entry_date, agency_id, day)):
        if row.vendor_id:
            vendor_ids.add(row.vendor_id)
        db.session.delete(row)
        removed += 1
    db.session.flush()

    loss_delta = {}
    seen_losses = set()
    for loss in list(_created_on(InventoryLoss, agency_id, day)) + list(_dated_on(
        InventoryLoss, InventoryLoss.entry_date, agency_id, day, is_date=True,
    )):
        if loss.id in seen_losses or db.session.get(InventoryLoss, loss.id) is None:
            continue
        seen_losses.add(loss.id)
        loss_delta[loss.fuel_type_id] = loss_delta.get(loss.fuel_type_id, 0.0) + float(loss.loss_liters or 0)
        db.session.delete(loss)
        removed += 1
    for fuel_id, liters in loss_delta.items():
        inv = _inventory(agency_id, fuel_id)
        if inv is None:
            continue
        inv.current_stock_liters = max(0.0, float(inv.current_stock_liters or 0) + liters)
        sync_fuel_batches_to_stock(fuel_id, float(inv.current_stock_liters or 0))
    db.session.flush()

    for row in list(_created_on(StockBatchConsumption, agency_id, day)):
        if db.session.get(StockBatchConsumption, row.id) is None:
            continue
        source_alive = False
        if row.source_type == SOURCE_METER:
            source_alive = db.session.get(MeterReading, row.source_id) is not None
        elif row.source_type == SOURCE_CREDIT:
            source_alive = db.session.get(CreditSale, row.source_id) is not None
        if not source_alive:
            batch = db.session.get(StockBatch, row.stock_batch_id)
            if batch is not None:
                restored = float(batch.qty_remaining or 0) + float(row.qty_consumed or 0)
                received = float(batch.qty_received or 0)
                batch.qty_remaining = restored if received <= 0 else min(restored, received)
        db.session.delete(row)
        removed += 1
    db.session.flush()

    for batch in list(_created_on(StockBatch, agency_id, day)):
        if db.session.get(StockBatch, batch.id) is None:
            continue
        purchase_left = (
            batch.purchase_log_id
            and db.session.get(ItemPurchaseLog, batch.purchase_log_id) is not None
        )
        rem = float(batch.qty_remaining or 0) if purchase_left else 0.0
        if rem > 0 and batch.fuel_type_id:
            inv = _inventory(agency_id, batch.fuel_type_id)
            if inv is not None:
                inv.current_stock_liters = max(0.0, float(inv.current_stock_liters or 0) - rem)
                sync_fuel_batches_to_stock(batch.fuel_type_id, float(inv.current_stock_liters or 0))
        if rem > 0 and batch.other_item_id:
            item = db.session.get(OtherItem, batch.other_item_id)
            if item is not None:
                if item.tracks_liters():
                    item.liters = max(0.0, float(item.liters or 0) - rem)
                else:
                    item.quantity = max(0, int(item.quantity or 0) - int(round(rem)))
        for cons in list(batch.consumptions or []):
            db.session.delete(cons)
        db.session.delete(batch)
        removed += 1
    db.session.flush()

    price_items = set()
    for row in list(_created_on(ItemPriceLog, agency_id, day)):
        price_items.add(row.other_item_id)
        db.session.delete(row)
        removed += 1
    db.session.flush()
    _restore_item_prices(price_items)

    start, end = pkt_bounds(day)
    for price in list(_created_on(FuelPrice, agency_id, day)):
        if db.session.get(FuelPrice, price.id) is None:
            continue
        db.session.delete(price)
        removed += 1
    db.session.flush()
    for item in OtherItem.query.filter(
        OtherItem.agency_id == agency_id,
        OtherItem.updated_at >= start,
        OtherItem.updated_at < end,
    ).all():
        if float(item.liters or 0) > 0.0001 or int(item.quantity or 0) > 0:
            continue
        if _item_still_used(item, agency_id, day):
            continue
        db.session.delete(item)
        removed += 1
    db.session.flush()

    for machine in list(_created_on(Machine, agency_id, day)):
        removed += _wipe_machine(machine)

    for customer in list(_created_on(Customer, agency_id, day)):
        customer_ids.discard(customer.id)
        for pay in Payment.query.filter_by(customer_id=customer.id):
            paid_on = _as_date(pay.payment_date)
            if paid_on and paid_on != day:
                affected_dates.add(paid_on)
        for sale in CreditSale.query.filter_by(customer_id=customer.id):
            if sale.sale_date and sale.sale_date != day:
                affected_dates.add(sale.sale_date)
        removed += _wipe_customer(customer)

    for vendor in list(_created_on(Vendor, agency_id, day)):
        vendor_ids.discard(vendor.id)
        removed += _wipe_vendor(vendor)
    db.session.flush()

    option_rows = (
        ShopCategoryOption.query
        .join(ShopCategory, ShopCategoryOption.category_id == ShopCategory.id)
        .filter(
            ShopCategory.agency_id == agency_id,
            ShopCategoryOption.created_at >= start,
            ShopCategoryOption.created_at < end,
        )
        .all()
    )
    for opt in option_rows:
        cat = opt.category
        if (
            cat is not None
            and not cat.is_system
            and pkt_date(cat.created_at) == day
            and not OtherItem.query.filter_by(agency_id=agency_id, category=cat.key).first()
        ):
            continue
        db.session.delete(opt)
        removed += 1
    db.session.flush()

    for cat in list(_created_on(ShopCategory, agency_id, day)):
        if cat.is_system:
            continue
        if OtherItem.query.filter_by(agency_id=agency_id, category=cat.key).first():
            continue
        db.session.delete(cat)
        removed += 1

    for row in list(_created_on(DipChart, agency_id, day)):
        db.session.delete(row)
        removed += 1
    for row in list(_created_on(BackupLog, agency_id, day)):
        db.session.delete(row)
        removed += 1
    db.session.flush()

    for cid in customer_ids:
        customer = db.session.get(Customer, cid)
        if customer is not None:
            recalculate_customer_balance(customer)
    for vid in vendor_ids:
        vendor = db.session.get(Vendor, vid)
        if vendor is not None:
            recalculate_vendor_balance(vendor)

    db.session.flush()
    for business_date in affected_dates:
        _sync_till(agency_id, business_date)
    _drop_reverted_till(agency_id, day)

    return {'removed': removed, 'kept_prices': kept_prices}
