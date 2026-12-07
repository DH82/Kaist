// 보정값(캘) 이상 알림: RAW 전처리 점검에서 이상이 나온 보정 회차를 창으로 띄우고, 비교 그림·원인·보정 제안을 보여 줍니다.
// 30초마다 확인합니다. 확인하지 않은 회차는 이 브라우저에서 처음 볼 때 창을 자동으로 한 번 열고, 그 뒤에는 오른쪽 아래 알림으로 남깁니다.
// 보정은 회차마다 한 번이라 같은 회차의 RAW는 한 건으로 묶습니다. 캘 오류 확정은 작업자가 누르고(NAS RAW 이동값 일괄 수정, 원본 백업), 되돌리기는 관리자만 합니다.
(()=>{
const POLL_MS=30000;let busy=false,data=null,openId=null;
const css=document.createElement('style');
css.textContent='#calCheckDialog{width:min(1180px,96vw);max-height:94vh;overflow:auto;border:0;border-radius:14px;padding:22px 26px}#calCheckDialog h3{margin:18px 0 6px;font-size:15px}#calCheckDialog .calWhy{background:#fdf0f2;border:1px solid #f1cdd5;color:#8f2b40;border-radius:10px;padding:12px 14px;margin:10px 0;line-height:1.6}#calCheckDialog .calShot{margin:8px 0 14px}#calCheckDialog .calShot img{display:block;width:100%;border-radius:8px;background:#111}#calCheckDialog .calShot figcaption{font-weight:600;margin-bottom:5px}#calCheckDialog .calShot.bad figcaption{color:#b3261e}#calCheckDialog .calShot.good figcaption{color:#1f6f43}#calCheckDialog figure{margin:0}#calCheckDialog table{width:auto;margin:0 0 10px;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}#calCheckDialog th,#calCheckDialog td{border-bottom:1px solid #e6e6ef;padding:6px 12px;text-align:left}#calCheckDialog .calActions{display:flex;gap:8px;flex-wrap:wrap;margin-top:18px;position:sticky;bottom:-22px;background:#fff;padding:12px 0;align-items:center}#calCheckDialog .calActions button,#calCheckDialog .calActions a{width:auto;margin:0;padding:9px 14px;text-decoration:none;line-height:1.3}#calCheckDialog .calDone{background:#eef7f1;border-color:#bfe0cb;color:#1f6f43}#hcAlerts .hcAlert.cal{border-left-color:#b3261e}';
document.head.append(css);
const dlg=document.createElement('dialog');dlg.id='calCheckDialog';document.body.append(dlg);
dlg.addEventListener('close',()=>{openId=null});
if(typeof ALERT_KINDS!=='undefined')ALERT_KINDS.splice(Math.max(ALERT_KINDS.length-1,0),0,{k:'cal',t:'⚠ 캘(보정값) 이상',d:'RAW 전처리 점검에서 카메라 보정값 이상이 나오면 비교 그림과 보정 제안을 띄웁니다.'});
const seenKey=()=>'kaistCalSeen:'+(currentUser?currentUser.name+'/'+currentUser.role:'');
const seen=()=>{try{return new Set(JSON.parse(localStorage.getItem(seenKey())||'[]'))}catch(e){return new Set()}};
const remember=id=>{const s=seen();s.add(id);try{localStorage.setItem(seenKey(),JSON.stringify([...s].slice(-200)))}catch(e){}};
const num=(v,d=1)=>v==null?'—':Number(v).toFixed(d);
const file=(s,n)=>'/api/cal-check/file/'+s+'/'+n;
const DEC={normal:'정상으로 확인함',bad:'캘 오류로 기록함 (적용 안 함)',ignored:'무시하기로 한 회차 (알림·적용 안 함)',applied:'캘 오류 확정 · 보정 일괄 적용'};
const canApply=s=>{const g=s.report.suggestion;return !!g&&g.basis==='reference'&&!s.applied};
function shot(kind,title,src){return '<figure class="calShot '+kind+'"><figcaption>'+escape(title)+'</figcaption><a href="'+src+'" target="_blank" rel="noopener"><img alt="'+escape(title)+'" src="'+src+'"></a></figure>'}
function render(s){
 const r=s.report,g=r.suggestion,ref=data.reference,e=s.raws;
 let h='<h2>'+(s.applied?'캘(보정값) 일괄 적용':'⚠ 캘(보정값)에 문제가 있습니다')+'</h2><p class="help">보정 회차 '+escape(s.session)+' · RAW '+e.length+'개 ('+escape(e[0])+(e.length>1?' ~ '+escape(e[e.length-1]):'')+')'+(s.pcs.length?' · '+escape(s.pcs.map(p=>p.toUpperCase()).join(', ')):'')+' · 그림은 '+escape(s.first)+'</p>';
 h+='<div class="calWhy">'+r.problems.map(p=>escape(p.text)).join('<br>')+'</div>';
 if(r.note)h+='<p class="help">'+escape(r.note)+'</p>';
 h+='<h3>비교 그림</h3><p class="help">한 카메라의 영상을 보정값으로 다른 카메라에 겹친 그림입니다(빨강 = 옮긴 영상, 하늘색 = 실제 영상). <b>정상이면 천·손이 한 장으로 겹치고 테두리에 얇은 선만 남습니다. 빨강·하늘색으로 두 장처럼 벌어져 있으면 캘이 잘못된 것입니다.</b> 움직이는 손보다 천·책상 테두리를 보세요. 그림을 누르면 크게 볼 수 있습니다.</p>';
 h+=shot('bad','지금 캘값',file(s.session,'cal_current.jpg'));
 if(s.files.includes('cal_suggested.jpg'))h+=shot('good','보정 제안을 적용했을 때'+(s.applied?'':' (아직 적용 안 됨)'),file(s.session,'cal_suggested.jpg'));
 if(ref)h+=shot('','정상 예시 ('+ref.raw+')',file('reference','reference.jpg'));
 if(g){
  h+='<h3>보정 제안값</h3><p>'+escape(g.method)+': <b>모든 카메라 이동(T) × '+num(g.factor,5)+'</b>'+(g.basis==='depth'?' <span class="help">(깊이 맞춤으로 추정한 값이라 ±3% 오차가 있을 수 있습니다)</span>':' <span class="help">(기준 보정의 카메라 간 거리에 맞춘 값)</span>')+'</p>';
  h+='<table><tr><th></th><th>지금</th><th>제안 적용</th><th>정상 예시</th></tr><tr><td>깊이 겹침 중앙값</td><td>'+num(r.overlap_mm)+' mm</td><td>'+num(g.overlap_mm)+' mm</td><td>'+num(ref&&ref.overlap_mm)+' mm</td></tr><tr><td>1cm 안에 맞는 비율</td><td>'+num(r.overlap_share,0)+' %</td><td>'+num(g.overlap_share,0)+' %</td><td>'+num(ref&&ref.overlap_share,0)+' %</td></tr></table>';
  h+='<table><tr><th>카메라 T (mm)</th><th>지금</th><th>제안</th></tr>'+Object.entries(g.T_mm).map(([c,t])=>'<tr><td>'+escape(c)+'</td><td>'+t.current.map(x=>num(x)).join(', ')+'</td><td><b>'+t.suggested.map(x=>num(x)).join(', ')+'</b></td></tr>').join('')+'</table>';
 }else h+='<h3>보정 제안값</h3><p>거리 배율로는 고칠 수 없어 제안값이 없습니다. 카메라 위치를 확인하고 다시 보정해야 합니다.</p>';
 if(s.decision)h+='<p><b>'+escape(DEC[s.decision.decision]||s.decision.decision)+'</b> · '+escape(s.decision.by)+' · '+new Date(s.decision.at*1000).toLocaleString('ko-KR')+'</p>';
 const ap=s.applied;
 if(ap)h+='<div class="calWhy calDone">'+(ap.state==='done'?'RAW '+ap.count+'개에 보정(T × '+num(ap.factor,5)+')을 적용했습니다.':ap.state==='reverting'?'되돌리는 중입니다.':ap.stuck?'적용이 중간에 멈췄습니다. ‘이어서 적용’을 누르세요. ('+ap.count+' / '+ap.total+')':'적용하는 중… '+ap.count+' / '+ap.total)+(ap.errors.length?'<br>확인 필요: '+ap.errors.map(x=>escape((x.raw?x.raw+' ':'')+x.error)).join(', '):'')+(ap.finished&&ap.finished.length?'<br>적용 전에 이미 결과가 저장된 RAW '+ap.finished.length+'개: 옛 캘값일 수 있으니 관리자가 확인하세요.':'')+(ap.stale.length?'<br>옛 캘값으로 만든 결과: '+escape(ap.stale.slice(0,8).join(', '))+(ap.stale.length>8?' 외 '+(ap.stale.length-8)+'개':''):'')+'</div>';
 else h+='<p class="help">아직 아무것도 바뀌지 않았습니다. <b>캘 오류 확정</b>을 누르면 이 회차 전체 RAW의 카메라 이동값(T)을 제안값으로 고칩니다(원본은 백업). 그림으로 판단하기 어려우면 누르지 말고 관리자를 부르세요.</p>';
 const admin=currentUser.role==='admin';
 h+='<div class="calActions"><button type="button" class="smallbtn" data-cal="close">닫기</button>'+(g&&s.files.includes('cal_suggested_extrinsics.json')?'<a class="smallbtn" download="extrinsics_suggested_'+s.session+'.json" href="'+file(s.session,'cal_suggested_extrinsics.json')+'">제안 캘값 파일 받기</a>':'')+(ap?(ap.stuck?'<button type="button" class="primary" data-cal="apply">이어서 적용</button>':'')+(admin&&(ap.state!=='running'||ap.stuck)?'<button type="button" class="smallbtn" data-cal="revert">되돌리기 (관리자)</button>':''):s.decision?(s.decision.decision==='ignored'&&!admin?'':'<button type="button" class="smallbtn" data-cal="open">확인 취소</button>'):'<button type="button" class="smallbtn" data-cal="normal">정상으로 확인 (더 알리지 않음)</button>'+(canApply(s)?'<button type="button" class="primary" data-cal="apply">캘 오류 확정 · 보정 일괄 적용</button>':'<button type="button" class="primary" data-cal="bad">캘 오류로 기록 (관리자 확인 필요)</button>'))+'</div>';
 dlg.innerHTML=h;
 dlg.querySelectorAll('[data-cal]').forEach(b=>b.onclick=()=>act(s,b.dataset.cal));
}
function open(id){const s=data&&data.sessions.find(x=>x.session===id);if(!s)return;remember(id);openId=id;render(s);if(!dlg.open)dlg.showModal();dlg.scrollTop=0}
// 🔔 알림 설정 창의 '캘 점검 기록': 확인·적용이 끝난 회차도 다시 열어 봅니다(관리자 되돌리기).
function list(){
 const rows=(data&&data.sessions)||[],st=s=>s.applied?(s.applied.state==='done'?'보정 적용함 · RAW '+s.applied.count+'개 · '+s.applied.by:s.applied.stuck?'적용 중단됨':s.applied.state==='reverting'?'되돌리는 중':'적용 중'):s.decision?(DEC[s.decision.decision]||'')+' · '+s.decision.by:'확인 전';
 openId=null;
 dlg.innerHTML='<h2>캘 점검 기록</h2>'+(rows.length?'<table><tr><th>처음 걸린 RAW</th><th>걸린 RAW</th><th>문제</th><th>상태</th><th></th></tr>'+rows.map(s=>'<tr><td>'+escape(s.first)+'</td><td>'+s.raws.length+'개</td><td>'+escape(s.report.problems[0]?.text||'')+'</td><td>'+escape(st(s))+'</td><td><button type="button" class="smallbtn" data-cal-open="'+s.session+'">보기</button></td></tr>').join('')+'</table>':'<p>캘 이상이 나온 RAW가 없습니다.</p>')+'<div class="calActions"><button type="button" class="smallbtn" data-cal="close">닫기</button></div>';
 dlg.querySelector('[data-cal=close]').onclick=()=>dlg.close();
 dlg.querySelectorAll('[data-cal-open]').forEach(b=>b.onclick=()=>open(b.dataset.calOpen));
 if(!dlg.open)dlg.showModal();dlg.scrollTop=0;
}
const logBtn=document.createElement('button');logBtn.type='button';logBtn.className='smallbtn';logBtn.id='calLogBtn';logBtn.textContent='캘 점검 기록';
logBtn.onclick=async()=>{$('alertSettingsDialog').close();await poll();list()};
$('alertSettingsClose').before(logBtn);
// 서버 확인(대상 RAW 조회 등)이 끝날 때까지 버튼을 잠그고 창 안에 진행·오류를 보여 줍니다. 알림줄(notice)은 열린 창 뒤에 가려집니다.
let acting=false;
function actState(msg,error=false){
 dlg.querySelectorAll('[data-cal]').forEach(b=>{if(b.dataset.cal!=='close')b.disabled=!!msg&&!error});
 let el=dlg.querySelector('.calBusy');const bar=dlg.querySelector('.calActions');
 if(!el&&bar){el=document.createElement('span');el.className='calBusy';el.setAttribute('role','status');bar.append(el)}
 if(el){el.textContent=msg||'';el.style.color=error?'#b3261e':'#6453bd';el.style.fontWeight=error?'600':'400'}
}
async function act(s,what){
 if(what==='close')return dlg.close();
 if(acting)return;acting=true;
 try{
  let text={normal:'그림에서 천·손이 한 장으로 겹쳐 보여 정상으로 확인할까요?\n\n이 회차는 모든 PC에서 더 알리지 않습니다.',bad:'이 회차를 캘 오류로 기록할까요?\n\n기록만 남기고 캘값은 그대로입니다. 관리자에게 알려 주세요.',open:'확인 기록을 지우고 다시 알릴까요?',revert:'이 적용이 고친 RAW를 모두 원본 캘값으로 되돌릴까요?\n\n3D를 시작하지 않은 실행은 3D를 시작할 때 함께 되돌아갑니다. 이미 만든 결과는 그대로입니다.'}[what];
  if(what==='apply'){
   const stuck=s.applied&&s.applied.stuck;if(!stuck)actState('적용할 RAW를 확인하는 중… (몇 초 걸릴 수 있습니다)');
   const t=stuck?null:await api('/api/cal-check/targets/'+s.session);actState('');
   text=stuck?'멈춘 일괄 적용을 이어서 진행할까요?':'캘 오류로 확정하고 이 회차의 RAW '+t.raws.length+'개에 보정을 적용할까요?\n\n· 모든 카메라 이동(T) × '+num(t.factor,5)+' (회전은 그대로)\n· NAS RAW 원본을 고칩니다. 고치기 전 파일은 백업되고 관리자가 되돌릴 수 있습니다.\n· 3D를 시작하지 않은 실행은 3D 시작 때 자동으로 새 값을 씁니다.\n· 이미 결과가 저장된 RAW '+t.finished.length+'개는 다시 만들지 않습니다(관리자 확인).\n\n‘지금 캘값’ 그림은 벌어져 있고, ‘보정 제안’ 그림은 정상 예시처럼 겹치는지 확인했나요?';
  }
  dlg.close();if(!await uiConfirm(text)){open(s.session);return}
  if(what==='apply'){notice('보정 적용을 시작하는 중…');const r=await api('/api/cal-check/apply',{method:'POST',body:JSON.stringify({session:s.session})});notice(r.resumed?'이어서 적용합니다.':'RAW '+r.total+'개에 보정을 적용합니다.')}
  else if(what==='revert'){await api('/api/cal-check/revert',{method:'POST',body:JSON.stringify({session:s.session})});notice('원본 캘값으로 되돌렸습니다.')}
  else{await api('/api/cal-check/decision',{method:'POST',body:JSON.stringify({session:s.session,decision:what})});notice(what==='normal'?'정상으로 확인했습니다.':what==='bad'?'캘 오류로 기록했습니다. 관리자에게 알려 주세요.':'확인 기록을 지웠습니다.')}
  acting=false;await poll();if(what==='apply')watch(s.session);
 }catch(e){
  // 창이 열려 있으면 창 안에, 닫혔으면 다시 열어 그 안에 오류를 보여 줍니다.
  notice(e.message,true);if(!dlg.open)open(s.session);actState(e.message,true);
 }finally{acting=false}
}
// 적용이 끝날 때까지 2초마다 창을 새로 그립니다.
async function watch(id){open(id);for(let i=0;i<300;i++){await new Promise(r=>setTimeout(r,2000));await poll();const s=data&&data.sessions.find(x=>x.session===id);if(!s||!s.applied)return;if(openId===id){const top=dlg.scrollTop;render(s);dlg.scrollTop=top}if(s.applied.state==='done'||s.applied.stuck)return}}
function toast(s){
 const box=$('hcAlerts'),key=s.session;if(box.querySelector('.hcAlert.cal[data-key="'+key+'"]'))return;
 const el=document.createElement('div');el.className='hcAlert cal';el.dataset.key=key;el.setAttribute('role','alert');
 el.innerHTML='<b>⚠ 캘(보정값) 이상</b><div class="hcAlertEp">'+escape(s.first)+(s.raws.length>1?' 외 '+(s.raws.length-1)+'개':'')+'</div><div class="hcAlertMeta">'+escape(s.report.problems[0]?.text||'')+'</div><div class="hcAlertActions"><button class="smallbtn primary" data-act="open">그림·보정값 보기</button><button class="smallbtn" data-act="close">닫기</button></div>';
 el.querySelector('[data-act="close"]').onclick=()=>{el.remove();closed.add(key)};
 el.querySelector('[data-act="open"]').onclick=()=>open(key);
 box.prepend(el);
}
const closed=new Set();   // 닫은 알림은 새로고침 전까지 다시 띄우지 않습니다.
async function poll(){
 if(busy||!currentUser)return;busy=true;
 try{
  data=await api('/api/cal-check');
  const todo=alertOn('cal')?data.sessions.filter(s=>!s.decision||(s.applied&&s.applied.stuck)):[],ids=new Set(todo.map(s=>s.session));
  $('hcAlerts').querySelectorAll('.hcAlert.cal').forEach(el=>{if(!ids.has(el.dataset.key))el.remove()});
  todo.forEach(s=>{if(!closed.has(s.session))toast(s)});
  const fresh=todo.find(s=>!seen().has(s.session));
  if(fresh&&!document.querySelector('dialog[open]')){alertDesktop('KAIST 캘(보정값) 이상',fresh.first+' · '+(fresh.report.problems[0]?.text||''),()=>open(fresh.session));open(fresh.session)}
 }catch(e){}finally{busy=false}
}
setInterval(poll,POLL_MS);setTimeout(poll,5000);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)poll()});
})();
