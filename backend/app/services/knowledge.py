"""Shared, versioned RAG sources. Draft and archived sources never enter retrieval."""
import hashlib
import json
import math
import re
from functools import lru_cache
import time
from datetime import date
from urllib.parse import urlsplit
from uuid import uuid4
from backend.app.db import auth_repository as repository
from backend.app.services.accounts.administration import AdminConflict, audit


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def builtin_id(filename):
    return 'source_' + hashlib.sha256(filename.encode()).hexdigest()[:24]


def initialize_sources():
    from ai.rag.labor_law import load_index
    groups = {}
    for chunk in load_index():
        groups.setdefault(chunk['file'], []).append(chunk)
    with repository.transaction() as store:
        for filename, chunks in groups.items():
            first = chunks[0]
            value = dict(document_id=builtin_id(filename), title=first['title'], url=first['url'], effective=first['effective'],
                         file=filename, origin='builtin', status='published', version=1, chunks=chunks,
                         created_at=time.time(), updated_at=time.time())
            store.execute('INSERT INTO admin_documents(document_id,payload,updated_at) VALUES (?,?,?) ON CONFLICT(document_id) DO NOTHING',
                          (value['document_id'], encode(value), value['updated_at']))


def all_documents():
    with repository.transaction() as store:
        rows = store.execute('SELECT payload FROM admin_documents ORDER BY updated_at DESC').fetchall()
    return [json.loads(row['payload']) for row in rows]


def summary(value):
    chi_muc = dict(value.get('index', {'status': 'legacy', 'message': 'Nguồn cũ đang tra cứu theo từ khóa.'}))
    from backend.app.core.config import settings
    if chi_muc.get('status') == 'ready' and (chi_muc.get('model') != settings.embedding_model or chi_muc.get('content_hash') != dau_van_ban(value)):
        chi_muc.update(status='outdated', message='Model hoặc nội dung đã thay đổi; cần lập lại chỉ mục.')
    if chi_muc.get('status') == 'indexing' and time.time() - chi_muc.get('started_at', 0) >= 1800:
        chi_muc.update(status='failed', error='Lần lập chỉ mục trước đã quá thời gian. Có thể thử lại.')
    return {**{k:v for k,v in value.items() if k not in {'chunks', 'text', 'index'}},
            'chunk_count': len(value['chunks']), 'index': chi_muc}


def list_documents():
    return [summary(value) for value in all_documents()]


def detail(document_id):
    with repository.transaction() as store:
        row = store.execute('SELECT payload FROM admin_documents WHERE document_id=?', (document_id,)).fetchone()
    if row is None: raise LookupError('Không tìm thấy tài liệu.')
    value = json.loads(row['payload'])
    # Existing page/article boundaries remain intact unless the administrator edits the text.
    return {**summary(value), 'text': value.get('text', '\n\n'.join(chunk['text'] for chunk in value['chunks']))}


def validate(payload):
    title = payload['title'].strip()
    text = payload['text'].strip()
    url = payload.get('url', '').strip()
    effective = payload.get('effective', '').strip()
    if not 3 <= len(title) <= 200: raise ValueError('Tên tài liệu cần từ 3 đến 200 ký tự.')
    if not 80 <= len(text) <= 500000: raise ValueError('Nội dung cần từ 80 đến 500.000 ký tự.')
    if url:
        try:
            parsed = urlsplit(url)
            if parsed.scheme not in {'https', 'http'} or not parsed.hostname or parsed.username or parsed.password or any(c.isspace() for c in url):
                raise ValueError()
        except ValueError:
            raise ValueError('Đường dẫn nguồn cần là URL http hoặc https hợp lệ.')
    if effective:
        try: date.fromisoformat(effective)
        except ValueError: raise ValueError('Ngày hiệu lực cần có dạng YYYY-MM-DD.')
    return title, text, url, effective


