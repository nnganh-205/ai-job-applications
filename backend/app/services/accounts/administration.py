"""Administrator provisioning, account controls and an append-only activity log."""
import json
import os
import secrets
import time
from pathlib import Path
from uuid import uuid4
from backend.app.core.config import PROJECT_ROOT
from backend.app.db import auth_repository as accounts, database
from backend.app.services.accounts import auth


class AdminConflict(ValueError):
    pass


def audit(store, actor, action, target, detail=''):
    store.execute('INSERT INTO admin_audit(audit_id,actor_id,action,target_id,detail,created_at) VALUES (?,?,?,?,?,?)',
                  ('audit_' + uuid4().hex, actor, action, target, detail, time.time()))


def bootstrap_admin():
    """Provision once. Never promote an existing public signup or reset on restart."""
    with accounts.transaction() as store:
        if store.postgres:
            store.execute("SELECT pg_advisory_xact_lock(hashtext('kltn_admin_accounts'))")
        if store.execute("SELECT user_id FROM auth_users WHERE role='admin' LIMIT 1").fetchone():
            return
        path = Path(os.getenv('ADMIN_BOOTSTRAP_PATH', str(PROJECT_ROOT/'backend/storage/admin-bootstrap.json')))
        saved = json.loads(path.read_text()) if path.is_file() else {}
        email = auth.normalize_email(os.getenv('ADMIN_EMAIL') or saved.get('email') or 'admin@career.local')
        password = os.getenv('ADMIN_PASSWORD') or saved.get('password') or secrets.token_urlsafe(18)
        if not 12 <= len(password) <= 128:
            raise ValueError('ADMIN_PASSWORD cần từ 12 đến 128 ký tự.')
        if store.execute('SELECT user_id FROM auth_users WHERE email=?', (email,)).fetchone():
            raise AdminConflict('Email quản trị đã thuộc tài khoản khác. Chọn ADMIN_EMAIL riêng để khởi tạo an toàn.')
        user_id = 'user_' + uuid4().hex
        store.execute("INSERT INTO auth_users(user_id,email,full_name,password_hash,created_at,role,is_active) VALUES (?,?,?,?,?,'admin',1)",
                      (user_id, email, 'Quản trị viên', auth.hash_password(password), time.time()))
        from backend.app.core.workspace import workspace
        from backend.app.db import profile_repository
        from backend.app.schemas.profile import MasterProfile
        with workspace(user_id):
            profile_repository.save_master_profile('account_' + user_id,
                MasterProfile(contact={'full_name': 'Quản trị viên', 'email': email}, experience=[], project=[], education=[], involvement=[], skills=[]),
                connection=store.connection if store.postgres else None)
        audit(store, user_id, 'admin.bootstrap', user_id, 'Khởi tạo tài khoản quản trị')
        # This local file is ignored by Git and never served by the web app.
        if not os.getenv('ADMIN_PASSWORD') and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as output:
                json.dump({'email': email, 'password': password, 'login_url': '/login?next=/admin'}, output, ensure_ascii=False, indent=2)
        if path.exists():
            os.chmod(path, 0o600)


def users():
    with accounts.transaction() as store:
        rows = store.execute('''SELECT u.user_id,u.email,u.full_name,u.role,u.is_active,u.created_at,
            (SELECT count(*) FROM auth_sessions s WHERE s.user_id=u.user_id AND s.expires_at>?) AS active_sessions
            FROM auth_users u ORDER BY u.created_at DESC''', (time.time(),)).fetchall()
    return [{**dict(row), 'is_active': bool(row['is_active'])} for row in rows]


