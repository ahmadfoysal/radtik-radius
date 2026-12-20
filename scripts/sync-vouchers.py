#!/usr/bin/env python3
"""
RadTik RADIUS API Server
Flask-based API server for syncing vouchers from Laravel to FreeRADIUS SQLite database.

Endpoints:
- POST /sync/vouchers - Sync batch of vouchers to RADIUS database
- DELETE /delete/voucher - Delete a voucher from RADIUS database
- GET /health - Health check endpoint
- POST /vouchers/details - Everything RADIUS knows about one voucher (read only)

Authentication: Bearer token (configured in config.ini)
"""

import sqlite3
import configparser
import logging
import os
import sys
from datetime import datetime
from functools import wraps
from flask import Flask, request, jsonify

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

# Initialize Flask app
app = Flask(__name__)

# Load configuration
config = configparser.ConfigParser()
config_path = os.path.join(os.path.dirname(__file__), 'config.ini')

if not os.path.exists(config_path):
    logger.error(f"Configuration file not found: {config_path}")
    sys.exit(1)

config.read(config_path)

# Configuration variables
DB_PATH = config.get('radius', 'db_path', fallback='/etc/freeradius/3.0/sqlite/radius.db')
AUTH_TOKEN = config.get('api', 'auth_token')
API_HOST = config.get('api', 'host', fallback='0.0.0.0')
API_PORT = config.getint('api', 'port', fallback=5000)
DEBUG_MODE = config.getboolean('api', 'debug', fallback=False)

# Validate configuration
if not AUTH_TOKEN or AUTH_TOKEN == 'your-secure-token-here':
    logger.error("AUTH_TOKEN not configured in config.ini! Please set a secure token.")
    sys.exit(1)

if not os.path.exists(DB_PATH):
    logger.error(f"RADIUS database not found: {DB_PATH}")
    sys.exit(1)


_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def radius_expiration_value(iso_utc: str) -> str:
    """
    "2026-11-12T10:00:00Z" (UTC, as sent by Laravel) -> "Nov 12 2026 16:00:00" in THIS server's
    local clock. FreeRADIUS reads the Expiration attribute in the server's local time zone (checked
    with FreeRADIUS 3.2: the same text is 6 hours off on a UTC+6 server), so the value must be
    converted. Month names are English whatever the server locale is.
    """
    from datetime import timezone
    text = str(iso_utc).strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone()  # server local time zone
    return f"{_MONTHS[local.month - 1]} {local.day:02d} {local.year} {local:%H:%M:%S}"


def valid_group_name(name) -> bool:
    """A MikroTik PPP profile name: printable, no quotes or control characters, max 64."""
    if not isinstance(name, str) or not 0 < len(name) <= 64:
        return False
    return all(32 <= ord(c) < 127 and c not in '"\'\\' for c in name)


def valid_ipv4(value) -> bool:
    """A plain dotted IPv4 address (no mask, no host name)."""
    import ipaddress
    if not isinstance(value, str):
        return False
    try:
        return isinstance(ipaddress.ip_address(value), ipaddress.IPv4Address) and value.count('.') == 3
    except ValueError:
        return False



def get_db_connection():
    """Get SQLite database connection"""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as e:
        logger.error(f"Database connection error: {e}")
        raise


