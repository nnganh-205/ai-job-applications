"""Durable text practice sessions pinned to a published CV and a JD snapshot."""
import hashlib
import json
import os
import re
from copy import deepcopy
from typing import Literal
from pydantic import create_model,Field
from datetime import datetime,timezone
from backend.app.db import database
from backend.app.db import workflow_repository as records, match_repository, job_repository
from backend.app.db.profile_revision_repository import RevisionConflict
from backend.app.db.job_posting_repository import get_posting, list_postings
from backend.app.schemas.cv import CVDocument
from backend.app.schemas.profile import StrictModel
from backend.app.schemas.interview import InterviewStart,InterviewAnswer,PracticeTurn,PracticeQuestion,PracticeFeedback,QuestionPlan,InitialTurn,FinalTurn,RaSoatCauHoi
from backend.app.services.background import tasks
from ai.prompts.interview_prompt import PROMPT_VERSION,SYSTEM,KIEM_TRA_CAU_HOI
from ai.llm.ollama_client import request_structured,llm_deadline,OllamaSchemaError
from backend.app.core.config import settings

from backend.app.core.workspace import owner_id, record_kind
KIND='interviews'


def matched_jobs(cv_id):
    if records.get('cv_versions',cv_id) is None:
        raise LookupError('Không tìm thấy phiên bản CV đã xác nhận.')
    analysis_ids={m.get('job_analysis_id') for m in match_repository.list_matches()
                  if m.get('input_type')=='cv' and m.get('input_id')==cv_id}
    hashes=set()
    for key in analysis_ids:
        analysis=job_repository.load_job_analysis(key) if key else None
        if analysis and analysis.content_hash:hashes.add(analysis.content_hash)
    return [job for job in list_postings() if job.content_hash in hashes]


def choices(cv_id=None):
    cvs=sorted(records.list_kind('cv_versions'),key=lambda c:c.get('created_at',''),reverse=True)
    return dict(cvs=[{key:c.get(key) for key in ('cv_id','title','created_at','resume_id','draft_version')} for c in cvs],
                jobs=[dict(posting_id=j.posting_id,title=j.title,company=j.company,source_name=j.source_name)
                      for j in matched_jobs(cv_id)] if cv_id else [])


def question_focus(index):
    return ('jd','cv','both')[index%3]


def now():return datetime.now(timezone.utc).isoformat()
def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def read(session_id,*,connection=None):
    if connection is None:
        tasks.require_database()
        with database.connect() as c:return read(session_id,connection=c)
    row=connection.execute('SELECT payload FROM kltn_app.records WHERE kind=%s AND record_id=%s',(record_kind(KIND),session_id)).fetchone()
    if row is None or row['payload']['owner_id']!=owner_id():raise LookupError('Không tìm thấy phiên phỏng vấn')
    return row['payload']


def public(session):
    return {key:value for key,value in session.items() if key not in {'owner_id','source','start_digest','events','processed_tasks'}}


def recent():
    tasks.require_database()
    with database.connect() as c:
        rows=c.execute("SELECT payload FROM kltn_app.records WHERE kind=%s AND payload->>'owner_id'=%s ORDER BY updated_at DESC LIMIT 50",(record_kind(KIND),owner_id())).fetchall()
    return [dict(session_id=s['session_id'],status=s['status'],version=s['version'],cv_id=s['cv_id'],posting_id=s['posting_id'],job_title=s['job_title'],language=s['language'],answered=sum(t.get('answer') is not None for t in s['turns']),question_count=s['question_count'],updated_at=s['updated_at']) for s in (row['payload'] for row in rows)]


def cv_text(document):
    # Contact details are not needed by an interviewer. Only published visible
    # content is available; never load hidden Master Profile facts or answers.
    lines=[]
    if document.summary:lines.append(document.summary.text)
    for section in document.sections:
        if section.kind == 'references':
            continue
        lines.append(section.heading)
        for entry in section.entries:
            lines.extend(filter(None,[entry.title,entry.subtitle,entry.period]))
            lines.extend(bullet.text for bullet in entry.bullets)
    return '\n'.join(lines)