def update_user(actor, target, changes):
    with accounts.transaction() as store:
        if store.postgres:
            store.execute("SELECT pg_advisory_xact_lock(hashtext('kltn_admin_accounts'))")
        row = store.execute('SELECT * FROM auth_users WHERE user_id=?', (target,)).fetchone()
        if row is None:
            raise LookupError('Không tìm thấy tài khoản.')
        role = changes.get('role', row['role'])
        active = int(changes.get('is_active', row['is_active']))
        password = changes.get('password')
        if actor == target and (role != row['role'] or active != row['is_active']):
            raise AdminConflict('Không thể tự khóa hoặc tự đổi quyền tài khoản đang dùng.')
        if row['role'] == 'admin' and row['is_active'] and (role != 'admin' or not active):
            total = store.execute("SELECT count(*) AS total FROM auth_users WHERE role='admin' AND is_active=1").fetchone()['total']
            if total <= 1:
                raise AdminConflict('Hệ thống phải còn ít nhất một quản trị viên đang hoạt động.')
        if password and not 12 <= len(password) <= 128:
            raise ValueError('Mật khẩu đặt lại cần từ 12 đến 128 ký tự.')
        store.execute('UPDATE auth_users SET role=?,is_active=?,password_hash=? WHERE user_id=?',
                      (role, active, auth.hash_password(password) if password else row['password_hash'], target))
        if password or role != row['role'] or active != row['is_active']:
            store.execute('DELETE FROM auth_sessions WHERE user_id=?', (target,))
        actions = []
        if role != row['role']: actions.append('Đổi quyền: ' + role)
        if active != row['is_active']: actions.append('Mở khóa' if active else 'Khóa tài khoản')
        if password: actions.append('Đặt lại mật khẩu')
        if actions: audit(store, actor, 'account.update', target, row['full_name'] + ' · ' + '; '.join(actions))
    return {'updated': True}


def activity():
    with accounts.transaction() as store:
        rows = store.execute('SELECT a.*,u.full_name AS actor_name FROM admin_audit a LEFT JOIN auth_users u ON u.user_id=a.actor_id ORDER BY a.created_at DESC LIMIT 100').fetchall()
    return [dict(row) for row in rows]


def task_list():
    if not database.enabled():
        return {'available': False, 'items': []}
    with database.connect() as connection:
        rows = connection.execute('''SELECT t.task_id,t.kind,t.status,t.attempt,t.error,t.created_at,t.updated_at,
            u.full_name AS owner_name,u.email AS owner_email,u.is_active AS owner_active
            FROM kltn_app.tasks t LEFT JOIN kltn_app.auth_users u ON u.user_id=t.owner_id
            ORDER BY t.created_at DESC LIMIT 100''').fetchall()
    return {'available': True, 'items': [{**dict(row), 'created_at': row['created_at'].isoformat(), 'updated_at': row['updated_at'].isoformat()} for row in rows]}


def retry_task(actor, task_id):
    from backend.app.services.background import tasks
    tasks.require_database()
    with database.connect() as connection, connection.transaction():
        row = connection.execute('SELECT t.owner_id,u.is_active FROM kltn_app.tasks t LEFT JOIN kltn_app.auth_users u ON u.user_id=t.owner_id WHERE task_id=%s FOR UPDATE OF t', (task_id,)).fetchone()
        if row is None: raise LookupError('Không tìm thấy tác vụ.')
        if row['is_active'] == 0: raise AdminConflict('Mở khóa tài khoản trước khi thử lại tác vụ.')
        updated = connection.execute("UPDATE kltn_app.tasks SET status='queued',result=NULL,error=NULL,progress=NULL,worker_token=NULL,updated_at=now() WHERE task_id=%s AND status='failed' RETURNING task_id", (task_id,)).fetchone()
        if not updated: raise AdminConflict('Chỉ thử lại tác vụ đã thất bại.')
        audit(accounts.Store(connection, True), actor, 'task.retry', task_id, 'Đưa tác vụ lỗi trở lại hàng chờ')
    return {'queued': True}


