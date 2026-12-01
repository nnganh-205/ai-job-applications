import React, { useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import Icon from '../../components/ui/Icon.jsx';
import PageHeading from '../../components/ui/PageHeading.jsx';
import {EmptyState} from '../../components/ui/PageState.jsx';
import { request } from '../../lib/api.js';
import { getTask, retryTask, taskLabel } from '../../lib/tasks.js';

const labels = { relevance: 'Đúng trọng tâm', clarity: 'Diễn đạt rõ ràng', specificity: 'Ví dụ cụ thể', technical_accuracy: 'Độ chính xác chuyên môn' };
const nhan_do_kho = { tu_dong: 'Tự điều chỉnh', co_ban: 'Cơ bản', van_dung: 'Vận dụng thực tế', chuyen_sau: 'Chuyên sâu' };
const nhan_muc_tieu = { tong_hop: 'Tổng hợp chuyên môn và hành vi', ky_thuat: 'Chuyên môn', hanh_vi: 'Hành vi và hợp tác' };
function Feedback({ value }) {
  return <div className="practice-feedback"><h3>Nhận xét luyện tập</h3><div className="practice-rubric">{value.rubric.map(r => <article key={r.dimension}><strong>{labels[r.dimension]} · {r.score === null ? 'Chưa chấm' : `${r.score}/4`}</strong><p>{r.reason}</p></article>)}</div>
    {value.strengths.length > 0 && <><h4>Điểm tốt</h4><ul>{value.strengths.map((s,i) => <li key={i}>{s}</li>)}</ul></>}
    <h4>Có thể cải thiện</h4><ul>{value.improvements.map((s,i) => <li key={i}>{s}</li>)}</ul><p><strong>Gợi ý cách triển khai:</strong> {value.suggested_approach}</p>
    <details><summary>Đoạn câu trả lời dùng để nhận xét</summary>{value.answer_quotes.map((q,i) => <blockquote key={i}>{q}</blockquote>)}</details></div>;
}

export default function InterviewRoute() {
  const { id } = useParams();
  return <InterviewPage key={id || "new"} />;
}

function InterviewPage() {
  const { id } = useParams(), navigate = useNavigate();
  const [choices,setChoices] = useState(null), [history,setHistory] = useState([]), [session,setSession] = useState(null), [task,setTask] = useState(null);
  const [cv,setCV] = useState(''), [job,setJob] = useState(''), [language,setLanguage] = useState('vi'), [count,setCount] = useState('5');
  const [do_kho, dat_do_kho] = useState('tu_dong'), [muc_tieu, dat_muc_tieu] = useState('tong_hop');
  const [answer,setAnswer] = useState(''), [busy,setBusy] = useState(false), [error,setError] = useState(''), [reload,setReload] = useState(0);
  const [choicesLoading,setChoicesLoading] = useState(false);
  const [startEvent,setStartEvent] = useState(() => crypto.randomUUID());
  const [answerEvent,setAnswerEvent] = useState(() => crypto.randomUUID());
  useEffect(() => { setStartEvent(crypto.randomUUID()); }, [cv,job,language,count,do_kho,muc_tieu]);
  useEffect(() => { setAnswerEvent(crypto.randomUUID()); }, [answer]);
  useEffect(() => {
    const c = new AbortController(); setError('');setChoicesLoading(true);
    Promise.all([request('/api/interviews/options'+(cv?'?cv_id='+encodeURIComponent(cv):''),{signal:c.signal}),request('/api/interviews',{signal:c.signal})])
      .then(([options,sessions]) => { if (!c.signal.aborted) { setChoices(options);setHistory(sessions); } })
      .catch(e => { if(e.name!=='AbortError')setError(e.message); })
      .finally(()=>{if(!c.signal.aborted)setChoicesLoading(false);});
    return () => c.abort();
  },[reload,cv]);
  useEffect(() => {
    const c = new AbortController(); let timer; setSession(null);setTask(null);setAnswer('');setBusy(false);setError('');
    if (!id) return () => c.abort();
    async function load() {
      try {
        const s = await request('/api/interviews/'+id,{signal:c.signal});
        if(c.signal.aborted)return;
        setSession(s);
        if(s.pending) {
          const t = await getTask(s.pending.task_id,c.signal);
          if(c.signal.aborted)return;
          setTask(t);
          if(t.status==='queued'||t.status==='running'||t.status==='completed')timer=setTimeout(load,1500);
        } else setTask(null);
      } catch(e) { if(e.name!=='AbortError')setError(e.message); }
    }
    load();return () => {c.abort();clearTimeout(timer);};
  },[id,reload]);
  async function start(e) {
    e.preventDefault();setBusy(true);setError('');
    try {
      const s = await request('/api/interviews',{method:'POST',body:JSON.stringify({cv_id:cv,posting_id:job,language,question_count:Number(count),do_kho,muc_tieu,event_id:startEvent}),headers:{'Content-Type':'application/json'}});
      navigate('/workspace/interviews/'+s.session_id);
    }catch(e){setError(e.message);}finally{setBusy(false);}
  }
  async function send(e) {
    e.preventDefault();const scope=id;setBusy(true);setError('');
    try {
      await request('/api/interviews/'+scope+'/answers',{method:'POST',body:JSON.stringify({expected_version:session.version,event_id:answerEvent,answer}),headers:{'Content-Type':'application/json'}});
      setReload(n=>n+1);
    }catch(e){setError(e.message);}finally{setBusy(false);}
  }
  async function retry() {
    setBusy(true);setError('');try{await retryTask(task.task_id);setReload(n=>n+1);}catch(e){setError(e.message);}finally{setBusy(false);}
  }
  return <main className="interview-page"><PageHeading eyebrow="LUYỆN TẬP ĐỂ TỰ TIN HƠN" title="Luyện phỏng vấn">Luyện trả lời qua văn bản với câu hỏi từ CV và công việc bạn chọn. Nhận phản hồi và tiếp tục cải thiện ở lần sau.</PageHeading>
    <div className="form-actions"><Link to="/workspace">Workspace</Link>{id && <Link to="/workspace/interviews">Tạo phiên khác / lịch sử</Link>}</div>
    {error && <p className="error" role="alert">{error} <button onClick={()=>setReload(n=>n+1)}>Tải lại</button></p>}
    {!id && <><section className="interview-setup-card"><div className="interview-setup-title"><span className="surface-icon"><Icon name="chat" size={24}/></span><div><h2>Chuẩn bị một buổi luyện tập</h2><p>Chọn CV và JD đã đối chiếu để luyện câu hỏi về kinh nghiệm và yêu cầu tuyển dụng.</p></div></div>{!choices ? <p role="status">Đang tải CV và việc làm…</p> : !choices.cvs.length ? <div className="interview-prerequisites"><Link to="/workspace"><Icon name="file" size={23}/><strong>Chuẩn bị CV của bạn</strong><span>Lưu và xác nhận một bản CV để câu hỏi sát với kinh nghiệm của bạn.</span><small>Mở Tổng quan →</small></Link><Link to="/jobs"><Icon name="briefcase" size={23}/><strong>Chọn vị trí mục tiêu</strong><span>Đối chiếu CV với JD bạn muốn luyện phỏng vấn.</span><small>Khám phá việc làm →</small></Link></div> : <form onSubmit={start} className="practice-setup">
      <label>CV đã xác nhận<select name="cv_id" required value={cv} onChange={e=>{setJob('');setChoices(current=>({...current,jobs:[]}));setCV(e.target.value);}}><option value="">Chọn phiên bản CV</option>{choices.cvs.map(c=><option value={c.cv_id} key={c.cv_id}>{c.title||'CV đã xác nhận'} · {c.created_at ? new Date(c.created_at).toLocaleString('vi-VN') : c.cv_id.slice(-8)}</option>)}</select></label>
      <label>JD đã đối chiếu với CV<select name="posting_id" required value={job} disabled={!cv||choicesLoading||!choices.jobs.length} onChange={e=>setJob(e.target.value)}><option value="">{!cv?'Chọn CV trước':choicesLoading?'Đang tải JD…':choices.jobs.length?'Chọn JD':'Chưa có JD đã đối chiếu'}</option>{choices.jobs.map(j=><option value={j.posting_id} key={j.posting_id}>{j.title} · {j.company||j.source_name}</option>)}</select></label>
      {cv&&!choicesLoading&&!choices.jobs.length&&<p>CV này chưa có JD đã đối chiếu hoặc JD đã thay đổi. <Link to="/jobs">Chọn việc làm và phân tích với CV này</Link> trước khi luyện tập.</p>}
      <label>Ngôn ngữ<select name="language" value={language} onChange={e=>setLanguage(e.target.value)}><option value="vi">Tiếng Việt</option><option value="en">English</option></select></label>
      <label>Số câu hỏi<select name="question_count" value={count} onChange={e=>setCount(e.target.value)}>{[2,3,4,5,6,7,8,10,12].map(n=><option key={n}>{n}</option>)}</select></label>
      <label>Độ khó<select name="do_kho" value={do_kho} onChange={e=>dat_do_kho(e.target.value)}>{Object.entries(nhan_do_kho).map(([ma,ten])=><option value={ma} key={ma}>{ten}</option>)}</select></label>
      <label>Trọng tâm luyện tập<select name="muc_tieu" value={muc_tieu} onChange={e=>dat_muc_tieu(e.target.value)}>{Object.entries(nhan_muc_tieu).map(([ma,ten])=><option value={ma} key={ma}>{ten}</option>)}</select></label>
      <p className="practice-setup-note">Câu hỏi bám CV và JD, có thể đào sâu câu trả lời vừa gửi. Câu đào sâu tính trong tổng số câu đã chọn. Chế độ tự điều chỉnh sẽ thay đổi độ khó theo phần trả lời của bạn.</p>
      <button disabled={busy||choicesLoading||!cv||!job}>{busy?'Đang tạo…':'Bắt đầu luyện tập'}</button></form>}</section>
      <section><h2>Lịch sử luyện tập</h2>{history.length ? history.map(s=><article className="workspace-row" key={s.session_id}><div><h3>{s.job_title}</h3><p>{s.answered}/{s.question_count} câu · {s.language==='vi'?'Tiếng Việt':'English'} · {s.status==='completed'?'Hoàn tất':'Đang luyện tập'}</p></div><Link to={'/workspace/interviews/'+s.session_id}>Mở lại →</Link></article>) : <div className="quiet-empty"><Icon name="clock" size={24}/><div><strong>Lần luyện tập đầu tiên bắt đầu từ đây</strong><p>Lịch sử câu trả lời và nhận xét được lưu để bạn mở lại.</p></div></div>}</section></>}
    {id && !session && !error && <p role="status">Đang tải phiên…</p>}
    {session && <><section className="practice-source"><h2>{session.job_title}</h2><p>CV version {session.cv_id.slice(-8)} · JD snapshot {session.job_content_hash.slice(0,8)} · {session.question_count} câu</p><p>{nhan_muc_tieu[session.muc_tieu || 'tong_hop']} · {nhan_do_kho[session.do_kho || 'tu_dong']}</p><p>Phiên giữ nguyên CV/JD đã chọn lúc bắt đầu, kể cả khi bạn sửa CV sau đó.</p>{session.warnings.map((w,i)=><p key={i} className="muted">{w}</p>)}</section>
      {session.turns.map((turn,i)=><article className="practice-turn" key={i}><p className="eyebrow">Câu {i+1} · {turn.question.kind==='technical'?'Chuyên môn':'Hành vi'}{turn.question.do_kho && ` · ${nhan_do_kho[turn.question.do_kho]}`}{turn.question.noi_tiep_cau && ` · Đào sâu câu ${turn.question.noi_tiep_cau}`}</p><h2>{turn.question.text}</h2>
        {turn.question.muc_tieu && <p className="practice-objective"><strong>Năng lực đang luyện:</strong> {turn.question.muc_tieu}</p>}
        {turn.question.trich_cau_tra_loi && <p className="practice-followup">Bạn vừa đề cập: “{turn.question.trich_cau_tra_loi}”</p>}
        <details><summary>Căn cứ từ CV / JD</summary>{turn.question.evidence.map((e,j)=><blockquote key={j}><strong>{e.source.toUpperCase()}</strong>: {e.quote}</blockquote>)}</details>
        {turn.answer!==null && <><h3>Câu trả lời của bạn</h3><p className="practice-answer">{turn.answer}</p></>}{turn.feedback && <Feedback value={turn.feedback}/>}</article>)}
      {session.pending && <section role="status"><p>{task ? taskLabel(task) : 'Đang tải tác vụ…'} Bạn có thể rời trang rồi mở lại phiên.</p>{session.pending.answer && <><h3>Câu trả lời đã gửi</h3><p className="practice-answer">{session.pending.answer}</p></>}{task?.status==='failed' && <><p className="error">{task.error}</p><button disabled={busy} onClick={retry}>Thử lại lượt này</button></>}</section>}
      {session.status==='awaiting_answer' && <form onSubmit={send} className="practice-turn"><label htmlFor="practice-answer">Câu trả lời của bạn</label><textarea id="practice-answer" required maxLength={6000} rows={7} value={answer} onChange={e=>setAnswer(e.target.value)} placeholder={session.language==='vi'?'Nêu cách bạn suy nghĩ, hành động và kiểm chứng kết quả. Nếu chưa từng làm, hãy nói rõ và trình bày cách bạn sẽ tiếp cận…':'Explain your reasoning, actions, and how you would verify the outcome. Be clear when describing a hypothetical approach…'}/><p className="muted">{answer.length}/6000 ký tự. Bản gõ chưa gửi chỉ giữ trong trang này.</p><button disabled={busy||!answer.trim()}>{busy?'Đang gửi…':'Gửi và nhận xét'}</button></form>}
      {session.report && <section className="practice-turn"><h2>Báo cáo luyện tập</h2><p>{session.report.notice}</p><p>Đã trả lời {session.report.answered} câu. Điểm trung bình chỉ tính lượt có thể chấm.</p><div className="practice-rubric">{Object.entries(session.report.rubric).map(([key,r])=><article key={key}><h3>{labels[key]}</h3><p>{r.average===null?'Chưa đủ căn cứ':`${r.average}/4`} · {r.rated_answers} lượt</p></article>)}</div><h3>Điểm tốt</h3><ul>{session.report.strengths.map((s,i)=><li key={i}>{s}</li>)}</ul><h3>Ưu tiên luyện tiếp</h3><ul>{session.report.improvements.map((s,i)=><li key={i}>{s}</li>)}</ul></section>}
      {session.report?.noi_dung_da_luyen?.length > 0 && <details className="practice-coverage"><summary>Năng lực đã luyện · {session.report.so_cau_dao_sau || 0} câu đào sâu</summary><ul>{session.report.noi_dung_da_luyen.map((noi_dung,vi_tri)=><li key={vi_tri}>{noi_dung}</li>)}</ul></details>}
    </>}
  </main>;
}
