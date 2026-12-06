from flask import render_template, redirect, url_for, flash, request, jsonify
from flask_login import login_required, current_user
from app.sales import sales_bp
from app.models import (
    db, FuelType, FuelPrice, Inventory, MeterReading, Customer,
    Machine, CreditSale, OtherItem, Expense, Payment, DailyCashCount
)
from app.tenancy import apply_agency_filter, require_agency_access, stamp_agency
from app.utils import (
    parse_period, PERIOD_CHOICES, compute_period_stats, fuel_rate_for,
    paginate, parse_form_date, datetime_from_date, infer_sale_overpayments,
    build_sales_price_bands,
)
from app.services.entries import (
    EntryError, edit_credit_sale, delete_credit_sale,
)
from app.services.stock_batches import (
    consume_fifo, reverse_consumptions, BatchStockError, SOURCE_METER, SOURCE_CREDIT,
)
from app.customers.service import recalculate_customer_balance
from datetime import datetime
from types import SimpleNamespace

PER_PAGE = 15


def _today():
    from app.utils import business_today
    return business_today()


def _models_ns():
    return SimpleNamespace(
        MeterReading=MeterReading,
        FuelType=FuelType,
        FuelPrice=FuelPrice,
        CreditSale=CreditSale,
        Expense=Expense,
        Payment=Payment,
        DailyCashCount=DailyCashCount,
        Customer=Customer,
    )


def _fuel_rate(fuel_type_id, as_of_date=None):
    rate = fuel_rate_for(fuel_type_id, FuelPrice, as_of_date=as_of_date)
    return rate if rate > 0 else None


def _machines_for_fuel(fuel_type_id):
    return (
        apply_agency_filter(
            Machine.query.filter_by(fuel_type_id=fuel_type_id, is_active=True),
            Machine,
        )
        .order_by(Machine.name.asc())
        .all()
    )


def _payment_status(amount, amount_paid):
    if amount_paid <= 0:
        return 'unpaid'
    return 'paid' if amount_paid >= amount else 'unpaid'


def _apply_sale_overpayment(customer, overpayment, sale_day, item_label, recorded_by):
    """
    Cash above sale total: clear existing balance due first (Payment entry),
    then post remainder as customer advance.
    Returns (cleared_due, advance_amount).
    """
    if overpayment <= 0 or not customer:
        return 0.0, 0.0

    due_now = max(float(customer.current_balance_due or 0), 0.0)
    cleared = min(overpayment, due_now)
    advance_amt = max(overpayment - cleared, 0.0)

    if cleared > 0:
        db.session.add(stamp_agency(Payment(
            customer_id=customer.id,
            amount_paid=cleared,
            payment_date=datetime_from_date(sale_day),
            method='Cash',
            note=f'Overpayment from sale ({item_label}) — cleared due',
        )))

    if advance_amt > 0:
        db.session.add(stamp_agency(CreditSale(
            customer_id=customer.id,
            sale_date=sale_day,
            liters=0,
            rate=0,
            amount=advance_amt,
            amount_paid=advance_amt,
            entry_type='advance',
            payment_status='paid',
            remarks=f'Overpayment from sale ({item_label})',
            recorded_by=recorded_by,
        )))

    return cleared, advance_amt


def _filter_args():
    """Preserve period / type / search filters after create/edit."""
    args = {}
    period = (request.args.get('period') or request.form.get('period') or '').strip()
    if period:
        args['period'] = period
    start_date = (request.args.get('start_date') or request.form.get('start_date') or '').strip()
    end_date = (request.args.get('end_date') or request.form.get('end_date') or '').strip()
    if start_date:
        args['start_date'] = start_date
    if end_date:
        args['end_date'] = end_date
    entry_type = (request.args.get('entry_type') or request.form.get('entry_type') or '').strip()
    if entry_type and entry_type != 'all':
        args['entry_type'] = entry_type
    search = (request.args.get('search') or request.form.get('search') or '').strip()
    if search:
        args['search'] = search
    fuel = (request.args.get('fuel') or request.form.get('fuel') or '').strip().lower()
    if fuel in ('petrol', 'diesel'):
        args['fuel'] = fuel
    meter_period = (request.args.get('meter_period') or request.form.get('meter_period') or '').strip()
    if meter_period:
        args['meter_period'] = meter_period
    meter_start = (request.args.get('meter_start') or request.form.get('meter_start') or '').strip()
    meter_end = (request.args.get('meter_end') or request.form.get('meter_end') or '').strip()
    if meter_start:
        args['meter_start'] = meter_start
    if meter_end:
        args['meter_end'] = meter_end
    return args


def _poured_back_liters(raw, machine_name, meter_liters):
    """Optional liters taken from this machine and poured back into the tank."""
    if raw in (None, ''):
        return 0.0
    try:
        returned = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f'{machine_name}: poured-back liters must be a number.')
    if returned < -0.0001:
        raise ValueError(f'{machine_name}: poured-back liters cannot be negative.')
    if returned - meter_liters > 0.0001:
        raise ValueError(
            f'{machine_name}: poured-back liters ({returned:.3f}) '
            f'cannot be more than the meter liters ({meter_liters:.3f}).'
        )
    return max(returned, 0.0)


def _linked_meter_chain(reading, new_opening, new_closing):
    """This reading plus later segments that opened on the previous closing."""
    old_close = float(reading.closing_reading or 0)
    chain = [(reading, float(new_opening), float(new_closing))]
    if not reading.machine_id:
        return chain
    later = (
        MeterReading.query.filter(
            MeterReading.machine_id == reading.machine_id,
            MeterReading.id != reading.id,
            MeterReading.closing_reading.isnot(None),
        )
        .order_by(MeterReading.reading_date.asc(), MeterReading.id.asc())
        .all()
    )
    origin = (reading.reading_date, reading.id)
    expected = old_close
    prev_close = float(new_closing)
    for nxt in later:
        if (nxt.reading_date, nxt.id) <= origin:
            continue
        if abs(float(nxt.opening_reading or 0) - expected) > 0.01:
            break
        nxt_close = float(nxt.closing_reading or 0)
        if nxt_close + 0.0001 < prev_close:
            break
        chain.append((nxt, prev_close, nxt_close))
        expected = nxt_close
        prev_close = nxt_close
    return chain


