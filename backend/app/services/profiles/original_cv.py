"""Unmodified uploaded CVs, isolated by the existing workspace record store."""
import base64
import hashlib
from html import escape
from pathlib import Path

import pymupdf

from backend.app.db import workflow_repository as records
from backend.app.services.profiles.document_reader import validate_cv_file


def save(source_id, filename, content):
    extension = validate_cv_file(filename, content)
    data = dict(source_id=source_id, filename=Path(filename).name,
                mime='application/pdf' if extension == '.pdf' else
                'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                checksum=hashlib.sha256(content).hexdigest(),
                content=base64.b64encode(content).decode('ascii'))
    records.put('original_cvs', source_id, data)
    return metadata(data)


def metadata(data):
    return {key: data[key] for key in ('source_id', 'filename', 'mime', 'checksum')}


def read(source_id):
    data = records.get('original_cvs', source_id)
    if data is None:
        raise LookupError('Không tìm thấy CV gốc. Vui lòng tải lại CV.')
    content = base64.b64decode(data['content'], validate=True)
    if hashlib.sha256(content).hexdigest() != data['checksum']:
        raise ValueError('CV gốc không khớp với file đã tải lên.')
    return metadata(data), content


def thumbnail(source_id):
    meta, content = read(source_id)
    if meta['mime'] != 'application/pdf':
        raise ValueError('File Word gốc chỉ hỗ trợ tải xuống.')
    with pymupdf.open(stream=content, filetype='pdf') as document:
        return document[0].get_pixmap(matrix=pymupdf.Matrix(1.3, 1.3), alpha=False).tobytes('png')


def preview_html(meta, image_url):
    if meta['mime'] != 'application/pdf':
        return '<!doctype html><html><body><p>CV Word gốc</p></body></html>'
    return ('<!doctype html><html><head><meta charset="utf-8"><style>'
            'html,body{margin:0;background:white}img{display:block;width:100%;height:auto}'
            '</style></head><body><img alt="CV gốc" src="' + escape(image_url, quote=True) + '"></body></html>')
