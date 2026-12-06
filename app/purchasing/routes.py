"""Purchasing — all purchase logs with filter, search, edit, delete, receipt."""
from datetime import datetime

from flask import render_template, redirect, url_for, flash, request
from flask_login import login_required
from sqlalchemy import or_

from app.purchasing import purchasing_bp
from app.models import db, ItemPurchaseLog, Vendor
from app.tenancy import apply_agency_filter, require_agency_access
from app.utils import (
    paginate, parse_period, PERIOD_CHOICES, parse_form_date, datetime_from_date,
    business_today,
)
from app.vendors.service import (
    resolve_vendor,
    purchase_log_total,
    delete_purchase_log_cascade,
    apply_purchase_stock_delta,
    sync_auto_payment_for_log,
    recalculate_vendor_balance,
    purchase_log_payment_status,
    normalize_purchase_payment_status,
    counts_toward_purchase_kpis,
)
from app.inventory.categories import list_active_categories

PER_PAGE = 20

STATUS_CHOICES = (
    ('all', 'All statuses'),
    ('paid', 'Paid'),
    ('unpaid', 'Unpaid'),
)


def _category_choices():
    choices = [('all', 'All categories'), ('fuel', 'Fuel')]
    for cat in list_active_categories():
        key = (cat.key or '').strip()
        if not key or key == 'fuel':
            continue
        label = (cat.name or key).strip()
        choices.append((key, label))
    known = {c[0] for c in choices}
    for key, label in (
        ('ft_mobile', 'FT Mobile Oil'),
        ('other', 'Other'),
    ):
        if key not in known:
            choices.append((key, label))
    return choices


@purchasing_bp.route('/', methods=['GET'])
@login_required
def index():
    if not request.args:
        return redirect(url_for('purchasing.index', period='all'))

    period, start, end = parse_period(request.args, default_period='all')
    category = (request.args.get('category') or 'all').strip().lower()
    status = (request.args.get('status') or 'all').strip().lower()
    if status not in dict(STATUS_CHOICES):
        status = 'all'
    search_q = (request.args.get('search') or '').strip()
    page = request.args.get('page', 1)

    from app.vendors.service import OPENING_VENDOR_NAMES, normalize_vendor_name
    from sqlalchemy import func as sa_func

    logs_q = apply_agency_filter(ItemPurchaseLog.query, ItemPurchaseLog).filter(
        ItemPurchaseLog.entry_date >= datetime.combine(start, datetime.min.time()),
        ItemPurchaseLog.entry_date <= datetime.combine(end, datetime.max.time().replace(microsecond=0)),
        # Expense→vendor settles live on vendor ledger, not Purchasing stock buys
        ItemPurchaseLog.category != 'expense_settle',
        # Opening / previous stock (no vendor) stays out of purchasing activity
        ItemPurchaseLog.vendor_id.isnot(None),
        # Named opening vendor (e.g. \"Open for previous\") also excluded
        sa_func.lower(sa_func.trim(ItemPurchaseLog.vendor)).notin_(list(OPENING_VENDOR_NAMES)),
    )

    if category and category != 'all':
        logs_q = logs_q.filter(ItemPurchaseLog.category == category)

    if search_q:
        like = f'%{search_q}%'
        logs_q = logs_q.filter(
            or_(
                ItemPurchaseLog.item_name.ilike(like),
                ItemPurchaseLog.vendor.ilike(like),
                ItemPurchaseLog.category.ilike(like),
                ItemPurchaseLog.company.ilike(like),
                ItemPurchaseLog.item_type.ilike(like),
            )
        )

    logs_q = logs_q.order_by(ItemPurchaseLog.entry_date.desc(), ItemPurchaseLog.id.desc())
    all_for_stats = logs_q.all()

    # Status filter after load (payment status is derived)
    status_map = {log.id: purchase_log_payment_status(log) for log in all_for_stats}
    if status in ('paid', 'unpaid'):
        filtered = [log for log in all_for_stats if status_map.get(log.id) == status]
    else:
        filtered = all_for_stats

    kpi_logs = [log for log in filtered if counts_toward_purchase_kpis(log)]
    purchase_total = sum(purchase_log_total(log) for log in kpi_logs)
    paid_total = sum(
        purchase_log_total(log) for log in kpi_logs if status_map.get(log.id) == 'paid'
    )
    unpaid_total = purchase_total - paid_total

    purchase_logs, hist_pagination = paginate(filtered, page, PER_PAGE)
    page_status = {log.id: status_map.get(log.id, 'unpaid') for log in purchase_logs}

    vendors = apply_agency_filter(Vendor.query, Vendor).order_by(Vendor.name.asc()).all()
    category_choices = _category_choices()
    if category not in dict(category_choices):
        category = 'all'

    return render_template(
        'purchasing/index.html',
        purchase_logs=purchase_logs,
        hist_pagination=hist_pagination,
        purchase_log_status=page_status,
        purchase_total=purchase_total,
        paid_total=paid_total,
        unpaid_total=unpaid_total,
        vendors=vendors,
        period=period,
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        period_choices=PERIOD_CHOICES,
        category=category,
        category_choices=category_choices,
        status=status,
        status_choices=STATUS_CHOICES,
        search=search_q,
        today=business_today().isoformat(),
    )