def _refresh_till_chain(days):
    """Rebuild saved till figures for the edited days and carry the new remaining forward."""
    if not days:
        return
    from datetime import timedelta
    from app.account.service import cash_taken_total, upsert_till_balance
    from app.models import DailyTillBalance

    models = _models_ns()
    day = min(days)
    last = max(days)
    for _ in range(400):
        till = apply_agency_filter(
            DailyTillBalance.query.filter_by(balance_date=day),
            DailyTillBalance,
        ).first()
        nxt_day = day + timedelta(days=1)
        nxt = apply_agency_filter(
            DailyTillBalance.query.filter_by(balance_date=nxt_day),
            DailyTillBalance,
        ).first()
        if till is not None:
            old_rem = float(till.remaining_balance or 0)
            stats = compute_period_stats(day, day, models)
            cash = float(stats.get('cash_in_hand') or 0)
            upsert_till_balance(day, cash, current_user.id)
            db.session.flush()
            new_rem = cash - cash_taken_total(day)
            if nxt is not None and abs(float(nxt.previous_balance or 0) - old_rem) <= 0.05:
                nxt.previous_balance = new_rem
                db.session.flush()
                day = nxt_day
                continue
        if day >= last:
            break
        day = nxt_day


def _sales_redirect():
    if (request.form.get('next') or '').strip() == 'meters':
        return _meters_redirect()
    return redirect(url_for('sales.index', **_filter_args()))


def _meters_redirect():
    args = _filter_args()
    keep = {k: args[k] for k in ('period', 'start_date', 'end_date', 'search', 'fuel') if args.get(k)}
    return redirect(url_for('sales.meters', **keep))


def _meter_fuel_key(row):
    name = ''
    if getattr(row, 'fuel_type', None):
        name = (row.fuel_type.name or '').lower()
    if 'diesel' in name:
        return 'diesel'
    if 'petrol' in name or 'gasoline' in name:
        return 'petrol'
    return 'other'


def _meter_machine_name(row):
    if getattr(row, 'machine', None) and row.machine.name:
        return row.machine.name
    return row.dispenser_nozzle_id or 'Meter'


def _load_meter_rows(start, end, search_q='', fuel=''):
    from sqlalchemy.orm import joinedload
    rows = apply_agency_filter(
        MeterReading.query.options(
            joinedload(MeterReading.fuel_type),
            joinedload(MeterReading.machine),
        ).filter(
            MeterReading.reading_date >= start,
            MeterReading.reading_date <= end,
            MeterReading.closing_reading.isnot(None),
        ),
        MeterReading,
    ).all()
    fuel_key = (fuel or '').strip().lower()
    if fuel_key in ('petrol', 'diesel'):
        rows = [row for row in rows if _meter_fuel_key(row) == fuel_key]
    needle = (search_q or '').strip().lower()
    if needle:
        def _match(row):
            blob = ' '.join([
                str(getattr(row, 'reading_date', '') or ''),
                row.fuel_type.name if getattr(row, 'fuel_type', None) else '',
                _meter_machine_name(row),
                str(getattr(row, 'opening_reading', '') or ''),
                str(getattr(row, 'closing_reading', '') or ''),
                str(getattr(row, 'sale_rate', '') or ''),
            ]).lower()
            return needle in blob
        rows = [row for row in rows if _match(row)]

    buckets = {}
    for row in rows:
        key = (row.reading_date, row.machine_id or row.dispenser_nozzle_id or row.id)
        buckets.setdefault(key, []).append(row)
    for items in buckets.values():
        items.sort(key=lambda row: row.id or 0)
        count = len(items)
        for index, row in enumerate(items, 1):
            row.segment_no = index
            row.segment_count = count

    rows.sort(key=lambda row: (
        -(row.reading_date.toordinal() if row.reading_date else 0),
        _meter_fuel_key(row),
        _meter_machine_name(row).lower(),
        row.segment_no or 1,
        row.id or 0,
    ))
    return rows


