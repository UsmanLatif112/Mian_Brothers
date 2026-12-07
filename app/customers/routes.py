from flask import render_template, redirect, url_for, flash, request, jsonify
from flask_login import login_required, current_user
from app.customers import customers_bp
from app.models import db, Customer, Sale, Payment, CreditSale
from app.tenancy import (
    apply_agency_filter, require_agency_access, stamp_agency, is_agency_manager,
)
from app.utils import (
    paginate, parse_form_date, datetime_from_date, business_today, is_expense_settle_remark,
    is_salary_payment_note,
)
from app.services.entries import (
    EntryError, edit_credit_sale, delete_credit_sale, edit_payment, delete_payment,
)
from app.customers.service import (
    recalculate_customer_balance,
    customer_has_linked_activity,
    register_customer,
    customer_option_label,
    build_recovery_list,
    set_recovery_due,
    clear_recovery_due,
    RECOVERY_DAYS_CHOICES,
)
from datetime import datetime
from urllib.parse import urlparse

PER_PAGE = 15


@customers_bp.route('/api/create', methods=['POST'])
@login_required
def api_create():
    """Full Register Customer (same fields as customers page) for AJAX modal."""
    data = request.get_json(silent=True) or {}
    if not data:
        data = request.form.to_dict()
    customer, err = register_customer(data, recorded_by=current_user.id)
    if err:
        return jsonify({'ok': False, 'error': err}), 400
    return jsonify({
        'ok': True,
        'id': customer.id,
        'text': customer_option_label(customer),
        'phone': customer.phone or '',
    })


