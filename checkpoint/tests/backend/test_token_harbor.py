import json
import os
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch
import httpx
from pydantic import BaseModel
from backend.app.core.config import Settings
from ai.llm import ollama_client as client
from backend.app.services.cv import cv_writer as editor
from backend.app.services.cv.cv_writer import WriterRequest, WriterPlan, WriterBullet, write_bullets
from backend.app.services.cv.cv_writer import Review


class Output(BaseModel):
    value: str


class TokenHarborTests(unittest.TestCase):
    def settings(self):
        return replace(Settings(),token_harbor_enabled=True,token_harbor_api_key='test-private-key')

    def proposal(self):
        source='Used Python to process data.'
        return dict(status='review_required',engine='model',facts=[dict(id='f0',kind='work',text=source)],
            bullets=[dict(text=source,source_ids=['f0'],sources=[source],origin='model',review_required=True)],complete=True)

    def plan(self,text='Processed data using Python.',ids=None):
        return editor.PostEditPlan(edits=[editor.PostEditItem(index=0,lines=[text],source_ids=ids or ['f0'])])

    def reviews(self,messages):
        candidates=json.loads(messages[1]['content'])
        return editor.PostEditReviews(reviews=[Review(**{'source_id':c['source_id'],
            **{name:True for name,field in Review.model_fields.items() if field.annotation is bool},
            'omitted_facts':[],'added_claims':[]}) for c in candidates])

    def test_routing_keeps_finetuned_stages_local_and_key_private(self):
        s=self.settings()
        self.assertEqual(s.provider_for_task('postedit'),'token_harbor')
        self.assertEqual(s.model_for_task('postedit'),'deepseek-v4.1-flash:free')
        for task in ('writer','refine'):
            self.assertEqual(s.provider_for_task(task),'ollama')
            self.assertEqual(s.model_for_task(task),'kltn-writer-8b-unsloth:latest')
        self.assertNotIn('test-private-key',repr(s))
        with patch.dict(os.environ,{'TOKEN_HARBOR_ENABLED':'1','TOKEN_HARBOR_API_KEY':''},clear=True):
            with self.assertRaises(ValueError):Settings.from_environment()

    def test_wire_payload_and_schema_are_validated(self):
        seen=[]
        def response(request):
            seen.append(request)
            return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'{"value":"ok"}'}}]})
        with httpx.Client(transport=httpx.MockTransport(response)) as transport,patch.object(client,'_client',transport),patch.object(client,'settings',self.settings()):
            self.assertEqual(client.request_structured([{'role':'user','content':'test'}],Output,task='postedit').value,'ok')
        self.assertEqual(str(seen[0].url),'https://tokenharbor.ai/v1/chat/completions')
        self.assertEqual(seen[0].headers['authorization'],'Bearer test-private-key')
        body=json.loads(seen[0].content)
        self.assertIn('max_tokens',body)
        self.assertEqual(body['model'],'deepseek-v4.1-flash:free')
        self.assertNotIn('reasoning_effort',body)
        self.assertNotIn('keep_alive',body)
        self.assertEqual(body['response_format']['type'],'json_schema')

    def test_assistant_and_update_route_to_token_harbor(self):
        s=replace(self.settings(),token_harbor_tasks=('assistant','update'),
                  cloudflare_tasks=('jd','cv','interview','verifier'),profile_model='qwen3:30b-a3b-q4_K_M')
        for task in ('assistant','update','postedit'):
            self.assertEqual(s.provider_for_task(task),'token_harbor')
            self.assertEqual(s.model_for_task(task),'deepseek-v4.1-flash:free')
        self.assertEqual(s.provider_for_task('profile'),'ollama')
        self.assertEqual(s.model_for_task('profile'),'qwen3:30b-a3b-q4_K_M')
        for task in ('jd','cv','interview','verifier'):self.assertEqual(s.provider_for_task(task),'cloudflare')

    def test_token_harbor_task_env_checks_overlap_and_qwen_roles(self):
        base={'TOKEN_HARBOR_ENABLED':'1','TOKEN_HARBOR_API_KEY':'test-secret',
              'TOKEN_HARBOR_TASKS':'assistant,update,assistant'}
        with patch.dict(os.environ,base,clear=True):
            s=Settings.from_environment()
        self.assertEqual(s.token_harbor_tasks,('assistant','update'))
        for change in ({'TOKEN_HARBOR_TASKS':'typo'},{'TOKEN_HARBOR_TASKS':'writer'},
                       {'TOKEN_HARBOR_TASKS':'refine'},{'TOKEN_HARBOR_ENABLED':'0'},
                       {'GROQ_TASKS':'assistant','GROQ_API_KEY':'groq-secret'}):
            with self.subTest(change=change),patch.dict(os.environ,{**base,**change},clear=True):
                with self.assertRaises(ValueError):Settings.from_environment()

    def test_authorization_errors_do_not_expose_key(self):
        with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(401,json={'error':{'message':'test-private-key'}}))) as transport,patch.object(client,'_client',transport),patch.object(client,'settings',self.settings()):
            with self.assertRaises(client.OllamaError) as failure:client.request_structured([],Output,task='postedit')
        self.assertIn('Token Harbor',str(failure.exception))
        self.assertNotIn('test-private-key',str(failure.exception))

    def run_editor(self,plan,request=None):
        base=self.proposal();unchanged=deepcopy(base)
        def respond(messages,schema,**kwargs):return plan if schema is editor.PostEditPlan else self.reviews(messages)
        with patch.object(editor,'settings',self.settings()),patch.object(editor,'request_structured',side_effect=respond):
            result=editor.post_edit(request or WriterRequest(text=base['facts'][0]['text']),base)
        self.assertEqual(base,unchanged)
        return result

    def test_source_grounded_edit_keeps_sources_and_user_approval(self):
        result=self.run_editor(self.plan())
        self.assertEqual(result['postedit']['accepted'],1)
        self.assertEqual(result['bullets'][0]['sources'],self.proposal()['bullets'][0]['sources'])
        self.assertTrue(result['bullets'][0]['review_required'])
        self.assertEqual(result['bullets'][0]['origin'],'postedit')

    def test_fabricated_numbers_and_changed_sources_keep_qwen_proposal(self):
        for plan in (self.plan('Processed 100 records using Python.'),self.plan(ids=['invented'])):
            with self.subTest(plan=plan):
                result=self.run_editor(plan)
                self.assertEqual(result['bullets'],self.proposal()['bullets'])
                self.assertEqual(result['postedit']['rejected'],1)

    def test_unavailable_gateway_keeps_existing_safe_proposal(self):
        base=self.proposal()
        with patch.object(editor,'settings',self.settings()),patch.object(editor,'request_structured',side_effect=client.OllamaTimeoutError('timeout')):
            result=editor.post_edit(WriterRequest(text='source'),base)
        self.assertEqual(result['bullets'],base['bullets'])
        self.assertEqual(result['postedit']['status'],'unavailable')
        self.assertIn('postedit_message',result)

    def test_refinement_replacement_lines_match_final_text(self):
        base=self.proposal();base['bullets'][0]['replacement_lines']=[base['bullets'][0]['text']]
        def respond(messages,schema,**kwargs):return self.plan() if schema is editor.PostEditPlan else self.reviews(messages)
        with patch.object(editor,'settings',self.settings()),patch.object(editor,'request_structured',side_effect=respond):
            result=editor.post_edit(WriterRequest(text=base['facts'][0]['text']),base)
        self.assertEqual(result['bullets'][0]['replacement_lines'],['Processed data using Python.'])

    def test_qwen_proposal_precedes_token_harbor_and_both_inputs_are_sent(self):
        calls=[]
        def qwen(*args,**kwargs):
            calls.append(kwargs['task']);return WriterPlan(bullets=[WriterBullet(text='Used Python to process data.',source_ids=['f0'])])
        def harbor(messages,schema,**kwargs):
            calls.append(kwargs['task'])
            if schema is editor.PostEditReviews:return self.reviews(messages)
            payload=json.loads(messages[1]['content'])
            self.assertEqual(payload['facts'][0]['text'],'Used Python to process data.')
            self.assertEqual(payload['drafts'][0]['text'],'Used Python to process data.')
            return self.plan()
        def respond(messages,schema,**kwargs):
            return qwen(messages,schema,**kwargs) if kwargs['task']=='writer' else harbor(messages,schema,**kwargs)
        with patch.object(editor,'settings',self.settings()),patch.object(editor,'request_structured',side_effect=respond),patch('ai.agents.cv_agent.semantic_edit',return_value=dict(accepted=True,method='model_semantic_review',reasons=[])):
            result=write_bullets(WriterRequest(text='Used Python to process data.',count=1))
        self.assertEqual(calls[:2],['writer','postedit'])
        self.assertTrue(all(task=='postedit' for task in calls[2:]))
        self.assertEqual(result['postedit']['accepted'],1)

    def test_failed_fact_review_keeps_qwen_output(self):
        def respond(messages,schema,**kwargs):
            if schema is editor.PostEditPlan:return self.plan()
            reviews=self.reviews(messages)
            reviews.reviews[0].all_facts_retained=False
            reviews.reviews[0].omitted_facts=['Original work omitted']
            return reviews
        base=self.proposal()
        with patch.object(editor,'settings',self.settings()),patch.object(editor,'request_structured',side_effect=respond):
            result=editor.post_edit(WriterRequest(text=base['facts'][0]['text']),base)
        self.assertEqual(result['bullets'],base['bullets'])
        self.assertEqual(result['postedit']['rejected'],1)

    def test_disabled_stage_does_not_call_gateway(self):
        base=self.proposal()
        with patch.object(editor,'settings',Settings()),patch.object(editor,'request_structured') as request:
            self.assertEqual(editor.post_edit(WriterRequest(text='source'),base),base)
            request.assert_not_called()