@sales_bp.route('/', methods=['GET', 'POST'])
@login_required
def index():
    today = _today()
    if request.method == 'GET' and not request.args:
        return redirect(url_for('sales.index', period='today'))

    if request.method == 'GET':
        args = request.args.to_dict()
    else:
        args = {
            'period': request.form.get('period') or request.args.get('period') or 'today',
            'start_date': request.form.get('start_date') or request.args.get('start_date'),
            'end_date': request.form.get('end_date') or request.args.get('end_date'),
        }
    if not (args.get('period') or '').strip():
        args['period'] = 'today'
    period, start, end = parse_period(args, default_period='today')

    if request.method == 'POST':
        action = request.form.get('action', 'meter_sale')

        # ---------- Meter Sale ----------
        if action == 'meter_sale':
            fuel_type_id = request.form.get('fuel_type_id')
            sale_day = parse_form_date(request.form.get('entry_date'), today)
            if not fuel_type_id:
                flash('Please select a fuel type.', 'danger')
                return _sales_redirect()

            fuel_type = FuelType.query.get(fuel_type_id)
            if not fuel_type:
                flash('Fuel type not found.', 'danger')
                return _sales_redirect()
            require_agency_access(fuel_type)

            machines = _machines_for_fuel(fuel_type.id)
            if len(machines) < 1:
                flash(f'No machines for {fuel_type.name}. Add a machine from the dropdown.', 'danger')
                return _sales_redirect()

            # Snapshot rate at save time using the entry moment.
            # Same-day price hike: meters/sales after the change use the new rate;
            # earlier segments keep their stored sale_rate.
            rate_as_of = datetime_from_date(sale_day)
            rate = _fuel_rate(fuel_type.id, as_of_date=rate_as_of)
            if not rate:
                flash(f'No active price for {fuel_type.name}. Set price first.', 'danger')
                return _sales_redirect()

            try:
                machine_sales = []
                segment_liters = 0.0

                for machine in machines:
                    open_raw = request.form.get(f'opening_{machine.id}')
                    close_raw = request.form.get(f'closing_{machine.id}')
                    if open_raw in (None, '') or close_raw in (None, ''):
                        raise ValueError(f'Enter both readings for {machine.name}.')

                    opening = float(open_raw)
                    closing = float(close_raw)
                    if opening < 0 or closing < 0:
                        raise ValueError(f'Readings for {machine.name} cannot be negative.')
                    if closing < opening:
                        raise ValueError(
                            f'{machine.name}: Reading 2 ({closing}) cannot be less than Reading 1 ({opening}).'
                        )

                    liters = closing - opening
                    # Same reading (no movement) is a real zero sale, kept so a
                    # second entry can be recorded without a greater-than-zero error.
                    if liters > 0:
                        returned = _poured_back_liters(
                            request.form.get(f'returned_{machine.id}'),
                            machine.name,
                            liters,
                        )
                        sale_liters = liters - returned
                    else:
                        returned = _poured_back_liters(
                            request.form.get(f'returned_{machine.id}'),
                            machine.name,
                            0.0,
                        )
                        sale_liters = 0.0
                    segment_liters += liters
                    machine_sales.append({
                        'machine': machine,
                        'opening': opening,
                        'closing': closing,
                        'liters': liters,
                        'returned': returned,
                        'sale_liters': sale_liters,
                    })

                inventory = Inventory.query.filter_by(fuel_type_id=fuel_type.id).first()
                if not inventory:
                    raise ValueError(f'No inventory record for {fuel_type.name}.')

                stock_delta = 0.0
                day_liters_before = 0.0
                touched_readings = []
                for machine in machines:
                    for existing in MeterReading.query.filter_by(
                        machine_id=machine.id,
                        reading_date=sale_day,
                    ).all():
                        if existing.liters_sold is not None:
                            day_liters_before += float(existing.liters_sold)

                def _near(a, b):
                    return abs(float(a) - float(b)) < 0.01

                saved_today = {}
                for item in machine_sales:
                    saved_today[item['machine'].id] = (
                        MeterReading.query
                        .filter_by(machine_id=item['machine'].id, reading_date=sale_day)
                        .order_by(MeterReading.id.asc())
                        .all()
                    )

                # A zero sale has opening = closing, so the next segment's opening
                # is the same number. Treat that as a new row when any machine
                # is continuing from a real sale, or the rate has changed.
                new_segment_save = False
                for item in machine_sales:
                    rows = saved_today[item['machine'].id]
                    latest_row = rows[-1] if rows else None
                    if latest_row is None or latest_row.closing_reading is None:
                        continue
                    if not _near(item['opening'], latest_row.closing_reading):
                        continue
                    moved = not _near(latest_row.opening_reading, latest_row.closing_reading)
                    rate_differs = (
                        latest_row.sale_rate is not None
                        and not _near(latest_row.sale_rate, rate)
                    )
                    if moved or rate_differs:
                        new_segment_save = True
                        break

                for item in machine_sales:
                    machine = item['machine']
                    opening = item['opening']
                    closing = item['closing']
                    liters = item['liters']
                    returned = item['returned']
                    sale_liters = item['sale_liters']

                    readings = saved_today[machine.id]
                    latest = readings[-1] if readings else None

                    match = next(
                        (r for r in readings if _near(opening, r.opening_reading)),
                        None,
                    )
                    starts_next = (
                        new_segment_save
                        and latest is not None
                        and latest.closing_reading is not None
                        and _near(opening, latest.closing_reading)
                    )
                    if starts_next:
                        match = None

                    if match is not None:
                        # Re-edit an existing segment (same opening)
                        old_liters = float(match.liters_sold or 0)
                        match.closing_reading = closing
                        match.liters_sold = sale_liters
                        match.liters_returned = returned
                        match.closed_by = current_user.id
                        match.closed_at = datetime.utcnow()
                        match.fuel_type_id = fuel_type.id
                        if match.sale_rate is None:
                            match.sale_rate = rate
                        # Keep existing sale_rate on re-edit so a later price
                        # change does not rewrite earlier same-day liters.
                        stock_delta += sale_liters - old_liters
                        touched_readings.append(match)
                    elif latest and latest.closing_reading is not None and _near(
                        opening, latest.closing_reading
                    ):
                        # Next segment after price change — append
                        row = stamp_agency(MeterReading(
                            machine_id=machine.id,
                            dispenser_nozzle_id=machine.name,
                            fuel_type_id=fuel_type.id,
                            opening_reading=opening,
                            closing_reading=closing,
                            liters_sold=sale_liters,
                            liters_returned=returned,
                            sale_rate=rate,
                            reading_date=sale_day,
                            recorded_by=current_user.id,
                            closed_by=current_user.id,
                            closed_at=datetime.utcnow(),
                        ))
                        db.session.add(row)
                        touched_readings.append(row)
                        stock_delta += sale_liters
                    elif not latest:
                        row = stamp_agency(MeterReading(
                            machine_id=machine.id,
                            dispenser_nozzle_id=machine.name,
                            fuel_type_id=fuel_type.id,
                            opening_reading=opening,
                            closing_reading=closing,
                            liters_sold=sale_liters,
                            liters_returned=returned,
                            sale_rate=rate,
                            reading_date=sale_day,
                            recorded_by=current_user.id,
                            closed_by=current_user.id,
                            closed_at=datetime.utcnow(),
                        ))
                        db.session.add(row)
                        touched_readings.append(row)
                        stock_delta += sale_liters
                    else:
                        last_close = float(latest.closing_reading or latest.opening_reading)
                        raise ValueError(
                            f'{machine.name}: to add next segment after a price change, '
                            f'set Opening to last closing ({last_close:.2f}). '
                            f'To edit a segment, keep its Opening reading.'
                        )

                available = float(inventory.current_stock_liters)
                if stock_delta > available + 0.0001:
                    raise ValueError(
                        f'Insufficient {fuel_type.name} stock. Available: {available:.2f}L, '
                        f'Additional sold: {stock_delta:.2f}L.'
                    )

                inventory.current_stock_liters = available - stock_delta
                db.session.flush()
                for reading in touched_readings:
                    sold = float(reading.liters_sold or 0)
                    if sold <= 0.0001:
                        reverse_consumptions(SOURCE_METER, reading.id)
                        reading.cogs_total = 0
                        continue
                    try:
                        reading.cogs_total = consume_fifo(
                            qty=sold,
                            source_type=SOURCE_METER,
                            source_id=reading.id,
                            fuel_type_id=fuel_type.id,
                            allow_short=True,
                        )
                    except BatchStockError as e:
                        raise ValueError(str(e)) from e
                db.session.commit()

                day_liters_after = day_liters_before + stock_delta
                sale_liters_total = sum(item['sale_liters'] for item in machine_sales)
                returned_total = sum(item['returned'] for item in machine_sales)
                amount = sale_liters_total * rate
                returned_note = (
                    f' Poured back {returned_total:.2f}L.'
                    if returned_total > 0.0001 else ''
                )
                flash(
                    f'{fuel_type.name} meter segment saved for {sale_day}: '
                    f'meter {segment_liters:.2f}L, sale {sale_liters_total:.2f}L '
                    f'@ PKR {rate:,.2f} (PKR {amount:,.2f}).{returned_note} '
                    f'Day sale {day_liters_after:.2f}L. Inventory adjusted by {stock_delta:.2f}L.',
                    'success'
                )
            except ValueError as e:
                db.session.rollback()
                flash(str(e), 'danger')

            return _sales_redirect()

        # ---------- Edit one meter segment ----------
        if action == 'edit_meter_sale':
            try:
                reading_id = int(request.form.get('reading_id') or 0)
            except (TypeError, ValueError):
                reading_id = 0
            reading = MeterReading.query.get(reading_id) if reading_id else None
            if not reading:
                flash('Meter sale not found.', 'danger')
                return _sales_redirect()
            require_agency_access(reading)

            sale_day = parse_form_date(request.form.get('entry_date'), reading.reading_date)
            try:
                opening = float(request.form.get('opening_reading') or 0)
                closing = float(request.form.get('closing_reading') or 0)
                rate_raw = (request.form.get('sale_rate') or '').strip()
                rate = float(rate_raw) if rate_raw else float(reading.sale_rate or 0)
                if opening < 0 or closing < 0:
                    raise ValueError('Readings cannot be negative.')
                if closing < opening:
                    raise ValueError('Closing reading cannot be less than the opening reading.')
                if rate <= 0:
                    raise ValueError('Sale rate must be greater than zero.')
            except (TypeError, ValueError) as e:
                flash(str(e) if str(e) else 'Invalid meter reading.', 'danger')
                return _sales_redirect()

            liters = closing - opening
            try:
                returned = _poured_back_liters(
                    request.form.get('liters_returned'),
                    'This reading',
                    liters,
                )
            except ValueError as e:
                flash(str(e), 'danger')
                return _sales_redirect()
            sale_liters = liters - returned

            inventory = apply_agency_filter(
                Inventory.query.filter_by(fuel_type_id=reading.fuel_type_id),
                Inventory,
            ).first()
            if not inventory:
                flash('No inventory record for this fuel.', 'danger')
                return _sales_redirect()

            old_date = reading.reading_date
            chain = _linked_meter_chain(reading, opening, closing)
            stock_delta = 0.0
            chain_sale = []
            for index, (row, new_open, new_close) in enumerate(chain):
                gap = new_close - new_open
                row_returned = returned if index == 0 else float(row.liters_returned or 0)
                if row_returned - gap > 0.0001:
                    name = row.machine.name if row.machine else 'A later reading'
                    flash(
                        f'{name}: poured-back liters ({row_returned:.3f}) '
                        f'cannot be more than the meter liters ({gap:.3f}).',
                        'danger',
                    )
                    return _sales_redirect()
                new_sale = gap - row_returned
                chain_sale.append(new_sale)
                stock_delta += new_sale - float(row.liters_sold or 0)
            available = float(inventory.current_stock_liters or 0)
            if stock_delta > available + 0.0001:
                flash(
                    f'Insufficient stock. Available {available:.2f} L, '
                    f'extra liters {stock_delta:.2f} L.',
                    'danger',
                )
                return _sales_redirect()

            touched_days = {old_date, sale_day}
            try:
                for index, (row, new_open, new_close) in enumerate(chain):
                    old_liters = float(row.liters_sold or 0)
                    new_liters = chain_sale[index]
                    touched_days.add(row.reading_date)
                    row.opening_reading = new_open
                    row.closing_reading = new_close
                    row.liters_sold = new_liters
                    row.closed_by = current_user.id
                    row.closed_at = datetime.utcnow()
                    if index == 0:
                        row.liters_returned = returned
                        row.sale_rate = rate
                        row.reading_date = sale_day
                        touched_days.add(sale_day)
                    if abs(new_liters - old_liters) > 0.0001:
                        db.session.flush()
                        if new_liters <= 0.0001:
                            reverse_consumptions(SOURCE_METER, row.id)
                            row.cogs_total = 0
                        else:
                            row.cogs_total = consume_fifo(
                                qty=new_liters,
                                source_type=SOURCE_METER,
                                source_id=row.id,
                                fuel_type_id=row.fuel_type_id,
                                allow_short=True,
                            )
                if abs(stock_delta) > 0.0001:
                    inventory.current_stock_liters = available - stock_delta
                db.session.flush()
                _refresh_till_chain(touched_days)
                db.session.commit()
            except BatchStockError as e:
                db.session.rollback()
                flash(str(e), 'danger')
                return _sales_redirect()

            fuel_name = reading.fuel_type.name if reading.fuel_type else 'Fuel'
            linked = len(chain) - 1
            linked_note = f' {linked} later meter reading{"s" if linked != 1 else ""} moved with it.' if linked else ''
            returned_note = (
                f' Poured back {returned:.2f} L.'
                if returned > 0.0001 else ''
            )
            flash(
                f'{fuel_name} meter sale updated for {sale_day}: '
                f'meter {liters:.2f} L, sale {sale_liters:.2f} L '
                f'@ PKR {rate:,.2f} (PKR {sale_liters * rate:,.2f}).{returned_note} '
                f'Stock adjusted by {stock_delta:.2f} L.{linked_note}',
                'success',
            )
            return _sales_redirect()

        # ---------- Item sale (paid / unpaid) ----------
        if action == 'credit_sale':
            customer_id = (request.form.get('customer_id') or '').strip() or None
            item_key = (request.form.get('item_key') or '').strip()
            qty_raw = request.form.get('liters')
            discount_raw = request.form.get('discount')
            remarks = (request.form.get('remarks') or '').strip() or None
            payment_status = request.form.get('payment_status', 'unpaid')
            if payment_status not in ('paid', 'unpaid'):
                payment_status = 'unpaid'
            amount_paid_raw = request.form.get('amount_paid')
            sale_day = parse_form_date(request.form.get('entry_date'), today)

            if not item_key or not qty_raw:
                flash('Item and quantity are required.', 'danger')
                return _sales_redirect()

            is_fuel_sale = item_key.startswith('fuel:')
            is_shop_sale = item_key.startswith('item:')

            if is_fuel_sale and not customer_id:
                flash('Customer is required for petrol/diesel sales (walk-in not allowed).', 'danger')
                return _sales_redirect()

            if is_shop_sale and not customer_id:
                payment_status = 'paid'

            try:
                qty_val = float(qty_raw)
                if qty_val <= 0:
                    raise ValueError('Quantity must be greater than zero.')
            except ValueError as e:
                flash(f'Invalid sale input: {e}', 'danger')
                return _sales_redirect()

            customer = Customer.query.get(customer_id) if customer_id else None
            if customer_id and not customer:
                flash('Customer not found.', 'danger')
                return _sales_redirect()
            if customer:
                require_agency_access(customer)

            fuel_type = None
            other_item = None
            rate = None
            item_label = ''
            stock_note = 'stock updated'

            if is_fuel_sale:
                fuel_type = FuelType.query.get(item_key.split(':', 1)[1])
                if not fuel_type:
                    flash('Fuel type not found.', 'danger')
                    return _sales_redirect()
                require_agency_access(fuel_type)
                rate = _fuel_rate(fuel_type.id, as_of_date=datetime_from_date(sale_day))
                item_label = fuel_type.name
                if not rate:
                    flash(f'No active price for {fuel_type.name}.', 'danger')
                    return _sales_redirect()
                # Fuel credit is customer-ledger only — tank stock is taken by meter sale.
                stock_note = 'ledger only (tank via meter)'
            elif is_shop_sale:
                other_item = OtherItem.query.get(item_key.split(':', 1)[1])
                if not other_item:
                    flash('Shop item not found.', 'danger')
                    return _sales_redirect()
                require_agency_access(other_item)
                rate = float(other_item.sale_price or 0)
                item_label = other_item.display_name()
                if rate <= 0:
                    flash(f'No sale price for {item_label}. Set price first.', 'danger')
                    return _sales_redirect()

                is_ft = other_item.tracks_liters()
                if is_ft:
                    available = float(other_item.liters or 0)
                    if available + 0.0001 < qty_val:
                        flash(
                            f'Insufficient stock for {item_label}. '
                            f'Available: {available:.2f}L, requested: {qty_val:.2f}L.',
                            'danger',
                        )
                        return _sales_redirect()
                    other_item.liters = available - qty_val
                    stock_note = f'stock −{qty_val:.2f}L (left {float(other_item.liters):.2f}L)'
                else:
                    qty_units = int(round(qty_val))
                    if qty_units < 1:
                        flash('Shop item quantity must be at least 1.', 'danger')
                        return _sales_redirect()
                    available = int(other_item.quantity or 0)
                    if available < qty_units:
                        flash(
                            f'Insufficient stock for {item_label}. Available: {available}, requested: {qty_units}.',
                            'danger'
                        )
                        return _sales_redirect()
                    other_item.quantity = available - qty_units
                    qty_val = float(qty_units)
                    stock_note = f'stock −{qty_units} (left {other_item.quantity})'
            else:
                flash('Invalid item selection.', 'danger')
                return _sales_redirect()

            # Round to 2 dp so backend totals match what the sale form displays.
            gross = round(qty_val * rate, 2)
            amount_raw = (request.form.get('amount') or '').strip()
            try:
                # Optional billed total override (e.g. rounding). Else use discount.
                if amount_raw:
                    amount = round(float(amount_raw), 2)
                    if amount <= 0:
                        raise ValueError('Total amount must be greater than zero.')
                    # Billed total may differ from qty×rate (rounding up/down).
                    discount = round(max(gross - amount, 0.0), 2)
                else:
                    discount = float(discount_raw or 0)
                    if discount < 0:
                        raise ValueError('Discount cannot be negative.')
                    if discount > gross:
                        raise ValueError(
                            f'Discount PKR {discount:,.2f} cannot exceed sale total PKR {gross:,.2f}.'
                        )
                    amount = round(max(gross - discount, 0.0), 2)
            except (TypeError, ValueError) as e:
                flash(f'Invalid total/discount: {e}', 'danger')
                return _sales_redirect()

            # Resolve cash paid now (paid / unpaid only; paid may include overpayment)
            overpayment = 0.0
            try:
                if payment_status == 'paid':
                    if amount_paid_raw not in (None, ''):
                        cash_received = float(amount_paid_raw)
                        if cash_received < 0:
                            raise ValueError('Amount paid cannot be negative.')
                        # Allow a 1-paisa rounding tolerance (qty × rate float precision).
                        if cash_received < amount - 0.01:
                            raise ValueError(
                                'For Paid, cash must be at least the sale total. '
                                'Use Unpaid if the customer is not paying now.'
                            )
                        cash_received = max(cash_received, amount)
                    else:
                        cash_received = amount
                else:
                    cash_received = 0.0
            except (TypeError, ValueError) as e:
                flash(f'Invalid amount paid: {e}', 'danger')
                return _sales_redirect()

            amount_paid = min(cash_received, amount)
            overpayment = max(cash_received - amount, 0.0)
            credit_amt = max(amount - amount_paid, 0.0)
            payment_status = _payment_status(amount, amount_paid)

            if overpayment > 0:
                if not customer:
                    flash('Customer is required when cash paid exceeds the sale total.', 'danger')
                    return _sales_redirect()

            if credit_amt > 0:
                if not customer:
                    flash('Customer is required when any amount is on credit.', 'danger')
                    return _sales_redirect()
                if customer.credit_limit is not None:
                    projected = float(customer.current_balance_due) + credit_amt
                    if projected > float(customer.credit_limit):
                        flash(
                            f"Exceeds credit limit of PKR {float(customer.credit_limit):,.2f}.",
                            'danger'
                        )
                        return _sales_redirect()

            cs = stamp_agency(CreditSale(
                customer_id=customer.id if customer else None,
                fuel_type_id=fuel_type.id if fuel_type else None,
                other_item_id=other_item.id if other_item else None,
                sale_date=sale_day,
                liters=qty_val,
                rate=rate,
                amount=amount,
                discount=discount,
                amount_paid=amount_paid,
                overpayment=overpayment,
                entry_type='sale',
                payment_status=payment_status,
                remarks=remarks,
                recorded_by=current_user.id
            ))
            db.session.add(cs)
            db.session.flush()
            # Shop/FT decrease stock + FIFO; fuel credit is ledger-only (meter owns tank).
            if other_item:
                try:
                    cs.cogs_total = consume_fifo(
                        qty=qty_val,
                        source_type=SOURCE_CREDIT,
                        source_id=cs.id,
                        other_item_id=other_item.id,
                        allow_short=True,
                    )
                except BatchStockError as e:
                    db.session.rollback()
                    flash(str(e), 'danger')
                    return _sales_redirect()


            cleared_due = 0.0
            advance_amt = 0.0
            if overpayment > 0 and customer:
                # Recalc after sale so we know current due before applying overpay
                recalculate_customer_balance(customer)
                cleared_due, advance_amt = _apply_sale_overpayment(
                    customer, overpayment, sale_day, item_label, current_user.id
                )
                db.session.flush()

            if customer:
                recalculate_customer_balance(customer)

            db.session.commit()

            who = customer.name if customer else 'Walk-in'
            disc_note = f', discount {discount:,.2f}' if discount > 0 else ''
            over_note = ''
            if overpayment > 0:
                parts = []
                if cleared_due > 0:
                    parts.append(f'cleared due {cleared_due:,.2f}')
                if advance_amt > 0:
                    parts.append(f'advance +{advance_amt:,.2f}')
                over_note = f' — overpay {overpayment:,.2f}' + (f' ({", ".join(parts)})' if parts else '')
            flash(
                f'Sale recorded for {who}: {item_label} — total {amount:,.2f}{disc_note} — '
                f'paid {cash_received:,.2f}, credit {credit_amt:,.2f}{over_note} — {stock_note}.',
                'success'
            )
            return _sales_redirect()

        # ---------- Customer advance / loan removed from Sales UI ----------
        if action in ('advance', 'loan'):
            flash('Advance and loan are not available on Sales. Use Customers later.', 'warning')
            return _sales_redirect()

        # ---------- Cash in hand count (journal) ----------
        if action == 'cash_count':
            amount_raw = request.form.get('cash_in_hand')
            note = (request.form.get('note') or '').strip() or None
            try:
                cash_val = float(amount_raw)
                if cash_val < 0:
                    raise ValueError('Cash cannot be negative.')
            except (TypeError, ValueError) as e:
                flash(f'Invalid cash amount: {e}', 'danger')
                return _sales_redirect()

            row = apply_agency_filter(
                DailyCashCount.query.filter_by(count_date=today), DailyCashCount
            ).first()
            if row:
                row.cash_in_hand = cash_val
                row.note = note
                row.recorded_by = current_user.id
            else:
                db.session.add(stamp_agency(DailyCashCount(
                    count_date=today,
                    cash_in_hand=cash_val,
                    note=note,
                    recorded_by=current_user.id,
                )))
            db.session.commit()
            flash(f'Cash in hand for today set to PKR {cash_val:,.2f}.', 'success')
            return _sales_redirect()

        # ---------- Edit / delete period entry (CreditSale) ----------
        if action == 'edit_entry':
            entry = CreditSale.query.get(request.form.get('entry_id'))
            if not entry:
                flash('Entry not found.', 'danger')
                return _sales_redirect()
            require_agency_access(entry)
            try:
                edit_credit_sale(entry, request.form)
                db.session.commit()
                flash(f'Entry #{entry.id} updated.', 'success')
            except EntryError as e:
                db.session.rollback()
                flash(str(e), 'danger')
            return _sales_redirect()

        if action == 'delete_entry':
            entry = CreditSale.query.get(request.form.get('entry_id'))
            if not entry:
                flash('Entry not found.', 'danger')
                return _sales_redirect()
            require_agency_access(entry)
            try:
                label = f'{entry.entry_type} #{entry.id}'
                delete_credit_sale(entry)
                db.session.commit()
                flash(f'Deleted {label}. Balance and stock recalculated.', 'success')
            except EntryError as e:
                db.session.rollback()
                flash(str(e), 'danger')
            return _sales_redirect()

        flash('Unknown action.', 'danger')
        return _sales_redirect()

    # GET
    fuel_types = apply_agency_filter(FuelType.query, FuelType, include_shared=True).order_by(FuelType.name.asc()).all()
    fuel_prices = {ft.id: _fuel_rate(ft.id) or 0.0 for ft in fuel_types}
    machines_by_fuel = {ft.id: _machines_for_fuel(ft.id) for ft in fuel_types}

    today_readings = {}
    for r in (
        apply_agency_filter(MeterReading.query.filter_by(reading_date=today), MeterReading)
        .order_by(MeterReading.id.asc())
        .all()
    ):
        if r.machine_id:
            # Keep latest segment per machine for form prefill
            today_readings[r.machine_id] = r

    customers = apply_agency_filter(Customer.query, Customer).order_by(Customer.name.asc()).all()
    shop_items = (
        apply_agency_filter(OtherItem.query, OtherItem)
        .order_by(OtherItem.category.asc(), OtherItem.name.asc())
        .all()
    )

    stats = compute_period_stats(
        start, end, _models_ns(),
        include_opening_credit=False,
    )

    day_cash = apply_agency_filter(
        DailyCashCount.query.filter_by(count_date=today), DailyCashCount
    ).first()

    entries_page = request.args.get('page', 1)
    entry_type = (request.args.get('entry_type') or 'all').strip().lower()
    if entry_type not in {'all', 'sale', 'advance', 'loan', 'payment'}:
        entry_type = 'all'
    search_q = (request.args.get('search') or '').strip().lower()

    editable_entries = [
        e for e in stats['entries']
        if (getattr(e, 'entry_type', None) or 'sale').lower() != 'opening'
    ]
    if entry_type != 'all':
        editable_entries = [
            e for e in editable_entries
            if (getattr(e, 'entry_type', None) or 'sale').lower() == entry_type
        ]
    if search_q:
        def _sale_match(e):
            cust = getattr(e, 'customer', None)
            cust_name = (cust.name if cust else '') or ''
            blob = ' '.join([
                str(getattr(e, 'id', '') or ''),
                cust_name,
                str(getattr(e, 'item_name', '') or ''),
                str(getattr(e, 'entry_type', '') or ''),
                str(getattr(e, 'payment_status', '') or ''),
                str(getattr(e, 'remarks', '') or ''),
            ]).lower()
            return search_q in blob
        editable_entries = [e for e in editable_entries if _sale_match(e)]

    editable_entries.sort(
        key=lambda e: (
            getattr(e, 'created_at', None) or datetime.min,
            getattr(e, 'sale_date', None) or datetime.min.date(),
            getattr(e, 'id', 0) or 0,
        ),
        reverse=True,
    )
    period_entries, entries_pagination = paginate(editable_entries, entries_page, PER_PAGE)

    sale_overs = infer_sale_overpayments(stats['entries'], stats.get('payments'))
    price_bands = build_sales_price_bands(stats)
    price_band_days, price_pagination = paginate(
        price_bands.days, request.args.get('price_page', 1), 5,
    )
    from app.charts_data import sales_listing_series

    return render_template(
        'sales/index.html',
        fuel_types=fuel_types,
        fuel_prices=fuel_prices,
        machines_by_fuel=machines_by_fuel,
        today_readings=today_readings,
        customers=customers,
        shop_items=shop_items,
        stats=stats,
        price_bands=price_bands,
        price_band_days=price_band_days,
        price_pagination=price_pagination,
        period_entries=period_entries,
        entries_pagination=entries_pagination,
        sale_overs=sale_overs,
        chart_series=sales_listing_series(stats),
        period=period,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        period_choices=PERIOD_CHOICES,
        today=today.isoformat() if hasattr(today, 'isoformat') else today,
        day_cash=day_cash,
        entry_type=entry_type,
        search=search_q,
    )