def require_auth(f):
    """Decorator to require Bearer token authentication"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        auth_header = request.headers.get('Authorization')
        
        if not auth_header:
            logger.warning(f"Missing Authorization header from {request.remote_addr}")
            return jsonify({'error': 'Missing Authorization header'}), 401
        
        if not auth_header.startswith('Bearer '):
            logger.warning(f"Invalid Authorization format from {request.remote_addr}")
            return jsonify({'error': 'Invalid Authorization format. Use: Bearer <token>'}), 401
        
        token = auth_header.replace('Bearer ', '', 1)
        
        if token != AUTH_TOKEN:
            logger.warning(f"Invalid token from {request.remote_addr}")
            return jsonify({'error': 'Invalid authentication token'}), 401
        
        return f(*args, **kwargs)
    
    return decorated_function


@app.route('/health', methods=['GET'])
@require_auth
def health_check():
    """Health check endpoint"""
    try:
        # Test database connection
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM radcheck")
        count = cursor.fetchone()[0]
        conn.close()
        
        return jsonify({
            'status': 'healthy',
            'timestamp': datetime.now().isoformat(),
            'database': 'connected',
            'radcheck_records': count
        }), 200
    except Exception as e:
        logger.error(f"Health check failed: {e}")
        return jsonify({
            'status': 'unhealthy',
            'error': str(e)
        }), 500


@app.route('/sync/vouchers', methods=['POST'])
@require_auth
def sync_vouchers():
    """
    Sync batch of vouchers to RADIUS database
    
    Expected JSON payload:
    {
        "vouchers": [
            {
                "username": "ABC12345",
                "password": "pass123",
                "mikrotik_rate_limit": "512k/512k",
                "nas_identifier": "mikrotik-router-1"
            }
        ]
    }
    
    Returns:
    {
        "success": true,
        "synced": 250,
        "failed": 0,
        "errors": []
    }
    """
    try:
        data = request.get_json()
        
        if not data or 'vouchers' not in data:
            logger.warning(f"Invalid request payload from {request.remote_addr}")
            return jsonify({
                'success': False,
                'error': 'Missing vouchers array in request'
            }), 400
        
        vouchers = data['vouchers']
        
        if not isinstance(vouchers, list):
            return jsonify({
                'success': False,
                'error': 'vouchers must be an array'
            }), 400
        
        if len(vouchers) == 0:
            return jsonify({
                'success': True,
                'synced': 0,
                'failed': 0,
                'errors': []
            }), 200
        
        logger.info(f"Received sync request for {len(vouchers)} vouchers from {request.remote_addr}")
        
        # overwrite=true (a rebuilt server is being refilled from the database): what is in the
        # database wins, so an existing user is replaced instead of reported as a conflict.
        overwrite = bool(data.get('overwrite', False))

        synced = 0
        failed = 0
        errors = []
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        for voucher in vouchers:
            try:
                # Validate required fields
                # mikrotik_rate_limit is required for vouchers; a PPP secret (framed_protocol PPP)
                # takes its speed from the MikroTik PPP profile, so it may leave it out.
                is_ppp = voucher.get('framed_protocol') == 'PPP'
                required_fields = ['username', 'password', 'nas_identifier'] + ([] if is_ppp else ['mikrotik_rate_limit'])
                missing_fields = [field for field in required_fields if field not in voucher]
                
                if missing_fields:
                    raise ValueError(f"Missing required fields: {', '.join(missing_fields)}")
                
                username = voucher['username']
                password = voucher['password']
                rate_limit = voucher.get('mikrotik_rate_limit') or None
                nas_identifier = voucher['nas_identifier']
                mac_address = voucher.get('mac_address')   # optional: MAC binding to restore
                disabled = bool(voucher.get('disabled'))   # optional: voucher is disabled
                expiration = voucher.get('expiration')     # optional: UTC moment RADIUS must reject after
                expiration_value = radius_expiration_value(expiration) if expiration else None  # ValueError if malformed
                # PPP secrets (radtik-radius 1.4.0): only allowed with framed_protocol PPP.
                framed_protocol = voucher.get('framed_protocol')
                if framed_protocol not in (None, '', 'PPP'):
                    raise ValueError("framed_protocol must be PPP")
                mikrotik_group = voucher.get('mikrotik_group') or None   # MikroTik PPP profile name
                framed_ip = voucher.get('framed_ip') or None             # static IPv4 address
                if (mikrotik_group or framed_ip) and not is_ppp:
                    raise ValueError("mikrotik_group and framed_ip are only for PPP users")
                if mikrotik_group is not None and not valid_group_name(mikrotik_group):
                    raise ValueError("Invalid mikrotik_group")
                if framed_ip is not None and not valid_ipv4(framed_ip):
                    raise ValueError("Invalid framed_ip")

                if overwrite:
                    # Replace everything RADTik manages for this user, then write it again below.
                    # A MAC binding that RADIUS has but the database does not know yet (first login
                    # not reported yet) is kept; the database value replaces it only when it has one.
                    managed = ['Cleartext-Password', 'NAS-Identifier', 'Expiration', 'Framed-Protocol'] + (['Calling-Station-Id'] if mac_address else [])
                    cursor.execute(
                        "DELETE FROM radcheck WHERE username = ? AND (attribute IN (%s) "
                        "OR (attribute = 'Auth-Type' AND value = 'Reject'))" % ','.join('?' * len(managed)),
                        (username, *managed)
                    )
                    cursor.execute(
                        "DELETE FROM radreply WHERE username = ? AND attribute IN "
                        "('Mikrotik-Rate-Limit', 'Mikrotik-Group', 'Framed-IP-Address')",
                        (username,)
                    )
                
                # Check if voucher already exists
                cursor.execute(
                    "SELECT COUNT(*) FROM radcheck WHERE username = ? AND attribute = 'Cleartext-Password'",
                    (username,)
                )
                exists = cursor.fetchone()[0] > 0
                
                if exists:
                    # Idempotent: the same voucher sent again (e.g. a retry after a lost
                    # answer) is a success. A different password or NAS is a real conflict.
                    cursor.execute(
                        "SELECT attribute, value FROM radcheck WHERE username = ? "
                        "AND attribute IN ('Cleartext-Password', 'NAS-Identifier')",
                        (username,)
                    )
                    current = {row[0]: row[1] for row in cursor.fetchall()}
                    if current.get('Cleartext-Password') == password and current.get('NAS-Identifier') == nas_identifier:
                        synced += 1
                        logger.info(f"Voucher {username} already exists with the same data, treated as synced")
                    else:
                        logger.warning(f"Voucher {username} already exists with different credentials")
                        errors.append(f"{username}: Already exists with different credentials")
                        failed += 1
                    continue
                
                # Insert into radcheck table (2 rows per voucher)
                # Row 1: Password
                cursor.execute(
                    "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                    (username, 'Cleartext-Password', ':=', password)
                )
                
                # Row 2: NAS Identifier (for router binding)
                cursor.execute(
                    "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                    (username, 'NAS-Identifier', '==', nas_identifier)
                )
                
                # Optional state that lives in RADIUS too (restored after a rebuild)
                if mac_address:
                    cursor.execute(
                        "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Calling-Station-Id', '==', mac_address)
                    )
                if disabled:
                    cursor.execute(
                        "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Auth-Type', ':=', 'Reject')
                    )
                if expiration_value:
                    cursor.execute(
                        "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Expiration', ':=', expiration_value)
                    )

                if is_ppp:
                    # Marks the user as a PPP secret: the authorize rule in sites-enabled/default
                    # rejects a PPP login of a user without it (a hotspot voucher), and this check
                    # item rejects a hotspot login of a PPP secret (no Framed-Protocol in it).
                    cursor.execute(
                        "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Framed-Protocol', '==', 'PPP')
                    )

                # radreply: the voucher's rate limit; a PPP secret's profile / static address
                if rate_limit:
                    cursor.execute(
                        "INSERT INTO radreply (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Mikrotik-Rate-Limit', ':=', rate_limit)
                    )
                if mikrotik_group:
                    cursor.execute(
                        "INSERT INTO radreply (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Mikrotik-Group', ':=', mikrotik_group)
                    )
                if framed_ip:
                    cursor.execute(
                        "INSERT INTO radreply (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Framed-IP-Address', ':=', framed_ip)
                    )
                
                synced += 1
                logger.debug(f"Successfully synced voucher: {username}")
                
            except ValueError as e:
                failed += 1
                error_msg = f"{voucher.get('username', 'unknown')}: {str(e)}"
                errors.append(error_msg)
                logger.error(f"Validation error: {error_msg}")
                
            except sqlite3.Error as e:
                failed += 1
                error_msg = f"{username}: Database error - {str(e)}"
                errors.append(error_msg)
                logger.error(f"Database error for {username}: {e}")
                
            except Exception as e:
                failed += 1
                error_msg = f"{voucher.get('username', 'unknown')}: {str(e)}"
                errors.append(error_msg)
                logger.error(f"Unexpected error: {error_msg}")
        
        # Commit all changes
        conn.commit()
        conn.close()
        
        success = failed == 0
        
        logger.info(f"Sync completed: {synced} synced, {failed} failed")
        
        return jsonify({
            'success': success,
            'synced': synced,
            'failed': failed,
            'errors': errors
        }), 200 if success else 207  # 207 Multi-Status for partial success
        
    except Exception as e:
        logger.error(f"Sync endpoint error: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/delete/voucher', methods=['DELETE'])
@require_auth
def delete_voucher():
    """
    Delete a voucher from RADIUS database
    
    Expected JSON payload:
    {
        "username": "ABC12345"
    }
    
    Returns:
    {
        "success": true,
        "message": "Voucher deleted successfully"
    }
    """
    try:
        data = request.get_json()
        
        if not data or 'username' not in data:
            return jsonify({
                'success': False,
                'error': 'Missing username in request'
            }), 400
        
        username = data['username']
        
        logger.info(f"Deleting voucher: {username}")
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Delete from radcheck
        cursor.execute("DELETE FROM radcheck WHERE username = ?", (username,))
        radcheck_deleted = cursor.rowcount
        
        # Delete from radreply
        cursor.execute("DELETE FROM radreply WHERE username = ?", (username,))
        radreply_deleted = cursor.rowcount
        
        # Delete from radpostauth
        cursor.execute("DELETE FROM radpostauth WHERE username = ?", (username,))
        radpostauth_deleted = cursor.rowcount
        
        conn.commit()
        conn.close()
        
        if radcheck_deleted == 0 and radreply_deleted == 0:
            logger.warning(f"Voucher not found: {username}")
            return jsonify({
                'success': False,
                'error': 'Voucher not found'
            }), 404
        
        logger.info(f"Voucher deleted: {username} ({radcheck_deleted} radcheck, {radreply_deleted} radreply, {radpostauth_deleted} radpostauth)")
        
        return jsonify({
            'success': True,
            'message': 'Voucher deleted successfully',
            'deleted': {
                'radcheck': radcheck_deleted,
                'radreply': radreply_deleted,
                'radpostauth': radpostauth_deleted
            }
        }), 200
        
    except Exception as e:
        logger.error(f"Delete endpoint error: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/vouchers/usernames', methods=['GET'])
@require_auth
def list_usernames():
    """
    List the usernames this RADIUS server has, page by page (keyset paging), so Laravel can
    compare them with its database (reconcile, #78).

    Query: ?after=<last username of the previous page>&limit=5000 (max 5000)

    Returns:
    {"success": true, "usernames": ["A", "B"], "next": "B"}     "next" is null on the last page
    """
    after = request.args.get('after', '')
    try:
        limit = max(1, min(int(request.args.get('limit', 5000)), 5000))
    except ValueError:
        return jsonify({'success': False, 'error': 'limit must be a number'}), 400

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT DISTINCT username FROM radcheck WHERE attribute = 'Cleartext-Password' AND username > ? "
            "ORDER BY username LIMIT ?",
            (after, limit + 1)
        )
        rows = [row[0] for row in cursor.fetchall()]
        has_more = len(rows) > limit
        usernames = rows[:limit]

        return jsonify({
            'success': True,
            'usernames': usernames,
            'next': usernames[-1] if has_more else None
        }), 200
    except Exception as e:
        logger.error(f"List usernames error: {e}")
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        if conn is not None:
            conn.close()


def _to_utc_iso(value):
    """radacct times are epoch seconds (queries.conf event_timestamp); radpostauth.authdate is local text."""
    from datetime import timezone
    if value is None or value == '':
        return None
    try:
        return datetime.fromtimestamp(int(float(value)), tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except (TypeError, ValueError):
        pass
    try:
        text = str(value).strip().replace(' ', 'T', 1).split('.', 1)[0]
        return datetime.fromisoformat(text).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        return None


@app.route('/vouchers/details', methods=['POST'])
@require_auth
def voucher_details():
    """
    Everything RADIUS knows about ONE voucher, read only (panel voucher page and login checker, #137).

    Body: {"username": "ABC123"}
    The password itself is never returned: only its SHA-256, so the panel can compare it with its own copy.
    Times are UTC ("...Z").
    """
    import hashlib
    from datetime import timezone

    data = request.get_json(silent=True) or {}
    username = str(data.get('username', '')).strip()
    if not username or len(username) > 64:
        return jsonify({'success': False, 'error': 'username is required (max 64 characters)'}), 400

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT attribute, op, value FROM radcheck WHERE username = ? ORDER BY id", (username,))
        check = []
        password_sha256 = None
        for row in cursor.fetchall():
            if row['attribute'] == 'Cleartext-Password':
                password_sha256 = hashlib.sha256(str(row['value']).encode('utf-8')).hexdigest()
                check.append({'attribute': row['attribute'], 'op': row['op'], 'value': '(hidden)'})
            else:
                check.append({'attribute': row['attribute'], 'op': row['op'], 'value': row['value']})

        cursor.execute("SELECT attribute, op, value FROM radreply WHERE username = ? ORDER BY id", (username,))
        reply = [{'attribute': r['attribute'], 'op': r['op'], 'value': r['value']} for r in cursor.fetchall()]

        cursor.execute("SELECT groupname FROM radusergroup WHERE username = ? ORDER BY priority", (username,))
        groups = [r['groupname'] for r in cursor.fetchall()]

        cursor.execute(
            "SELECT acctsessionid, acctstarttime, acctupdatetime, acctstoptime, acctsessiontime, "
            "acctinputoctets, acctoutputoctets, nasipaddress, nasportid, callingstationid, framedipaddress, "
            "acctterminatecause FROM radacct WHERE username = ? ORDER BY radacctid DESC LIMIT 20",
            (username,)
        )
        sessions = [{
            'session_id': r['acctsessionid'],
            'start': _to_utc_iso(r['acctstarttime']),
            'update': _to_utc_iso(r['acctupdatetime']),
            'stop': _to_utc_iso(r['acctstoptime']),
            'seconds': int(r['acctsessiontime'] or 0),
            'download': int(r['acctoutputoctets'] or 0),  # to the customer
            'upload': int(r['acctinputoctets'] or 0),
            'nas_ip': r['nasipaddress'],
            'nas_port': r['nasportid'],
            'mac': r['callingstationid'],
            'ip': r['framedipaddress'],
            'terminate_cause': r['acctterminatecause'],
            'open': r['acctstoptime'] in (None, ''),
        } for r in cursor.fetchall()]

        cursor.execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN acctstoptime IS NULL OR acctstoptime = '' THEN 1 ELSE 0 END) AS open_n, "
            "COALESCE(SUM(acctsessiontime), 0) AS secs, COALESCE(SUM(acctoutputoctets), 0) AS down, "
            "COALESCE(SUM(acctinputoctets), 0) AS up, MIN(acctstarttime) AS first FROM radacct WHERE username = ?",
            (username,)
        )
        t = cursor.fetchone()
        totals = {
            'sessions': int(t['n'] or 0),
            'open_sessions': int(t['open_n'] or 0),
            'seconds': int(t['secs'] or 0),
            'download': int(t['down'] or 0),
            'upload': int(t['up'] or 0),
            'first_start': _to_utc_iso(t['first']),
        }

        cursor.execute(
            "SELECT reply, authdate, calling_station_id, nas_identifier FROM radpostauth "
            "WHERE username = ? ORDER BY id DESC LIMIT 30",
            (username,)
        )
        attempts = [{
            'at': _to_utc_iso(r['authdate']),
            'reply': r['reply'],
            'mac': r['calling_station_id'],
            'nas': r['nas_identifier'],
        } for r in cursor.fetchall()]

        return jsonify({
            'success': True,
            'username': username,
            'exists': password_sha256 is not None,
            'password_sha256': password_sha256,
            'check': check,
            'reply': reply,
            'groups': groups,
            'sessions': sessions,
            'totals': totals,
            'attempts': attempts,
            'server_time': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        }), 200
    except Exception as e:
        logger.error(f"Voucher details error: {e}")
        return jsonify({'success': False, 'error': 'Could not read the RADIUS database'}), 500
    finally:
        if conn is not None:
            conn.close()


@app.route('/delete/vouchers', methods=['POST'])
@require_auth
def delete_vouchers():
    """
    Delete many vouchers from the RADIUS database with one request (#77).

    Expected JSON payload:
    {"usernames": ["ABC12345", "DEF67890"]}      (at most 1000)

    Idempotent: a username that does not exist counts as deleted. One transaction, so either
    every username is deleted or (on a database error) none and the failure is reported for all.

    Returns:
    {"success": true, "requested": 2, "deleted": 1, "failed": 0, "errors": []}
    """
    data = request.get_json(silent=True)

    if not data or not isinstance(data.get('usernames'), list):
        return jsonify({'success': False, 'error': 'Missing usernames array in request'}), 400

    usernames = [u for u in data['usernames'] if isinstance(u, str) and u]
    usernames = list(dict.fromkeys(usernames))  # unique, keep order

    if len(usernames) != len(data['usernames']) and len(usernames) == 0:
        return jsonify({'success': False, 'error': 'usernames must be non-empty strings'}), 400

    if len(usernames) > 1000:
        return jsonify({'success': False, 'error': 'At most 1000 usernames per request'}), 400

    if not usernames:
        return jsonify({'success': True, 'requested': 0, 'deleted': 0, 'failed': 0, 'errors': []}), 200

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        deleted = 0
        for username in usernames:
            cursor.execute("DELETE FROM radcheck WHERE username = ?", (username,))
            found = cursor.rowcount
            cursor.execute("DELETE FROM radreply WHERE username = ?", (username,))
            found += cursor.rowcount
            cursor.execute("DELETE FROM radpostauth WHERE username = ?", (username,))
            if found > 0:
                deleted += 1

        conn.commit()
        logger.info(f"Batch delete: {len(usernames)} requested, {deleted} existed and were deleted")

        return jsonify({
            'success': True,
            'requested': len(usernames),
            'deleted': deleted,
            'failed': 0,
            'errors': []
        }), 200

    except Exception as e:
        if conn is not None:
            conn.rollback()
        logger.error(f"Batch delete failed, nothing deleted: {e}")
        return jsonify({
            'success': False,
            'requested': len(usernames),
            'deleted': 0,
            'failed': len(usernames),
            'errors': [f"{u}: {str(e)}" for u in usernames[:50]]
        }), 207
    finally:
        if conn is not None:
            conn.close()


@app.route('/reset/voucher', methods=['POST'])
@require_auth
def reset_voucher():
    """Remove a voucher's Calling-Station-Id binding without deleting it."""
    try:
        data = request.get_json()
        if not data or 'username' not in data:
            return jsonify({
                'success': False,
                'error': 'Missing username in request'
            }), 400

        username = data['username']
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM radcheck WHERE username = ? AND attribute = 'Calling-Station-Id'",
            (username,)
        )
        deleted = cursor.rowcount
        conn.commit()
        conn.close()

        logger.info(f"Reset MAC binding for {username}: {deleted} row(s) removed")

        return jsonify({
            'success': True,
            'message': 'Voucher MAC binding reset successfully',
            'deleted': deleted,
        }), 200
    except Exception as e:
        logger.error(f"Reset voucher endpoint error: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/toggle/voucher-status', methods=['POST'])
@require_auth
def toggle_voucher_status():
    """
    Enable or disable a voucher in RADIUS database
    
    When disabling: Adds Auth-Type = Reject to block authentication
    When enabling: Removes Auth-Type = Reject to allow authentication
    
    Expected JSON payload:
    {
        "username": "ABC12345",
        "status": "disabled"  // or "active"
    }
    
    Returns:
    {
        "success": true,
        "message": "Voucher status updated successfully",
        "status": "disabled"
    }
    """
    try:
        data = request.get_json()
        
        if not data or 'username' not in data or 'status' not in data:
            return jsonify({
                'success': False,
                'error': 'Missing username or status in request'
            }), 400
        
        username = data['username']
        status = data['status']
        
        if status not in ['active', 'disabled']:
            return jsonify({
                'success': False,
                'error': 'Invalid status. Must be "active" or "disabled"'
            }), 400
        
        logger.info(f"Toggling voucher status: {username} → {status}")
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Check if voucher exists
        cursor.execute(
            "SELECT COUNT(*) FROM radcheck WHERE username = ? AND attribute = 'Cleartext-Password'",
            (username,)
        )
        exists = cursor.fetchone()[0] > 0
        
        if not exists:
            conn.close()
            return jsonify({
                'success': False,
                'error': 'Voucher not found in RADIUS database'
            }), 404
        
        if status == 'disabled':
            # Check if Auth-Type Reject already exists
            cursor.execute(
                "SELECT COUNT(*) FROM radcheck WHERE username = ? AND attribute = 'Auth-Type' AND value = 'Reject'",
                (username,)
            )
            reject_exists = cursor.fetchone()[0] > 0
            
            if not reject_exists:
                # Add Auth-Type = Reject to disable authentication
                cursor.execute(
                    "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                    (username, 'Auth-Type', ':=', 'Reject')
                )
                conn.commit()
                logger.info(f"Voucher disabled: {username} (Auth-Type = Reject added)")
            else:
                logger.info(f"Voucher already disabled: {username}")
        else:
            # status == 'active'
            # Remove Auth-Type = Reject to enable authentication
            cursor.execute(
                "DELETE FROM radcheck WHERE username = ? AND attribute = 'Auth-Type' AND value = 'Reject'",
                (username,)
            )
            deleted_count = cursor.rowcount
            conn.commit()
            
            if deleted_count > 0:
                logger.info(f"Voucher enabled: {username} (Auth-Type = Reject removed)")
            else:
                logger.info(f"Voucher already enabled: {username}")
        
        conn.close()
        
        return jsonify({
            'success': True,
            'message': 'Voucher status updated successfully',
            'status': status
        }), 200
        
    except Exception as e:
        logger.error(f"Toggle status endpoint error: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/sync-mac-bindings', methods=['POST'])
@require_auth
def sync_mac_bindings():
    """
    Sync MAC address bindings from MikroTik to RADIUS database
    
    Expected JSON payload:
    {
        "bindings": [
            {
                "username": "ABC12345",
                "mac_address": "AA:BB:CC:DD:EE:FF",
                "profile": "default"
            }
        ]
    }
    
    Returns:
    {
        "success": true,
        "synced": 10,
        "updated": 5,
        "failed": 0,
        "errors": []
    }
    """
    try:
        data = request.get_json()
        
        if not data or 'bindings' not in data:
            logger.warning(f"Invalid MAC binding request from {request.remote_addr}")
            return jsonify({
                'success': False,
                'error': 'Missing bindings array in request'
            }), 400
        
        bindings = data['bindings']
        
        if not isinstance(bindings, list):
            return jsonify({
                'success': False,
                'error': 'bindings must be an array'
            }), 400
        
        if len(bindings) == 0:
            return jsonify({
                'success': True,
                'synced': 0,
                'updated': 0,
                'failed': 0,
                'errors': []
            }), 200
        
        logger.info(f"Received MAC binding sync request for {len(bindings)} users from {request.remote_addr}")
        
        synced = 0  # New records inserted
        updated = 0  # Existing records updated
        failed = 0
        errors = []
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        for binding in bindings:
            try:
                # Validate required fields
                if 'username' not in binding or 'mac_address' not in binding:
                    raise ValueError("Missing username or mac_address")
                
                username = binding['username']
                mac_address = binding['mac_address']
                
                # Check if MAC binding already exists for this user
                cursor.execute(
                    "SELECT id, value FROM radcheck WHERE username = ? AND attribute = 'Calling-Station-Id'",
                    (username,)
                )
                existing = cursor.fetchone()
                
                if existing:
                    # Update existing MAC binding
                    existing_mac = existing['value']
                    
                    if existing_mac != mac_address:
                        cursor.execute(
                            "UPDATE radcheck SET value = ? WHERE username = ? AND attribute = 'Calling-Station-Id'",
                            (mac_address, username)
                        )
                        updated += 1
                        logger.info(f"Updated MAC for {username}: {existing_mac} → {mac_address}")
                    else:
                        logger.debug(f"MAC binding unchanged for {username}: {mac_address}")
                        synced += 1  # Count as synced even though no change
                else:
                    # Insert new MAC binding
                    cursor.execute(
                        "INSERT INTO radcheck (username, attribute, op, value) VALUES (?, ?, ?, ?)",
                        (username, 'Calling-Station-Id', '==', mac_address)
                    )
                    synced += 1
                    logger.info(f"Added MAC binding for {username}: {mac_address}")
                
            except ValueError as e:
                failed += 1
                error_msg = f"{binding.get('username', 'unknown')}: {str(e)}"
                errors.append(error_msg)
                logger.error(f"Validation error: {error_msg}")
                
            except sqlite3.Error as e:
                failed += 1
                error_msg = f"{username}: Database error - {str(e)}"
                errors.append(error_msg)
                logger.error(f"Database error for {username}: {e}")
                
            except Exception as e:
                failed += 1
                error_msg = f"{binding.get('username', 'unknown')}: {str(e)}"
                errors.append(error_msg)
                logger.error(f"Unexpected error: {error_msg}")
        
        # Commit all changes
        conn.commit()
        conn.close()
        
        success = failed == 0
        
        logger.info(f"MAC binding sync completed: {synced} new, {updated} updated, {failed} failed")
        
        return jsonify({
            'success': success,
            'synced': synced,
            'updated': updated,
            'failed': failed,
            'errors': errors
        }), 200 if success else 207  # 207 Multi-Status for partial success
        
    except Exception as e:
        logger.error(f"MAC binding sync endpoint error: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/stats', methods=['GET'])
@require_auth
def get_stats():
    """Get RADIUS database statistics"""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Count unique users
        cursor.execute("SELECT COUNT(DISTINCT username) FROM radcheck WHERE attribute = 'Cleartext-Password'")
        total_users = cursor.fetchone()[0]
        
        # Count MAC bindings
        cursor.execute("SELECT COUNT(*) FROM radcheck WHERE attribute = 'Calling-Station-Id'")
        mac_bindings_count = cursor.fetchone()[0]
        
        # Count total records
        cursor.execute("SELECT COUNT(*) FROM radcheck")
        radcheck_count = cursor.fetchone()[0]
        
        cursor.execute("SELECT COUNT(*) FROM radreply")
        radreply_count = cursor.fetchone()[0]
        
        # Get NAS identifiers
        cursor.execute("SELECT DISTINCT value FROM radcheck WHERE attribute = 'NAS-Identifier'")
        nas_identifiers = [row[0] for row in cursor.fetchall()]
        
        conn.close()
        
        return jsonify({
            'total_users': total_users,
            'mac_bindings': mac_bindings_count,
            'radcheck_records': radcheck_count,
            'radreply_records': radreply_count,
            'nas_identifiers': nas_identifiers,
            'timestamp': datetime.now().isoformat()
        }), 200
        
    except Exception as e:
        logger.error(f"Stats endpoint error: {e}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.errorhandler(404)
def not_found(e):
    """Handle 404 errors"""
    return jsonify({
        'error': 'Endpoint not found',
        'available_endpoints': [
            'GET /health',
            'POST /sync/vouchers',
            'POST /sync-mac-bindings',
            'POST /vouchers/details',
            'DELETE /delete/voucher',
            'GET /stats'
        ]
    }), 404


@app.errorhandler(500)
def internal_error(e):
    """Handle 500 errors"""
    logger.error(f"Internal server error: {e}")
    return jsonify({
        'error': 'Internal server error',
        'message': str(e)
    }), 500


def main():
    """Main entry point"""
    logger.info("=" * 60)
    logger.info("RadTik RADIUS API Server Starting")
    logger.info("=" * 60)
    logger.info(f"Database: {DB_PATH}")
    logger.info(f"Listening on: {API_HOST}:{API_PORT}")
    logger.info(f"Debug mode: {DEBUG_MODE}")
    logger.info("Endpoints:")
    logger.info("  - GET  /health              (Health check)")
    logger.info("  - POST /sync/vouchers       (Sync vouchers)")
    logger.info("  - POST /sync-mac-bindings   (Sync MAC bindings)")
    logger.info("  - DELETE /delete/voucher    (Delete voucher)")
    logger.info("  - GET  /stats               (Database stats)")
    logger.info("=" * 60)
    
    # Run Flask app
    app.run(
        host=API_HOST,
        port=API_PORT,
        debug=DEBUG_MODE,
        threaded=True
    )


if __name__ == '__main__':
    main()
