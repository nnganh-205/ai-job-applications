"""API thư viện CV, mẫu trình bày và tải bản đã xác nhận."""
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError

from backend.app.api.dashboard import execute
from backend.app.db import workflow_repository as records
from backend.app.db.profile_revision_repository import RevisionConflict
from backend.app.schemas.cv import CVDocument
from backend.app.schemas.profile_draft import DraftSave
from backend.app.schemas.resume import (
    ResumeEditComplete, ResumeEditStart, ResumePublish, ResumeRestore, ResumeSave, ResumeStart,
)
from backend.app.services.cv import resume_editing, resume_history, resumes
from backend.app.services.cv.resume_writer import ResumeWriterApply, ResumeWriterRequest
from backend.app.services.templates.cv_renderer import render_html, render_pdf

router = APIRouter()

CVID = Annotated[str, Path(pattern=r'^cv_[a-f0-9]{32}$')]


def xu_ly_cv(function, *args):
    def kiem_tra():
        try:
            return function(*args)
        except ValidationError as error:
            raise HTTPException(status_code=422, detail='Dữ liệu CV không đúng schema; chưa lưu thay đổi.') from error
        except RevisionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    return execute(kiem_tra)


@router.get('/api/cv/templates', tags=['CV Templates and Exports'])
def templates():
    from backend.app.services.templates.template_catalog import list_templates
    return list_templates()


@router.get('/api/cv/templates/{template_id}/preview', tags=['CV Templates and Exports'], response_class=HTMLResponse)
def template_preview(template_id: str):
    from backend.app.services.templates.cv_templates import metadata, example_document
    meta=xu_ly_cv(metadata,template_id)
    return HTMLResponse(xu_ly_cv(render_html,example_document(),template_id,{'template':template_id,'font':meta['font'],'color':meta['color']}),headers={'Cache-Control':'no-store'})


@router.get('/api/cv/templates/{template_id}/thumbnail', tags=['CV Templates and Exports'])
def template_thumbnail(template_id: str):
    from backend.app.services.templates.cv_templates import metadata
    from backend.app.services.templates.designed_templates import thumbnail
    meta=xu_ly_cv(metadata,template_id)
    if meta.get('renderer') != 'designed':
        raise HTTPException(404, 'Mẫu không có ảnh thu nhỏ thiết kế.')
    return Response(xu_ly_cv(thumbnail,meta), media_type='image/svg+xml',
                    headers={'Cache-Control':'no-store','Content-Security-Policy':"default-src 'none'; style-src 'unsafe-inline'", 'X-Content-Type-Options':'nosniff'})


def _load_version(cv_id: CVID):
    data = records.get('cv_versions', cv_id)
    if data is None:
        raise HTTPException(status_code=404, detail='Không tìm thấy CV đã xác nhận.')
    return data