@customers_bp.route('/', methods=['GET', 'POST'])
@login_required
def index():
    if request.method == 'POST':
        action = request.form.get('action')

        if action in ('create', 'edit'):
            name = (request.form.get('name') or '').strip()
            phone = (request.form.get('phone') or '').strip() or None
            address = (request.form.get('address') or '').strip() or None
            old_book_no = (request.form.get('old_book_no') or '').strip() or None
            limit = request.form.get('credit_limit')
            prev_raw = (request.form.get('previous_credit') or '').strip()
            entry_date = parse_form_date(request.form.get('entry_date'))

            if not name:
                flash('Customer name is required.', 'danger')
                return redirect(url_for('customers.index'))

            limit_val = None
            if limit:
                try:
                    limit_val = float(limit)
                    if limit_val <= 0:
                        raise ValueError('Limit must be greater than zero.')
                except ValueError as e:
                    flash(f'Invalid credit limit: {e}', 'danger')
                    return redirect(url_for('customers.index'))

            prev_credit = 0.0
            if prev_raw:
                try:
                    prev_credit = float(prev_raw)
                except ValueError as e:
                    flash(f'Invalid previous balance: {e}', 'danger')
                    return redirect(url_for('customers.index'))

            # Signed previous balance:
            #   +ve  → customer owes us (opening credit)
            #   -ve  → advance / we owe customer
            #    0   → clear opening balance
            if action == 'create':
                customer = Customer(
                    name=name,
                    phone=phone,
                    address=address,
                    old_book_no=old_book_no,
                    previous_credit=prev_credit if prev_credit != 0 else None,
                    credit_limit=limit_val,
                    current_balance_due=0,
                )
                stamp_agency(customer)
                db.session.add(customer)
                db.session.flush()
            else:
                customer = Customer.query.get(request.form.get('customer_id'))
                if not customer:
                    flash('Customer not found.', 'danger')
                    return redirect(url_for('customers.index'))
                require_agency_access(customer)
                customer.name = name
                customer.phone = phone
                customer.address = address
                customer.old_book_no = old_book_no
                customer.credit_limit = limit_val
                customer.previous_credit = prev_credit if prev_credit != 0 else None

            # Replace managed opening / previous-advance rows, then recalc balance.
            opening_rows = (
                CreditSale.query
                .filter(
                    CreditSale.customer_id == customer.id,
                    CreditSale.entry_type.in_(('opening', 'advance')),
                    CreditSale.remarks.in_((
                        'Previous / opening book credit',
                        'Previous / opening advance',
                    )),
                )
                .all()
            )
            # Also treat plain opening rows (legacy) as managed previous credit.
            legacy_opening = (
                CreditSale.query
                .filter_by(customer_id=customer.id, entry_type='opening')
                .all()
            )
            managed = {row.id: row for row in opening_rows}
            for row in legacy_opening:
                managed[row.id] = row
            for row in managed.values():
                db.session.delete(row)
            db.session.flush()

            if prev_credit > 0:
                cs = CreditSale(
                    customer_id=customer.id,
                    sale_date=entry_date,
                    liters=0,
                    rate=0,
                    amount=prev_credit,
                    amount_paid=0,
                    entry_type='opening',
                    payment_status='unpaid',
                    remarks='Previous / opening book credit',
                    recorded_by=current_user.id,
                )
                stamp_agency(cs)
                db.session.add(cs)
            elif prev_credit < 0:
                cs = CreditSale(
                    customer_id=customer.id,
                    sale_date=entry_date,
                    liters=0,
                    rate=0,
                    amount=abs(prev_credit),
                    amount_paid=0,
                    entry_type='advance',
                    payment_status='paid',
                    remarks='Previous / opening advance',
                    recorded_by=current_user.id,
                )
                stamp_agency(cs)
                db.session.add(cs)

            db.session.flush()
            recalculate_customer_balance(customer)
            db.session.commit()

            if action == 'create':
                flash(f"Customer '{name}' registered successfully.", 'success')
            else:
                flash(f"Customer details updated for '{customer.name}'.", 'success')

        elif action == 'delete':
            customer = Customer.query.get(request.form.get('customer_id'))
            if not customer:
                flash('Customer not found.', 'danger')
                return redirect(url_for('customers.index'))
            require_agency_access(customer)
            if customer_has_linked_activity(customer):
                flash(
                    f'Cannot delete “{customer.name}”. This customer already has sales or payments. '
                    f'Clear linked ledger activity first.',
                    'danger',
                )
                return redirect(url_for('customers.index'))
            name = customer.name
            db.session.delete(customer)
            db.session.commit()
            flash(f'Deleted customer “{name}”.', 'success')

        return redirect(url_for('customers.index'))

    # GET request
    search_query = request.args.get('search', '').strip()
    status_filter = request.args.get('filter', 'all')  # 'all', 'due', 'clear'

    query = apply_agency_filter(Customer.query, Customer)

    if search_query:
        query = query.filter(
            Customer.name.like(f"%{search_query}%")
            | Customer.phone.like(f"%{search_query}%")
            | Customer.old_book_no.like(f"%{search_query}%")
        )

    if status_filter == 'due':
        query = query.filter(Customer.current_balance_due > 0)
    elif status_filter == 'clear':
        query = query.filter(Customer.current_balance_due <= 0)

    customers, customers_pagination = paginate(
        query.order_by(Customer.name.asc()),
        request.args.get('page', 1),
        PER_PAGE,
    )

    opening_dates = {}
    if customers:
        openings = (
            CreditSale.query
            .filter(
                CreditSale.customer_id.in_([c.id for c in customers]),
                CreditSale.entry_type.in_(('opening', 'advance')),
                CreditSale.remarks.in_((
                    'Previous / opening book credit',
                    'Previous / opening advance',
                )),
            )
            .all()
        )
        for row in openings:
            opening_dates[row.customer_id] = row.sale_date.isoformat() if row.sale_date else ''
        # Legacy opening rows (no remarks match) still supply entry date.
        legacy = (
            CreditSale.query
            .filter(
                CreditSale.customer_id.in_([c.id for c in customers]),
                CreditSale.entry_type == 'opening',
            )
            .all()
        )
        for row in legacy:
            if row.customer_id not in opening_dates and row.sale_date:
                opening_dates[row.customer_id] = row.sale_date.isoformat()

    customer_linked = {c.id: customer_has_linked_activity(c) for c in customers}

    from app.charts_data import customers_listing_series

    return render_template(
        'customers/index.html',
        customers=customers,
        customers_pagination=customers_pagination,
        customer_linked=customer_linked,
        search=search_query,
        filter=status_filter,
        today=business_today().isoformat(),
        opening_dates=opening_dates,
        chart_series=customers_listing_series(),
    )