def enqueue(session,operation,answer,c):
    task=tasks.submit('interview',{'session_id':session['session_id'],'request_version':session['version']},
        'interview-'+session['session_id']+'-'+str(session['version']),connection=c)
    session.update(status='processing',pending={'task_id':task['task_id'],'operation':operation,'answer':answer},updated_at=now())
    database.put_record(KIND,session['session_id'],session,connection=c)
    return public(session)


def start(request:InterviewStart):
    tasks.require_database()
    identity='interview_'+digest([owner_id(),request.event_id])[:32]
    request_hash=digest(request.model_dump())
    with database.connect() as c,c.transaction():
        c.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(identity,))
        previous=c.execute('SELECT payload FROM kltn_app.records WHERE kind=%s AND record_id=%s',(record_kind(KIND),identity)).fetchone()
        if previous:
            ma_cu = (digest(request.model_dump(exclude={'do_kho','muc_tieu'}))
                      if request.do_kho == 'tu_dong' and request.muc_tieu == 'tong_hop'
                      and 'do_kho' not in previous['payload'] else None)
            if previous['payload']['start_digest'] not in {request_hash, ma_cu}:raise RevisionConflict('Mã tạo phiên đã dùng với lựa chọn khác')
            return public(previous['payload'])
        version=database.get_record('cv_versions',request.cv_id)
        if version is None:raise LookupError('Chọn CV version đã xuất bản')
        job=get_posting(request.posting_id)
        if job is None:raise LookupError('Không tìm thấy JD')
        matched=next((j for j in matched_jobs(request.cv_id) if j.posting_id==request.posting_id),None)
        if matched is None:
            raise ValueError('JD chưa được đối chiếu với phiên bản CV này. Hãy phân tích CV với JD trước khi luyện tập.')
        job=matched
        document=CVDocument.model_validate(version['document'])
        text=cv_text(document)
        if not text.strip():raise ValueError('CV chưa có nội dung để luyện tập')
        warnings=[]
        if len(text)>14000 or len(job.description)>14000:warnings.append('CV/JD dài: câu hỏi chỉ dùng 14.000 ký tự đầu mỗi tài liệu.')
        session=dict(schema_version=1,session_id=identity,owner_id=owner_id(),cv_id=request.cv_id,
            profile_revision_id=document.source_profile_revision_id,posting_id=request.posting_id,
            job_content_hash=job.content_hash,job_title=job.title,language=request.language,
            question_count=request.question_count,do_kho=request.do_kho,muc_tieu=request.muc_tieu,
            version=1,status='processing',turns=[],pending=None,
            source={'cv':text[:14000],'jd':job.description[:14000]},start_digest=request_hash,events={},processed_tasks=[],
            prompt_version=PROMPT_VERSION,model=settings.model_for_task('interview'),provider=settings.provider_for_task('interview'),warnings=warnings,report=None,created_at=now(),updated_at=now())
        return enqueue(session,'question',None,c)


def answer(session_id,request:InterviewAnswer):
    tasks.require_database()
    if not request.answer.strip():raise ValueError('Câu trả lời không được để trống')
    payload_digest=digest(request.model_dump())
    with database.connect() as c,c.transaction():
        c.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(session_id,))
        session=read(session_id,connection=c)
        event=session['events'].get(request.event_id)
        if event:
            if event!=payload_digest:raise RevisionConflict('Mã trả lời đã dùng với nội dung khác')
            return public(session)
        if session['version']!=request.expected_version:raise RevisionConflict('Phiên đã thay đổi. Tải lại trước khi gửi câu trả lời.')
        if session['status']!='awaiting_answer':raise RevisionConflict('Phiên chưa chờ câu trả lời')
        session['version']+=1
        session['events'][request.event_id]=payload_digest
        return enqueue(session,'answer',request.answer,c)


