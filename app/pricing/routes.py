from flask import render_template, redirect, url_for, flash, request
from flask_login import login_required, current_user
from app.pricing import pricing_bp
from app.models import db, FuelType, FuelPrice, OtherItem, ItemPriceLog
from app.tenancy import apply_agency_filter, require_agency_access, stamp_agency
from app.utils import parse_form_datetime, fuel_rate_for, business_today
from datetime import datetime
from app.pricing.service import (
    fuel_price_window_end,
    item_price_window_end,
    latest_item_price_log,
    refresh_customers_and_till,
    retarget_fuel_price,
    retarget_item_price,
)


@pricing_bp.route('/', methods=['GET', 'POST'])
@login_required
def index():
    if request.method == 'POST':
        item_key = (request.form.get('item_key') or '').strip()
        new_price = request.form.get('price')
        effective_at = parse_form_datetime(request.form.get('effective_at'))
        effective = effective_at.date()

        if not item_key or not new_price:
            flash('Item and price are required.', 'danger')
            return redirect(url_for('pricing.index'))

        try:
            price_val = float(new_price)
            if price_val <= 0:
                raise ValueError('Price must be greater than zero.')
        except ValueError as e:
            flash(f'Invalid price value: {e}', 'danger')
            return redirect(url_for('pricing.index'))

        if item_key.startswith('fuel:'):
            fuel_type_id = item_key.split(':', 1)[1]
            fuel_type = FuelType.query.get(fuel_type_id)
            if not fuel_type:
                flash('Selected fuel type does not exist.', 'danger')
                return redirect(url_for('pricing.index'))
            require_agency_access(fuel_type)

            db.session.add(stamp_agency(FuelPrice(
                fuel_type_id=fuel_type.id,
                price_per_liter=price_val,
                effective_date=effective,
                effective_at=effective_at,
                updated_by=current_user.id,
                created_at=datetime.utcnow(),
            )))
            db.session.commit()
            flash(
                f"Updated price for {fuel_type.name} to PKR {price_val:,.2f}/{fuel_type.unit} "
                f"from {effective_at.strftime('%Y-%m-%d %H:%M')} onward.",
                'success',
            )
            return redirect(url_for('pricing.index'))

        if item_key.startswith('item:'):
            item_id = item_key.split(':', 1)[1]
            shop_item = OtherItem.query.get(item_id)
            if not shop_item:
                flash('Selected inventory item does not exist.', 'danger')
                return redirect(url_for('pricing.index'))
            require_agency_access(shop_item)

            # Same product = same category + company + type (each has its own price).
            query = apply_agency_filter(
                OtherItem.query.filter_by(category=shop_item.category), OtherItem
            )
            if shop_item.company:
                query = query.filter_by(company=shop_item.company)
            else:
                query = query.filter(OtherItem.company.is_(None))
            if shop_item.item_type:
                query = query.filter_by(item_type=shop_item.item_type)
            else:
                query = query.filter(OtherItem.item_type.is_(None))
            if shop_item.category == 'other':
                query = query.filter_by(name=shop_item.name)

            updated = 0
            for item in query.all():
                item.sale_price = price_val
                db.session.add(stamp_agency(ItemPriceLog(
                    other_item_id=item.id,
                    sale_price=price_val,
                    cost_price=item.cost_price,
                    effective_date=effective,
                    updated_by=current_user.id,
                    created_at=effective_at,
                )))
                updated += 1

            db.session.commit()
            label = shop_item.display_name()
            flash(
                f"Updated sale price for {label} to PKR {price_val:,.2f} "
                f"from {effective_at.strftime('%Y-%m-%d %H:%M')} "
                f"({updated} stock row{'s' if updated != 1 else ''}).",
                'success'
            )
            return redirect(url_for('pricing.index'))

        flash('Invalid item selection.', 'danger')
        return redirect(url_for('pricing.index'))

    # GET
    fuel_types = apply_agency_filter(FuelType.query, FuelType, include_shared=True).order_by(FuelType.name.asc()).all()
    shop_items = apply_agency_filter(OtherItem.query, OtherItem).order_by(
        OtherItem.category.asc(), OtherItem.name.asc()
    ).all()

    current_fuel_prices = {}
    for ft in fuel_types:
        current_fuel_prices[ft.id] = fuel_rate_for(ft.id, FuelPrice) or 0.0

    # Unified price history (fuel + shop items)
    price_history = []
    for record in apply_agency_filter(FuelPrice.query, FuelPrice).order_by(
        FuelPrice.effective_date.desc(),
        FuelPrice.created_at.desc(),
    ).limit(100).all():
        at = record.effective_at or record.created_at
        price_history.append({
            'kind': 'fuel',
            'id': record.id,
            'category': 'fuel',
            'item_name': record.fuel_type.name,
            'price': float(record.price_per_liter),
            'unit': record.fuel_type.unit,
            'updated_by': record.updater.name if record.updater else '-',
            'logged_at': record.created_at,
            'effective_date': record.effective_date,
            'effective_at': at,
        })

    for record in apply_agency_filter(ItemPriceLog.query, ItemPriceLog).order_by(
        ItemPriceLog.created_at.desc()
    ).limit(100).all():
        eff = record.effective_date
        if eff is None and record.created_at:
            eff = record.created_at.date() if hasattr(record.created_at, 'date') else record.created_at
        at = record.created_at
        if eff and at is None:
            at = datetime.combine(eff, datetime.min.time())
        price_history.append({
            'kind': 'item',
            'id': record.id,
            'category': record.item.category if record.item else 'other',
            'item_name': record.item.display_name() if record.item else 'Unknown',
            'price': float(record.sale_price),
            'unit': 'L' if (record.item and record.item.tracks_liters()) else 'unit',
            'updated_by': record.updater.name if record.updater else '-',
            'logged_at': record.created_at,
            'effective_date': eff,
            'effective_at': at,
        })

    price_history.sort(
        key=lambda r: (
            r.get('effective_at') or datetime.min,
            r['logged_at'] or datetime.min,
        ),
        reverse=True,
    )

    search_q = (request.args.get('search') or '').strip().lower()
    if search_q:
        price_history = [
            r for r in price_history
            if search_q in (r.get('item_name') or '').lower()
            or search_q in (r.get('category') or '').lower()
            or search_q in (r.get('updated_by') or '').lower()
        ]
        shop_items = [
            i for i in shop_items
            if search_q in (i.name or '').lower()
            or search_q in (i.category or '').lower()
            or search_q in (i.company or '').lower()
        ]

    clock = datetime.utcnow().replace(second=0, microsecond=0)
    now_local = datetime.combine(business_today(), clock.time())
    return render_template(
        'pricing/index.html',
        fuel_types=fuel_types,
        shop_items=shop_items,
        current_fuel_prices=current_fuel_prices,
        price_history=price_history[:100],
        today=business_today().isoformat(),
        now_local=now_local.strftime('%Y-%m-%dT%H:%M'),
        search=search_q,
    )


