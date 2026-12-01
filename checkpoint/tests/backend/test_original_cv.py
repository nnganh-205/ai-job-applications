import hashlib
import pymupdf
from backend.tests.test_profile_drafts import ProfileDraftTests
from backend.app.core.workspace import workspace
from backend.app.services.profiles import original_cv, profile_drafts
from backend.app.services.cv import resumes
from backend.app.schemas.profile import MasterProfile
from backend.app.schemas.profile_draft import DraftConfirm
from backend.app.schemas.resume import ResumeSave, ResumePublish, Presentation
from backend.app.schemas.cv import CVDocument
from backend.app.api import resumes as api


class OriginalCVTests(ProfileDraftTests):
    def make_import(self):
        document=pymupdf.open()
        page=document.new_page();page.insert_text((72,72),'Example Candidate - Original CV')
        content=document.tobytes();document.close()
        original_cv.save('a'*32,'example.pdf',content)
        profile=MasterProfile(contact={'full_name':'Example Candidate'},experience=[],project=[{'project_name':'Inventory Portal','description':['Built an inventory portal.']}],education=[],involvement=[],skills=[])
        draft=profile_drafts.from_extraction('a'*32,dict(status='pending_confirmation',profile=profile.model_dump(),resume_text='Example Candidate\nProjects\nInventory Portal\nBuilt an inventory portal.',filename='example.pdf'))
        return draft,content

    def test_preservation_is_byte_identical_and_idempotent(self):
        draft,content=self.make_import()
        request=DraftConfirm(expected_version=1,event_id='keep-original')
        resume=resumes.preserve_import(draft['draft_id'],request)
        self.assertEqual(resumes.preserve_import(draft['draft_id'],request),resume)
        meta,result=original_cv.read(resume['original_source']['source_id'])
        self.assertEqual(result,content)
        self.assertEqual(meta['checksum'],hashlib.sha256(content).hexdigest())
        self.assertTrue(original_cv.thumbnail(meta['source_id']).startswith(b'\x89PNG'))
        response=api.original(resume['resume_id'],download=True)
        self.assertEqual(response.body,content)
        self.assertIn('attachment',response.headers['content-disposition'])
        self.assertIn(b'data:image/png;base64,',api.preview(resume['resume_id']).body)

    def test_original_requires_explicit_editable_copy(self):
        draft,content=self.make_import()
        resume=resumes.preserve_import(draft['draft_id'],DraftConfirm(expected_version=1,event_id='keep'))
        request=ResumeSave(expected_version=1,title='Changed',document=CVDocument.model_validate(resume['document']),presentation=Presentation())
        with self.assertRaises(ValueError):resumes.save(resume['resume_id'],request)
        with self.assertRaises(ValueError):resumes.publish(resume['resume_id'],ResumePublish(expected_version=1,event_id='publish'))
        copy=resumes.editable_copy(resume['resume_id'])
        self.assertNotIn('original_source',copy)
        self.assertNotEqual(copy['resume_id'],resume['resume_id'])
        self.assertEqual(original_cv.read(resume['original_source']['source_id'])[1],content)
        self.assertTrue(resumes.read(resume['resume_id'])['original_source'])

    def test_other_workspace_cannot_read_original(self):
        with workspace('owner-one'):
            draft,_=self.make_import()
            resume=resumes.preserve_import(draft['draft_id'],DraftConfirm(expected_version=1,event_id='keep'))
        with workspace('owner-two'):
            with self.assertRaises(LookupError):original_cv.read('a'*32)
            with self.assertRaises(LookupError):resumes.read(resume['resume_id'])

    def test_legacy_draft_without_original_cannot_preserve(self):
        draft=profile_drafts.start()
        with self.assertRaises(LookupError):resumes.preserve_import(draft['draft_id'],DraftConfirm(expected_version=1,event_id='keep'))
