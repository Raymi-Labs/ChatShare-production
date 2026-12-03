"""Verified money facts and event-time windows, independent of fleet capacity."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
import time

from utils import plans, store


_RECEIPT_FIELDS = (
    'order_id', 'provider', 'transaction_id', 'amount_minor', 'currency',
    'paid_at', 'time_source', 'payment_status', 'received_at',
)


def migrate(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS payment_receipts (
        provider TEXT NOT NULL, transaction_id TEXT NOT NULL,
        order_id TEXT NOT NULL UNIQUE,
        amount_minor INTEGER NOT NULL, currency TEXT NOT NULL,
        paid_at INTEGER, time_source TEXT NOT NULL,
        payment_status TEXT NOT NULL, received_at INTEGER NOT NULL,
        materializes_window INTEGER NOT NULL DEFAULT 0,
        projected_start_at INTEGER, projected_expires_at INTEGER,
        PRIMARY KEY(provider,transaction_id)
    )''')

    conn.execute('''CREATE TABLE IF NOT EXISTS payment_receipt_time_verifications (
        provider TEXT NOT NULL, transaction_id TEXT NOT NULL,
        previous_paid_at INTEGER, paid_at INTEGER NOT NULL,
        time_source TEXT NOT NULL, evidence_id TEXT NOT NULL,
        verified_at INTEGER NOT NULL, PRIMARY KEY(provider,transaction_id)
    )''')


def order_snapshot(plan_id, amount, *, conn=None):
    """Freeze server-selected commercial terms; never rewrite legacy rows."""
    try:
        value = Decimal(str(amount))
        minor = value * 100
        amount_minor = int(minor) if minor.is_finite() and minor == minor.to_integral_value() else None
        if amount_minor is not None and not 0 <= amount_minor <= 2**63 - 1:
            amount_minor = None
    except (InvalidOperation, ValueError, OverflowError):
        amount_minor = None
    detail = plans.plan_detail(plan_id, conn=conn)
    if detail is None:
        return amount_minor, None, None, None, None, None
    if not detail['listed']:
        raise ValueError('Offer is not listed')
    return (amount_minor, int(detail['days']) * 86400, detail['tier'], detail['density'],
            detail['seat_count'], detail['version'])


def _receipt_on_conn(conn, provider, transaction_id):
    row = conn.execute('SELECT ' + ','.join(_RECEIPT_FIELDS) +
                       ' FROM payment_receipts WHERE provider=? AND transaction_id=?',
                       (provider, transaction_id)).fetchone()
    return dict(zip(_RECEIPT_FIELDS, row)) if row else None


def get_receipt(provider, transaction_id):
    try:
        with closing(store._connect()) as conn:
            return _receipt_on_conn(conn, provider, transaction_id)
    except Exception as exc:
        raise store.StoreError('Payment receipt lookup unavailable') from exc


def _materialize(conn, email, tier, now):
    """Rebuild only new event-backed windows, retaining legacy anchors and deltas.

    projected_expires_at is the last unadjusted event projection. A separate
    administrator change to orders.expires_at survives as an explicit delta.
    Unknown edits to the start or removal of an existing end are a conflict;
    never overwrite them merely because another receipt arrived.
    """
    from utils.entitlements import _order_window

    orders = [store._order_row_to_dict(row) for row in conn.execute(
        'SELECT ' + store._ORDER_COLS + ' FROM orders WHERE email=?', (email,)).fetchall()]
    events, anchors = [], []
    for order in orders:
        oid = order['order_id']
        receipt = conn.execute('''SELECT paid_at,materializes_window,projected_start_at,
            projected_expires_at FROM payment_receipts WHERE order_id=?''', (oid,)).fetchone()
        if receipt and receipt[1] and order['snapshot_tier'] == tier and order['status'] == 'paid':
            if receipt[3] is None:
                delta = 0
            elif (type(order['expires_at']) is not int or order['service_start_at'] != receipt[2]):
                return False
            else:
                delta = order['expires_at'] - receipt[3]
            bonus = conn.execute('SELECT seconds FROM promotion_purchase_bonuses WHERE order_id=?', (oid,)).fetchone()
            events.append((receipt[0], oid, order['duration_seconds'] + (bonus[0] if bonus else 0), delta))
        elif order['status'] == 'paid':
            window = _order_window(order)
            if window and window[0] == tier:
                anchors.append(window[2])
        elif receipt and receipt[1] and order['snapshot_tier'] == tier and receipt[3] is not None:
            # Existing dispositions are not undone or reinterpreted by replay.
            # Their established timeline is fixed until an audited adjustment
            # operation explicitly reconstructs it.
            anchors.append(order['expires_at'] or receipt[3])
    end = max(anchors, default=0)
    changes = []
    for paid_at, oid, duration, delta in sorted(events):
        start = max(paid_at, end)
        projected = start + duration
        end = projected + delta
        if end <= start or end > 2**63 - 1:
            return False
        changes.append((oid, start, end, projected))
    for oid, start, end, projected in changes:
        conn.execute('UPDATE orders SET service_start_at=?,expires_at=?,updated_at=? WHERE order_id=?',
                     (start, end, now, oid))
        conn.execute('UPDATE payment_receipts SET projected_start_at=?,projected_expires_at=? WHERE order_id=?',
                     (start, projected, oid))
    return True


def settle(receipt, now=None):
    from utils import entitlement_store
    from utils.payment import PaymentError, VerifiedPaymentReceipt, _order_txn_key, _txn_key

    if not isinstance(receipt, VerifiedPaymentReceipt):
        raise PaymentError('Expected a verified receipt', 'invalid_receipt')
    ts = int(time.time()) if now is None else int(now)
    if receipt.provider == 'mock':
        from utils import configs
        if configs.app_env not in ('development', 'test') or receipt.time_source != 'mock_server_time':
            raise PaymentError('Mock settlement is disabled', 'mock_disabled')
    if receipt.paid_at is not None and receipt.paid_at > ts:
        raise PaymentError('Payment time is in the future', 'invalid_payment_time')
    try:
        with store._WRITE_LOCK, closing(store._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                previous = _receipt_on_conn(conn, receipt.provider, receipt.transaction_id)
                if previous is not None:
                    if previous['order_id'] != receipt.order_id:
                        raise PaymentError('Payment transaction already bound', 'transaction_replay')
                    if any(previous[key] != value for key, value in asdict(receipt).items()
                           if key != 'time_source'):
                        raise PaymentError('Payment fact conflicts with existing receipt', 'receipt_conflict')
                    if previous['time_source'] != receipt.time_source and not (
                            previous['time_source'] in ('provider_callback', 'provider_query')
                            and receipt.time_source in ('provider_callback', 'provider_query')):
                        raise PaymentError('Payment provenance conflicts', 'receipt_conflict')
                    conn.rollback()
                    return False
                row = conn.execute('SELECT ' + store._ORDER_COLS + ' FROM orders WHERE order_id=?',
                                   (receipt.order_id,)).fetchone()
                order = store._order_row_to_dict(row) if row else None
                if (not order or order['amount_minor'] != receipt.amount_minor
                        or order['currency'].upper() != receipt.currency
                        or order['payment_provider'].lower() != receipt.provider
                        or type(order['duration_seconds']) is not int or order['duration_seconds'] <= 0
                        or order['snapshot_tier'] not in ('plus', 'pro')):
                    raise PaymentError('Receipt does not match order snapshot', 'receipt_mismatch')
                if conn.execute('SELECT 1 FROM payment_receipts WHERE order_id=?', (receipt.order_id,)).fetchone():
                    raise PaymentError('Order already has a payment fact', 'receipt_conflict')
                for key, expected in (
                    (_txn_key(receipt.provider, receipt.transaction_id), receipt.order_id),
                    (_order_txn_key(receipt.order_id), receipt.provider + ':' + receipt.transaction_id),
                ):
                    legacy = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
                    if legacy and legacy[0] != expected:
                        raise PaymentError('Payment transaction already bound', 'transaction_replay')
                    conn.execute('INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)', (key, expected))
                closed = order['status'] not in ('pending', 'paid')
                status = ('exception_review' if closed else 'pending_time_verification'
                          if receipt.paid_at is None else 'verified')
                materializes = not closed and order['status'] == 'pending' and receipt.paid_at is not None
                conn.execute('''INSERT INTO payment_receipts
                    (order_id,provider,transaction_id,amount_minor,currency,paid_at,time_source,
                     payment_status,received_at,materializes_window) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                    (*asdict(receipt).values(), status, ts, int(materializes)))
                if not closed:
                    conn.execute('''UPDATE orders SET status='paid',verified_paid_at=?,payment_time_source=?,
                        activation_status=?,updated_at=? WHERE order_id=?''',
                        (receipt.paid_at, receipt.time_source,
                         'pending_time_verification' if receipt.paid_at is None else 'pending', ts, receipt.order_id))
                    from utils.promotions import first_purchase_bonus, reconcile_paid
                    if materializes:
                        first_purchase_bonus(conn, order, receipt.paid_at, ts)
                    if materializes and not _materialize(conn, order['email'], order['snapshot_tier'], ts):
                        conn.execute("UPDATE payment_receipts SET payment_status='window_reconciliation_required',"
                                     "materializes_window=0 WHERE order_id=?", (receipt.order_id,))
                        conn.execute("UPDATE orders SET activation_status='window_reconciliation_required' WHERE order_id=?",
                                     (receipt.order_id,))
                    # Identity/source links and the money fact commit together. This
                    # never allocates an account and does not depend on fleet supply.
                    reconcile_paid(conn, order['email'], ts)
                    entitlement_store.sync_on_conn(conn, order['email'], ts)
                conn.commit()
                return True
            except BaseException:
                conn.rollback()
                raise
    except PaymentError:
        raise
    except Exception as exc:
        raise store.StoreError('Verified payment settlement unavailable') from exc


def get_receipt_time_verification(provider, transaction_id):
    fields = ('provider', 'transaction_id', 'previous_paid_at', 'paid_at',
              'time_source', 'evidence_id', 'verified_at')
    try:
        with closing(store._connect()) as conn:
            row = conn.execute('SELECT ' + ','.join(fields) +
                ' FROM payment_receipt_time_verifications WHERE provider=? AND transaction_id=?',
                (provider, transaction_id)).fetchone()
            return dict(zip(fields, row)) if row else None
    except Exception as exc:
        raise store.StoreError('Payment time verification lookup unavailable') from exc


def verify_receipt_time(provider, transaction_id, paid_at, time_source, evidence_id, *, now=None):
    """Audited unknown -> verified only; normal receipt replay remains immutable.

    Internal trusted-adapter seam. Callers validate fresh evidence and the money
    identity before invoking it. No HTTP payload can call this operation directly.
    Money, order projection, entitlement links and audit commit together.
    """
    from utils import entitlement_store
    from utils.payment import PaymentError
    ts = int(time.time()) if now is None else now
    if (type(paid_at) is not int or type(ts) is not int or not 0 < paid_at <= ts
            or paid_at > 2**63 - 1 or time_source not in ('provider_query', 'provider_callback')
            or not isinstance(evidence_id, str) or not evidence_id.strip() or len(evidence_id) > 512):
        raise PaymentError('Invalid payment time evidence', 'invalid_payment_time')
    try:
        with closing(store._connect()) as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                previous = _receipt_on_conn(conn, provider, transaction_id)
                if (previous is None or previous['paid_at'] is not None
                        or previous['payment_status'] != 'pending_time_verification'):
                    conn.rollback()
                    return False
                row = conn.execute('SELECT ' + store._ORDER_COLS + ' FROM orders WHERE order_id=?',
                                   (previous['order_id'],)).fetchone()
                order = store._order_row_to_dict(row) if row else None
                if (not order or order['status'] != 'paid'
                        or order['activation_status'] != 'pending_time_verification'
                        or order['service_start_at'] is not None or order['expires_at'] is not None
                        or order['amount_minor'] != previous['amount_minor']
                        or order['currency'].upper() != previous['currency']
                        or order['payment_provider'] != provider
                        or type(order['duration_seconds']) is not int or order['duration_seconds'] <= 0):
                    conn.rollback()
                    return False
                conn.execute("UPDATE payment_receipts SET paid_at=?,time_source=?,payment_status='verified',"
                             "materializes_window=1 WHERE provider=? AND transaction_id=?",
                             (paid_at, time_source, provider, transaction_id))
                conn.execute("UPDATE orders SET verified_paid_at=?,payment_time_source=?,activation_status='pending',"
                             "updated_at=? WHERE order_id=?", (paid_at, time_source, ts, order['order_id']))
                from utils.promotions import first_purchase_bonus, reconcile_paid
                first_purchase_bonus(conn, order, paid_at, ts)
                if not _materialize(conn, order['email'], order['snapshot_tier'], ts):
                    raise PaymentError('Payment windows require reconciliation', 'window_reconciliation_required')
                reconcile_paid(conn, order['email'], ts)
                entitlement_store.sync_on_conn(conn, order['email'], ts)
                conn.execute('INSERT INTO payment_receipt_time_verifications '
                             '(provider,transaction_id,previous_paid_at,paid_at,time_source,evidence_id,verified_at) '
                             'VALUES (?,?,NULL,?,?,?,?)',
                             (provider, transaction_id, paid_at, time_source, evidence_id, ts))
                conn.commit()
                return True
            except BaseException:
                conn.rollback()
                raise
    except PaymentError:
        raise
    except Exception as exc:
        raise store.StoreError('Payment time verification unavailable') from exc


def list_time_pending_orders(limit=50):
    """Already recorded money needs polling too; it is no longer status=pending."""
    try:
        with closing(store._connect()) as conn:
            rows = conn.execute('SELECT ' + store._ORDER_COLS +
                " FROM orders WHERE status='paid' AND activation_status='pending_time_verification' "
                'ORDER BY created_at ASC LIMIT ?', (limit,)).fetchall()
            return [store._order_row_to_dict(row) for row in rows]
    except Exception as exc:
        raise store.StoreError('Payment time verification scan unavailable') from exc