@sales_bp.route('/meters', methods=['GET', 'POST'])
@login_required
def meters():
    """Full meter-reading log. Period defaults to all time; Today is the working date."""
    if request.method == 'POST':
        return index()

    args = request.args.to_dict()
    if not (args.get('period') or '').strip():
        args['period'] = 'all'
    period, start, end = parse_period(args, default_period='all')
    search_q = (request.args.get('search') or '').strip()
    fuel = (request.args.get('fuel') or 'all').strip().lower()
    if fuel not in ('all', 'petrol', 'diesel'):
        fuel = 'all'
    rows = _load_meter_rows(start, end, search_q, '' if fuel == 'all' else fuel)
    total_liters = 0.0
    total_returned = 0.0
    total_sale = 0.0
    pour_rows = []
    for row in rows:
        liters = float(row.liters_sold or 0)
        returned = float(row.liters_returned or 0)
        rate = float(row.sale_rate or 0)
        total_liters += liters
        total_returned += returned
        total_sale += liters * rate
        if returned > 0.0001:
            pour_rows.append(row)
    page_rows, meter_pagination = paginate(rows, request.args.get('page', 1), 50)
    return render_template(
        'sales/meters.html',
        meter_rows=page_rows,
        meter_pagination=meter_pagination,
        total_liters=total_liters,
        total_returned=total_returned,
        total_sale=total_sale,
        pour_rows=pour_rows,
        period=period,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        period_choices=PERIOD_CHOICES,
        search=search_q,
        fuel=fuel,
    )