def _price_value(raw):
    price_val = float(raw or 0)
    if price_val <= 0:
        raise ValueError('Price must be greater than zero.')
    return price_val


@pricing_bp.route('/fuel/<int:price_id>/edit', methods=['POST'])
@login_required
def edit_fuel_price(price_id):
    """Correct a fuel price that was saved with the wrong amount or time."""
    record = FuelPrice.query.get_or_404(price_id)
    require_agency_access(record)
    try:
        price_val = _price_value(request.form.get('price'))
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('pricing.index'))

    effective_at = parse_form_datetime(request.form.get('effective_at'))
    old_rate = float(record.price_per_liter or 0)
    old_day = record.effective_date
    end_day = fuel_price_window_end(record)

    record.price_per_liter = price_val
    record.effective_at = effective_at
    record.effective_date = effective_at.date()
    record.updated_by = current_user.id

    start_day = old_day or effective_at.date()
    if effective_at.date() < start_day:
        start_day = effective_at.date()
    moved = retarget_fuel_price(record, old_rate, price_val, start_day, end_day)
    refresh_customers_and_till(moved['customers'], moved['days'])
    db.session.commit()
    flash(
        f"Updated {record.fuel_type.name} price to PKR {price_val:,.2f}. "
        f"{moved['meters']} meter row(s) and {moved['sales']} credit sale(s) now use it.",
        'success',
    )
    return redirect(url_for('pricing.index'))


@pricing_bp.route('/item-log/<int:log_id>/edit', methods=['POST'])
@login_required
def edit_item_price_log(log_id):
    """Correct an inventory sale price that was logged by mistake."""
    log = ItemPriceLog.query.get_or_404(log_id)
    require_agency_access(log)
    item = log.item
    if item is None:
        flash('That price is not linked to an item.', 'danger')
        return redirect(url_for('pricing.index'))
    try:
        price_val = _price_value(request.form.get('price'))
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('pricing.index'))

    effective_at = parse_form_datetime(request.form.get('effective_at'))
    old_rate = float(log.sale_price or 0)
    old_day = log.effective_date
    end_day = item_price_window_end(log)

    log.sale_price = price_val
    log.effective_date = effective_at.date()
    log.updated_by = current_user.id
    if latest_item_price_log(item) is None or latest_item_price_log(item).id == log.id:
        item.sale_price = price_val

    start_day = old_day or effective_at.date()
    if effective_at.date() < start_day:
        start_day = effective_at.date()
    moved = retarget_item_price(log, old_rate, price_val, start_day, end_day)
    refresh_customers_and_till(moved['customers'], moved['days'])
    db.session.commit()
    flash(
        f"Updated {item.display_name()} sale price to PKR {price_val:,.2f}. "
        f"{moved['sales']} sale(s) now use it.",
        'success',
    )
    return redirect(url_for('pricing.index'))


@pricing_bp.route('/item/<int:item_id>/edit', methods=['POST'])
@login_required
def edit_item_prices(item_id):
    """Correct the cost and sale price shown for an inventory item."""
    item = OtherItem.query.get_or_404(item_id)
    require_agency_access(item)
    try:
        cost_val = float(request.form.get('cost_price') or 0)
        sale_val = _price_value(request.form.get('sale_price'))
        if cost_val < 0:
            raise ValueError('Cost cannot be negative.')
    except ValueError as e:
        flash(str(e), 'danger')
        return redirect(url_for('pricing.index'))

    old_sale = float(item.sale_price or 0)
    item.cost_price = cost_val
    item.sale_price = sale_val
    log = latest_item_price_log(item)
    moved = {'sales': 0, 'customers': set(), 'days': set()}
    if log is not None and abs(float(log.sale_price or 0) - old_sale) <= 0.02:
        old_day = log.effective_date
        end_day = item_price_window_end(log)
        log.sale_price = sale_val
        log.cost_price = cost_val
        log.updated_by = current_user.id
        moved = retarget_item_price(log, old_sale, sale_val, old_day or business_today(), end_day)
    else:
        db.session.add(stamp_agency(ItemPriceLog(
            other_item_id=item.id,
            sale_price=sale_val,
            cost_price=cost_val,
            effective_date=business_today(),
            updated_by=current_user.id,
        )))
    refresh_customers_and_till(moved['customers'], moved['days'])
    db.session.commit()
    flash(f"Updated {item.display_name()} to cost PKR {cost_val:,.2f} and sale PKR {sale_val:,.2f}.", 'success')
    return redirect(url_for('pricing.index'))