@customers_bp.route('/ledger/<int:customer_id>', methods=['GET', 'POST'])
@login_required
def ledger(customer_id):
    customer = Customer.query.get_or_404(customer_id)
    require_agency_access(customer)

    if request.method == 'POST':
        def _done():
            nxt = (request.form.get('return_to') or '').strip()
            index_path = url_for('customers.index')
            parsed = urlparse(nxt)
            same_list = (
                nxt.startswith('/')
                and not nxt.startswith('//')
                and not parsed.scheme
                and not parsed.netloc
                and parsed.path.rstrip('/') == index_path.rstrip('/')
            )
            if same_list:
                return redirect(nxt)
            return redirect(url_for('customers.ledger', customer_id=customer.id))

        action = (request.form.get('action') or 'payment').strip().lower()

        # ---------- Edit / delete ledger rows ----------
        if action == 'edit_entry':
            source_type = (request.form.get('source_type') or '').strip().lower()
            source_id = request.form.get('source_id')
            try:
                if source_type == 'payment':
                    payment = Payment.query.filter_by(id=source_id, customer_id=customer.id).first()
                    if not payment:
                        raise EntryError('Payment not found.')
                    edit_payment(payment, request.form)
                elif source_type == 'credit_sale':
                    cs = CreditSale.query.filter_by(id=source_id, customer_id=customer.id).first()
                    if not cs:
                        raise EntryError('Entry not found.')
                    edit_credit_sale(cs, request.form)
                else:
                    raise EntryError('Unknown entry type.')
                db.session.commit()
                flash('Ledger entry updated. Balance recalculated.', 'success')
            except EntryError as e:
                db.session.rollback()
                flash(str(e), 'danger')
            return _done()

        if action == 'delete_entry':
            source_type = (request.form.get('source_type') or '').strip().lower()
            source_id = request.form.get('source_id')
            try:
                sid = int(source_id or 0)
            except (TypeError, ValueError):
                sid = 0
            try:
                if not sid:
                    raise EntryError('Missing entry id.')
                if source_type == 'payment':
                    payment = Payment.query.filter_by(id=sid, customer_id=customer.id).first()
                    if not payment:
                        raise EntryError('Payment not found.')
                    delete_payment(payment)
                elif source_type == 'credit_sale':
                    cs = CreditSale.query.filter_by(id=sid, customer_id=customer.id).first()
                    if not cs:
                        raise EntryError('Entry not found.')
                    delete_credit_sale(cs)
                elif source_type == 'legacy_sale':
                    raise EntryError('Legacy fuel sales cannot be deleted here.')
                else:
                    raise EntryError(f'Unknown entry type: {source_type or "(empty)"}.')
                db.session.commit()
                flash('Ledger entry deleted. Balance recalculated.', 'success')
            except EntryError as e:
                db.session.rollback()
                flash(str(e), 'danger')
            except Exception as e:
                db.session.rollback()
                flash(f'Could not delete entry: {e}', 'danger')
            return _done()

        # ---------- Advance / Loan ----------
        if action == 'advance_loan':
            kind = (request.form.get('entry_kind') or '').strip().lower()
            amount = request.form.get('amount')
            note = (request.form.get('note') or '').strip() or None
            entry_date = parse_form_date(request.form.get('entry_date'))

            if kind not in ('advance', 'loan', 'salary'):
                flash('Please select Advance, Loan, or Salary.', 'danger')
                return _done()

            try:
                amt_val = float(amount)
                if amt_val <= 0:
                    raise ValueError('Amount must be greater than zero.')
            except (TypeError, ValueError) as e:
                flash(f'Invalid amount: {e}', 'danger')
                return _done()

            if kind in ('advance', 'salary'):
                cs = CreditSale(
                    customer_id=customer.id,
                    sale_date=entry_date,
                    liters=0,
                    rate=0,
                    amount=amt_val,
                    amount_paid=amt_val,
                    entry_type=kind,
                    payment_status='paid',
                    remarks=note,
                    recorded_by=current_user.id,
                )
                stamp_agency(cs)
                db.session.add(cs)
                db.session.flush()
                recalculate_customer_balance(customer)
                db.session.commit()
                bal = float(customer.current_balance_due)
                if bal < -0.004:
                    bal_note = f' Payable PKR {abs(bal):,.2f}.'
                elif bal > 0.004:
                    bal_note = f' Receivable PKR {bal:,.2f}.'
                else:
                    bal_note = ' Account settled.'
                label = 'Salary' if kind == 'salary' else 'Advance'
                flash(
                    f"{label} of PKR {amt_val:,.2f} saved for {customer.name}.{bal_note}",
                    'success'
                )
            else:
                cs = CreditSale(
                    customer_id=customer.id,
                    sale_date=entry_date,
                    liters=0,
                    rate=0,
                    amount=amt_val,
                    amount_paid=0,
                    entry_type='loan',
                    payment_status='unpaid',
                    remarks=note,
                    recorded_by=current_user.id,
                )
                stamp_agency(cs)
                db.session.add(cs)
                db.session.flush()
                recalculate_customer_balance(customer)
                db.session.commit()
                flash(
                    f"Loan of PKR {amt_val:,.2f} saved for {customer.name}. "
                    f"Balance due: PKR {float(customer.current_balance_due):,.2f}.",
                    'success'
                )
            return _done()

        # ---------- Payment / credit clear ----------
        if action != 'payment':
            flash('Unknown action.', 'danger')
            return _done()

        amount = request.form.get('amount_paid')
        method = request.form.get('method', 'Cash')
        note = request.form.get('note')
        entry_date = parse_form_date(request.form.get('entry_date'))
        
        if not amount:
            flash('Payment amount is required.', 'danger')
            return _done()
            
        try:
            amt_val = float(amount)
            if amt_val <= 0:
                raise ValueError("Payment amount must be greater than zero.")
        except ValueError as e:
            flash(f"Invalid payment amount: {e}", 'danger')
            return _done()
            
        payment = Payment(
            customer_id=customer.id,
            amount_paid=amt_val,
            payment_date=datetime_from_date(entry_date),
            method=method,
            note=note
        )
        stamp_agency(payment)
        db.session.add(payment)
        db.session.flush()
        recalculate_customer_balance(customer)
        db.session.commit()
        
        bal = float(customer.current_balance_due)
        bal_note = ' (advance / prepaid)' if bal < 0 else ''
        flash(
            f"Recorded payment of PKR {amt_val:,.2f} from {customer.name}. "
            f"Balance: PKR {bal:,.2f}{bal_note}.",
            'success'
        )
        return _done()
        
    # GET request — credit sales are the customer receivable source of truth
    purchases = CreditSale.query.filter_by(customer_id=customer.id).all()
    legacy_sales = Sale.query.filter_by(customer_id=customer.id).all()
    payments = Payment.query.filter_by(customer_id=customer.id).all()
    
    ledger_entries = []
    
    for p in purchases:
        unit = 'L' if p.is_fuel else 'pcs'
        et = (p.entry_type or 'sale').lower()
        sale_date_str = p.sale_date.isoformat() if p.sale_date else ''
        base = {
            'source_type': 'credit_sale',
            'source_id': p.id,
            'entry_kind': et,
            'can_edit': True,
            'sale_date': sale_date_str,
            'amount': float(p.amount or 0),
            'amount_paid': float(p.amount_paid or 0),
            'liters': float(p.liters or 0),
            'rate': float(p.rate or 0),
            'discount': float(getattr(p, 'discount', 0) or 0),
            'payment_status': p.payment_status or 'unpaid',
            'remarks': p.remarks or '',
            'method': '',
        }
        if et == 'advance':
            is_prev_adv = (p.remarks or '') == 'Previous / opening advance'
            ledger_entries.append({
                **base,
                'date': datetime.combine(p.sale_date, datetime.min.time()) if p.sale_date else p.created_at,
                'type': 'payment',
                'desc': (
                    'Previous balance (advance — we owe customer)'
                    if is_prev_adv
                    else f"Advance / prepaid {f'({p.remarks})' if p.remarks else ''}"
                ),
                'debit': 0.0,
                'credit': float(p.amount or 0),
                'ref_id': f"Advance #{p.id}",
                'pay_type': 'advance',
            })
        elif et == 'salary':
            ledger_entries.append({
                **base,
                'date': datetime.combine(p.sale_date, datetime.min.time()) if p.sale_date else p.created_at,
                'type': 'payment',
                'desc': f"Salary {f'({p.remarks})' if p.remarks else ''}".strip(),
                'debit': 0.0,
                'credit': float(p.amount or 0),
                'ref_id': f"Salary #{p.id}",
                'pay_type': 'salary',
            })
        elif et == 'loan':
            if is_expense_settle_remark(p.remarks):
                remark = (p.remarks or '').strip()
                ledger_entries.append({
                    **base,
                    'entry_kind': 'settle',
                    'date': datetime.combine(p.sale_date, datetime.min.time()) if p.sale_date else p.created_at,
                    'type': 'purchase',
                    'desc': remark or 'Settle',
                    'debit': float(p.amount or 0),
                    'credit': 0.0,
                    'ref_id': f"Settle #{p.id}",
                    'pay_type': 'settle',
                })
            else:
                ledger_entries.append({
                    **base,
                    'date': datetime.combine(p.sale_date, datetime.min.time()) if p.sale_date else p.created_at,
                    'type': 'purchase',
                    'desc': f"Loan / borrow {f'({p.remarks})' if p.remarks else ''}",
                    'debit': float(p.amount or 0),
                    'credit': 0.0,
                    'ref_id': f"Loan #{p.id}",
                    'pay_type': 'loan',
                })
        elif et == 'opening':
            ledger_entries.append({
                **base,
                'date': datetime.combine(p.sale_date, datetime.min.time()) if p.sale_date else p.created_at,
                'type': 'purchase',
                'desc': 'Previous balance (customer owes us)',
                'debit': float(p.amount or 0),
                'credit': 0.0,
                'ref_id': f"Opening #{p.id}",
                'pay_type': 'opening',
            })
        else:
            paid = float(p.amount_paid or 0)
            credit = max(float(p.amount or 0) - paid, 0.0)
            disc = float(getattr(p, 'discount', 0) or 0)
            desc = f"{float(p.liters):.2f} {unit} of {p.item_name}"
            if disc > 0:
                desc += f" (−{disc:,.2f} discount)"
            if paid > 0 and credit > 0:
                desc += f" (paid {paid:,.2f}, credit {credit:,.2f})"
            note = (p.remarks or '').strip()
            if note:
                desc += f" — {note}"
            ledger_entries.append({
                **base,
                'date': datetime.combine(p.sale_date, datetime.min.time()) if p.sale_date else p.created_at,
                'type': 'purchase',
                'desc': desc,
                'debit': credit,
                'credit': 0.0,
                'ref_id': f"Sale #{p.id}",
                'pay_type': p.payment_status,
            })

    for p in legacy_sales:
        ledger_entries.append({
            'date': p.sale_date,
            'type': 'purchase',
            'desc': f"{p.liters:.2f}L of {p.fuel_type.name} (legacy)",
            'debit': float(p.total_amount) if p.payment_type == 'credit' else 0.0,
            'credit': 0.0,
            'ref_id': f"Legacy Sale #{p.id}",
            'pay_type': p.payment_type,
            'source_type': 'legacy_sale',
            'source_id': p.id,
            'entry_kind': 'legacy',
            'can_edit': False,
            'sale_date': '',
            'amount': float(p.total_amount or 0),
            'amount_paid': 0,
            'liters': float(p.liters or 0),
            'rate': float(p.price_per_liter or 0),
            'discount': 0,
            'payment_status': p.payment_type or '',
            'remarks': '',
            'method': '',
        })
        
    for pay in payments:
        pay_date = pay.payment_date
        sale_date_str = pay_date.date().isoformat() if hasattr(pay_date, 'date') else str(pay_date)[:10]
        salary_pay = is_salary_payment_note(pay.note)
        ledger_entries.append({
            'date': pay.payment_date,
            'type': 'payment',
            'desc': (
                'Salary'
                if salary_pay
                else f"Cleared credit via {pay.method} {f'({pay.note})' if pay.note else ''}"
            ),
            'debit': 0.0,
            'credit': float(pay.amount_paid),
            'ref_id': f"{'Salary' if salary_pay else 'Payment'} #{pay.id}",
            'pay_type': 'salary' if salary_pay else 'payment',
            'source_type': 'payment',
            'source_id': pay.id,
            'entry_kind': 'salary' if salary_pay else 'payment',
            'can_edit': True,
            'sale_date': sale_date_str,
            'amount': float(pay.amount_paid or 0),
            'amount_paid': float(pay.amount_paid or 0),
            'liters': 0,
            'rate': 0,
            'discount': 0,
            'payment_status': 'paid',
            'remarks': pay.note or '',
            'method': pay.method or 'Cash',
        })
        
    # Sort by date ascending to calculate running balance correctly
    ledger_entries.sort(key=lambda x: x['date'] or datetime.min)
    
    # Calculate running balance
    running_balance = 0.0
    for entry in ledger_entries:
        running_balance += entry['debit'] - entry['credit']
        entry['running_balance'] = running_balance
        kind = (entry.get('entry_kind') or entry.get('pay_type') or '').lower()
        status = (entry.get('payment_status') or '').strip().lower()
        pay_word = (entry.get('pay_type') or '').strip().lower()
        if kind not in ('sale', 'legacy', 'settle', 'advance', 'loan', 'payment', 'salary', 'opening'):
            kind = 'payment' if (entry.get('type') or '').lower() == 'payment' else 'sale'
        if kind in ('advance', 'loan') or pay_word in ('advance', 'loan'):
            entry['type_label'] = 'Payment'
        elif kind in ('settle', 'payment', 'salary'):
            entry['type_label'] = 'Settle'
        else:
            entry['type_label'] = 'Sale'
        if kind == 'advance' or pay_word == 'advance':
            entry['payment_label'] = 'Advance'
        elif kind == 'loan' or pay_word == 'loan':
            entry['payment_label'] = 'Loan'
        elif kind in ('payment', 'salary') or pay_word == 'payment' or entry.get('source_type') == 'payment':
            entry['payment_label'] = 'Payment'
        elif kind == 'opening':
            entry['payment_label'] = 'Unpaid'
        elif status == 'partial' or pay_word == 'partial':
            entry['payment_label'] = 'Unpaid'
        elif status in ('unpaid', 'paid') or pay_word in ('unpaid', 'paid'):
            entry['payment_label'] = (status or pay_word).capitalize()
        elif pay_word == 'credit':
            entry['payment_label'] = 'Unpaid'
        elif pay_word == 'cash':
            entry['payment_label'] = 'Paid'
        else:
            entry['payment_label'] = ''
        
    # Reverse list for displaying newest first
    ledger_entries.reverse()

    total_sales = sum(float(e.get('debit') or 0) for e in ledger_entries)
    total_received = sum(
        float(e.get('credit') or 0) for e in ledger_entries
        if (e.get('pay_type') or '').lower() != 'salary'
    )

    entry_filter = (request.args.get('filter') or 'all').strip().lower()
    allowed = {'all', 'sale', 'payment', 'advance', 'loan', 'salary', 'settle', 'opening'}
    if entry_filter not in allowed:
        entry_filter = 'all'
    search_q = (request.args.get('search') or '').strip().lower()

    def _customer_entry_kind(e):
        kind = (e.get('entry_kind') or e.get('pay_type') or '').lower()
        if kind in ('advance', 'loan', 'salary', 'settle', 'opening'):
            return kind
        if (e.get('type') or '').lower() == 'payment' or kind == 'payment':
            return 'payment'
        return 'sale'

    visible_entries = ledger_entries
    if entry_filter != 'all':
        visible_entries = [e for e in visible_entries if _customer_entry_kind(e) == entry_filter]
    if search_q:
        visible_entries = [
            e for e in visible_entries
            if search_q in (e.get('desc') or '').lower()
            or search_q in (e.get('ref_id') or '').lower()
            or search_q in (e.get('pay_type') or '').lower()
        ]

    from app.charts_data import customer_ledger_pie

    return render_template(
        'customers/ledger.html',
        customer=customer,
        ledger_entries=visible_entries,
        total_sales=total_sales,
        total_received=total_received,
        entry_filter=entry_filter,
        search=search_q,
        today=business_today().isoformat(),
        chart_series=customer_ledger_pie(ledger_entries),
    )