def overview():
    from backend.app.services import knowledge
    members = users()
    documents = knowledge.list_documents()
    now = time.time()
    days = [time.strftime('%Y-%m-%d', time.gmtime(now - n*86400)) for n in range(6, -1, -1)]
    trend = [{'date': day, 'accounts': sum(time.strftime('%Y-%m-%d', time.gmtime(u['created_at'])) == day for u in members)} for day in days]
    result = dict(accounts=len(members), active_accounts=sum(u['is_active'] for u in members),
                  admins=sum(u['role'] == 'admin' for u in members), documents=len(documents),
                  published=sum(d['status'] == 'published' for d in documents),
                  chunks=sum(d['chunk_count'] for d in documents if d['status'] == 'published'),
                  recent_accounts=members[:5], trend=trend, tasks_available=database.enabled(),
                  tasks={'queued': 0, 'running': 0, 'completed': 0, 'failed': 0}, jobs=0)
    if database.enabled():
        with database.connect() as c:
            result['tasks'].update({r['status']: r['total'] for r in c.execute('SELECT status,count(*) AS total FROM kltn_app.tasks GROUP BY status').fetchall()})
            result['jobs'] = c.execute('SELECT count(*) AS total FROM kltn_app.job_postings').fetchone()['total']
    return result


def chi_tiet_tai_khoan(user_id):
    with accounts.transaction() as store:
        row = store.execute('SELECT user_id,email,full_name,role,is_active,created_at FROM auth_users WHERE user_id=?', (user_id,)).fetchone()
        if row is None:
            raise LookupError('Không tìm thấy tài khoản.')
        phien = store.execute('SELECT count(*) AS total,max(expires_at) AS latest_expiry FROM auth_sessions WHERE user_id=? AND expires_at>?', (user_id, time.time())).fetchone()
    thong_tin = dict(row)
    thong_tin.update(is_active=bool(row['is_active']), active_sessions=phien['total'], latest_session_expiry=phien['latest_expiry'])
    thong_tin['resources'] = {}
    if database.enabled():
        with database.connect() as connection:
            rows = connection.execute("SELECT kind,count(*) AS total FROM kltn_app.records WHERE starts_with(kind,%s) GROUP BY kind", (user_id + ':',)).fetchall()
            thong_tin['resources'] = {r['kind'].split(':', 1)[1]:r['total'] for r in rows}
    return thong_tin


def thu_hoi_phien(actor, user_id):
    with accounts.transaction() as store:
        row = store.execute('SELECT full_name FROM auth_users WHERE user_id=?', (user_id,)).fetchone()
        if row is None:
            raise LookupError('Không tìm thấy tài khoản.')
        store.execute('DELETE FROM auth_sessions WHERE user_id=?', (user_id,))
        audit(store, actor, 'account.sessions_revoke', user_id, row['full_name'])
    return {'revoked': True}


def cau_hinh_may():
    if database.enabled():
        with database.connect() as connection:
            row = connection.execute("SELECT payload FROM kltn_app.records WHERE kind='admin_hatang' AND record_id='ollama'").fetchone()
        if row:
            return row['payload']
    return dict(ten_may='Máy AI', ma_may='', don_gia_gio_usd=0, ngan_sach_usd=0,
                gio_bat_dau=None, dang_tinh_phi=False, ghi_chu='', revision=0)