@purchasing_bp.route('/log/<int:log_id>/edit', methods=['POST'])
@login_required
def edit_purchase_log(log_id):
    """Edit a purchase batch — updates stock, vendor payment, and payable."""
    log = ItemPurchaseLog.query.get_or_404(log_id)
    require_agency_access(log)
    try:
        cost_val = float(request.form.get('cost_price') or 0)
        sale_val = float(request.form.get('sale_price') or log.sale_price or 0)
        if cost_val < 0 or sale_val < 0:
            raise ValueError('Prices cannot be negative.')
    except (TypeError, ValueError) as e:
        flash(f'Invalid values: {e}', 'danger')
        return redirect(url_for('purchasing.index'))

    old_liters = float(log.liters or 0) if log.liters is not None else 0.0
    old_qty = int(log.quantity or 0) if log.quantity is not None else 0
    new_liters = old_liters
    new_qty = old_qty

    liters_raw = request.form.get('liters')
    qty_raw = request.form.get('quantity')
    if liters_raw not in (None, ''):
        try:
            new_liters = float(liters_raw)
            if new_liters < 0:
                raise ValueError('Liters cannot be negative.')
        except (TypeError, ValueError) as e:
            flash(f'Invalid liters: {e}', 'danger')
            return redirect(url_for('purchasing.index'))
    if qty_raw not in (None, ''):
        try:
            new_qty = int(qty_raw)
            if new_qty < 0:
                raise ValueError('Quantity cannot be negative.')
        except (TypeError, ValueError) as e:
            flash(f'Invalid quantity: {e}', 'danger')
            return redirect(url_for('purchasing.index'))

    vendor_id = (request.form.get('vendor_id') or '').strip() or None
    vendor_name = (request.form.get('vendor') or log.vendor or '').strip() or None
    payment_status = normalize_purchase_payment_status(request.form.get('payment_status'))
    entry_day = parse_form_date(request.form.get('entry_date'))
    old_sale = float(log.sale_price or 0)
    old_vendor_id = log.vendor_id
    log.company = (request.form.get('company') or '').strip() or None
    log.cost_price = cost_val
    log.sale_price = sale_val
    apply_purchase_stock_delta(log, old_liters, old_qty, new_liters, new_qty)

    log.entry_date = datetime_from_date(entry_day)
    log.liters = new_liters if (log.category in ('fuel', 'ft_mobile') or new_liters > 0) else log.liters
    if log.category not in ('fuel', 'ft_mobile'):
        log.quantity = new_qty

    vendor = resolve_vendor(vendor_id=vendor_id, vendor_name=vendor_name)
    if vendor:
        log.vendor = vendor.name
        log.vendor_id = vendor.id
    elif vendor_name:
        log.vendor = vendor_name

    sync_auto_payment_for_log(log, payment_status=payment_status, payment_date=log.entry_date)
    if (
        log.category == 'fuel'
        and log.fuel_type_id
        and abs(old_sale - float(sale_val)) > 0.02
    ):
        from app.models import FuelPrice
        from app.pricing.service import (
            fuel_price_window_end,
            refresh_customers_and_till,
            retarget_fuel_price,
        )
        entry_dt = log.entry_date
        match = None
        match_gap = None
        for fp in apply_agency_filter(
            FuelPrice.query.filter_by(fuel_type_id=log.fuel_type_id),
            FuelPrice,
        ).all():
            if abs(float(fp.price_per_liter or 0) - old_sale) > 0.02:
                continue
            if fp.effective_date != entry_day:
                continue
            at = fp.effective_at or entry_dt
            gap = abs((at - entry_dt).total_seconds()) if at and entry_dt else 0
            if match is None or gap < match_gap:
                match = fp
                match_gap = gap
        if match is not None:
            end_day = fuel_price_window_end(match)
            match.price_per_liter = sale_val
            moved = retarget_fuel_price(match, old_sale, sale_val, entry_day, end_day)
            refresh_customers_and_till(moved['customers'], moved['days'])
    from app.models import OtherItem, StockBatch
    batch = StockBatch.query.filter_by(purchase_log_id=log.id).first()
    if batch is not None and batch.other_item_id:
        item = db.session.get(OtherItem, batch.other_item_id)
        if item is not None:
            item.company = log.company
            item.cost_price = cost_val
            item.sale_price = sale_val
            if log.vendor:
                item.vendor = log.vendor
    db.session.flush()
    touched_vendors = {vid for vid in (old_vendor_id, log.vendor_id) if vid}
    for vid in touched_vendors:
        vendor = Vendor.query.get(vid)
        if vendor:
            recalculate_vendor_balance(vendor)
    db.session.commit()
    flash(f'Purchase log #{log.id} updated. Stock and vendor ledger recalculated.', 'success')
    nxt = (request.form.get('next') or '').strip()
    if nxt.startswith('/inventory/log') and not nxt.startswith('//') and '\\' not in nxt:
        return redirect(nxt)
    return redirect(url_for('purchasing.index'))


@purchasing_bp.route('/log/<int:log_id>/delete', methods=['POST'])
@login_required
def delete_purchase_log(log_id):
    log = ItemPurchaseLog.query.get_or_404(log_id)
    require_agency_access(log)
    label = f'{log.item_name} (#{log.id})'
    delete_purchase_log_cascade(log)
    db.session.commit()
    flash(f'Deleted purchase {label}. Stock and vendor ledger updated.', 'success')
    return redirect(url_for('purchasing.index'))