@sales_bp.route('/api/meter-openings', methods=['GET'])
@login_required
def meter_openings():
    """Opening for a sale date is that day's saved opening, or the previous closing."""
    sale_day = parse_form_date(request.args.get('date'), _today())
    machines = (
        apply_agency_filter(Machine.query.filter_by(is_active=True), Machine)
        .order_by(Machine.name.asc())
        .all()
    )
    payload = []
    for machine in machines:
        same_day = (
            apply_agency_filter(
                MeterReading.query.filter_by(machine_id=machine.id, reading_date=sale_day),
                MeterReading,
            )
            .order_by(MeterReading.id.desc())
            .first()
        )
        prior = (
            apply_agency_filter(
                MeterReading.query.filter(
                    MeterReading.machine_id == machine.id,
                    MeterReading.reading_date < sale_day,
                    MeterReading.closing_reading.isnot(None),
                ),
                MeterReading,
            )
            .order_by(MeterReading.reading_date.desc(), MeterReading.id.desc())
            .first()
        )
        opening = None
        closing = None
        if same_day is not None and same_day.closing_reading is not None:
            # Next reading on this date starts where the last one closed.
            opening = float(same_day.closing_reading)
        elif same_day is not None:
            opening = float(same_day.opening_reading or 0)
        elif prior is not None and prior.closing_reading is not None:
            opening = float(prior.closing_reading)
        payload.append({
            'id': machine.id,
            'opening': opening,
            'closing': closing,
            'locked': False,
        })
    return jsonify({'ok': True, 'date': sale_day.isoformat(), 'machines': payload})