@router.get('/api/cv/versions/{cv_id}/pdf', tags=['CV Templates and Exports'])
def pdf(cv_id: CVID):
    data = _load_version(cv_id)
    if data.get('original_source'):
        from backend.app.services.profiles.original_cv import read
        meta,content=xu_ly_cv(read,data['original_source']['source_id'])
        extension='pdf' if meta['mime']=='application/pdf' else 'docx'
        return Response(content,media_type=meta['mime'],headers={'Content-Disposition':f'attachment; filename="original-cv.{extension}"','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})
    content = xu_ly_cv(render_pdf, CVDocument.model_validate(data['document']), data['template'], {**(data.get('presentation') or {'template':data['template']}),'template_version':(data.get('presentation') or {}).get('template_version',1)})
    from backend.app.services.cv.cv_evaluation import content_hash
    return Response(content, media_type='application/pdf', headers={'Content-Disposition': f'attachment; filename="{cv_id}.pdf"', 'Cache-Control': 'no-store', 'X-CV-ID':cv_id, 'X-CV-Version':str(data.get('draft_version','')), 'X-CV-Content-Hash':content_hash(data['document'])})


@router.get('/api/cv/versions/{cv_id}/status', tags=['CV Templates and Exports'])
def version_status(cv_id: CVID):
    from backend.app.services.cv.cv_evaluation import version_status as status
    return xu_ly_cv(status,cv_id)


# Thư viện, bản nháp và lịch sử chỉnh sửa CV.
ResumeID=Annotated[str,Path(pattern=r'^resume_[a-f0-9]{32}$')]


@router.get('/api/resumes', tags=['CV Library'])
def library():return resumes.library()


@router.post('/api/resumes', tags=['CV Library'])
def start(request:ResumeStart):return xu_ly_cv(resumes.start,request)


@router.post('/api/resumes/{key}/evaluation-version', tags=['CV Library'])
def evaluation_version(key:ResumeID,request:ResumeEditStart):
    return xu_ly_cv(resumes.evaluation_version,key,request)


@router.get('/api/resumes/published', tags=['CV Library'])
def published():
    from backend.app.db import workflow_repository as records
    from backend.app.services.cv.cv_evaluation import version_status
    return [{**{k:v.get(k) for k in ('cv_id','title','created_at','resume_id','draft_version')},'cv_version':version_status(v['cv_id'],v)} for v in records.list_kind('cv_versions')]


@router.get('/api/resumes/{key}', tags=['CV Library'])
def read(key:ResumeID):return xu_ly_cv(resumes.read,key)


@router.put('/api/resumes/{key}', tags=['CV Library'])
def save(key:ResumeID,request:ResumeSave):return xu_ly_cv(resumes.save,key,request)


@router.delete('/api/resumes/{key}', tags=['CV Library'])
def delete(key: ResumeID, expected_version: Annotated[int, Query(ge=1)]):
    return xu_ly_cv(resumes.delete, key, expected_version)


@router.post('/api/resumes/{key}/publish', tags=['CV Library'])
def publish(key:ResumeID,request:ResumePublish):return xu_ly_cv(resumes.publish,key,request)


@router.post('/api/resumes/{key}/duplicate', tags=['CV Library'])
def duplicate(key:ResumeID):return xu_ly_cv(resumes.duplicate,key)


@router.get('/api/resumes/{key}/preview', tags=['CV Library'],response_class=HTMLResponse)
def preview(key:ResumeID):
    data=xu_ly_cv(resumes.read,key)
    if data.get('original_source'):
        import base64
        from backend.app.services.profiles.original_cv import preview_html, thumbnail
        meta=data['original_source']
        image_url=('data:image/png;base64,'+base64.b64encode(xu_ly_cv(thumbnail,meta['source_id'])).decode('ascii')
                   if meta['mime']=='application/pdf' else '')
        return HTMLResponse(preview_html(meta,image_url),
                            headers={'Cache-Control':'no-store'})
    return HTMLResponse(render_html(CVDocument.model_validate(data['document']),data['presentation']['template'],data['presentation']),headers={'Cache-Control':'no-store'})


@router.get('/api/resumes/{key}/original', tags=['CV Library'])
def original(key:ResumeID, download:bool=False):
    from backend.app.services.profiles import original_cv
    data=xu_ly_cv(resumes.read,key)
    if not data.get('original_source'):raise HTTPException(404, 'Không tìm thấy CV gốc.')
    meta,content=xu_ly_cv(original_cv.read,data['original_source']['source_id'])
    extension='pdf' if meta['mime']=='application/pdf' else 'docx'
    disposition='attachment' if download or extension=='docx' else 'inline'
    return Response(content,media_type=meta['mime'],headers={'Cache-Control':'no-store',
                    'Content-Disposition':f'{disposition}; filename="original-cv.{extension}"',
                    'X-Content-Type-Options':'nosniff'})


@router.post('/api/resumes/{key}/editable-copy', tags=['CV Library'])
def editable_copy(key:ResumeID):
    return xu_ly_cv(resumes.editable_copy,key)


@router.post('/api/resumes/{key}/preview', tags=['CV Library'], response_class=HTMLResponse)
def preview_changes(key: ResumeID, request: ResumeSave):
    return HTMLResponse(xu_ly_cv(resumes.preview_changes, key, request), headers={'Cache-Control': 'no-store'})


@router.post('/api/resumes/{key}/writer', tags=['CV Library'])
def writer(key:ResumeID,request:ResumeWriterRequest):
    from backend.app.services.cv.resume_writer import preview
    return xu_ly_cv(preview,key,request)


@router.post('/api/resumes/{key}/writer/apply', tags=['CV Library'])
def writer_apply(key:ResumeID,request:ResumeWriterApply):
    from backend.app.services.cv.resume_writer import apply
    return xu_ly_cv(apply,key,request)


@router.post('/api/resumes/{key}/source-edit', tags=['CV Library'])
def begin_edit(key: ResumeID, request: ResumeEditStart):
    return xu_ly_cv(resume_editing.begin, key, request)


@router.get('/api/resumes/{key}/source-edit', tags=['CV Library'])
def read_edit(key: ResumeID):
    return xu_ly_cv(resume_editing.read, key)


@router.put('/api/resumes/{key}/source-edit', tags=['CV Library'])
def save_edit(key: ResumeID, request: DraftSave):
    return xu_ly_cv(resume_editing.save, key, request)


@router.post('/api/resumes/{key}/source-edit/complete', tags=['CV Library'])
def complete_edit(key: ResumeID, request: ResumeEditComplete):
    return xu_ly_cv(resume_editing.complete, key, request)




@router.get('/api/resumes/{key}/history', tags=['CV Library'])
def history(key: ResumeID):
    return xu_ly_cv(resume_history.listing, key)


@router.get('/api/resumes/{key}/history/{version}/preview', tags=['CV Library'], response_class=HTMLResponse)
def history_preview(key: ResumeID, version: int):
    value=xu_ly_cv(resume_history.selected,key,version)
    return HTMLResponse(render_html(CVDocument.model_validate(value['document']),value['presentation']['template'],value['presentation']),headers={'Cache-Control':'no-store'})


@router.post('/api/resumes/{key}/history/restore', tags=['CV Library'])
def restore_history(key: ResumeID, request: ResumeRestore):
    return xu_ly_cv(resume_history.restore,key,request)


@router.get('/api/resumes/{key}/history/drafts/{draft_id}', tags=['CV Library'])
def archived_history_draft(key: ResumeID, draft_id: str):
    return xu_ly_cv(resume_history.archived_draft,key,draft_id)