def luu_cau_hinh_may(actor, payload):
    from datetime import datetime, timezone
    if not database.enabled():
        raise ValueError('Lưu cấu hình máy chủ cần PostgreSQL.')
    if payload.get('gio_bat_dau'):
        moc = datetime.fromisoformat(payload['gio_bat_dau'].replace('Z', '+00:00'))
        if moc.tzinfo is None or moc > datetime.now(timezone.utc):
            raise ValueError('Thời điểm bắt đầu cần có múi giờ và không ở tương lai.')
    elif payload.get('dang_tinh_phi'):
        raise ValueError('Nhập thời điểm bắt đầu tính phí.')
    from psycopg.types.json import Jsonb
    with database.connect() as connection, connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(hashtext('kltn_admin_hatang'))")
        row = connection.execute("SELECT payload FROM kltn_app.records WHERE kind='admin_hatang' AND record_id='ollama' FOR UPDATE").fetchone()
        cu = row['payload'] if row else {'revision': 0}
        if cu['revision'] != payload['expected_revision']:
            raise AdminConflict('Cấu hình đã thay đổi. Tải lại trước khi lưu.')
        value = {k:v for k,v in payload.items() if k != 'expected_revision'}
        value.update(revision=cu['revision']+1, updated_at=time.time(),
                     gio_ket_thuc=None if value.get('dang_tinh_phi') else (cu.get('gio_ket_thuc') or datetime.now(timezone.utc).isoformat()))
        connection.execute("INSERT INTO kltn_app.records(kind,record_id,payload) VALUES ('admin_hatang','ollama',%s) ON CONFLICT(kind,record_id) DO UPDATE SET payload=EXCLUDED.payload,updated_at=now()", (Jsonb(value),))
        audit(accounts.Store(connection, True), actor, 'server.update', 'ollama', 'Cập nhật thông số ước tính chi phí')
    return value


