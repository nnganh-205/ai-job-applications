import unittest
from unittest.mock import patch, MagicMock
from contextlib import nullcontext
from types import SimpleNamespace
from backend.app.schemas.interview import PracticeTurn
from backend.app.services.career.interviews import validate_turn,report,cv_text
from ai.llm.ollama_client import OllamaSchemaError
from backend.app.schemas.cv import CVDocument


def feedback():
    return dict(rubric=[dict(dimension=d,score=3,reason='Clear example') for d in ('relevance','clarity','specificity','technical_accuracy')],strengths=['Specific example'],improvements=['Explain tradeoffs'],answer_quotes=['Python'],suggested_approach='Explain the decision and its tradeoffs.')


def question(kind='technical'):
    return dict(kind=kind,text='How did you use Python in the service?',evidence=[dict(source='cv',quote='Python')])


class InterviewGuardTests(unittest.TestCase):
    def session(self,kind='technical'):
        return dict(source={'cv':'Built Python services','jd':'Requires SQL'},question_count=2,turns=[dict(question=question(kind))])

    def test_question_cannot_cite_hidden_profile_content(self):
        value=question();value['evidence'][0]['quote']='Hidden Kubernetes achievement'
        with self.assertRaises(OllamaSchemaError):validate_turn(PracticeTurn(question=value,feedback=None),dict(source={'cv':'Python','jd':'SQL'},turns=[],question_count=2),{'answer':None})

    def test_feedback_must_quote_actual_answer(self):
        value=feedback();value['answer_quotes']=['Invented promotion']
        with self.assertRaises(OllamaSchemaError):validate_turn(PracticeTurn(question=question('behavioral'),feedback=value),self.session(),{'answer':'I used Python.'})

    def test_duplicate_rubric_dimension_rejected(self):
        value=feedback();value['rubric'][0]['dimension']='clarity'
        with self.assertRaises(OllamaSchemaError):validate_turn(PracticeTurn(question=question('behavioral'),feedback=value),self.session(),{'answer':'Python'})

    def test_repeated_question_rejected(self):
        with self.assertRaises(OllamaSchemaError):validate_turn(PracticeTurn(question=question(),feedback=feedback()),self.session(),{'answer':'Python'})

    def test_behavioral_technical_grade_is_not_counted(self):
        session=self.session('behavioral');session['turns'].append(dict(question=question('behavioral')))
        value=PracticeTurn(question=None,feedback=feedback())
        validate_turn(value,session,{'answer':'I used Python.'})
        technical=next(r for r in value.feedback.rubric if r.dimension=='technical_accuracy')
        self.assertIsNone(technical.score)
        result=report([dict(feedback=value.feedback.model_dump())])
        self.assertIsNone(result['rubric']['technical_accuracy']['average'])
        self.assertEqual(result['rubric']['relevance']['average'],3)

    def test_last_answer_must_not_generate_another_question(self):
        session=self.session();session['turns']*=2
        with self.assertRaises(OllamaSchemaError):validate_turn(PracticeTurn(question=question('behavioral'),feedback=feedback()),session,{'answer':'Python'})

    def test_contact_details_do_not_go_to_model(self):
        document=CVDocument(source_profile_revision_id='fixture',language='en',contact={'full_name':'Private Name','email':'private@example.com'},sections=[])
        text=cv_text(document)
        self.assertNotIn('private@example.com',text)
        self.assertNotIn('Private Name',text)

    def test_model_schema_limits_evidence_ids_and_question_kind(self):
        from pydantic import ValidationError
        from backend.app.services.career.interviews import response_schema
        schema=response_schema({'cv:0':'Python'},'technical')
        schema.model_validate({'question':{'kind':'technical','text':'How do you test Python APIs?','evidence_refs':['cv:0']}})
        for changes in ({'evidence_refs':['jd:999']},{'kind':'behavioral'}):
            with self.assertRaises(ValidationError):
                schema.model_validate({'question':{'kind':'technical','text':'How do you test Python APIs?','evidence_refs':['cv:0'],**changes}})

    def test_segment_quotes_are_exact_and_bounded(self):
        from backend.app.services.career.interviews import evidence_segments
        source={'cv':'Python. '+('A'*1300),'jd':'SQL transactions'}
        segments=evidence_segments(source)
        self.assertTrue(all(quote in source[key.split(':')[0]] and len(quote)<=600 for key,quote in segments.items()))

    def test_vietnamese_session_does_not_accept_english_question(self):
        session=dict(source={'cv':'Python','jd':'SQL'},turns=[],question_count=2,language='vi')
        with self.assertRaises(OllamaSchemaError):
            validate_turn(PracticeTurn(question=question(),feedback=None),session,{'answer':None})

    def test_first_question_requires_a_jd_requirement(self):
        session=dict(source={'cv':'Built Python services','jd':'Requires SQL'},turns=[],question_count=3)
        with self.assertRaises(OllamaSchemaError):
            validate_turn(PracticeTurn(question=question(),feedback=None),session,{'answer':None})
        q=dict(kind='technical',text='How would you use SQL transactions?',evidence=[dict(source='jd',quote='Requires SQL')])
        validate_turn(PracticeTurn(question=q,feedback=None),session,{'answer':None})

    def test_joint_question_requires_both_sources(self):
        session=dict(source={'cv':'Python','jd':'SQL'},turns=[dict(question=question()),dict(question=question('behavioral'))],question_count=3)
        q=dict(kind='technical',text='How would you combine Python and SQL?',evidence=[dict(source='cv',quote='Python')])
        with self.assertRaises(OllamaSchemaError):
            validate_turn(PracticeTurn(question=q,feedback=feedback()),session,{'answer':'Python'})
        q['evidence'].append(dict(source='jd',quote='SQL'))
        validate_turn(PracticeTurn(question=q,feedback=feedback()),session,{'answer':'Python'})

    def test_question_schema_excludes_wrong_focus(self):
        from pydantic import ValidationError
        from backend.app.services.career.interviews import response_schema
        schema=response_schema({'cv:0':'Python','jd:0':'SQL'},'technical','jd')
        schema.model_validate({'question':{'kind':'technical','text':'Explain SQL transactions.','evidence_refs':['jd:0']}})
        with self.assertRaises(ValidationError):
            schema.model_validate({'question':{'kind':'technical','text':'Explain SQL transactions.','evidence_refs':['cv:0']}})