# ---------- Quick-add APIs (dropdown "Add new") ----------

@sales_bp.route('/api/quick/customer', methods=['POST'])
@login_required
def quick_customer():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    phone = (data.get('phone') or '').strip() or None
    if not name:
        return jsonify({'ok': False, 'error': 'Name is required'}), 400
    customer = Customer(name=name, phone=phone, current_balance_due=0)
    stamp_agency(customer)
    db.session.add(customer)
    db.session.commit()
    label = f"{customer.name}{' · ' + customer.phone if customer.phone else ''} (Due: PKR 0.00)"
    return jsonify({'ok': True, 'id': customer.id, 'text': label, 'phone': customer.phone or ''})


@sales_bp.route('/api/quick/fuel', methods=['POST'])
@login_required
def quick_fuel():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'Fuel name is required'}), 400
    for ft in apply_agency_filter(FuelType.query, FuelType, include_shared=True).all():
        if ft.name.lower() == name.lower():
            return jsonify({'ok': True, 'id': ft.id, 'text': ft.name, 'rate': _fuel_rate(ft.id) or 0})
    fuel = FuelType(name=name, unit='Liter')
    stamp_agency(fuel)
    db.session.add(fuel)
    db.session.flush()
    db.session.add(stamp_agency(Inventory(
        fuel_type_id=fuel.id, current_stock_liters=0, reorder_threshold=0
    )))
    db.session.commit()
    return jsonify({'ok': True, 'id': fuel.id, 'text': fuel.name, 'rate': 0})