def gioi_han_cau(session, nhan_xet=None):
    cac_cau = session['turns']
    so_cau = len(cac_cau)
    muc_tieu = session.get('muc_tieu', 'tong_hop')
    bat_buoc = {'ky_thuat': 'technical', 'hanh_vi': 'behavioral'}.get(muc_tieu)
    if not bat_buoc:
        da_hoi = {luot['question']['kind'] for luot in cac_cau}
        if so_cau == 0:
            bat_buoc = 'technical'
        elif session['question_count'] - so_cau == 1 and len(da_hoi) == 1:
            bat_buoc = 'behavioral' if 'technical' in da_hoi else 'technical'
        elif so_cau >= 2 and cac_cau[-1]['question']['kind'] == cac_cau[-2]['question']['kind']:
            bat_buoc = 'behavioral' if cac_cau[-1]['question']['kind'] == 'technical' else 'technical'
    so_cau_sau = sum(bool(luot['question'].get('noi_tiep_cau')) for luot in cac_cau)
    cho_dao_sau = bool(cac_cau) and not cac_cau[-1]['question'].get('noi_tiep_cau') and so_cau_sau < max(1, session['question_count'] // 3)
    diem = []
    cac_muc = ['co_ban', 'van_dung', 'chuyen_sau']
    do_kho = session.get('do_kho', 'tu_dong')
    cho_phep = [do_kho] if do_kho != 'tu_dong' else cac_muc[:2]
    if do_kho == 'tu_dong' and nhan_xet and cac_cau:
        diem = [muc['score'] for muc in nhan_xet['rubric']
                if muc['dimension'] in {'relevance','specificity','technical_accuracy'} and muc['score'] is not None]
        if diem:
            muc_cu = cac_cau[-1]['question'].get('do_kho') or 'van_dung'
            tran = 0 if min(diem) <= 1 else 1 if min(diem) == 2 else min(2, cac_muc.index(muc_cu) + 1)
            cho_phep = cac_muc[:tran + 1]
    elif nhan_xet:
        diem = [muc['score'] for muc in nhan_xet['rubric'] if muc['dimension'] in {'relevance','specificity'} and muc['score'] is not None]
    hoi_dao_sau = bool(cho_dao_sau and diem and min(diem) <= 2
                      and (not bat_buoc or bat_buoc == cac_cau[-1]['question']['kind']))
    if hoi_dao_sau:
        bat_buoc = cac_cau[-1]['question']['kind']
    return dict(loai_bat_buoc=bat_buoc, con_lai=max(0, session['question_count'] - so_cau),
                do_kho_cho_phep=cho_phep,
                cho_dao_sau=cho_dao_sau,hoi_dao_sau=hoi_dao_sau)


def lich_su_cau_hoi(session, pending, nhan_xet):
    lich_su = []
    for vi_tri, luot in enumerate(session['turns'], 1):
        cau_tra_loi = pending['answer'] if vi_tri == len(session['turns']) else luot.get('answer')
        da_cham = nhan_xet if vi_tri == len(session['turns']) else luot.get('feedback')
        gioi_han = 6000 if vi_tri == len(session['turns']) else 1800 if vi_tri >= len(session['turns']) - 1 else 600
        lich_su.append(dict(so_cau=vi_tri, question=luot['question'],
                            answer=cau_tra_loi[:gioi_han] if cau_tra_loi else None,
                            tra_loi_da_rut_gon=bool(cau_tra_loi and len(cau_tra_loi) > gioi_han),
                            can_cai_thien=da_cham.get('improvements', []) if da_cham else []))
    return lich_su


def nguon_chua_hoi(session):
    da_hoi = {(can_cu['source'], can_cu['quote']) for luot in session['turns'] for can_cu in luot['question']['evidence']}
    return {ma:doan for ma, doan in evidence_segments(session['source']).items()
            if (ma.split(':')[0], doan) not in da_hoi}


def kiem_tra_nhan_xet(nhan_xet, session, answer):
    if {item.dimension for item in nhan_xet.rubric} != {'relevance','clarity','specificity','technical_accuracy'}:
        raise OllamaSchemaError('Rubric chưa đủ tiêu chí; vui lòng thử lại.')
    if any(not quote.strip() or quote not in answer for quote in nhan_xet.answer_quotes):
        raise OllamaSchemaError('Nhận xét trích sai câu trả lời; vui lòng thử lại.')
    if session['turns'][-1]['question']['kind'] == 'behavioral':
        for item in nhan_xet.rubric:
            if item.dimension == 'technical_accuracy':
                if item.score is not None:
                    item.reason = ('Không chấm độ chính xác chuyên môn cho câu hỏi hành vi.'
                                   if session.get('language') == 'vi' else 'Technical accuracy is not rated for a behavioral question.')
                item.score = None
    if session.get('language') == 'vi' and not re.search(r'[ăâđêôơưàáạảãèéẹẻẽìíịỉĩòóọỏõùúụủũỳýỵỷỹ]', nhan_xet.suggested_approach, re.I):
        raise OllamaSchemaError('Nhận xét chưa đúng tiếng Việt; vui lòng thử lại.')


def validate_turn(result,session,pending):
    answer=pending['answer']
    last=answer is not None and len(session['turns'])>=session['question_count']
    if (result.question is None)!=last:raise OllamaSchemaError('Câu hỏi chưa đúng lượt; bạn có thể thử lại.')
    if result.question:
        focus=result.question.trong_tam or question_focus(len(session['turns']))
        sources={e.source for e in result.question.evidence}
        if not ({'cv','jd'}<=sources if focus=='both' else focus in sources):
            raise OllamaSchemaError('Câu hỏi chưa bám đúng căn cứ CV/JD của lượt này; vui lòng thử lại.')
        for evidence in result.question.evidence:
            if evidence.quote not in session['source'][evidence.source]:raise OllamaSchemaError('Câu hỏi có trích dẫn ngoài CV/JD; vui lòng thử lại.')
        chuan_hoa = lambda chu: ' '.join(re.findall(r'\w+', chu.casefold()))
        if any(chuan_hoa(t['question']['text'])==chuan_hoa(result.question.text) for t in session['turns']):
            raise OllamaSchemaError('Câu hỏi bị lặp; cần kiểm tra khía cạnh mới.')
        if len({(e.source, e.quote) for e in result.question.evidence}) != len(result.question.evidence):
            raise OllamaSchemaError('Căn cứ bị lặp trong câu hỏi.')
        if result.question.trong_tam:
            gioi_han = gioi_han_cau(session, result.feedback.model_dump() if result.feedback else None)
            if not session['turns'] and focus != 'jd':
                raise OllamaSchemaError('Câu mở đầu cần bám một yêu cầu cụ thể của JD.')
            if gioi_han['loai_bat_buoc'] and result.question.kind != gioi_han['loai_bat_buoc']:
                raise OllamaSchemaError('Loại câu hỏi chưa phù hợp trọng tâm và độ bao phủ của phiên.')
            if not result.question.muc_tieu or not result.question.muc_tieu.strip() or not result.question.do_kho:
                raise OllamaSchemaError('Cần nêu rõ năng lực cần kiểm tra và độ khó của câu hỏi.')
            if result.question.do_kho not in gioi_han['do_kho_cho_phep']:
                raise OllamaSchemaError('Câu hỏi chưa đúng mức độ khó đã chọn.')
            if (result.question.noi_tiep_cau is not None) != gioi_han['hoi_dao_sau']:
                raise OllamaSchemaError('Câu hỏi chưa đúng nhánh làm rõ hoặc chuyển chủ đề của lượt này.')
            if result.question.noi_tiep_cau is not None:
                if not gioi_han['cho_dao_sau'] or answer is None or result.question.noi_tiep_cau != len(session['turns']):
                    raise OllamaSchemaError('Chỉ hỏi đào sâu câu vừa trả lời, không đào sâu liên tiếp hoặc vượt số lượt.')
                quote = result.question.trich_cau_tra_loi
                if not quote or not quote.strip() or quote not in answer:
                    raise OllamaSchemaError('Câu đào sâu phải trích nguyên văn một ý trong câu trả lời vừa gửi.')
            elif result.question.trich_cau_tra_loi is not None:
                raise OllamaSchemaError('Câu hỏi chính không được gắn trích dẫn trả lời như câu đào sâu.')
            elif any(chuan_hoa(t['question'].get('muc_tieu') or '') == chuan_hoa(result.question.muc_tieu)
                     for t in session['turns']):
                raise OllamaSchemaError('Mục tiêu này đã được hỏi; chọn năng lực hoặc khía cạnh khác cho câu hỏi chính.')
            if result.question.noi_tiep_cau is None:
                doan_moi = nguon_chua_hoi(session)
                for loai in ({'cv','jd'} if focus == 'both' else {focus}):
                    cac_doan = [doan for ma, doan in doan_moi.items() if ma.startswith(loai + ':')]
                    if cac_doan and not any(e.source == loai and any(e.quote in doan for doan in cac_doan) for e in result.question.evidence):
                        raise OllamaSchemaError('Câu hỏi chính cần khai thác đoạn '+loai+' chưa hỏi; nếu nối tiếp ý cũ phải đánh dấu đào sâu và trích câu trả lời.')
    if (result.feedback is not None)!=(answer is not None):raise OllamaSchemaError('Nhận xét chưa đúng lượt; vui lòng thử lại.')
    vi=r'[ăâđêôơưàáạảãầấậẩẫằắặẳẵèéẹẻẽềếệểễìíịỉĩòóọỏõồốộổỗờớợởỡùúụủũừứựửữỳýỵỷỹ]'
    if session.get('language')=='vi':
        texts=([result.question.text] if result.question else [])+([result.feedback.suggested_approach] if result.feedback else [])
        if any(not re.search(vi,text,re.I) for text in texts):raise OllamaSchemaError('AI chưa trả lời đúng tiếng Việt; vui lòng thử lại.')
    if result.feedback:
        kiem_tra_nhan_xet(result.feedback, session, answer)


def report(turns):
    feedbacks=[t['feedback'] for t in turns if t.get('feedback')]
    dimensions={}
    for name in ('relevance','clarity','specificity','technical_accuracy'):
        scores=[r['score'] for f in feedbacks for r in f['rubric'] if r['dimension']==name and r['score'] is not None]
        dimensions[name]={'average':round(sum(scores)/len(scores),2) if scores else None,'rated_answers':len(scores)}
    return dict(answered=len(feedbacks),rubric=dimensions,
        noi_dung_da_luyen=list(dict.fromkeys(t['question']['muc_tieu'] for t in turns if t.get('question', {}).get('muc_tieu'))),
        so_cau_dao_sau=sum(bool(t.get('question', {}).get('noi_tiep_cau')) for t in turns),
        strengths=list(dict.fromkeys(x for f in feedbacks for x in f['strengths'])),
        improvements=list(dict.fromkeys(x for f in feedbacks for x in f['improvements'])),
        notice='Nhận xét AI phục vụ luyện tập, có thể sai; không phải kết quả tuyển dụng hay xác suất trúng tuyển.')


def evidence_segments(source, do_dai=600):
    result={}
    for kind,text in source.items():
        chunks=[part.strip() for part in re.split(r'\n+|(?<=[.!?])\s+',text) if part.strip()]
        index=0
        for chunk in chunks:
            for offset in range(0,len(chunk),do_dai):
                result[f'{kind}:{index}']=chunk[offset:offset+do_dai]
                index+=1
    return result


def response_schema(refs,question_kind,focus=None,*,nang_cao=False,do_kho='tu_dong',cac_muc=None,hoi_dao_sau=None,noi_tiep=None,cac_doan=None):
    refs={key:value for key,value in refs.items() if focus in (None,'both') or key.startswith(focus+':')}
    if not refs:
        raise OllamaSchemaError('Thiếu đoạn nguồn CV/JD để đặt câu hỏi.')
    truong = dict(evidence_refs=(list[Literal[tuple(refs)]],Field(min_length=2 if focus=='both' else 1,max_length=3)))
    if question_kind:
        truong['kind'] = (Literal[question_kind], ...)
    if nang_cao:
        truong.update(
            trong_tam=(Literal[focus] if focus else Literal['cv','jd','both'], Field(..., description='Căn cứ chính của câu hỏi; both phải trích cả CV và JD.')),
            do_kho=(Literal[tuple(cac_muc)] if cac_muc else Literal[do_kho] if do_kho != 'tu_dong' else Literal['co_ban','van_dung','chuyen_sau'], ...),
            muc_tieu=(str, Field(..., min_length=5, max_length=240, description='Năng lực cụ thể cần kiểm tra, không phải đáp án.')),
            noi_tiep_cau=(int | None, Field(..., ge=1, le=12, description='Null với câu hỏi chính; số câu vừa trả lời nếu đào sâu.')),
            trich_cau_tra_loi=(str | None, Field(..., min_length=1, max_length=350, description='Đoạn nguyên văn trong câu trả lời làm căn cứ đào sâu; null với câu chính.')),
        )
        if hoi_dao_sau is True:
            if not cac_doan:
                raise OllamaSchemaError('Thiếu đoạn trả lời để hỏi làm rõ.')
            truong['noi_tiep_cau'] = (Literal[noi_tiep], ...)
            truong['trich_cau_tra_loi'] = (type(None), None)
            truong['ma_doan_tra_loi'] = (Literal[tuple(cac_doan)], ...)
        elif hoi_dao_sau is False:
            truong['noi_tiep_cau'] = (type(None), ...)
            truong['trich_cau_tra_loi'] = (type(None), ...)
            truong['ma_doan_tra_loi'] = (type(None), None)
    grounded_question=create_model('GroundedQuestion',__base__=QuestionPlan,
                                  **truong)
    return create_model('InitialGroundedTurn',__base__=InitialTurn,question=(grounded_question,...))


def goi_co_kiem_tra(noi_dung, cau_truc, huong_dan, kiem_tra):
    tin_nhan = [{'role':'system','content':huong_dan}, {'role':'user','content':json.dumps(noi_dung,ensure_ascii=False)}]
    for lan in range(2):
        ket_qua = None
        try:
            ket_qua = request_structured(tin_nhan, cau_truc, task='interview')
            kiem_tra(ket_qua)
            return ket_qua
        except OllamaSchemaError as loi:
            if lan:
                raise
            if ket_qua is not None:
                tin_nhan.append({'role':'assistant','content':ket_qua.model_dump_json()})
            tin_nhan.append({'role':'user','content':'Phản hồi chưa đạt kiểm tra: '+str(loi)+' Hãy trả lại toàn bộ JSON đúng schema, đối chiếu nguồn và hội thoại. Không tự tạo trích dẫn hoặc sửa dữ kiện.'})


def doi_cau_hoi(ke_hoach, cac_doan, doan_tra_loi=None):
    if any(ma not in cac_doan for ma in ke_hoach.evidence_refs):
        raise OllamaSchemaError('Câu hỏi chọn đoạn nguồn không tồn tại; vui lòng thử lại.')
    noi_dung = ke_hoach.model_dump(exclude={'evidence_refs', 'ma_doan_tra_loi'})
    if ke_hoach.ma_doan_tra_loi is not None:
        if ke_hoach.ma_doan_tra_loi not in (doan_tra_loi or {}):
            raise OllamaSchemaError('Đoạn trả lời được chọn không tồn tại.')
        noi_dung['trich_cau_tra_loi'] = doan_tra_loi[ke_hoach.ma_doan_tra_loi]
    return PracticeQuestion(**noi_dung,
        evidence=[{'source':ma.split(':')[0],'quote':cac_doan[ma]} for ma in ke_hoach.evidence_refs])


def cac_doan_tra_loi(answer):
    cac_doan = evidence_segments({'answer':answer}, do_dai=300)
    if len(cac_doan) > 40:
        cac_doan = {f'answer:{i}':answer[dau:dau+300].strip() for i,dau in enumerate(range(0,len(answer),300))
                    if answer[dau:dau+300].strip()}
    return cac_doan


def cau_truc_nhan_xet(cac_doan):
    if not cac_doan:
        raise OllamaSchemaError('Câu trả lời chưa có nội dung để nhận xét.')
    truong = {ten:(muc.annotation,deepcopy(muc)) for ten,muc in PracticeFeedback.model_fields.items() if ten != 'answer_quotes'}
    truong['answer_quote_refs'] = (list[Literal[tuple(cac_doan)]], Field(..., min_length=1, max_length=3))
    nhan_xet = create_model('NhanXetCoNguon', __base__=StrictModel, **truong)
    return create_model('KetQuaNhanXetCoNguon', __base__=FinalTurn, feedback=(nhan_xet, ...))


def doi_nhan_xet(ke_hoach, cac_doan):
    if any(ma not in cac_doan for ma in ke_hoach.answer_quote_refs):
        raise OllamaSchemaError('Nhận xét chọn đoạn trả lời không tồn tại.')
    return PracticeFeedback(**ke_hoach.model_dump(exclude={'answer_quote_refs'}),
                            answer_quotes=[cac_doan[ma] for ma in dict.fromkeys(ke_hoach.answer_quote_refs)])


def ra_soat_cau_hoi(cau_hoi, ngu_canh):
    noi_dung = {ten:ngu_canh[ten] for ten in ('language','vi_tri','source_segments','muc_tieu_luyen','do_kho','lich_su')}
    noi_dung['gioi_han'] = ngu_canh.get('gioi_han', {})
    noi_dung['cau_hoi_can_kiem_tra'] = cau_hoi.model_dump()
    if ngu_canh['lich_su']:
        noi_dung['cau_vua_hoi'] = ngu_canh['lich_su'][-1]['question']['text']
        noi_dung['tra_loi_vua_nhan'] = ngu_canh['lich_su'][-1]['answer']
    kiem_tra = request_structured([
        {'role':'system','content':KIEM_TRA_CAU_HOI},
        {'role':'user','content':json.dumps(noi_dung,ensure_ascii=False)},
    ],RaSoatCauHoi,task='interview',max_output_tokens=1800)
    cac_tieu_chi = kiem_tra.model_dump(exclude={'ly_do'})
    if not all(cac_tieu_chi.values()) or kiem_tra.ly_do:
        cac_loi = kiem_tra.ly_do or [ten for ten, dat in cac_tieu_chi.items() if not dat]
        raise OllamaSchemaError('Cần sửa chất lượng câu hỏi: ' + '; '.join(cac_loi))


def run_turn(task_id,payload):
    from backend.app.services.background.ai_progress import report as progress
    session=read(payload['session_id'])
    if task_id in session['processed_tasks']:return {'session_id':session['session_id'],'version':session['version']}
    if session['model']!=settings.model_for_task('interview') or session.get('provider','ollama')!=settings.provider_for_task('interview') or session['prompt_version'] not in {PROMPT_VERSION, 'interview-text-v5'}:raise RevisionConflict('Cấu hình AI đã thay đổi; tạo phiên mới để giữ nhất quán.')
    pending=session['pending']
    if not pending or pending['task_id']!=task_id or session['version']!=payload['request_version']:raise RevisionConflict('Tác vụ không còn thuộc lượt hiện tại')
    segments=evidence_segments(session['source'])
    focus = 'jd' if not session['turns'] else None
    question_segments={key:value for key,value in segments.items() if focus is None or key.startswith(focus+':')}
    last=pending['answer'] is not None and len(session['turns'])>=session['question_count']
    language_instruction='BẮT BUỘC: Viết câu hỏi, mục tiêu, nhận xét, lý do, điểm tốt, góp ý bằng TIẾNG VIỆT có dấu. Chỉ trích dẫn giữ nguyên ngôn ngữ gốc.' if session['language']=='vi' else 'BẮT BUỘC: Viết câu hỏi, mục tiêu và toàn bộ nhận xét bằng tiếng Anh; giữ nguyên văn các trích dẫn nguồn và câu trả lời.'
    system=language_instruction+'\n'+SYSTEM+'\n'+language_instruction
    generated=None;graded=None
    doan_tra_loi = cac_doan_tra_loi(pending['answer']) if pending['answer'] is not None else {}
    with llm_deadline(300):
        if pending['answer'] is not None:
            # Never show the forthcoming question to the grader. Combining both
            # tasks caused Qwen to grade an answer against the next question.
            grade_input=dict(operation='feedback',language=session['language'],
                current_question=session['turns'][-1]['question'],answer=pending['answer'],
                answer_segments=doan_tra_loi,allowed_answer_quote_refs=list(doan_tra_loi))
            progress('interview_feedback','Đang nhận xét câu trả lời vừa gửi')
            ke_hoach_cham=goi_co_kiem_tra(grade_input, cau_truc_nhan_xet(doan_tra_loi), system,
                lambda ket_qua: kiem_tra_nhan_xet(doi_nhan_xet(ket_qua.feedback,doan_tra_loi), session, pending['answer']))
            graded=FinalTurn(feedback=doi_nhan_xet(ke_hoach_cham.feedback,doan_tra_loi))
            kiem_tra_nhan_xet(graded.feedback, session, pending['answer'])
        if not last:
            gioi_han = gioi_han_cau(session, graded.feedback.model_dump() if graded else None)
            if not gioi_han['hoi_dao_sau']:
                chua_hoi = nguon_chua_hoi(session)
                for loai in ('cv','jd'):
                    ma_moi = {ma for ma in chua_hoi if ma.startswith(loai + ':')}
                    if ma_moi:
                        question_segments = {ma:doan for ma,doan in question_segments.items()
                                             if not ma.startswith(loai + ':') or ma in ma_moi}
            progress('interview_question','Đang chuẩn bị câu hỏi tiếp theo')
            if not question_segments:raise OllamaSchemaError('Thiếu nội dung CV/JD để đặt câu hỏi.')
            question_input=dict(operation='question',language=session['language'],vi_tri=session['job_title'],
                source_segments=segments,allowed_evidence_refs=list(question_segments),
                muc_tieu_luyen=session.get('muc_tieu','tong_hop'),do_kho=session.get('do_kho','tu_dong'),
                so_cau_tiep_theo=len(session['turns'])+1,tong_so_cau=session['question_count'],gioi_han=gioi_han,
                doan_chua_khai_thac=nguon_chua_hoi(session),
                answer_segments=doan_tra_loi,
                lich_su=lich_su_cau_hoi(session,pending,graded.feedback.model_dump() if graded else None),
                nhan_xet_vua_cham=graded.feedback.model_dump() if graded else None)
            def kiem_tra_ke_hoach(ket_qua):
                cau_hoi = doi_cau_hoi(ket_qua.question, segments, doan_tra_loi)
                validate_turn(PracticeTurn(question=cau_hoi, feedback=graded.feedback if graded else None), session, pending)
                progress('interview_review','Đang rà soát trọng tâm, tiền đề và độ lặp của câu hỏi')
                ra_soat_cau_hoi(cau_hoi, question_input)
            generated=goi_co_kiem_tra(question_input,
                response_schema(question_segments,gioi_han['loai_bat_buoc'],focus,nang_cao=True,do_kho=session.get('do_kho','tu_dong'),cac_muc=gioi_han['do_kho_cho_phep'],
                                hoi_dao_sau=gioi_han['hoi_dao_sau'],noi_tiep=len(session['turns']),cac_doan=doan_tra_loi),
                system,kiem_tra_ke_hoach)
    planned=getattr(generated,'question',None)
    question=None
    if planned:
        question=doi_cau_hoi(planned, segments, doan_tra_loi)
    result=PracticeTurn(question=question,feedback=getattr(graded,'feedback',None))
    validate_turn(result,session,pending)
    with database.connect() as c,c.transaction():
        c.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(session['session_id'],))
        current=read(session['session_id'],connection=c)
        if task_id in current['processed_tasks']:return {'session_id':current['session_id'],'version':current['version']}
        if current['version']!=session['version'] or current['pending']['task_id']!=task_id:raise RevisionConflict('Phiên đã đổi trong khi xử lý')
        if result.feedback:
            current['turns'][-1].update(answer=pending['answer'],feedback=result.feedback.model_dump(),answered_at=now())
        if result.question:current['turns'].append(dict(question=result.question.model_dump(),answer=None,feedback=None))
        current.update(version=current['version']+1,pending=None,status='awaiting_answer' if result.question else 'completed',
                       prompt_version=PROMPT_VERSION,updated_at=now())
        current['processed_tasks'].append(task_id)
        if current['status']=='completed':current['report']=report(current['turns'])
        database.put_record(KIND,current['session_id'],current,connection=c)
    return {'session_id':current['session_id'],'version':current['version']}