def split_text(text, document, *, page=None, article=None):
    """Chunk by article and nearby sentence boundaries, retaining an overlapping tail."""
    from ai.rag.labor_law import ARTICLE
    rows = []
    matches = list(ARTICLE.finditer(text))
    sections = [(article, text[:matches[0].start()])] if matches else [(article, text)]
    sections.extend(('Điều ' + match.group(1), text[match.start():matches[i+1].start() if i+1 < len(matches) else len(text)])
                    for i, match in enumerate(matches))
    for dieu, section in sections:
        dau = 0
        while dau < len(section):
            cuoi = min(dau + 1350, len(section))
            if cuoi < len(section):
                moc = [m.end() for m in re.finditer(r'\n\s*\n|(?<=[.!?;])\s+', section[dau:cuoi])]
                if moc and moc[-1] >= 700:
                    cuoi = dau + moc[-1]
            doan = section[dau:cuoi].strip()
            if len(doan) >= 40:
                rows.append(dict(id=f"{document['document_id']}:{document['version']}:{len(rows)+1}",
                                 file=document['file'], title=document['title'], url=document['url'],
                                 effective=document['effective'], article=dieu, page=page, text=doan))
            if cuoi == len(section):
                break
            dau = max(dau + 1, cuoi - 150)
    return rows


def dau_van_ban(value):
    noi_dung = [(doan['id'], doan['title'], doan['text']) for doan in value['chunks']]
    return hashlib.sha256(encode(noi_dung).encode()).hexdigest()


def tao_vectors(van_ban):
    import httpx
    from backend.app.core.config import settings
    try:
        with httpx.Client(timeout=90, trust_env=False) as client:
            response = client.post(settings.ollama_base_url + '/api/embed', json={
                'model': settings.embedding_model, 'input': van_ban, 'truncate': False, 'keep_alive': '5m',
            })
            response.raise_for_status()
            vectors = response.json()['embeddings']
        if len(vectors) != len(van_ban):
            raise ValueError('Số vector không khớp số đoạn nguồn.')
        ket_qua = []
        for vector in vectors:
            if not vector or any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector):
                raise ValueError('Mô hình trả vector không hợp lệ.')
            do_dai = math.sqrt(sum(x*x for x in vector))
            if do_dai == 0:
                raise ValueError('Mô hình trả vector rỗng.')
            ket_qua.append([x / do_dai for x in vector])
        if len({len(v) for v in ket_qua}) != 1:
            raise ValueError('Kích thước vector không đồng nhất.')
        return ket_qua
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
        raise ValueError('Không tạo được embedding. Kiểm tra kết nối Ollama và model embedding đã cài; tài liệu chưa được đưa vào chỉ mục ngữ nghĩa.') from error


@lru_cache(maxsize=64)
def vector_cau_hoi(cau_hoi, model, endpoint):
    return tuple(tao_vectors([cau_hoi])[0])


