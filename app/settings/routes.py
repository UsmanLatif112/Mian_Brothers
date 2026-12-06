from datetime import datetime

from flask import render_template, request, redirect, url_for, flash
from flask_login import login_required, current_user

from app.settings import settings_bp
from app.settings.service import listing_rows, revert_day
from app.decorators import role_required
from app.models import db


def _agency_id():
    if current_user.is_authenticated and current_user.agency_id:
        return current_user.agency_id
    return None


def _day_label(day):
    return day.strftime('%d %b %Y').lstrip('0')


def _rows(agency_id):
    return listing_rows(agency_id)


@settings_bp.route('/')
@login_required
@role_required('super_admin', 'admin')
def index():
    agency_id = _agency_id()
    rows = _rows(agency_id) if agency_id else []
    return render_template('settings/index.html', rows=rows, agency_ready=bool(agency_id))


@settings_bp.route('/revert', methods=['POST'])
@login_required
@role_required('super_admin', 'admin')
def revert():
    agency_id = _agency_id()
    if not agency_id:
        flash('This login is not tied to a station.', 'danger')
        return redirect(url_for('settings.index'))
    raw = (request.form.get('day') or '').strip()
    try:
        day = datetime.strptime(raw[:10], '%Y-%m-%d').date()
    except ValueError:
        flash('Choose a date to revert.', 'danger')
        return redirect(url_for('settings.index'))
    try:
        result = revert_day(agency_id, day)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
        return redirect(url_for('settings.index'))
    except Exception as exc:
        db.session.rollback()
        flash(f'Revert did not finish. Nothing was changed. ({exc.__class__.__name__})', 'danger')
        return redirect(url_for('settings.index'))

    message = f"{_day_label(day)} is cleared. {result['removed']} rows removed."
    if result['kept_prices']:
        message += ' The only fuel rate on file was kept.'
    flash(message, 'success')
    return redirect(url_for('settings.index'))
