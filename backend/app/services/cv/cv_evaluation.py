"""Track CV versions and project visible CV text into the evidence engine."""
import hashlib
import json
import re
from backend.app.db import workflow_repository as records
from backend.app.schemas.profile import MasterProfile


def displayed_profile(document):
    data=dict(contact=document.contact.model_dump(),experience=[],project=[],education=[],involvement=[],skills=[],summary=None)
    refs={}
    for si,section in enumerate(document.sections):
        for ei,entry in enumerate(section.entries):
            kind=section.kind;index=len(data[kind]);base=f'/{kind}/{index}';cv=f'/document/sections/{si}/entries/{ei}'
            texts=[b.text for b in entry.bullets]
            fields={}
            if kind=='skills':fields={'group':entry.title,'items':texts}
            elif kind=='education':fields={'institution':entry.title,'degree':entry.subtitle,'field_of_study':entry.subtitle,'details':texts}
            elif kind=='experience':fields={'job_title':entry.title,'company':entry.subtitle,'description':texts}
            elif kind=='project':fields={'project_name':entry.title,'role':entry.subtitle,'description':texts}
            elif kind=='involvement':fields={'role':entry.title,'organization':entry.subtitle,'description':texts}
            if kind!='skills' and entry.period:
                dates=re.fullmatch(r'(.+?)\s+[–-]\s+(.+)',entry.period)
                if dates:
                    fields.update(start_date=dates[1],end_date=dates[2])
            data[kind].append(fields)
            for field,value in fields.items():
                if isinstance(value,list):
                    for bi in range(len(value)):refs[f'{base}/{field}/{bi}']=f'{cv}/bullets/{bi}/text'
                else:refs[f'{base}/{field}']=f'{cv}/'+('period' if field in {'start_date','end_date'} else 'title' if value==entry.title else 'subtitle')
            # Degree assessor may emit all three paths, including a missing major.
            if kind=='education':
                for field in ('degree','major','field_of_study'):refs[f'{base}/{field}']=f'{cv}/subtitle'
    return MasterProfile.model_validate(data),refs


def visible_evidence(result,refs):
    def convert(value):
        if isinstance(value,dict):
            return {k:([refs[ref] for ref in v if ref in refs] if k=='evidence_refs' else convert(v)) for k,v in value.items()}
        if isinstance(value,list):return [convert(v) for v in value]
        return value
    return type(result).model_validate(convert(result.model_dump(mode='json')))


def content_hash(document):
    visible={k:v for k,v in document.items() if k not in {'source_profile_revision_id','job_analysis_id'}}
    return hashlib.sha256(json.dumps(visible,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def version_status(cv_id, version=None):
    version=version or records.get('cv_versions',cv_id)
    if version is None: raise LookupError('Không tìm thấy phiên bản CV.')
    key=version.get('resume_id')
    current=records.get('resume_drafts',key) if key else None
    published_version=version.get('draft_version')
    latest=None
    if current:
        latest_id=current.get('latest_cv_id')
        if latest_id:
            latest_record=records.get('cv_versions',latest_id)
            if latest_record and latest_record.get('draft_version')==current['version']: latest=latest_id
    return dict(cv_id=cv_id,resume_id=key,source_version=published_version,title=version.get('title'),
                current_version=current['version'] if current else None,
                version_changed=bool(current and published_version!=current['version']),
                content_stale=bool(current and content_hash(version['document'])!=content_hash(current['document'])),
                has_editing_draft=bool(current and current.get('source_edit',{}).get('status')=='editing'),
                latest_published_cv_id=latest, content_hash=content_hash(version['document']))