def lap_chi_muc(actor, document_id, expected_version):
    from backend.app.core.config import settings
    # Claim a version briefly; the network call never holds a DB transaction open.
    with repository.transaction() as store:
        suffix = ' FOR UPDATE' if store.postgres else ''
        row = store.execute('SELECT payload FROM admin_documents WHERE document_id=?' + suffix, (document_id,)).fetchone()
        if row is None:
            raise LookupError('Không tìm thấy tài liệu.')
        value = json.loads(row['payload'])
        if value['version'] != expected_version:
            raise AdminConflict('Tài liệu đã thay đổi. Tải lại trước khi lập chỉ mục.')
        if not value['chunks']:
            raise ValueError('Tài liệu chưa có đoạn văn bản để lập chỉ mục.')
        cu = value.get('index', {})
        if cu.get('status') == 'indexing' and time.time() - cu.get('started_at', 0) < 1800:
            raise AdminConflict('Tài liệu đang được lập chỉ mục.')
        ma_lan = uuid4().hex
        value['index'] = dict(status='indexing', run_id=ma_lan, started_at=time.time(), model=settings.embedding_model,
                              content_hash=dau_van_ban(value), source_version=expected_version, chunking_version='paragraph-1350-overlap-150-v1', completed=0, total=len(value['chunks']))
        store.execute('UPDATE admin_documents SET payload=?,updated_at=? WHERE document_id=?', (encode(value), time.time(), document_id))
    try:
        vectors = []
        for dau in range(0, len(value['chunks']), 16):
            vectors.extend(tao_vectors([doan['title'] + '\n' + doan['text'] for doan in value['chunks'][dau:dau+16]]))
            with repository.transaction() as store:
                suffix = ' FOR UPDATE' if store.postgres else ''
                row = store.execute('SELECT payload FROM admin_documents WHERE document_id=?' + suffix, (document_id,)).fetchone()
                hien_tai = json.loads(row['payload']) if row else None
                if not hien_tai or hien_tai['version'] != expected_version or hien_tai.get('index', {}).get('run_id') != ma_lan:
                    raise AdminConflict('Tài liệu đã thay đổi; dừng lần lập chỉ mục cũ.')
                hien_tai['index']['completed'] = len(vectors)
                store.execute('UPDATE admin_documents SET payload=?,updated_at=? WHERE document_id=?', (encode(hien_tai), time.time(), document_id))
        if len({len(vector) for vector in vectors}) != 1:
            raise ValueError('Kích thước vector thay đổi giữa các lô; hãy lập chỉ mục lại bằng cùng một model.')
        loi = None
    except ValueError as error:
        vectors, loi = [], str(error)
    with repository.transaction() as store:
        suffix = ' FOR UPDATE' if store.postgres else ''
        row = store.execute('SELECT payload FROM admin_documents WHERE document_id=?' + suffix, (document_id,)).fetchone()
        moi = json.loads(row['payload']) if row else None
        if not moi or moi['version'] != expected_version or moi.get('index', {}).get('run_id') != ma_lan:
            raise AdminConflict('Nội dung đã thay đổi khi đang lập chỉ mục; kết quả cũ không được áp dụng.')
        if loi:
            moi['index'].update(status='failed', error=loi, finished_at=time.time())
        else:
            for doan, vector in zip(moi['chunks'], vectors):
                doan['embedding'] = vector
            moi['index'].update(status='ready', dimensions=len(vectors[0]), completed=len(vectors), finished_at=time.time())
            moi['index'].pop('error', None)
        store.execute('UPDATE admin_documents SET payload=?,updated_at=? WHERE document_id=?', (encode(moi), time.time(), document_id))
        audit(store, actor, 'knowledge.index', document_id, moi['title'] + ' · ' + moi['index']['status'])
    if loi:
        raise ValueError(loi)
    return summary(moi)


def save(actor, payload, document_id=None, *, original_chunks=None):
    title, text, url, effective = validate(payload)
    with repository.transaction() as store:
        if document_id:
            suffix = ' FOR UPDATE' if store.postgres else ''
            row = store.execute('SELECT payload FROM admin_documents WHERE document_id=?' + suffix, (document_id,)).fetchone()
            if row is None: raise LookupError('Không tìm thấy tài liệu.')
            value = json.loads(row['payload'])
            if value['version'] != payload.get('expected_version'): raise AdminConflict('Tài liệu đã thay đổi. Tải lại trước khi lưu.')
            old_text = value.get('text', '\n\n'.join(c['text'] for c in value['chunks']))
            preserve_chunks = old_text.strip() == text
            value['version'] += 1
        else:
            document_id = 'source_' + uuid4().hex
            value = dict(document_id=document_id, file=document_id + '.txt', origin='uploaded' if original_chunks else 'manual', version=1, created_at=time.time())
            preserve_chunks = False
        cu_hash = dau_van_ban(value) if preserve_chunks else None
        value.update(title=title, text=text, url=url, effective=effective, status=payload.get('status', 'draft'), updated_at=time.time(),
                     chunking=dict(method='article-paragraph', max_characters=1350, overlap_characters=150))
        if preserve_chunks:
            value['chunks'] = [{**chunk, 'title': title, 'url': url, 'effective': effective} for chunk in value['chunks']]
        elif original_chunks:
            value['chunks'] = [{**chunk, 'id': f'{document_id}:1:{i}', 'file': value['file'], 'title': title, 'url': url, 'effective': effective} for i, chunk in enumerate(original_chunks, 1)]
        else:
            value['chunks'] = split_text(text, value)
        if not preserve_chunks or cu_hash != dau_van_ban(value) or value.get('index', {}).get('status') == 'indexing':
            value['index'] = dict(status='unindexed', total=len(value['chunks']), completed=0)
            for doan in value['chunks']:
                doan.pop('embedding', None)
        if value['status'] == 'published' and summary(value)['index']['status'] not in {'ready', 'legacy'}:
            raise ValueError('Hãy lập chỉ mục thành công trước khi đưa tài liệu vào sử dụng.')
        store.execute('INSERT INTO admin_documents(document_id,payload,updated_at) VALUES (?,?,?) ON CONFLICT(document_id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at',
                      (document_id, encode(value), value['updated_at']))
        audit(store, actor, 'knowledge.update' if value['version'] > 1 else 'knowledge.create', document_id, title + ' · ' + value['status'])
    return summary(value)