@sales_bp.route('/api/quick/item', methods=['POST'])
@login_required
def quick_item():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    try:
        sale_price = float(data.get('sale_price') or 0)
    except (TypeError, ValueError):
        sale_price = 0
    if not name:
        return jsonify({'ok': False, 'error': 'Item name is required'}), 400
    item = OtherItem(
        category='other',
        name=name,
        sale_price=sale_price,
        cost_price=0,
        quantity=0,
    )
    stamp_agency(item)
    db.session.add(item)
    db.session.commit()
    text = f"Other — {item.display_name()} (PKR {sale_price:,.2f}) · 0 left"
    return jsonify({
        'ok': True,
        'id': item.id,
        'value': f'item:{item.id}',
        'text': text,
        'rate': sale_price,
    })


@sales_bp.route('/api/quick/machine', methods=['POST'])
@login_required
def quick_machine():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    raw_fuel = data.get('fuel_type_id')
    if isinstance(raw_fuel, (list, tuple)):
        raw_fuel = raw_fuel[0] if raw_fuel else None
    try:
        fuel_type_id = int(raw_fuel or 0)
    except (TypeError, ValueError):
        fuel_type_id = 0
    if not name or not fuel_type_id:
        return jsonify({'ok': False, 'error': 'Machine name and fuel type are required'}), 400
    # Same scope as Meter Sale dropdown (agency + shared catalog fuels)
    fuel = apply_agency_filter(
        FuelType.query.filter_by(id=fuel_type_id),
        FuelType,
        include_shared=True,
    ).first()
    if not fuel:
        return jsonify({'ok': False, 'error': 'Fuel type not found'}), 404
    require_agency_access(fuel)
    if apply_agency_filter(Machine.query.filter_by(name=name), Machine).first():
        return jsonify({'ok': False, 'error': 'Machine name already exists'}), 400
    machine = Machine(name=name, fuel_type_id=fuel.id, is_active=True)
    stamp_agency(machine)
    db.session.add(machine)
    db.session.commit()
    return jsonify({
        'ok': True,
        'id': machine.id,
        'text': machine.name,
        'name': machine.name,
        'fuel_type_id': fuel.id,
    })
