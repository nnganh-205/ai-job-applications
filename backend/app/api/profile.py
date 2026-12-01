"""API hồ sơ, bản nháp và phiên bổ sung thông tin."""
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, File, HTTPException, Path, Response, UploadFile
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from ai.graph.profile_workflow import confirm_extraction, profile_graph, start_extraction
from ai.llm.ollama_client import OllamaConnectionError, OllamaError, OllamaTimeoutError
from backend.app.api.dashboard import execute
from backend.app.core.workspace import graph_config
from backend.app.db.profile_repository import list_profile_records, load_profile_record
from backend.app.db.profile_revision_repository import RevisionConflict, current_revision, history
from backend.app.schemas.profile import ConfirmationRequest, ExtractionResponse, MasterProfile, SavedProfileResponse
from backend.app.schemas.profile_draft import DraftConfirm, DraftPreview, DraftSave, DraftStart
from backend.app.schemas.profile_update import SessionAction, SessionView, UpdateStart
from backend.app.services.cv.cv_polish import PolishRequest
from backend.app.services.cv.cv_writer import WriterRequest
from backend.app.services.profiles import profile_drafts as ban_nhap, profile_sessions as phien
from backend.app.services.profiles.document_reader import DocumentReadError, MAX_FILE_SIZE

router = APIRouter()

ThreadID = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


@router.post('/api/profiles/extract', tags=['Profile Agent'], response_model=ExtractionResponse)
async def extract_cv(file: UploadFile = File(...)) -> ExtractionResponse:
    thread_id = uuid4().hex
    try:
        content = await file.read(MAX_FILE_SIZE + 1)
        if len(content) > MAX_FILE_SIZE:
            raise HTTPException(status_code=413, detail="File CV vượt quá giới hạn 5 MB")
        state = await run_in_threadpool(start_extraction, file.filename or "", content, thread_id)
        from backend.app.services.profiles import original_cv
        await run_in_threadpool(original_cv.save, thread_id, file.filename or '', content)
    except DocumentReadError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except OllamaConnectionError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except OllamaTimeoutError as error:
        raise HTTPException(status_code=504, detail=str(error)) from error
    except OllamaError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    finally:
        await file.close()
    return ExtractionResponse(
        thread_id=thread_id,
        status="pending_confirmation",
        profile=state["profile"],
        warnings=state.get("warnings", []),
        evidence=state.get("evidence", []),
    )


@router.post('/api/profiles/{thread_id}/confirm', tags=['Profile Agent'], response_model=SavedProfileResponse)
def confirm_profile(thread_id: ThreadID, request: ConfirmationRequest) -> SavedProfileResponse:
    try:
        state = confirm_extraction(thread_id, request.profile)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if state.get("status") != "confirmed":
        raise HTTPException(status_code=409, detail="Phiên trích xuất chưa sẵn sàng để xác nhận")
    return SavedProfileResponse(
        thread_id=thread_id,
        status="confirmed",
        profile=state["profile"],
        warnings=state.get("warnings", []),
        evidence=state.get("evidence", []),
    )