@customers_bp.route('/recover', methods=['GET', 'POST'])
@login_required
def recover():
    """
    Receivable recovery list for collection / print.
    Optional min_amount + overdue-days filter (7 / 15 / 30 / more than 30).
    POST: set / clear recovery due date for a receivable customer.
    """
    try:
        from app import ensure_customers_schema
        ensure_customers_schema()
    except Exception:
        pass

    min_raw = (request.args.get('min_amount') or '').strip()
    days_raw = (request.args.get('days') or '').strip()
    due_modal_error = None
    due_modal_open = False
    due_form_customer_id = None
    due_form_date = None
    due_form_note = None

    if request.method == 'POST':
        action = (request.form.get('action') or '').strip()
        due_form_date = (request.form.get('due_date') or '').strip() or None
        due_form_note = (request.form.get('note') or '').strip() or None
        try:
            cid = int(request.form.get('customer_id') or 0)
        except (TypeError, ValueError):
            cid = 0
        due_form_customer_id = cid or None
        customer = Customer.query.get(cid) if cid else None

        def _recover_redirect():
            return redirect(url_for('customers.recover', **{
                k: v for k, v in request.args.items() if k in ('min_amount', 'days')
            }))

        if not customer:
            due_modal_error = 'Select a customer first.'
            due_modal_open = True
        else:
            require_agency_access(customer)
            if action == 'clear_due_date':
                clear_recovery_due(customer)
                db.session.commit()
                flash(f'Due date cleared for {customer.name}.', 'success')
                return _recover_redirect()

            if action == 'set_due_date':
                due_day = parse_form_date(request.form.get('due_date'))
                note = due_form_note
                _, err = set_recovery_due(customer, due_day, note)
                if err:
                    due_modal_error = err
                    due_modal_open = True
                else:
                    db.session.commit()
                    flash(
                        f'Due date set for {customer.name}: {due_day.isoformat()}'
                        + (f' — {note}' if note else ''),
                        'success',
                    )
                    return _recover_redirect()
            else:
                due_modal_error = 'Unknown action.'
                due_modal_open = True

    rows, threshold, days_key = build_recovery_list(min_raw or None, days_raw or None)
    total_due = sum(r['amount'] for r in rows if r['amount'] > 0)
    days_label = dict(RECOVERY_DAYS_CHOICES).get(days_key, 'All days')
    due_customers = (
        apply_agency_filter(
            Customer.query.filter(Customer.current_balance_due > 0),
            Customer,
        )
        .order_by(Customer.name.asc())
        .all()
    )
    return render_template(
        'customers/recover.html',
        rows=rows,
        min_amount=min_raw,
        threshold=threshold,
        days_filter=days_key,
        days_label=days_label,
        days_choices=RECOVERY_DAYS_CHOICES,
        total_due=total_due,
        due_customers=due_customers,
        today=business_today().isoformat(),
        due_modal_error=due_modal_error,
        due_modal_open=due_modal_open,
        due_form_customer_id=due_form_customer_id,
        due_form_date=due_form_date,
        due_form_note=due_form_note,
    )


@customers_bp.route('/api/sync-balances', methods=['POST'])
@login_required
def sync_balances():
    """Rebuild all customer balances from sales + payments (cascade truth)."""
    if not is_agency_manager():
        flash('Only administrators can sync customer balances.', 'danger')
        return redirect(url_for('customers.index'))

    count = 0
    for customer in apply_agency_filter(Customer.query, Customer).all():
        recalculate_customer_balance(customer)
        count += 1
    db.session.commit()
    flash(f'Recalculated balances for {count} customer(s).', 'success')
    return redirect(url_for('customers.index'))