def change_status(actor, document_id, status, expected_version):
    # State-only edits do not concatenate/rechunk the original PDF source.
    with repository.transaction() as store:
        suffix = ' FOR UPDATE' if store.postgres else ''
        row = store.execute('SELECT payload FROM admin_documents WHERE document_id=?' + suffix, (document_id,)).fetchone()
        if row is None: raise LookupError('Không tìm thấy tài liệu.')
        value = json.loads(row['payload'])
        if value['version'] != expected_version: raise AdminConflict('Tài liệu đã thay đổi. Tải lại trước khi lưu.')
        if status == 'published' and summary(value)['index']['status'] not in {'ready', 'legacy'}:
            raise ValueError('Hãy lập chỉ mục thành công trước khi đưa tài liệu vào sử dụng.')
        if value.get('index', {}).get('status') == 'indexing':
            value['index'] = dict(status='unindexed', total=len(value['chunks']), completed=0)
            for doan in value['chunks']:
                doan.pop('embedding', None)
        value.update(status=status, version=value['version'] + 1, updated_at=time.time())
        store.execute('UPDATE admin_documents SET payload=?,updated_at=? WHERE document_id=?', (encode(value), value['updated_at'], document_id))
        audit(store, actor, 'knowledge.status', document_id, value['title'] + ' · ' + status)
    return summary(value)


def upload_pdf(actor, content, payload):
    import pymupdf
    if not content.startswith(b'%PDF-'): raise ValueError('Tệp tải lên cần là PDF hợp lệ.')
    try:
        with pymupdf.open(stream=content, filetype='pdf') as pdf:
            if pdf.is_encrypted: raise ValueError('PDF đang được bảo vệ bằng mật khẩu.')
            if pdf.page_count > 300: raise ValueError('Mỗi PDF tối đa 300 trang.')
            chunks, texts = [], []
            dieu = None
            from ai.rag.labor_law import ARTICLE
            for page_no, page in enumerate(pdf, 1):
                text = page.get_text(sort=True).strip()
                texts.append(text)
                if sum(map(len, texts)) > 500000: raise ValueError('Nội dung PDF vượt quá 500.000 ký tự.')
                moc = list(ARTICLE.finditer(text))
                doan = split_text(text, dict(document_id='upload', version=1, file='upload.pdf', title=payload['title'], url=payload.get('url', ''), effective=payload.get('effective', '')), page=page_no, article=dieu)
                chunks.extend(doan)
                if moc:
                    dieu = 'Điều ' + moc[-1].group(1)
    except (pymupdf.FileDataError, RuntimeError) as error:
        raise ValueError('Không đọc được nội dung PDF.') from error
    if not chunks: raise ValueError('PDF chưa có lớp văn bản. Hãy OCR trước khi tải lên.')
    return save(actor, {**payload, 'text': '\n\n'.join(texts)}, original_chunks=chunks)


def retrieval_rows(fallback):
    documents = all_documents()
    if not documents:
        return fallback
    from backend.app.core.config import settings
    rows = []
    for document in documents:
        if document['status'] != 'published':
            continue
        chi_muc = document.get('index', {})
        san_sang = (chi_muc.get('status') == 'ready' and chi_muc.get('model') == settings.embedding_model
                    and chi_muc.get('content_hash') == dau_van_ban(document))
        for chunk in document['chunks']:
            row = dict(chunk)
            if not san_sang:
                row.pop('embedding', None)
            rows.append(row)
    return rows