class InterviewChoicesTests(unittest.TestCase):
    def test_backend_rejects_unmatched_jd_before_creating_task(self):
        from backend.app.services.career import interviews
        from backend.app.schemas.interview import InterviewStart
        connection=MagicMock()
        connection.__enter__.return_value=connection
        connection.transaction.return_value=nullcontext()
        connection.execute.return_value.fetchone.return_value=None
        request=InterviewStart(cv_id='cv_'+'a'*32,posting_id='posting_'+'b'*24,event_id='new-practice')
        with patch.object(interviews.tasks,'require_database'),patch.object(interviews.database,'connect',return_value=connection), \
             patch.object(interviews.database,'get_record',return_value={'document':{}}), \
             patch.object(interviews,'get_posting',return_value=SimpleNamespace(posting_id=request.posting_id)), \
             patch.object(interviews,'matched_jobs',return_value=[]), \
             patch.object(interviews.tasks,'submit') as submit:
            with self.assertRaises(ValueError):interviews.start(request)
        submit.assert_not_called()

    def test_only_matches_of_selected_cv_and_current_jd_are_available(self):
        from backend.app.services.career import interviews
        matches=[dict(input_type='cv',input_id='cv_selected',job_analysis_id='right'),
                 dict(input_type='cv',input_id='cv_other',job_analysis_id='wrong'),
                 dict(input_type='profile',input_id='cv_selected',job_analysis_id='profile')]
        jobs=[SimpleNamespace(posting_id='eligible',content_hash='current'),
              SimpleNamespace(posting_id='unrelated',content_hash='other'),
              SimpleNamespace(posting_id='changed',content_hash='changed')]
        with patch.object(interviews.records,'get',return_value={'document':{}}), \
             patch.object(interviews.match_repository,'list_matches',return_value=matches), \
             patch.object(interviews.job_repository,'load_job_analysis',return_value=SimpleNamespace(content_hash='current')) as analysis, \
             patch.object(interviews,'list_postings',return_value=jobs):
            result=interviews.matched_jobs('cv_selected')
        self.assertEqual([j.posting_id for j in result],['eligible'])
        analysis.assert_called_once_with('right')

    def test_unknown_or_other_users_cv_has_no_options(self):
        from backend.app.services.career import interviews
        with patch.object(interviews.records,'get',return_value=None):
            with self.assertRaises(LookupError):interviews.matched_jobs('someone_else')

    def test_no_selected_cv_never_returns_all_jobs(self):
        from backend.app.services.career import interviews
        with patch.object(interviews.records,'list_kind',return_value=[{'cv_id':'cv_one','title':'CV One'}]), \
             patch.object(interviews,'matched_jobs') as matched:
            result=interviews.choices()
        self.assertEqual(result['jobs'],[])
        self.assertEqual(result['cvs'][0]['cv_id'],'cv_one')
        matched.assert_not_called()
