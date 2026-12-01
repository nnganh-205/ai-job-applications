import React, { useEffect, useState } from "react";
import { request } from "../../lib/api.js";
import { useAuth } from '../auth/AuthContext.jsx';
export const statusNames = {
  untracked: "Chưa theo dõi",
  saved: "Đã lưu hồ sơ",
  opened_source: "Đã mở nguồn",
  applied: "Đã xác nhận gửi hồ sơ",
  interviewing: "Đang phỏng vấn",
  offer: "Có offer",
  rejected: "Đã nhận từ chối",
  withdrawn: "Đã rút hồ sơ",
};
export default function ApplicationPanel({ job, selectedCVId }) {
  const {user}=useAuth();
  const [tracker,setTracker]=useState(null),[busy,setBusy]=useState(false),[error,setError]=useState('');
  useEffect(()=>{
    if(!user){setTracker(null);return;}
    const controller=new AbortController();setTracker(null);setError('');
    request('/api/applications/'+job.posting_id,{signal:controller.signal}).then(value=>{
      if(!controller.signal.aborted)setTracker(value);
    }).catch(error=>{if(error.name!=='AbortError')setError(error.message);});
    return()=>controller.abort();
  },[job.posting_id,user?.user_id]);
  async function saveApplication() {
    setBusy(true);setError('');
    try {
      const value=await request('/api/applications/'+job.posting_id+'/events',{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({status:'saved',expected_version:tracker.version,
          event_id:crypto.randomUUID(),job_content_hash:job.content_hash,
          cv_id:selectedCVId,profile_id:null}),
      });
      setTracker(value);
    } catch(error){setError(error.message);}
    finally{setBusy(false);}
  }
  const url=job.apply_url||job.source_url;
  const saved=tracker?.status==='saved'&&tracker.cv_id===selectedCVId;
  return <section className="job-apply-actions" aria-label="Ứng tuyển">
    <button type="button" disabled={!selectedCVId||!tracker||busy||saved} onClick={saveApplication}>
      {busy?'Đang lưu…':saved?'Đã lưu hồ sơ':'Gửi hồ sơ'}
    </button>
    {selectedCVId&&<a href={'/api/cv/versions/'+selectedCVId+'/pdf'} target="_blank" rel="noreferrer">Xem CV đã chọn</a>}
    {url&&<div className="job-source-row"><a href={url} target="_blank" rel="noopener noreferrer">Mở trang nguồn ↗</a></div>}
    {error&&<p className="error" role="alert">{error}</p>}
  </section>;
}