def tinh_trang_may():
    import httpx
    from datetime import datetime, timezone
    from backend.app.core.config import settings
    cau_hinh = cau_hinh_may()
    gio = 0
    if cau_hinh.get('gio_bat_dau'):
        moc = datetime.fromisoformat(cau_hinh['gio_bat_dau'].replace('Z', '+00:00'))
        ket_thuc = datetime.now(timezone.utc) if cau_hinh.get('dang_tinh_phi') else datetime.fromisoformat(cau_hinh.get('gio_ket_thuc') or cau_hinh['gio_bat_dau'])
        gio = max(0, (ket_thuc-moc).total_seconds()/3600)
    gia = cau_hinh['don_gia_gio_usd']
    chi_phi = round(gio*gia, 4)
    ket_qua = dict(config=cau_hinh, checked_at=time.time(), ollama=dict(available=False, models=[]),
                   cost=dict(source='manual_estimate', hours=round(gio, 2), estimated_usd=chi_phi,
                             remaining_usd=max(0, cau_hinh['ngan_sach_usd']-chi_phi),
                             includes='Ước tính từ thời gian và đơn giá tự nhập, chưa gồm lưu trữ, băng thông hoặc API cloud.'))
    bat_dau = time.monotonic()
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            tags = client.get(settings.ollama_base_url + '/api/tags')
            tags.raise_for_status()
            models = tags.json().get('models', [])
            dang_nap = client.get(settings.ollama_base_url + '/api/ps')
            dang_nap.raise_for_status()
            loaded = dang_nap.json().get('models', [])
        ket_qua['ollama'] = dict(available=True, latency_ms=round((time.monotonic()-bat_dau)*1000),
                                models=[dict(name=m.get('name'), size=m.get('size'), modified_at=m.get('modified_at')) for m in models],
                                running_models=[{k:m.get(k) for k in ('name', 'size_vram', 'expires_at', 'context_length')} for m in loaded])
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        ket_qua['ollama']['error'] = 'Không kết nối được Ollama. Kiểm tra máy thuê và SSH tunnel.'
    # Chỉ mô tả cấu hình đang dùng; trang quản trị không thay đổi cách định tuyến AI.
    tac_vu = (
        ('profile', 'Tách và rà soát thông tin CV'),
        ('update', 'Hỏi bổ sung và cập nhật hồ sơ'),
        ('jd', 'Phân tích yêu cầu tuyển dụng'),
        ('cv', 'Tạo nội dung CV từ hồ sơ'),
        ('writer', 'Viết và chỉnh câu trong CV'),
        ('refine', 'Tinh chỉnh nội dung CV'),
        ('verifier', 'Kiểm tra nội dung CV với dữ kiện nguồn'),
        ('assistant', 'Chatbot và trả lời từ tài liệu RAG'),
        ('interview', 'Tạo câu hỏi và đánh giá phỏng vấn'),
        ('postedit', 'Biên tập CV sau bước viết'),
        ('form', 'Cấu hình dự phòng; form hiện xử lý bằng Python'),
    )
    ket_qua['providers'] = [dict(task=ten, description=mo_ta,
                                provider=settings.provider_for_task(ten), model=settings.model_for_task(ten),
                                enabled=ten != 'form' and (ten != 'postedit' or settings.token_harbor_enabled))
                           for ten, mo_ta in tac_vu]
    # Embedding gọi trực tiếp Ollama /api/embed, không đi qua provider_for_task.
    ket_qua['providers'].append(dict(task='embedding', description='Lập chỉ mục và tìm kiếm ngữ nghĩa tài liệu RAG',
                                    provider='ollama', model=settings.embedding_model, enabled=True))
    ket_qua['vast'] = dict(configured=bool(os.getenv('VAST_API_KEY')), available=False)
    if os.getenv('VAST_API_KEY'):
        import math
        def doc_so(gia_tri):
            if gia_tri is None or isinstance(gia_tri, bool):
                return None
            try:
                so = float(gia_tri)
                return so if math.isfinite(so) else None
            except (TypeError, ValueError):
                return None

        vast = ket_qua['vast']
        vast.update(instances=[], source='Vast.ai API', checked_at=time.time(),
                    instances_available=False, account_available=False)
        with httpx.Client(timeout=8, trust_env=False, headers={'Authorization':'Bearer '+os.environ['VAST_API_KEY']}) as client:
            for muc, duong_dan in (('instances', '/api/v1/instances/'), ('account', '/api/v0/users/current/')):
                try:
                    phan_hoi = client.get('https://console.vast.ai' + duong_dan)
                    phan_hoi.raise_for_status()
                    du_lieu = phan_hoi.json()
                    if not isinstance(du_lieu, dict) or du_lieu.get('success') is False:
                        raise ValueError('Phản hồi VastAI không hợp lệ.')
                    if muc == 'instances':
                        cac_may = du_lieu.get('instances')
                        if not isinstance(cac_may, list) or any(not isinstance(may, dict) for may in cac_may):
                            raise ValueError('Danh sách máy không hợp lệ.')
                        # Do not forward raw API data: instances include tokens and environment variables.
                        vast['instances'] = [{**{k:may.get(k) for k in ('id','actual_status','gpu_name','num_gpus','geolocation')},
                                              **{k:doc_so(may.get(k)) for k in ('disk_space','dph_total')}} for may in cac_may]
                        vast['has_more'] = bool(du_lieu.get('next_token'))
                    else:
                        vast.update(credit_usd=doc_so(du_lieu.get('credit')),
                                    balance_usd=doc_so(du_lieu.get('balance')),
                                    total_spend_usd=doc_so(du_lieu.get('total_spend')))
                    vast[muc + '_available'] = True
                except httpx.HTTPStatusError as loi:
                    ma = loi.response.status_code
                    vast[muc + '_error'] = ('VastAI từ chối key hoặc key thiếu quyền đọc ' + ('Instances.' if muc == 'instances' else 'User.')
                                           if ma in {401, 403} else 'VastAI đang giới hạn yêu cầu. Thử lại sau ít phút.' if ma == 429
                                           else f'VastAI trả lỗi HTTP {ma}. Thử kiểm tra kết nối lại.')
                except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                    vast[muc + '_error'] = 'Chưa đọc được ' + ('danh sách máy thuê' if muc == 'instances' else 'số dư tài khoản') + ' từ VastAI. Thử kiểm tra kết nối lại.'
        vast['available'] = vast['instances_available'] or vast['account_available']
        if not vast['available']:
            vast['error'] = vast.get('instances_error') or vast.get('account_error')
    return ket_qua