@router.post('/api/profiles/{thread_id}/form-draft', tags=['Profile Agent'])
def open_import_form(thread_id: ThreadID):
    from backend.app.services.profiles.profile_drafts import from_extraction
    state = profile_graph.get_state(graph_config(thread_id)).values
    try:
        return from_extraction(thread_id, state)
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.get('/api/profiles/{thread_id}', tags=['Profile Agent'], response_model=SavedProfileResponse)
def get_master_profile(thread_id: ThreadID) -> SavedProfileResponse:
    record = load_profile_record(thread_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Master Profile chưa được xác nhận hoặc không tồn tại")
    return SavedProfileResponse(
        thread_id=thread_id,
        status="confirmed",
        profile=record.profile,
        warnings=record.warnings,
        evidence=record.evidence,
    )


# Bản nháp và biểu mẫu hồ sơ.
DraftID = Annotated[str, Path(pattern=r'^draft_[a-f0-9]{32}$')]


def xu_ly_ban_nhap(fn, *args):
    try:
        return fn(*args)
    except RevisionConflict as error:
        raise HTTPException(409, str(error)) from error
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@router.get('/api/profile-drafts/schema', tags=['Profile forms'])
def schema():
    return MasterProfile.model_json_schema()


@router.get('/api/profile-drafts/profiles', tags=['Profile forms'])
def profiles():
    return [{'profile_id': key, 'full_name': record.profile.contact.full_name, 'parent_profile_id': record.parent_profile_id} for key, record in list_profile_records() if not key.startswith("cvlocal_")]


@router.post('/api/profile-drafts', tags=['Profile forms'])
def start(request: DraftStart):
    return xu_ly_ban_nhap(ban_nhap.start, request.base_profile_id, request.presentation)


@router.post('/api/profile-drafts/preview', tags=['Profile forms'])
def form_preview(request: DraftPreview):
    from ai.agents.cv_agent import source_document
    from backend.app.services.templates.cv_renderer import render_html
    document=source_document(request.profile,'form-preview',language='vi')
    try:
        return {'html':render_html(document,request.presentation.template,request.presentation.model_dump(mode='json'))}
    except (ValueError,LookupError) as error:
        raise HTTPException(422,str(error)) from error


@router.post('/api/profile-drafts/writer', tags=['Profile forms'])
def writer(request: WriterRequest):
    from backend.app.services.cv.cv_writer import write_bullets
    return write_bullets(request)


@router.post('/api/profile-drafts/polish', tags=['Profile forms'])
def polish_text(request: PolishRequest):
    from backend.app.services.cv.cv_polish import polish
    return polish(request)


@router.get('/api/profile-drafts/{draft_id}', tags=['Profile forms'])
def read(draft_id: DraftID):
    return xu_ly_ban_nhap(ban_nhap.read, draft_id)


@router.put('/api/profile-drafts/{draft_id}', tags=['Profile forms'])
def save(draft_id: DraftID, request: DraftSave):
    return xu_ly_ban_nhap(ban_nhap.save, draft_id, request)


@router.post('/api/profile-drafts/{draft_id}/confirm', tags=['Profile forms'])
def confirm(draft_id: DraftID, request: DraftConfirm):
    return xu_ly_ban_nhap(ban_nhap.confirm, draft_id, request)


@router.post('/api/profile-drafts/{draft_id}/preserve-original', tags=['Profile forms'])
def preserve_original(draft_id: DraftID, request: DraftConfirm):
    from backend.app.services.cv import resumes
    return xu_ly_ban_nhap(resumes.preserve_import, draft_id, request)


@router.get('/api/profile-drafts/{draft_id}/original', tags=['Profile forms'])
def original(draft_id: DraftID):
    from backend.app.services.profiles import original_cv
    draft = xu_ly_ban_nhap(ban_nhap.read, draft_id)
    if not draft.get('original_source'):
        raise HTTPException(404, 'Không tìm thấy CV gốc.')
    meta, content = xu_ly_ban_nhap(original_cv.read, draft['original_source']['source_id'])
    return Response(content, media_type=meta['mime'], headers={'Cache-Control':'no-store',
                    'Content-Disposition':'inline; filename="original-cv.pdf"' if meta['mime']=='application/pdf'
                    else 'attachment; filename="original-cv.docx"', 'X-Content-Type-Options':'nosniff'})


# Phiên hội thoại và bổ sung hồ sơ.
SessionID = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]


def xu_ly_phien(function, *args):
    def kiem_tra():
        try:
            return function(*args)
        except RevisionConflict as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValidationError as error:
            raise HTTPException(status_code=422, detail="Thông tin hồ sơ/câu trả lời không đúng schema; hồ sơ chưa được cập nhật") from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
    return execute(kiem_tra)


@router.post('/api/profile-sessions/update', tags=['Profile Update and Chat'], response_model=SessionView)
def start_update(request: UpdateStart):
    return xu_ly_phien(phien.start_update, request)


@router.post('/api/profile-sessions/build', tags=['Profile Update and Chat'], response_model=SessionView)
def start_build():
    return xu_ly_phien(phien.start_build)


@router.get('/api/profile-sessions/{session_id}', tags=['Profile Update and Chat'], response_model=SessionView)
def get_session(session_id: SessionID):
    return xu_ly_phien(phien.view_session, session_id)


@router.post('/api/profile-sessions/{session_id}/actions', tags=['Profile Update and Chat'], response_model=SessionView)
def action(session_id: SessionID, request: SessionAction):
    return xu_ly_phien(phien.act, session_id, request)


@router.post('/api/profile-sessions/{session_id}/retry', tags=['Profile Update and Chat'], response_model=SessionView)
def retry(session_id: SessionID):
    return xu_ly_phien(phien.retry, session_id)


@router.get('/api/profile-sessions/profiles/{profile_id}/revisions', tags=['Profile Update and Chat'])
def revisions(profile_id: Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")]):
    return {"current_profile_id": xu_ly_phien(current_revision, profile_id), "revisions": xu_ly_phien(history, profile_id)}
