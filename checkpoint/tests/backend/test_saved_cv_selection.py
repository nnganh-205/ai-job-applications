import unittest
from backend.tests.test_profile_drafts import ProfileDraftTests
from backend.tests.test_original_cv import OriginalCVTests
from backend.app.services.cv import resumes
from backend.app.schemas.profile import MasterProfile
from backend.app.schemas.resume import ResumeStart,ResumeEditStart
from backend.app.schemas.profile_draft import DraftConfirm
from backend.app.db import profile_repository,workflow_repository as records
from backend.app.db.profile_revision_repository import RevisionConflict
from backend.app.core.workspace import workspace


class SavedCVSelectionTests(unittest.TestCase):
    setUp=ProfileDraftTests.setUp

    def create(self):
        profile=MasterProfile(contact={'full_name':'Example Candidate'},experience=[],project=[{'project_name':'Inventory API','description':['Built a Python API.']}],education=[],involvement=[],skills=[])
        profile_repository.save_master_profile('fixture',profile,profile_repository.DEFAULT_STORAGE_DIR)
        return resumes.start(ResumeStart(profile_id='fixture'))

    def test_selected_saved_cv_is_frozen_without_changing_saved_cv(self):
        saved=self.create()
        request=ResumeEditStart(expected_version=saved['version'])
        selected=resumes.evaluation_version(saved['resume_id'],request)
        self.assertEqual(resumes.evaluation_version(saved['resume_id'],request),selected)
        frozen=records.get('cv_versions',selected['cv_id'])
        self.assertEqual(frozen['document'],saved['document'])
        self.assertEqual(resumes.read(saved['resume_id']),saved)
        self.assertIsNone(resumes.read(saved['resume_id'])['latest_cv_id'])

    def test_stale_selection_and_other_workspace_are_rejected(self):
        saved=self.create()
        with self.assertRaises(RevisionConflict):resumes.evaluation_version(saved['resume_id'],ResumeEditStart(expected_version=2))
        with workspace('other-user'):
            with self.assertRaises(LookupError):resumes.evaluation_version(saved['resume_id'],ResumeEditStart(expected_version=1))

    def test_original_upload_can_be_selected_for_matching(self):
        draft,content=OriginalCVTests.make_import(self)
        saved=resumes.preserve_import(draft['draft_id'],DraftConfirm(expected_version=1,event_id='keep'))
        selected=resumes.evaluation_version(saved['resume_id'],ResumeEditStart(expected_version=1))
        frozen=records.get('cv_versions',selected['cv_id'])
        self.assertEqual(frozen['original_source'],saved['original_source'])
        from backend.app.api.resumes import pdf
        self.assertEqual(pdf(selected['cv_id']).body,content)
