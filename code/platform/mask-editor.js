// HC 마스크 검수 화면의 카메라 1~4 타일에서 바로 마스크를 수정합니다.
// - 원본 + 마스크 표시에서 타일 위를 드래그(또는 클릭)하면 선택한 대상(손/물체)의 마스크를 칠하거나 지웁니다.
// - 마법봉: 클릭한 곳을 SAM3.1로 분할합니다. 물체 이름을 함께 주면 같은 종류의 물체를 먼저 찾고 클릭한 것을 고릅니다.
//   왼쪽 클릭 = 포함할 곳, Shift+클릭 또는 오른쪽 클릭 = 제외할 곳, Enter = 모든 카메라의 결과 적용 후 바로 저장(분할 중이면 끝나는 대로),
//   Backspace(또는 Ctrl+Z) = 마지막 점 하나 취소, Esc = 마지막으로 누른 카메라의 점 지우기, '모든 점 초기화' = 모든 카메라의 점·결과 지우기
//   클릭은 기다리지 않고 바로 분할을 시작합니다. 더블클릭(크게 보기)이면 방금 찍은 점을 되돌립니다.
//   '빈 마스크 일괄 적용' = 마지막으로 누른 카메라의 점 프롬프트로, 같은 카메라에서 마스크가 비어 있는 프레임들을 일괄 분할·저장
//     (이웃 프레임 마스크 안쪽으로 점을 옮겨 가며 이어 붙임 — 움직이는 손도 따라감)
// - 타일을 더블클릭하면 그 카메라만 크게 보고, 다시 더블클릭(또는 Esc)하면 2×2로 돌아갑니다.
// - 마스크 좌표와 브러시 반경은 원본 해상도 기준이며, 원본 RGB는 바꾸지 않습니다.
const hcEdit={cams:[null,null,null,null],history:[],future:[],stroke:null,tap:null,saving:false,solo:null,
 names:{0:null,1:'hand'},wandCam:null,wandLoaded:false,hover:null,warmTimer:0,applyWait:false,
 // 옛 워커(묶음 저장·픽셀 수 조회 없음)에서는 예전 방식으로 동작합니다.
 legacySave:false,legacyAreas:false};
// 백그라운드 저장 대기열: 프레임을 옮길 때 수정 내용을 떼어 내 순서대로 저장하고, 화면은 바로 다음 프레임으로 갑니다.
// tail = 마지막 저장이 끝나는 약속(실패해도 reject하지 않음), pending = 'path|frame' → 저장 중인 건수
const hcSaveQueue={tail:Promise.resolve(),pending:new Map()};
function hcSaveKey(path,frame){return path+'|'+frame}
function hcSaveBusy(path,frame){return frame===undefined?hcSaveQueue.pending.size>0:hcSaveQueue.pending.has(hcSaveKey(path,frame))}
const HC_TAP_DELAY=260;
// 마법봉 일괄 적용 상태(같은 카메라의 빈 마스크 프레임에 현재 점 프롬프트를 차례로 적용·저장)
const hcBatch={running:false,stop:false,track:false,leaveOk:false};  // track: 추적 일괄 교체(워커 작업이라 중간에 멈출 수 없음)
// 빈 마스크 찾기 상태. lists[대상] = 찾은 프레임 목록(또는 일괄 적용에서 적용되지 않은 프레임 목록)
const hcEmptyNav={running:false,stop:false,lists:{},saves:[]};

function hcTool(){return $('hcBrushMode').value}
// ---- 양손 손별 라벨 ----
// 양손 에피소드(hcMeta.hand_sides)는 손 마스크(두 손 합집합)와 함께 오른손/왼손 라벨 층을 편집합니다(entry.sides).
// 브러시·마법봉으로 손을 칠하면 고른 손(hcHandSide, R로 전환)의 라벨로 표시되고 다른 손 라벨에서는 빠집니다.
// 지우개·마법봉 빼기는 고른 손 자리만 지웁니다(다른 손은 그대로). 정리 도구·빈 마스크 찾기/채우기도 고른 손에만 적용됩니다.
// 이미 칠해진 손 위를 다른 손으로 다시 칠하면 손 라벨만 바뀝니다. MANO 손 단계가 이 라벨로 두 손을 나눕니다.
// 색: 오른손 = 손 색, 왼손 = 파랑. 손 픽셀은 항상 둘 중 하나입니다(저장할 때 서버가 라벨 없는 손 픽셀을 가장 가까운 손으로 붙임).
const HC_SIDE_COLORS={left:'#3c96ff'};
function hcSide(){return $('hcHandSide').value==='left'?'left':'right'}
function hcSideName(){return hcSide()==='left'?'왼손':'오른손'}
// 양손 에피소드면 요청에 붙일 {side}, 아니면 {}.
function hcSideReq(){return hcMeta?.hand_sides?{side:hcSide()}:{}}
// 양손: 고른 손 라벨 안쪽만 손 마스크와 그 손 라벨에서 지웁니다(shape = 지울 모양을 그리는 함수).
function hcSideErase(e,shape){
 const own=e.sides[hcSide()],t=e.eraseTmp||(e.eraseTmp=document.createElement('canvas'));
 if(t.width!==e.width||t.height!==e.height){t.width=e.width;t.height=e.height}
 const c=t.getContext('2d');c.globalCompositeOperation='source-over';c.clearRect(0,0,t.width,t.height);shape(c);
 c.globalCompositeOperation='destination-in';c.drawImage(own,0,0);c.globalCompositeOperation='source-over';
 const m=e.mask.getContext('2d');m.globalCompositeOperation='destination-out';m.drawImage(t,0,0);m.globalCompositeOperation='source-over';
 const o=own.getContext('2d');o.globalCompositeOperation='destination-out';shape(o);o.globalCompositeOperation='source-over';
}
function hcAlphaCanvas(img,w,h){
 const c=document.createElement('canvas');c.width=w;c.height=h;const ctx=c.getContext('2d',{willReadFrequently:true});ctx.drawImage(img,0,0);
 const px=ctx.getImageData(0,0,w,h);
 for(let i=0;i<px.data.length;i+=4){const inside=px.data[i]>0;px.data[i]=px.data[i+1]=px.data[i+2]=255;px.data[i+3]=inside?255:0}
 ctx.putImageData(px,0,0);return c;
}
// 고른 손 라벨에 shape(ctx를 받아 그리는 함수)를 더하고 다른 손 라벨에서는 뺍니다. erase=true면 두 손 라벨 모두에서 뺍니다.
function hcSidesPaint(e,shape,erase){
 if(!e.sides)return;
 for(const [s,c] of Object.entries(e.sides)){
  const ctx=c.getContext('2d');ctx.globalCompositeOperation=!erase&&s===hcSide()?'source-over':'destination-out';shape(ctx);ctx.globalCompositeOperation='source-over';
 }
}
function hcEditKey(){return $('hcEditObj').value+':'+hcFrame}
function hcEditDirtyCams(){return [0,1,2,3].filter(cam=>hcEdit.cams[cam]?.ready&&hcEdit.cams[cam].dirty)}
function hcEditDirty(){return hcEditDirtyCams().length>0}
function hcEditMessage(text,error=false){$('hcEditState').textContent=text;$('hcEditState').classList.toggle('error',error)}
function hcWandMessage(text,error=false){const el=$('hcWandState');el.textContent=text;el.classList.toggle('error',error);if(error&&text&&!el.closest('[hidden]'))el.scrollIntoView({block:'nearest'})}
function hcEditBlocked(){
 if(!hcMeta||hcStage!=='mask')return '검수 화면을 불러온 뒤 수정할 수 있습니다.';
 if(hcEdit.saving)return '저장하는 중입니다.';
 if(hcBusy)return '검수 결정을 기록하는 중입니다.';
 if(hcFrameLoading)return '프레임을 불러오는 중입니다.';
 if($('hcMaskMode').value!=='overlay')return '표시를 "원본 + 마스크"로 바꾸면 화면에서 바로 수정할 수 있습니다.';
 return '';
}
function hcWandPending(e){return Boolean(e?.ready&&e.wand&&(e.wand.mask||e.wand.points.length))}
// 적용·지우기 후에는 마법봉 작업이 남아 있는 다른 카메라를 이어서 활성 카메라로 삼습니다.
function hcWandNextCam(){const cam=[0,1,2,3].find(c=>hcWandPending(hcEdit.cams[c]));return cam===undefined?null:cam}
function hcWandReadyCams(){return [0,1,2,3].filter(c=>{const e=hcEdit.cams[c];return e?.ready&&e.wand?.mask&&!e.wand.busy})}
function hcPost(data){return hcRequest(hcPath+'/edit',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':hcToken},body:JSON.stringify(data)})}
function hcWandPendingCams(){return [0,1,2,3].filter(c=>hcWandPending(hcEdit.cams[c]))}
function hcWandEntry(){const cam=hcEdit.wandCam;const e=cam===null?null:hcEdit.cams[cam];return e?.ready&&e.wand?e:null}
function hcEditControls(){
 const dirty=hcEditDirtyCams(),busy=hcEdit.saving||hcBusy,we=hcWandEntry();
 $('hcSaveEdits').disabled=busy||!dirty.length;$('hcDiscardEdits').disabled=busy||!dirty.length;
 $('hcEditUndo').disabled=busy||!hcEdit.history.length;$('hcEditRedo').disabled=busy||!hcEdit.future.length;
 $('hcSaveEdits').textContent='수정 저장';
 const twoHands=Boolean(hcMeta?.hand_sides);
 $('hcHandSideBox').hidden=!twoHands;$('hcLegendSides').hidden=!twoHands;
 if(twoHands&&!$('hcHandSide').style.outline)hcSetSide(hcSide());
 if(twoHands!==$('hcEditHelp').textContent.includes('R 오른손'))hcSetTool(hcTool());  // 도움말에 R 단축키 넣기/빼기
 const ready=hcWandReadyCams(),pending=hcWandPendingCams();
 // 분할 중에도 Enter(적용)를 받을 수 있습니다. 끝나는 대로 적용·저장합니다.
 $('hcWandApply').disabled=busy||!(ready.length||hcWandBusyCams().length);$('hcWandClear').disabled=busy||!we?.wand.points.length;$('hcWandClearAll').disabled=busy||!pending.length;
 $('hcWandUndo').disabled=busy||!we?.wand.points.length;
 hcEmptyNavControls();
 $('hcBatchApply').textContent='빈 '+($('hcEditObj').value==='0'?'물체':'손')+' 마스크 프레임만 채우기';
 $('hcShadowDark').disabled=$('hcOverlapRun').disabled=$('hcOverlapFrame').disabled=$('hcWristRun').disabled=$('hcWristFrame').disabled=$('hcGapRun').disabled=$('hcGapFrame').disabled=$('hcShadowRun').disabled=$('hcShadowFrame').disabled=$('hcShadowUndo').disabled=$('hcShadowUndoFrame').disabled=busy||hcBatch.running;
 $('hcBatchApply').disabled=busy||hcBatch.running;  // 조건이 안 맞으면 누를 때 이유를 보여 줍니다(꺼 두면 '반응 없음'처럼 보임)
 $('hcBatchStop').hidden=!hcBatch.running||hcBatch.track;
 // 추적 일괄 교체는 '마스크 수정 → 대상'에서 고른 마스크(손 / 물체)에만 진행합니다.
 const trackObj=$('hcEditObj').value==='0';
 // 구간을 비우면 '전체 프레임', 입력하면 그 구간을 버튼에 그대로 보여 줍니다.
 const ranged=$('hcBatchFrom').value.trim()!==''||$('hcBatchTo').value.trim()!=='',span=ranged&&hcMeta?hcBatchRange():null;
 $('hcBatchTarget').textContent=trackObj?'● 물체':'● 손';
 $('hcBatchTarget').classList.toggle('hcTrackObject',trackObj);$('hcBatchTarget').classList.toggle('hcTrackHand',!trackObj);
 $('hcTrackApply').textContent=(span?'프레임 '+(span[0]+1)+'~'+(span[1]+1):'전체 프레임')+' 교체';
 $('hcTrackApply').classList.toggle('hcTrackObject',trackObj);$('hcTrackApply').classList.toggle('hcTrackHand',!trackObj);
 $('hcTrackApply').disabled=busy||hcBatch.running;
 $('hcTrackForward').textContent='현재 프레임 이후만 교체'+(span?' (~'+(span[1]+1)+')':'');
 $('hcTrackForward').classList.toggle('hcTrackObject',trackObj);$('hcTrackForward').classList.toggle('hcTrackHand',!trackObj);
 $('hcTrackForward').disabled=$('hcTrackApply').disabled;
 $('hcWandApply').textContent=(ready.length>1?'마법봉 결과 적용·저장 · '+ready.map(c=>'카메라 '+(c+1)).join(', '):'마법봉 결과 적용·저장')+' (Enter)';
 for(let cam=0;cam<4;cam++){const tag=$('hcCamEdit'+cam);if(tag){const e=hcEdit.cams[cam],d=e?.ready&&e.dirty,none=e?.ready&&e.data.missing&&!d;
  // SAM3가 이 프레임에서 대상을 찾지 못해 마스크 파일이 없는 경우: 빈 마스크에서 새로 칠할 수 있습니다.
  const w=hcWandPending(e)?(e.wand.busy?'마법봉 분할 중…':e.wand.mask?'마법봉 적용 대기 (Enter)':'마법봉 점만 있음'):'';
  tag.textContent=[d?'':none?(e.obj===0?'물체':'손')+' 마스크 없음 · 칠하면 새로 만듦':'',w].filter(Boolean).join(' · ');tag.hidden=!tag.textContent;
  // Enter·Esc·일괄 적용이 동작하는 카메라(마지막으로 누른 카메라)와 분할 중인 카메라를 화면에서 바로 알 수 있게 표시합니다.
  const fig=tag.closest('figure');fig.classList.toggle('hcWandActive',cam===hcEdit.wandCam&&hcWandPending(e));fig.classList.toggle('hcWandBusy',Boolean(e?.ready&&e.wand?.busy))}}
 if(!busy&&!$('hcEditState').classList.contains('error'))hcEditMessage(hcSaveBusy()?'이전 프레임 수정 저장 중…':'');  // 수정 중 안내 문구는 띄우지 않습니다(이동·나가기 때 자동 저장)
}

// ---- 타일 렌더링 ----
function hcEditRender(cam){
 const e=hcEdit.cams[cam],canvas=$('hcEdit'+cam);if(!canvas)return;
 const ctx=canvas.getContext('2d'),wand=e?.ready&&e.wand&&(e.wand.mask||e.wand.points.length);
 if(!e?.ready||(!e.dirty&&!wand)){ctx.clearRect(0,0,canvas.width,canvas.height);return}
 if(canvas.width!==e.width||canvas.height!==e.height){canvas.width=e.width;canvas.height=e.height}
 ctx.globalCompositeOperation='source-over';ctx.globalAlpha=1;ctx.clearRect(0,0,e.width,e.height);
 const tint=e.tint.getContext('2d');
 if(e.dirty){
  // 수정 전·후 마스크가 닿는 영역만 다시 그립니다. 그 밖은 서버 오버레이 이미지가 그대로 보입니다.
  const region=e.scratch.getContext('2d');region.globalCompositeOperation='source-over';region.clearRect(0,0,e.width,e.height);
  region.putImageData(e.original,0,0);region.drawImage(e.mask,0,0);
  ctx.drawImage(e.rgb,0,0);ctx.globalCompositeOperation='destination-in';ctx.drawImage(e.scratch,0,0);ctx.globalCompositeOperation='source-over';
  const layer=(color,inside,outside=[])=>{
   tint.globalCompositeOperation='source-over';tint.clearRect(0,0,e.width,e.height);
   tint.fillStyle=color;tint.fillRect(0,0,e.width,e.height);
   tint.globalCompositeOperation='destination-in';for(const c of inside)tint.drawImage(c,0,0);
   tint.globalCompositeOperation='destination-out';for(const c of outside)tint.drawImage(c,0,0);
   tint.globalCompositeOperation='source-over';ctx.globalAlpha=.48;ctx.drawImage(e.tint,0,0);ctx.globalAlpha=1;
  };
  if(e.sides){
   // 양손: 왼손 라벨 = 파랑, 나머지 손 = 손 색(오른손) (서버 이미지와 같은 색)
   layer(HC_SIDE_COLORS.left,[e.mask,e.sides.left],[e.sides.right]);
   const notLeft=e.scratch.getContext('2d');notLeft.globalCompositeOperation='source-over';notLeft.clearRect(0,0,e.width,e.height);
   notLeft.drawImage(e.sides.left,0,0);notLeft.globalCompositeOperation='destination-out';notLeft.drawImage(e.sides.right,0,0);notLeft.globalCompositeOperation='source-over';
   layer(hcMaskColors.hand,[e.mask],[e.scratch]);
  }else layer(e.obj===0?hcMaskColors.object:hcMaskColors.hand,[e.mask]);
 }
 if(e.wand?.mask){
  // 마법봉 결과(적용 전)는 노란색으로 겹쳐 보여 줍니다.
  tint.globalCompositeOperation='source-over';tint.clearRect(0,0,e.width,e.height);
  tint.fillStyle='rgb(255,210,0)';tint.fillRect(0,0,e.width,e.height);
  tint.globalCompositeOperation='destination-in';tint.drawImage(e.wand.mask,0,0);
  ctx.globalAlpha=e.wand.busy?.3:.55;ctx.drawImage(e.tint,0,0);ctx.globalAlpha=1;
 }
 if(e.wand){
  const r=Math.max(3,e.width/110);
  for(const [x,y,label] of e.wand.points){
   ctx.beginPath();ctx.arc(x*e.width,y*e.height,r,0,Math.PI*2);ctx.fillStyle=label?'#22c55e':'#ef4444';ctx.fill();
   ctx.lineWidth=Math.max(1,r/3);ctx.strokeStyle='white';ctx.stroke();
   ctx.beginPath();ctx.moveTo(x*e.width-r*.55,y*e.height);ctx.lineTo(x*e.width+r*.55,y*e.height);
   if(label){ctx.moveTo(x*e.width,y*e.height-r*.55);ctx.lineTo(x*e.width,y*e.height+r*.55)}ctx.stroke();
  }
 }
}
function hcEditSchedule(cam){const e=hcEdit.cams[cam];if(e&&!e.raf)e.raf=requestAnimationFrame(()=>{e.raf=0;hcEditRender(cam)})}

// ---- 편집용 마스크 불러오기 (타일에 마우스를 올리면 미리 불러옵니다) ----
function hcEditImage(src){return new Promise((resolve,reject)=>{const im=new Image();im.onload=()=>resolve(im);im.onerror=()=>reject(Error('원본 이미지를 불러오지 못했습니다.'));im.src=src})}
function hcEditLoad(cam){
 const key=hcEditKey(),cur=hcEdit.cams[cam];
 if(cur&&cur.key===key&&!cur.failed)return cur.promise;
 const obj=Number($('hcEditObj').value),frame=hcFrame,path=hcPath;
 const entry={key,cam,obj,frame,ready:false,dirty:false,failed:false,raf:0,wand:null};
 entry.promise=(async()=>{
  const data=await hcRequest(path+'/edit?'+new URLSearchParams({cam,obj,frame}));
  const [rgb,maskImage]=await Promise.all([hcEditImage(path+'/image?'+new URLSearchParams({cam,frame,mode:'rgb'})),hcEditImage('data:image/png;base64,'+data.mask_png)]);
  if(hcEdit.cams[cam]!==entry)return null;
  const make=()=>{const c=document.createElement('canvas');c.width=data.width;c.height=data.height;return c};
  Object.assign(entry,{data,rgb,width:data.width,height:data.height,mask:make(),scratch:make(),tint:make()});
  const ctx=entry.mask.getContext('2d',{willReadFrequently:true});ctx.drawImage(maskImage,0,0);
  const px=ctx.getImageData(0,0,data.width,data.height);
  for(let i=0;i<px.data.length;i+=4){const inside=px.data[i]>0;px.data[i]=px.data[i+1]=px.data[i+2]=255;px.data[i+3]=inside?255:0}
  ctx.putImageData(px,0,0);entry.original=ctx.getImageData(0,0,data.width,data.height);
  if(data.sides){
   const imgs=await Promise.all(['right','left'].map(s=>hcEditImage('data:image/png;base64,'+data.sides[s])));
   if(hcEdit.cams[cam]!==entry)return null;
   entry.sides={right:hcAlphaCanvas(imgs[0],data.width,data.height),left:hcAlphaCanvas(imgs[1],data.width,data.height)};
  }
  entry.ready=true;
  // 물체 이름 기본값: 이 에피소드 SAM3 실행에 쓴 프롬프트
  if(hcEdit.names[0]===null&&data.sam_prompt){hcEdit.names[0]=data.sam_prompt;hcWandSyncName()}
  hcEditControls();
  return entry;
 })().catch(err=>{if(hcEdit.cams[cam]===entry){entry.failed=true;hcEditMessage('카메라 '+(cam+1)+': '+err.message,true)}return null});
 hcEdit.cams[cam]=entry;return entry.promise;
}
function hcEditReset(){
 clearTimeout(hcEdit.tap?.timer);hcEdit.tap=null;hcEdit.stroke=null;hcEdit.wandCam=null;clearTimeout(hcEdit.warmTimer);
 hcEdit.cams.forEach(e=>{if(e?.raf)cancelAnimationFrame(e.raf)});
 hcEdit.cams=[null,null,null,null];hcEdit.history=[];hcEdit.future=[];
 for(let cam=0;cam<4;cam++)hcEditRender(cam);
 $('hcEditState').classList.remove('error');hcWandMessage('');hcEditControls();
}
// 프레임을 옮긴 뒤에도 마우스가 카메라 화면 위에 그대로 있으면(pointerenter가 다시 오지 않음) 편집용 마스크를 미리 불러 둡니다.
// 재생 중이거나 프레임을 빠르게 넘기는 동안에는 불러오지 않습니다.
function hcEditWarm(){
 hcEmptyNavControls();
 if(hcShadowPv.open)hcShadowPvLoad();  // 그림자 미리보기가 열려 있으면 새 프레임으로 다시 계산
 clearTimeout(hcEdit.warmTimer);
 hcEdit.warmTimer=setTimeout(()=>{if(hcEdit.hover!==null&&!hcTimer&&!hcBatch.running&&!hcEditBlocked())hcEditLoad(hcEdit.hover)},150);
}
function hcEditSnap(cam,e){return {cam,entry:e,pixels:e.mask.getContext('2d').getImageData(0,0,e.width,e.height),dirty:e.dirty,
 sides:e.sides?Object.fromEntries(Object.entries(e.sides).map(([s,c])=>[s,c.getContext('2d').getImageData(0,0,e.width,e.height)])):null}}
// 되돌리기 한 단계 = 카메라 여러 개의 스냅숏. 마법봉을 여러 카메라에 한꺼번에 적용해도 한 번에 되돌립니다.
function hcEditPushHistory(snaps){
 hcEdit.history.push(snaps);
 if(hcEdit.history.length>30)hcEdit.history.shift();hcEdit.future=[];
}

// ---- 브러시 ----
function hcEditPoint(cam,ev){const r=$('hcEdit'+cam).getBoundingClientRect(),e=hcEdit.cams[cam],w=e?.width||$('hcImage'+cam).naturalWidth||r.width,h=e?.height||$('hcImage'+cam).naturalHeight||r.height;return {x:Math.max(0,Math.min(w-1,(ev.clientX-r.left)*w/r.width)),y:Math.max(0,Math.min(h-1,(ev.clientY-r.top)*h/r.height))}}
function hcEditDraw(e,from,to){
 const radius=Number($('hcRadius').value),erase=hcTool()!=='add';
 const shape=ctx=>{
  ctx.fillStyle=ctx.strokeStyle='white';
  if(from){ctx.lineWidth=2*radius;ctx.lineCap='round';ctx.lineJoin='round';ctx.beginPath();ctx.moveTo(from.x,from.y);ctx.lineTo(to.x,to.y);ctx.stroke()}
  else{ctx.beginPath();ctx.arc(to.x,to.y,radius,0,Math.PI*2);ctx.fill()}
 };
 if(erase&&e.sides){hcSideErase(e,shape);return}  // 양손: 고른 손만 지웁니다
 const ctx=e.mask.getContext('2d');
 ctx.globalCompositeOperation=erase?'destination-out':'source-over';shape(ctx);ctx.globalCompositeOperation='source-over';
 hcSidesPaint(e,shape,erase);
}
async function hcEditFlush(stroke){
 const e=await hcEditLoad(stroke.cam);
 if(!e||stroke.cancelled||hcEdit.cams[stroke.cam]!==e)return;
 const first=!stroke.started;
 if(first){stroke.started=true;hcEditPushHistory([hcEditSnap(stroke.cam,e)])}
 while(stroke.drawn<stroke.pts.length){hcEditDraw(e,stroke.drawn?stroke.pts[stroke.drawn-1]:null,stroke.pts[stroke.drawn]);stroke.drawn++}
 e.dirty=true;hcEditSchedule(stroke.cam);if(first)hcEditControls();  // 버튼 상태는 획이 시작될 때 한 번만 바뀝니다
}
function hcEditRing(cam,ev){
 const ring=$('hcRing'+cam),canvas=$('hcEdit'+cam);if(!ring||!canvas)return;
 if(!ev||hcTool()==='wand'||hcEditBlocked()){ring.hidden=true;return}
 const r=canvas.getBoundingClientRect(),w=hcEdit.cams[cam]?.width||$('hcImage'+cam).naturalWidth||r.width;
 const size=2*Number($('hcRadius').value)*r.width/w;
 Object.assign(ring.style,{width:size+'px',height:size+'px',left:(ev.clientX-r.left)+'px',top:(ev.clientY-r.top)+'px'});
 ring.classList.toggle('erase',hcTool()==='erase');ring.hidden=false;
}
function hcCancelTap(){if(hcEdit.tap){const s=hcEdit.tap.stroke;clearTimeout(hcEdit.tap.timer);s.cancelled=true;hcEdit.tap=null;if(s.wand)hcWandUnclick(s)}}
function hcEditBind(cam){
 const canvas=$('hcEdit'+cam);
 canvas.style.cursor=hcTool()==='wand'?'copy':'crosshair';
 canvas.onpointerenter=ev=>{hcEdit.hover=cam;if(!hcEditBlocked())hcEditLoad(cam);hcEditRing(cam,ev)};
 canvas.onpointerleave=()=>{if(hcEdit.hover===cam)hcEdit.hover=null;hcEditRing(cam,null)};
 canvas.oncontextmenu=ev=>{if(hcTool()==='wand')ev.preventDefault()};
 canvas.onpointerdown=ev=>{
  const wand=hcTool()==='wand';
  if(ev.button!==0&&!(wand&&ev.button===2))return;
  const blocked=hcEditBlocked();if(blocked){hcEditMessage(blocked,true);return}
  ev.preventDefault();hcStop();$('hcEditState').classList.remove('error');
  // preventDefault로 브라우저가 포커스를 옮기지 않으므로, '대상'(물체) 선택칸이나 물체 이름 칸에 포커스가 남아
  // Enter(적용·저장)·Esc·Backspace 단축키가 입력칸 몫으로 무시되던 문제를 막습니다. 화면을 누르면 입력칸 포커스를 풉니다.
  const focused=document.activeElement;if(focused&&focused!==document.body&&focused.closest('#hcWorkspace'))focused.blur();
  const p=hcEditPoint(cam,ev);
  // 마법봉 오른쪽 클릭은 더블클릭과 겹치지 않으므로 바로 '제외' 점으로 씁니다.
  if(wand&&ev.button===2){hcWandClick(cam,p,0);return}
  // 같은 자리를 빠르게 두 번 누르면 더블클릭(크게 보기)으로 보고 점을 찍지 않습니다.
  const second=Boolean(hcEdit.tap&&hcEdit.tap.cam===cam&&Math.hypot(hcEdit.tap.client.x-ev.clientX,hcEdit.tap.client.y-ev.clientY)<12);
  if(second)hcCancelTap();
  hcEdit.stroke={cam,pts:[p],drawn:0,started:false,moved:false,cancelled:false,pointer:ev.pointerId,client:{x:ev.clientX,y:ev.clientY},
   wand,label:ev.shiftKey||ev.altKey?0:1,second};
  canvas.setPointerCapture(ev.pointerId);hcEditLoad(cam);
 };
 canvas.onpointermove=ev=>{
  hcEditRing(cam,ev);const s=hcEdit.stroke;
  if(!s||s.cam!==cam||s.pointer!==ev.pointerId||s.wand)return;
  ev.preventDefault();s.pts.push(hcEditPoint(cam,ev));
  if(!s.moved&&Math.hypot(ev.clientX-s.client.x,ev.clientY-s.client.y)>4)s.moved=true;
  if(s.moved)hcEditFlush(s);
 };
 canvas.onpointerup=ev=>{
  const s=hcEdit.stroke;if(!s||s.cam!==cam||s.pointer!==ev.pointerId)return;hcEdit.stroke=null;
  if(s.moved){hcEditFlush(s);return}
  s.pts=[s.pts[0]];
  if(s.wand){
   // 마법봉 클릭은 더블클릭 판정을 기다리지 않고 바로 분할을 시작합니다. 같은 자리를 곧바로 다시 누르면(더블클릭 = 크게 보기)
   // hcCancelTap이 방금 찍은 점을 되돌리고, 그 두 번째 누름은 점으로 쓰지 않습니다.
   if(s.second)return;
   hcWandClick(cam,s.pts[0],s.label,s);
   hcEdit.tap={cam,stroke:s,client:s.client,timer:setTimeout(()=>{if(hcEdit.tap?.stroke===s)hcEdit.tap=null},HC_TAP_DELAY)};
   return;
  }
  hcEdit.tap={cam,stroke:s,client:s.client,timer:setTimeout(()=>{if(hcEdit.tap?.stroke===s)hcEdit.tap=null;hcEditFlush(s)},HC_TAP_DELAY)};
 };
 canvas.onpointercancel=()=>{if(hcEdit.stroke?.cam===cam){hcEdit.stroke.cancelled=!hcEdit.stroke.started;hcEdit.stroke=null}};
 canvas.ondblclick=ev=>{ev.preventDefault();hcCancelTap();hcToggleSolo(cam)};
}

// ---- 마법봉 (SAM3.1) ----
function hcWandSyncName(){const v=hcEdit.names[Number($('hcEditObj').value)];$('hcWandText').value=v||''}
function hcWandRequestBody(e){
 const useName=$('hcWandPrompt').value==='name';
 return {cam:e.cam,frame:e.frame,points:e.wand.points,text:useName?$('hcWandText').value.trim():'',threshold:Number($('hcWandThr').value)};
}
async function hcWandClick(cam,p,label,stroke=null){
 const blocked=hcEditBlocked();if(blocked){hcEditMessage(blocked,true);return}
 const e=await hcEditLoad(cam);if(!e||hcEdit.cams[cam]!==e||stroke?.cancelled)return;
 // 마법봉 점·결과는 카메라마다 따로 유지합니다. 다른 카메라를 눌러도 이전 카메라의 작업은 그대로 남고,
 // 적용(Enter)·점 지우기(Esc)는 마지막으로 누른 카메라에 동작합니다.
 hcEdit.wandCam=cam;
 if(!e.wand)e.wand={points:[],mask:null,seq:0,busy:false};
 if(label===0&&!e.wand.points.some(x=>x[2]===1)){hcWandMessage('먼저 포함할 곳을 왼쪽 클릭하세요. 제외는 Shift+클릭 또는 오른쪽 클릭입니다.',true);return}
 if(e.wand.points.length>=20){hcWandMessage('점은 20개까지 찍을 수 있습니다. 점 지우기 후 다시 시작하세요.',true);return}
 const point=[p.x/e.width,p.y/e.height,label];
 if(stroke){stroke.point=point;stroke.entry=e}
 e.wand.points.push(point);hcEditRender(cam);hcEditControls();hcWandRun(cam);
 if(label===1)hcBatchAutoRun(e);
}
// 점 하나를 빼고 남은 점으로 다시 분할합니다. 포함 점이 남지 않으면 그 카메라의 마법봉 작업을 지웁니다.
function hcWandDropPoint(e,point){
 const w=e.wand,i=w?w.points.indexOf(point):-1;if(i<0||hcEdit.cams[e.cam]!==e)return false;
 w.points.splice(i,1);
 if(!w.points.some(x=>x[2]===1)){e.wand=null;if(hcEdit.wandCam===e.cam)hcEdit.wandCam=hcWandNextCam();hcWandMessage('')}
 else hcWandRun(e.cam);
 hcEditRender(e.cam);hcEditControls();return true;
}
// 더블클릭의 첫 번째 누름으로 찍힌 점을 되돌립니다.
function hcWandUnclick(stroke){if(stroke.point&&stroke.entry)hcWandDropPoint(stroke.entry,stroke.point)}
// 마지막으로 누른 카메라에서 마지막에 찍은 점 하나만 취소합니다(Backspace · Ctrl+Z).
function hcWandUndoPoint(){
 const e=hcWandEntry();if(!e||!e.wand.points.length||hcEdit.saving||hcBusy)return false;
 return hcWandDropPoint(e,e.wand.points[e.wand.points.length-1]);
}
// 카메라마다 요청은 한 번에 하나만 보냅니다. 분할 중에 점·이름·기준이 바뀌면 끝난 뒤 최신 상태로 한 번만 다시 보냅니다
// (빠르게 여러 번 클릭해도 서버에 요청이 쌓여 밀리지 않습니다). w.done = 진행 중인 분할이 모두 끝나면 완료되는 Promise.
function hcWandRun(cam){
 const e=hcEdit.cams[cam],w=e?.wand;if(!w?.points.length)return Promise.resolve();
 if(w.busy){w.again=true;return w.done}
 const live=()=>hcEdit.cams[cam]===e&&e.wand===w;
 w.busy=true;hcEditRender(cam);hcEditControls();
 w.done=(async()=>{
  do{
   w.again=false;const sent=w.points.length;
   hcWandMessage(hcEdit.wandLoaded?'SAM3로 분할하는 중…':'SAM3 모델을 GPU에 불러오는 중… 처음 한 번은 5~10초 걸립니다. (GPU 메모리가 모자라면 실행 중인 작업을 멈추고 마법봉이 먼저 올라갑니다)');
   try{
    const r=await hcRequest(hcPath+'/wand',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':hcToken},body:JSON.stringify(hcWandRequestBody(e))});
    hcEdit.wandLoaded=true;
    if(!live())return;if(w.again)continue;
    const {canvas:c,ctx,px}=await hcPngPixels(r.mask_png,e.width,e.height);
    if(!live())return;if(w.again)continue;
    for(let i=0;i<px.data.length;i+=4){const inside=px.data[i]>127;px.data[i]=px.data[i+1]=px.data[i+2]=255;px.data[i+3]=inside?255:0}
    ctx.putImageData(px,0,0);w.mask=c;
    const how={text:'이름으로 찾음','text+points':'이름 + 클릭으로 다듬음',points:'클릭으로 분할'}[r.method]||r.method;
    hcWandMessage('카메라 '+(cam+1)+' · '+how+' · '+r.area.toLocaleString()+'px · '+r.message+' 노란 영역을 확인하고 Enter(적용)를 누르세요.'+(r.preempted?' ⚠ '+r.preempted:''));
   }catch(err){
    if(!live())return;if(w.again)continue;
    // 실패한 요청의 마지막 점은 되돌립니다(이전 결과가 있으면 그대로 둡니다).
    if(w.points.length===sent)w.points.pop();
    if(!w.points.length&&!w.mask){e.wand=null;if(hcEdit.wandCam===cam)hcEdit.wandCam=hcWandNextCam()}
    hcWandMessage(err.message,true);
   }
  }while(live()&&w.again);
 })().finally(()=>{w.busy=false;w.again=false;if(hcEdit.cams[cam]===e){hcEditRender(cam);hcEditControls()}});
 return w.done;
}
function hcWandBusyCams(){return [0,1,2,3].filter(c=>hcEdit.cams[c]?.wand?.busy)}
// 지금까지 마법봉 결과(노란 영역)가 나온 모든 카메라에 한 번에 적용하고 곧바로 저장합니다.
// 저장하면 프레임을 새로 불러와 남은 마법봉 점도 지워지므로, 분할 중인 카메라가 있으면 끝날 때까지 기다립니다.
async function hcWandApply(){
 if(hcEdit.saving||hcBusy||hcEdit.applyWait)return;
 const busyCams=hcWandBusyCams();
 if(busyCams.length){
  // 분할이 끝나기 전에 Enter를 눌러도 됩니다. 끝나는 대로 적용·저장합니다(저장하면 프레임을 새로 불러와 남은 점이 지워지므로 모두 기다립니다).
  hcEdit.applyWait=true;const key=hcEditKey();hcWandMessage('분할이 끝나는 대로 적용·저장합니다…');
  try{while(hcWandBusyCams().length)await Promise.all(hcWandBusyCams().map(c=>hcEdit.cams[c].wand.done))}catch(_){}finally{hcEdit.applyWait=false}
  if(hcEdit.saving||hcBusy||key!==hcEditKey()||$('hcWandState').classList.contains('error'))return;
 }
 const cams=hcWandReadyCams();if(!cams.length)return;
 const mode=$('hcWandMode').value;
 hcEditPushHistory(cams.map(cam=>hcEditSnap(cam,hcEdit.cams[cam])));
 for(const cam of cams){
  const e=hcEdit.cams[cam],ctx=e.mask.getContext('2d'),wm=e.wand.mask;
  if(mode==='replace'){
   // 양손: '교체'는 고른 손만 바꿉니다(그 손 라벨 자리를 손 마스크에서 지우고 새 결과로). 다른 손은 그대로 둡니다.
   if(e.sides){const old=e.sides[hcSide()];ctx.globalCompositeOperation='destination-out';ctx.drawImage(old,0,0);old.getContext('2d').clearRect(0,0,e.width,e.height)}
   else ctx.clearRect(0,0,e.width,e.height);
  }
  if(mode==='subtract'&&e.sides)hcSideErase(e,c=>c.drawImage(wm,0,0));  // 양손: 고른 손에서만 뺍니다
  else{
   ctx.globalCompositeOperation=mode==='subtract'?'destination-out':'source-over';ctx.drawImage(wm,0,0);ctx.globalCompositeOperation='source-over';
   hcSidesPaint(e,c=>c.drawImage(wm,0,0),mode==='subtract');
  }
  e.wand=null;e.dirty=true;hcEditRender(cam);
 }
 hcEdit.wandCam=hcWandNextCam();
 const names=cams.map(c=>'카메라 '+(c+1)).join(', '),how=$('hcWandMode').selectedOptions[0].textContent;
 hcWandMessage(names+'에 적용했습니다('+how+'). 저장하는 중…');hcEditControls();
 // 수정 저장과 같은 경로로 저장합니다(이 프레임의 저장 전 브러시 수정도 함께 저장됩니다). 저장 후 화면이 바로 새 마스크로 바뀝니다.
 const ok=await hcSaveEdits();
 if(ok&&!hcEditDirty())hcWandMessage(names+' 마법봉 수정을 저장했습니다('+how+').');
 else hcWandMessage(names+'에 적용했지만 저장하지 못했습니다. 위 메시지를 확인하고 수정 저장을 다시 누르세요.',true);
}
function hcWandClear(){
 const e=hcWandEntry();if(!e)return false;
 const cam=hcEdit.wandCam;e.wand=null;hcEdit.wandCam=hcWandNextCam();hcEditRender(cam);hcWandMessage('');hcEditControls();return true;
}
// 마음에 들지 않을 때: 모든 카메라의 마법봉 점(포인트 프롬프트)과 노란 결과를 지우고 처음부터 다시 찍습니다.
// 이미 적용한 마스크 수정은 그대로 두며, 그것은 ↶ 취소로 되돌립니다.
function hcWandClearAll(){
 const cams=hcWandPendingCams();if(!cams.length)return false;
 for(const cam of cams){hcEdit.cams[cam].wand=null;hcEditRender(cam)}
 hcEdit.wandCam=null;hcWandMessage(cams.map(c=>'카메라 '+(c+1)).join(', ')+'의 마법봉 점을 모두 지웠습니다. 다시 클릭해 시작하세요.');hcEditControls();return true;
}
function hcWandRerun(){for(let cam=0;cam<4;cam++){const e=hcEdit.cams[cam];if(e?.ready&&e.wand?.points.length)hcWandRun(cam)}}

// ---- 크게 보기 (더블클릭) ----
function hcToggleSolo(cam){
 hcEdit.solo=hcEdit.solo===cam?null:cam;
 const grid=$('hcImages');grid.classList.toggle('hcSolo',hcEdit.solo!==null);
 grid.querySelectorAll('figure').forEach(f=>f.classList.toggle('hcFocused',Number(f.dataset.cam)===hcEdit.solo));
 for(let c=0;c<4;c++)hcEditRing(c,null);
 if(hcEdit.solo!==null)grid.querySelector('figure[data-cam="'+cam+'"]').scrollIntoView({block:'nearest',behavior:'smooth'});
}

// ---- 되돌리기 ----
function hcEditSwap(from,to){
 const step=from.pop();if(!step)return;
 const live=step.filter(s=>hcEdit.cams[s.cam]===s.entry);
 if(!live.length){hcEditControls();return}
 to.push(live.map(s=>hcEditSnap(s.cam,s.entry)));
 for(const s of live){s.entry.mask.getContext('2d').putImageData(s.pixels,0,0);if(s.sides&&s.entry.sides)for(const k in s.sides)s.entry.sides[k].getContext('2d').putImageData(s.sides[k],0,0);s.entry.dirty=s.dirty;hcEditSchedule(s.cam)}
 hcEditControls();
}
function hcEditUndo(){if(!hcEdit.saving&&!hcEdit.stroke)hcEditSwap(hcEdit.history,hcEdit.future)}
function hcEditRedo(){if(!hcEdit.saving&&!hcEdit.stroke)hcEditSwap(hcEdit.future,hcEdit.history)}
async function hcEditDiscard(){
 if(!hcEditDirty()||hcEdit.saving)return;
 if(!await uiConfirm('저장하지 않은 마스크 수정을 모두 버릴까요?'))return;
 hcEditReset();
}

// ---- 저장 ----
function hcEditPng(e,source=e.mask){
 const out=document.createElement('canvas');out.width=e.width;out.height=e.height;const ctx=out.getContext('2d');
 ctx.fillStyle='black';ctx.fillRect(0,0,e.width,e.height);ctx.drawImage(source,0,0);
 const px=ctx.getImageData(0,0,e.width,e.height);
 for(let i=0;i<px.data.length;i+=4){const v=px.data[i]>=128?255:0;px.data[i]=px.data[i+1]=px.data[i+2]=v;px.data[i+3]=255}
 ctx.putImageData(px,0,0);return out.toDataURL('image/png').split(',')[1];
}
// 저장할 내용을 지금 캔버스에서 떼어 냅니다(이후 화면을 비워도 저장 내용은 그대로).
function hcEditItems(cams){return cams.map(cam=>{const e=hcEdit.cams[cam];return {cam,obj:e.obj,frame:e.frame,file_sha256:e.data.file_sha256,png:hcEditPng(e),
 ...(e.sides?{sides:Object.fromEntries(Object.entries(e.sides).map(([s,c])=>[s,hcEditPng(e,c)])),sides_sha256:e.data.sides_sha256}:{})}})}
function hcSideFields(it){return it.sides?{sides:it.sides,sides_sha256:it.sides_sha256}:{}}
// 저장 요청이 실패해도(일부만 저장됐거나 다른 곳에서 변경된 경우 포함) 미리 받아 둔 사진을 버리도록 hcImageRev를 올립니다.
function hcPostTo(path,data){return hcRequest(path+'/edit',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':hcToken},body:JSON.stringify(data)}).finally(()=>{hcImageRev++})}
// items를 저장합니다. 저장된 항목은 done에 넣습니다(옛 워커의 카메라별 저장이 중간에 실패해도 어디까지 저장됐는지 알 수 있게).
async function hcSaveItems(path,items,done=[]){
 // 수정한 카메라를 요청 한 번으로 저장합니다. 응답에 새 검수 기준값(basis)·승인 상태가 함께 옵니다.
 if(!hcEdit.legacySave){
  let many=null;
  try{many=await hcPostTo(path,{op:'save_many',masks:items.map(it=>({cam:it.cam,obj:it.obj,frame:it.frame,file_sha256:it.file_sha256,mask_png:it.png,...hcSideFields(it)}))})}
  catch(err){if(!/Invalid mask coordinates/.test(err.message))throw err;hcEdit.legacySave=true}  // 옛 워커: 아래 카메라별 저장으로
  if(many){done.push(...items);if(hcMeta&&hcPath===path){hcMeta.basis=many.basis;hcMeta.approval=many.approval}return}
 }
 try{
  for(const it of items){
   // 저장할 때마다 검수 기준값(basis)이 바뀌므로 카메라마다 최신 값을 다시 받아 저장합니다.
   const fresh=await hcRequest(path+'/edit?'+new URLSearchParams({cam:it.cam,obj:it.obj,frame:it.frame}));
   if(fresh.file_sha256!==it.file_sha256)throw Error('카메라 '+(it.cam+1)+' 마스크가 다른 곳에서 변경됐습니다. 수정을 버리고 다시 불러오세요.');
   await hcPostTo(path,{cam:it.cam,obj:it.obj,frame:it.frame,basis:fresh.basis,file_sha256:it.file_sha256,mask_png:it.png,...hcSideFields(it)});done.push(it);
  }
 }finally{try{const meta=await hcRequest(path);if(meta&&hcMeta&&hcPath===path&&meta.episode===hcMeta.episode)hcMeta=meta}catch(_){}}
}
// 저장 뒤: 서버 이미지 캐시를 새로 받게 하고, 빈 마스크 목록·작업 현황을 갱신합니다.
async function hcSaveAfter(path,items){
 if(hcPath!==path)return;hcImageRev++;
 for(const it of items)try{hcEmptySaved(it.cam,it.obj,it.frame,await hcPngArea(it.png))}catch(_){}
 if(typeof loadJobs==='function')loadJobs();
}
// 프레임 이동 때: 수정 내용을 떼어 내 대기열에 넣고 바로 돌아옵니다. 저장은 순서대로 뒤에서 진행합니다.
// 저장 중인 프레임으로 다시 오면 hcShowFrame이 그 저장이 끝난 뒤 이미지를 받습니다. 실패하면 오류를 보여 줍니다.
function hcSaveInBackground(){
 const cams=hcEditDirtyCams();if(!cams.length)return;
 const path=hcPath,frame=hcFrame,items=hcEditItems(cams),key=hcSaveKey(path,frame);
 // 떼어 낸 수정은 이 대기열이 저장합니다. dirty를 지우지 않으면 hcShowFrame이 같은 수정을 한 번 더 저장하려다
 // (파일이 이미 바뀌어) 실패하고 편집이 잠긴 채 원래 프레임에 머뭅니다.
 for(const cam of cams)hcEdit.cams[cam].dirty=false;
 hcSaveQueue.pending.set(key,(hcSaveQueue.pending.get(key)||0)+1);
 hcSaveQueue.tail=hcSaveQueue.tail.then(async()=>{
  try{await hcSaveItems(path,items);await hcSaveAfter(path,items)}
  catch(err){if(hcPath===path){const msg='프레임 '+(frame+1)+' 수정 저장 실패: '+err.message+' 그 프레임으로 돌아가 다시 수정해 주세요.';hcEditMessage(msg,true);hcStatus(msg,true)}}
  finally{const n=(hcSaveQueue.pending.get(key)||1)-1;if(n>0)hcSaveQueue.pending.set(key,n);else hcSaveQueue.pending.delete(key);hcEditControls();hcEnable()}
 });
}
// 지금 화면의 수정을 저장하고 끝날 때까지 기다립니다(Enter·대상 변경·일괄 작업 전 등).
// 저장은 백그라운드 저장 대기열(hcSaveQueue)에 넣어 순서를 지킵니다. 저장하는 동안 다른 프레임으로 옮기면(hcShowFrame)
// 화면은 바로 이동하고, 이 저장은 뒤에서 끝까지 진행합니다(그 뒤에는 이 프레임 화면을 건드리지 않고 실패만 알립니다).
async function hcSaveEdits(){
 const cams=hcEditDirtyCams();if(!cams.length||hcEdit.saving||hcBusy)return true;
 if(hcApproved()&&!await uiConfirm('수정한 마스크를 저장하면 기존 승인이 해제되고 다시 검수해야 합니다. 저장할까요?'))return false;
 if(hcEdit.saving||hcBusy||!hcEditDirtyCams().length)return true;
 const token={};hcStop();hcEdit.saving=token;hcEditControls();hcEditMessage('');  // 자동 저장은 조용히 진행합니다(실패할 때만 오류 표시)
 const frame=hcFrame,path=hcPath,epoch=hcEpoch,items=hcEditItems(hcEditDirtyCams()),key=hcSaveKey(path,frame),done=[];let error=null;
 hcSaveQueue.pending.set(key,(hcSaveQueue.pending.get(key)||0)+1);
 const job=hcSaveQueue.tail.then(async()=>{  // 뒤에서 진행 중인 저장이 먼저 끝나야 기준값(basis) 순서가 맞습니다
  try{await hcSaveItems(path,items,done)}catch(err){error=err}
  try{if(done.length)await hcSaveAfter(path,done)}catch(_){}
  finally{const n=(hcSaveQueue.pending.get(key)||1)-1;if(n>0)hcSaveQueue.pending.set(key,n);else hcSaveQueue.pending.delete(key)}
 });
 hcSaveQueue.tail=job;
 await job;
 const stayed=hcPath===path&&hcEpoch===epoch&&hcEdit.saving===token;  // 저장하는 동안 이 프레임에 머물렀는지
 if(hcEdit.saving===token)hcEdit.saving=false;
 if(!stayed){
  if(error&&hcPath===path){const msg='프레임 '+(frame+1)+' 수정 저장 실패: '+error.message+' 그 프레임으로 돌아가 다시 수정해 주세요.';hcEditMessage(msg,true);hcStatus(msg,true)}
  hcEditControls();hcEnable();return !error;
 }
 for(const it of done){const e=hcEdit.cams[it.cam];if(e)e.dirty=false}
 if(error)hcEditMessage(error.message,true);
 // 저장된 마스크로 서버 이미지를 새로 받습니다. 새 이미지가 뜰 때까지는 수정한 화면을 그대로 보여 줘 깜빡임이 없습니다.
 // 프레임 이동 중(hcFrameAsking)이면 다시 불러오지 않습니다. 이동이 새 이미지를 받고, 여기서 부르면
 // 이 프레임이 대기 이동(hcFramePending)으로 들어가 가려던 프레임을 덮어써 제자리로 돌아갑니다.
 if(!error&&!hcFrameAsking){const next=hcFramePending;hcFramePending=null;if(next!==null&&next!==frame)await hcShowFrame(next,true);else await hcShowFrame(frame,true,true)}
 else if(error){if(!hcFrameAsking)hcFramePending=null;hcEditControls()}
 hcEnable();return !error;
}
// 프레임 이동·재생·대상 변경 등을 하기 전에 호출합니다. 수정한 내용이 있으면 묻지 않고 그대로 저장한 뒤 진행합니다.
// 저장에 실패하면(원본 변경 등) 오류를 보여 주고 머무릅니다(false). action은 예전 호출과의 호환용입니다.
async function hcEditResolve(action='이동'){
 if(!hcEditDirty())return true;
 return hcSaveEdits();
}
// 검수 화면을 나가기 전에 호출합니다. 수정한 내용이 있으면 묻지 않고 저장을 시작하고 false를 돌려줍니다.
// 저장이 끝나면 retry(나가려던 동작)를 다시 실행합니다. 수정을 버리지 않습니다.
function hcEditLeaveOk(retry){
 // 일괄 작업 중이면 먼저 묻고(페이지 안 확인창이라 비동기), '나가기'를 고르면 나가려던 동작(retry)을 다시 실행합니다.
 if(hcBatch.running&&!hcBatch.leaveOk){
  uiConfirm(hcBatch.track?'추적 일괄 교체가 진행 중입니다. 나가도 교체는 끝까지 진행됩니다. 나갈까요?':'마법봉 일괄 적용 중입니다. 중지하고 나갈까요? (이미 저장한 프레임은 유지됩니다)',{title:'검수 화면 나가기',ok:'나가기'})
   .then(ok=>{if(!ok||!hcBatch.running)return;hcBatch.leaveOk=true;hcBatch.stop=true;if(typeof retry==='function')retry()});
  return false;
 }
 if(hcBatch.running)hcBatch.stop=true;
 if(!hcEditDirty()){
  // 뒤에서 저장 중이면 끝난 뒤 나갑니다(그 전에 나가면 이미지·목록 갱신이 다른 화면에 섞일 수 있음).
  if(!hcSaveBusy())return true;
  hcEditMessage('이전 프레임 수정 저장 중… 끝나면 이동합니다.');hcSaveQueue.tail.then(()=>{if(typeof retry==='function')retry()});return false;
 }
 if(!hcEdit.saving)hcSaveEdits().then(ok=>{if(ok&&typeof retry==='function')retry()});
 return false;
}

// ---- 도구 ----
function hcSetTool(tool){
 $('hcBrushMode').value=tool;
 for(const [id,t] of [['hcBrush','add'],['hcEraser','erase'],['hcWand','wand']])$(id).setAttribute('aria-pressed',String(tool===t));
 $('hcWandTools').hidden=tool!=='wand';$('hcBrushTools').hidden=tool==='wand';
 $('hcEditHelp').textContent=tool==='wand'
  ?'마법봉 · 클릭 = 포함할 곳 · Shift+클릭/오른쪽 클릭 = 제외할 곳 · Backspace 마지막 점 취소 · Esc 이 카메라 점 지우기 · Enter 모든 카메라 결과 적용·저장(분할 중에 눌러도 됩니다) · 노란 테두리 = Enter·Esc·일괄 적용이 동작하는 카메라'
  :(tool==='erase'?'지우개':'브러시')+' · "원본 + 마스크" 표시에서 카메라 화면을 드래그 · [ ] 반경 · Enter 저장(프레임을 옮겨도 자동 저장) · Ctrl/Cmd+Z 취소';
 $('hcEditHelp').textContent+=' · B 브러시 · E 지우개 · W 마법봉 · Q 대상(손↔물체) 전환 · '+(hcMeta?.hand_sides?'R 오른손↔왼손 · ':'')+'←→ 프레임 이동 · 더블클릭 크게 보기';
 document.querySelectorAll('.hcEditCanvas').forEach(c=>c.style.cursor=tool==='wand'?'copy':'crosshair');
 if(typeof hcRadiusShow==='function')hcRadiusShow();
 if(tool==='wand'&&hcTool.last!=='wand')hcWandWarm();hcTool.last=tool;
 for(let c=0;c<4;c++)hcEditRing(c,null);
}
$('hcBrush').onclick=()=>hcSetTool('add');$('hcEraser').onclick=()=>hcSetTool('erase');$('hcWand').onclick=()=>hcSetTool('wand');
// 마법봉을 고르면 모델을 미리 올려 첫 클릭의 기다림을 줄입니다. GPU가 비어 있을 때만 올리며(작업을 멈추지 않음), 실패해도 클릭할 때 다시 올리므로 알리지 않습니다.
// park=true(마스크 검수 화면을 열 때): GPU는 쓰지 않고 RAM에만 준비합니다.
async function hcWandWarm(park=false){
 if(!hcPath||!hcToken||hcEditBlocked())return;
 try{const r=await hcRequest(hcPath+'/wand/warm'+(park?'?park=1':''),{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':hcToken},body:'{}'});if(r.loaded)hcEdit.wandLoaded=true}catch(_){}
}
// 브러시·지우개 반경은 도구마다 따로 정하고, 바꾼 값을 브라우저에 기억해 프레임·에피소드를 옮기거나 새로고침·다시 접속해도 그 반경으로 이어서 작업합니다.
// 슬라이더는 하나이며, 도구를 바꾸면 그 도구의 반경을 불러옵니다(예전에 하나로 저장된 반경은 두 도구의 처음 값으로 씁니다).
const hcRadii={add:Number($('hcRadius').value),erase:Number($('hcRadius').value)};
try{const el=$('hcRadius'),ok=v=>v>=Number(el.min)&&v<=Number(el.max),legacy=Math.round(Number(localStorage.getItem('kaistHcRadius')));
 for(const t of ['add','erase']){const v=Math.round(Number(localStorage.getItem('kaistHcRadius.'+t)));hcRadii[t]=ok(v)?v:ok(legacy)?legacy:hcRadii[t]}}catch(_){}
function hcRadiusShow(){const t=hcTool();if(t==='wand')return;$('hcRadius').value=hcRadii[t];$('hcRadiusLabel').textContent=hcRadii[t]+'px';$('hcRadiusName').textContent=(t==='erase'?'지우개':'브러시')+' 반경'}
$('hcRadius').oninput=()=>{const t=hcTool();if(t==='wand')return;hcRadii[t]=Number($('hcRadius').value);$('hcRadiusLabel').textContent=hcRadii[t]+'px';try{localStorage.setItem('kaistHcRadius.'+t,String(hcRadii[t]))}catch(_){}};
// [ ] 로 지금 도구(브러시·지우개)의 반경을 줄이고 키웁니다(작을 때는 1px, 클수록 크게).
function hcRadiusStep(dir){const el=$('hcRadius'),v=Number(el.value),step=v<10?1:v<30?2:5;el.value=Math.max(Number(el.min),Math.min(Number(el.max),v+dir*step));el.oninput()}
$('hcWandUndo').onclick=hcWandUndoPoint;
// 일괄 적용 영역은 마법봉 패널에 항상 보입니다. 구간을 바꾸면 버튼 문구도 바로 바뀝니다.
$('hcBatchFrom').oninput=$('hcBatchTo').oninput=hcEditControls;
$('hcEditUndo').onclick=hcEditUndo;$('hcEditRedo').onclick=hcEditRedo;
$('hcDiscardEdits').onclick=hcEditDiscard;$('hcSaveEdits').onclick=()=>hcSaveEdits();
$('hcOverlapRun').onclick=()=>hcOverlapRun(false);$('hcOverlapFrame').onclick=()=>hcOverlapRun(true);$('hcWristRun').onclick=()=>hcRefineRun('wrist',false);$('hcWristFrame').onclick=()=>hcRefineRun('wrist',true);$('hcGapRun').onclick=()=>hcRefineRun('gap',false);$('hcGapFrame').onclick=()=>hcRefineRun('gap',true);$('hcShadowRun').onclick=()=>hcRefineRun('shadow',false);$('hcShadowFrame').onclick=()=>hcRefineRun('shadow',true);$('hcShadowUndo').onclick=()=>hcRefineRun('shadowUndo',false);$('hcShadowUndoFrame').onclick=()=>hcRefineRun('shadowUndo',true);$('hcTrackApply').onclick=()=>hcTrackRun(false);$('hcTrackForward').onclick=()=>hcTrackRun(true);$('hcWandApply').onclick=hcWandApply;$('hcBatchApply').onclick=hcBatchRun;$('hcBatchStop').onclick=()=>{hcBatch.stop=true;hcWandMessage('일괄 적용을 중지하는 중… 지금 처리 중인 프레임까지만 저장합니다.')};$('hcWandClear').onclick=hcWandClear;$('hcWandClearAll').onclick=hcWandClearAll;
$('hcWandText').oninput=()=>{hcEdit.names[Number($('hcEditObj').value)]=$('hcWandText').value};
$('hcWandText').onchange=hcWandRerun;$('hcWandPrompt').onchange=()=>{$('hcWandText').disabled=$('hcWandPrompt').value!=='name';hcWandRerun()};$('hcWandThr').onchange=hcWandRerun;
let hcEditObjValue=$('hcEditObj').value;
$('hcEditObj').onchange=async()=>{
 const next=$('hcEditObj').value;$('hcEditObj').value=hcEditObjValue;
 if(!await hcEditResolve('대상 변경'))return;
 $('hcEditObj').value=hcEditObjValue=next;hcEditReset();hcWandSyncName();
};
// 고른 손을 선택칸 테두리 색(오른손 = 손 색, 왼손 = 파랑)으로 보여 줍니다.
function hcSetSide(side){const el=$('hcHandSide');el.value=side;el.style.outline='3px solid '+(side==='left'?HC_SIDE_COLORS.left:hcMaskColors.hand);if(typeof hcEmptyNav!=='undefined')delete hcEmptyNav.lists[1];if(typeof hcShadowPv!=='undefined'&&hcShadowPv.open)hcShadowPvLoad();if(typeof hcEmptyNavControls==='function')hcEmptyNavControls()}
$('hcHandSide').onchange=()=>{hcSetSide(hcSide());$('hcHandSide').blur()};
hcWandSyncName();hcSetTool('add');
document.addEventListener('keydown',e=>{
 if(page!=='review'||!hcMeta||hcStage!=='mask'||$('hcWorkspace').classList.contains('hidden')||document.querySelector('dialog[open]')||e.isComposing||e.target.closest('input:not([type=range]):not([type=checkbox]),textarea,select,[contenteditable="true"]'))return;
 // 글자 단축키는 자판 위치(e.code)로 읽어 한글 입력 상태에서도 동작합니다.
 const key=/^Key[A-Z]$/.test(e.code)?e.code[3].toLowerCase():e.code==='BracketLeft'?'[':e.code==='BracketRight'?']':e.key.toLowerCase();
 // 마법봉으로 점을 찍는 중이면 Ctrl+Z·Backspace는 마지막 점 하나를 취소합니다.
 if((e.ctrlKey||e.metaKey)&&key==='z'&&!e.shiftKey&&hcTool()==='wand'&&hcWandUndoPoint())e.preventDefault();
 else if(key==='backspace'&&hcTool()==='wand'){e.preventDefault();hcWandUndoPoint()}
 else if((e.ctrlKey||e.metaKey)&&key==='z'){e.preventDefault();e.shiftKey?hcEditRedo():hcEditUndo()}
 else if(e.ctrlKey&&key==='y'){e.preventDefault();hcEditRedo()}
 else if(!e.ctrlKey&&!e.metaKey&&!e.altKey&&(key==='b'||key==='e'||key==='w')){e.preventDefault();hcSetTool({b:'add',e:'erase',w:'wand'}[key])}
 else if(!e.ctrlKey&&!e.metaKey&&!e.altKey&&(key==='['||key===']')&&hcTool()!=='wand'){e.preventDefault();hcRadiusStep(key==='['?-1:1)}
 else if(!e.ctrlKey&&!e.metaKey&&!e.altKey&&key==='q'&&!e.repeat){e.preventDefault();const sel=$('hcEditObj');if(!hcEdit.saving&&!hcBusy&&!hcBatch.running){sel.value=sel.value==='1'?'0':'1';sel.onchange()}}
 else if(!e.ctrlKey&&!e.metaKey&&!e.altKey&&key==='r'&&!e.repeat&&hcMeta?.hand_sides){e.preventDefault();hcSetSide(hcSide()==='right'?'left':'right')}
 else if(key==='enter'&&(hcWandReadyCams().length||hcWandBusyCams().length)){e.preventDefault();if(!e.repeat)hcWandApply()}
 // 브러시·지우개 수정: Enter = 수정 저장(버튼에 포커스가 있어도 그 버튼을 누르지 않고 저장합니다)
 else if(key==='enter'&&!e.repeat&&hcEditDirty()){e.preventDefault();if(!hcEdit.saving)hcSaveEdits()}
 else if(key==='escape'){if(hcWandClear())e.preventDefault();else if(hcEdit.solo!==null){e.preventDefault();hcToggleSolo(hcEdit.solo)}}
});
window.addEventListener('beforeunload',e=>{if(hcEditDirty()||hcSaveBusy()||hcBatch.running){e.preventDefault();e.returnValue=''}});

// ---- 마법봉 일괄 적용 ----
// 한 프레임에서 점(포함/제외)과 이름으로 결과를 확인한 뒤, 같은 카메라·같은 대상(손/물체)에서 마스크가 비어 있는
// 프레임들에 차례로 적용하고 바로 저장합니다. 손·물체가 움직여도 따라가도록 '이어 붙이기'를 씁니다: 기준 프레임(점을 찍은
// 프레임)에서 시작해 앞뒤로 진행하며, 이웃 프레임(HC_CHAIN_GAP 이내)에 이미 있거나 방금 채운 마스크의 안쪽 위치로 점을 옮겨 찍고
// (그 점에 대상이 없으면 Worker가 가장 가까운 검출을 고름), 결과가 그 이웃 마스크와 겹치지 않으면(다른 손일 수 있음) 건너뜁니다.
// 이웃 마스크가 없으면 처음 찍은 점을 같은 화면 위치로 씁니다.
// 마스크가 기준 px 이상 있는 프레임은 건드리지 않고(기준 미만 잡음은 새 결과로 교체), SAM3가 아무것도 찾지 못한 프레임은 건너뜁니다.
function hcPngPixels(b64,width,height){
 return hcEditImage('data:image/png;base64,'+b64).then(im=>{
  const c=document.createElement('canvas');c.width=width||im.width;c.height=height||im.height;
  const ctx=c.getContext('2d',{willReadFrequently:true});ctx.drawImage(im,0,0,c.width,c.height);
  return {canvas:c,ctx,px:ctx.getImageData(0,0,c.width,c.height)};
 });
}
// 마스크 픽셀 수. 화면에서는 비어 보여도 SAM3 잡음으로 몇 px가 남은 프레임이 많아 '빈 마스크'는 기준 px 미만으로 판단합니다.
async function hcPngArea(b64){const {px}=await hcPngPixels(b64);let n=0;for(let i=0;i<px.data.length;i+=4)if(px.data[i]>0)n++;return n}
// 기본 64px: 추적 자동 QC(tracking_qc_policy.json의 minimum_mask_pixels)가 '대상 없음'으로 보는 기준과 같습니다.
function hcBatchMinPx(){const v=Math.round(Number($('hcBatchMinPx').value));return Number.isFinite(v)&&v>=1?v:64}
// 마법봉 결과 중 다른 대상(손↔물체)의 기존 마스크 안에 들어가는 비율. 크면 다른 대상을 잡은 것으로 봅니다.
async function hcOverlapRatio(resultB64,otherB64,width,height){
 const [a,b]=await Promise.all([hcPngPixels(resultB64,width,height),hcPngPixels(otherB64,width,height)]);
 let area=0,inside=0;
 for(let i=0;i<a.px.data.length;i+=4)if(a.px.data[i]>127){area++;if(b.px.data[i]>0)inside++}
 return area?inside/area:0;
}
const HC_BATCH_MAX_OVERLAP=0.5;
const HC_CHAIN_GAP=10;           // 이어 붙이기: 이 프레임 수 안의 이웃 마스크만 기준으로 씁니다.
const HC_CHAIN_MIN_OVERLAP=0.1;  // 결과와 이웃 마스크의 겹침(작은 쪽 면적 대비)이 이보다 작으면 다른 대상으로 보고 건너뜁니다.
// 마스크 안쪽의 점(정규화 좌표): 무게중심에서 가장 가까운 마스크 픽셀. 손 모양이 오목해도 점이 마스크 안에 떨어집니다.
async function hcMaskAnchor(b64){
 const {canvas,px}=await hcPngPixels(b64),W=canvas.width,H=canvas.height,d=px.data;
 let n=0,sx=0,sy=0;
 for(let y=0,i=0;y<H;y++)for(let x=0;x<W;x++,i+=4)if(d[i]>0){n++;sx+=x;sy+=y}
 if(!n)return null;
 const cx=sx/n,cy=sy/n;let best=Infinity,bx=0,by=0;
 for(let y=0,i=0;y<H;y++)for(let x=0;x<W;x++,i+=4)if(d[i]>0){const q=(x-cx)*(x-cx)+(y-cy)*(y-cy);if(q<best){best=q;bx=x;by=y}}
 return [(bx+0.5)/W,(by+0.5)/H];
}
// 두 마스크의 겹침 = 교집합 / 작은 쪽 면적.
async function hcMaskOverlap(resultB64,anchorB64,width,height){
 const [a,b]=await Promise.all([hcPngPixels(resultB64,width,height),hcPngPixels(anchorB64,width,height)]);
 let na=0,nb=0,both=0;
 for(let i=0;i<a.px.data.length;i+=4){const x=a.px.data[i]>127,y=b.px.data[i]>0;if(x)na++;if(y)nb++;if(x&&y)both++}
 return Math.min(na,nb)?both/Math.min(na,nb):0;
}
// 마법봉 결과를 원본 해상도의 0/255 불투명 PNG로 바꿉니다(저장 API 형식).
async function hcBinaryPng(b64,width,height){
 const {canvas,ctx,px}=await hcPngPixels(b64,width,height);
 for(let i=0;i<px.data.length;i+=4){const v=px.data[i]>127?255:0;px.data[i]=px.data[i+1]=px.data[i+2]=v;px.data[i+3]=255}
 ctx.putImageData(px,0,0);return canvas.toDataURL('image/png').split(',')[1];
}
// 일괄 기능 확인창. 브라우저 confirm()은 크롬에서 '이 페이지가 추가 대화상자를 만들지 못하도록 차단'을 한 번 체크하면
// 창 없이 곧바로 취소되어 버튼이 반응하지 않는 것처럼 보이므로, 페이지 안의 대화상자를 씁니다.
function hcAsk(title,text,ok='진행'){return uiConfirm(text,{title,ok})}  // index.html의 uiConfirm(페이지 안 확인창)
// 분할 중에 일괄 버튼을 누르면 분할이 끝날 때까지 기다렸다가 이어서 진행합니다.
async function hcWandSettle(e,label){
 if(!e?.wand?.busy)return true;
 hcWandMessage('마법봉 분할이 끝나면 바로 이어서 시작합니다 ('+label+')…');
 try{await e.wand.done}catch(_){}
 return hcWandEntry()===e&&!e.wand?.busy;
}
function hcBatchRange(){
 const n=hcMeta.frames,num=id=>{const v=$(id).value.trim();return v===''?NaN:Math.round(Number(v))};
 let a=num('hcBatchFrom'),b=num('hcBatchTo');
 if(!Number.isFinite(a)||a<1)a=1;if(!Number.isFinite(b)||b>n)b=n;if(a>n)a=n;if(b<1)b=1;if(a>b)[a,b]=[b,a];
 return [a-1,b-1];
}
async function hcBatchRun(auto=false){
 if(hcBatch.running||hcEdit.saving||hcBusy)return;
 const blocked=hcEditBlocked();if(blocked){hcWandMessage(blocked,true);return}
 const e=hcWandEntry();
 if(!e?.wand?.points.some(x=>x[2]===1)){hcWandMessage('먼저 기준이 될 카메라·프레임에서 마법봉 점을 찍어 결과를 확인하세요. 그 점으로 일괄 적용합니다.',true);return}
 if(!await hcWandSettle(e,'빈 마스크 채우기')||!e.wand?.points.some(x=>x[2]===1)){hcWandMessage('마법봉 결과가 바뀌었습니다. 노란 결과를 확인한 뒤 다시 눌러 주세요.',true);return}
 // 저장하지 않은 수정을 저장하면 프레임을 다시 불러와 점이 지워지므로, 프롬프트를 먼저 복사해 둡니다.
 const {cam,frame:refFrame,points,threshold}=hcWandRequestBody(e),obj=e.obj,path=hcPath,token=hcToken,episode=hcMeta.episode;
 const side=obj===1&&hcMeta?.hand_sides?hcSide():null,other=side==='left'?'right':'left';  // 양손: 고른 손 자리만 보고 채웁니다
 const [from,to]=hcBatchRange(),ref=Math.min(to,Math.max(from,refFrame)),minPx=hcBatchMinPx(),objName=obj===0?'물체':side?hcSideName():'손',otherName=obj===0?'손':'물체';
 const pngOf=d=>d.missing?null:side?d.sides?.[side]:d.mask_png;  // 비교할 마스크: 양손이면 고른 손만
 // 손·물체 구분: 일괄 적용은 '이름으로 찾기'를 반드시 씁니다. 클릭만으로는 점 아래 무엇이든(손이면 천도) 잡히기 때문입니다.
 // 이름은 대상별 이름(손 = hand, 물체 = 이 에피소드의 SAM3 프롬프트)을 씁니다.
 const text=String(hcEdit.names[obj]||(obj===1?'hand':'')).trim();
 if(!text){hcWandMessage(objName+' 이름을 물체 이름 칸에 입력한 뒤 일괄 적용하세요. 일괄 적용은 이름으로 대상을 찾은 결과만 저장합니다.',true);return}
 if(!auto&&!await hcAsk('빈 '+objName+' 마스크 프레임 채우기','카메라 '+(cam+1)+' · '+objName+' 마스크\n프레임 '+(from+1)+'~'+(to+1)+' 중 마스크가 비어 있는(없거나 '+minPx+'px 미만) 프레임에, 현재 마법봉 점 '+points.length+'개'+(text?' + 이름 "'+text+'"':'')+'로 SAM3 분할을 일괄 적용하고 바로 저장합니다.\n\n· "'+text+'"(으)로 찾은 결과만 저장합니다. 이름으로 못 찾아 클릭만으로 분할된 프레임, 결과가 '+otherName+' 마스크와 대부분 겹치는 프레임은 건너뜁니다.\n· '+minPx+'px 미만으로 남은 잡음은 새 결과로 바꿉니다. 그 이상 마스크가 있는 프레임은 바꾸지 않습니다.\n· 프레임 '+(ref+1)+'(점을 찍은 프레임)에서 시작해 앞뒤로 이어 갑니다. '+objName+'이 움직여도 따라가도록 '+HC_CHAIN_GAP+'프레임 안의 이웃 마스크(원래 있거나 방금 채운 것) 안쪽으로 점을 옮겨 찍고, 그 마스크와 겹치지 않는 결과(다른 '+objName+'일 수 있음)는 건너뜁니다.\n· 이웃 마스크가 없는 프레임은 지금 찍은 점을 같은 화면 위치로 씁니다. 결과를 꼭 넘겨 보며 확인하세요.'+(hcApproved()?'\n· 저장하면 기존 승인이 해제되고 다시 검수해야 합니다.':'')))return;
 if(!await hcEditResolve('일괄 적용'))return;
 if(!hcMeta||hcMeta.episode!==episode||hcBatch.running)return;
 hcBatch.running=true;hcBatch.leaveOk=false;hcBatch.stop=false;hcStop();hcEditReset();hcEdit.saving=true;hcEditControls();
 const headers={'Content-Type':'application/json','X-CSRF-Token':token},targets=[],failed=[];let saved=0,notFound=0,changed=0,clickOnly=0,otherTarget=0,chained=0,lowOverlap=0;
 const gen=hcLoadGeneration,handled=new Set(),why=new Map();  // why: 적용되지 않은 프레임 → 이유
 hcEmptyNav.stop=true;  // 찾는 중이던 빈 마스크 목록은 일괄 저장으로 달라지므로 버립니다.
 try{
  // 1) 범위 안에서 마스크가 비어 있거나 없는 프레임 찾기
  hcWandMessage('일괄 적용 · 카메라 '+(cam+1)+' 빈 '+objName+' 마스크 찾는 중…');
  const areas=await hcAreas(obj,from,to,[cam]),area=new Map();  // area: 프레임 → 지금 마스크 면적(이어 붙이기 기준 찾기용)
  if(areas)areas[cam].forEach((a,i)=>{area.set(from+i,a);if(a<minPx)targets.push(from+i)});
  else for(let f=from;f<=to&&!hcBatch.stop;f++){
   hcWandMessage('일괄 적용 · 카메라 '+(cam+1)+' 빈 '+objName+' 마스크 찾는 중 '+(f-from+1)+'/'+(to-from+1));
   const d=await hcRequest(path+'/edit?'+new URLSearchParams({cam,obj,frame:f}));
   const a=pngOf(d)?await hcPngArea(pngOf(d)):0;area.set(f,a);
   if(a<minPx)targets.push(f);
  }
  // 이어 붙이기 순서: 기준 프레임부터 뒤로(오름차순), 그다음 기준 프레임 앞을 거꾸로(내림차순).
  const order=[...targets.filter(f=>f>=ref),...targets.filter(f=>f<ref).reverse()],masks=new Map();  // masks: 프레임 → 마스크 PNG(받아 둔 것)
  const maskOf=async g=>{if(!masks.has(g)){const d=await hcRequest(path+'/edit?'+new URLSearchParams({cam,obj,frame:g}));masks.set(g,pngOf(d)||null)}return masks.get(g)};
  // 이웃 마스크: 기준 프레임 쪽(방금 처리한 쪽)을 먼저, HC_CHAIN_GAP 프레임 안에서 마스크가 기준 px 이상인 가장 가까운 프레임.
  const anchorFor=async f=>{
   if(f===ref)return null;  // 기준 프레임은 직접 찍은 점을 씁니다.
   const back=f>ref?-1:1;
   for(let d=1;d<=HC_CHAIN_GAP;d++)for(const g of [f+back*d,f-back*d]){
    if(g<from||g>to||!((area.get(g)||0)>=minPx))continue;
    const png=await maskOf(g),pt=png&&await hcMaskAnchor(png);
    if(pt)return {frame:g,png,pt};
   }
   return null;
  };
  // 2) 프레임마다 SAM3 분할 → 저장 직전에 다시 비어 있는지 확인 → 저장
  for(const [i,f] of order.entries()){
   if(hcBatch.stop)break;
   hcWandMessage('일괄 적용 · 카메라 '+(cam+1)+' 프레임 '+(f+1)+' 분할 중 ('+(i+1)+'/'+order.length+') · 저장 '+saved+(hcEdit.wandLoaded?'':' · 처음 한 번은 모델을 불러오느라 5~10초 걸립니다'));
   try{
    const anchor=await anchorFor(f);
    const req=anchor?{cam,frame:f,points:[[anchor.pt[0],anchor.pt[1],1]],text,threshold,near:true}:{cam,frame:f,points,text,threshold};
    const r=await hcRequest(path+'/wand',{method:'POST',headers,body:JSON.stringify(req)});
    if(hcBatch.stop)break;hcEdit.wandLoaded=true;
    if(!r.area){notFound++;why.set(f,'SAM3 미검출');continue}
    // 이름으로 찾지 못해 클릭만으로 분할한 결과는 다른 대상일 수 있으므로 저장하지 않습니다.
    if(!String(r.method||'').startsWith('text')){clickOnly++;why.set(f,'"'+text+'"(으)로 못 찾음'+(anchor?' (프레임 '+(anchor.frame+1)+' 마스크 근처에 없음)':''));continue}
    const [fresh,other]=await Promise.all([hcRequest(path+'/edit?'+new URLSearchParams({cam,obj,frame:f})),hcRequest(path+'/edit?'+new URLSearchParams({cam,obj:1-obj,frame:f}))]);
    // 결과가 다른 대상(손↔물체)의 기존 마스크와 대부분 겹치면 그 대상을 잡은 것이므로 건너뜁니다.
    if(!other.missing&&await hcOverlapRatio(r.mask_png,other.mask_png,fresh.width,fresh.height)>HC_BATCH_MAX_OVERLAP){otherTarget++;why.set(f,otherName+' 마스크와 겹침');continue}
    // 양손: 결과가 다른 손 자리와 대부분 겹치면 다른 손을 잡은 것이므로 건너뜁니다.
    if(side&&fresh.sides?.[other]&&await hcOverlapRatio(r.mask_png,fresh.sides[other],fresh.width,fresh.height)>HC_BATCH_MAX_OVERLAP){otherTarget++;why.set(f,(other==='left'?'왼손':'오른손')+'과 겹침');continue}
    // 이어 붙인 결과가 이웃 마스크와 거의 겹치지 않으면 다른 손(물체)을 잡은 것일 수 있어 건너뜁니다.
    if(anchor&&await hcMaskOverlap(r.mask_png,anchor.png,fresh.width,fresh.height)<HC_CHAIN_MIN_OVERLAP){lowOverlap++;why.set(f,'프레임 '+(anchor.frame+1)+' '+objName+'과 겹침 부족(다른 '+objName+'일 수 있음)');continue}
    if(!(!pngOf(fresh)||await hcPngArea(pngOf(fresh))<minPx)){changed++;handled.add(f);area.set(f,minPx);masks.set(f,pngOf(fresh)||null);continue}  // 그 사이 다른 곳에서 수정됨
    const png=await hcBinaryPng(r.mask_png,fresh.width,fresh.height);
    const res=await hcRequest(path+'/edit',{method:'POST',headers,body:JSON.stringify({cam,obj,frame:f,basis:fresh.basis,file_sha256:fresh.file_sha256,mask_png:png,...(side?{side}:{})})});  // 양손: 서버가 그 손 자리만 이 결과로 바꿉니다
    if(res.changed===false){notFound++;why.set(f,'새 결과가 기존과 같음');continue}
    saved++;handled.add(f);if(anchor)chained++;
    const a=await hcPngArea(png).catch(()=>minPx);hcEmptySaved(cam,obj,f,a);
    area.set(f,a);masks.set(f,png);  // 다음 프레임의 이웃 마스크가 됩니다.
    if(a<minPx)why.set(f,'저장했지만 '+a+'px로 기준 미만');
   }catch(err){why.set(f,'실패: '+err.message.slice(0,60));failed.push((f+1)+'('+err.message.slice(0,60)+')')}
  }
 }catch(err){failed.push(err.message)}
 finally{hcBatch.running=false;hcEdit.saving=false}
 // 적용되지 않은 프레임(중지로 처리하지 못한 프레임 포함)을 위의 이전 / 다음 빈 마스크 버튼으로 바로 갈 수 있게 목록으로 둡니다.
 const left=targets.filter(f=>why.has(f)||!handled.has(f));
 if(left.length)hcEmptyNav.lists[obj]={gen,minPx,batch:true,items:left.map(frame=>({frame,cams:[{cam,note:why.get(frame)||'처리하지 않음(중지)'}]}))};
 // 3) 결과 반영: 승인 상태와 현재 프레임 이미지를 새로 받습니다.
 if(hcMeta&&hcMeta.episode===episode){
  try{const meta=await hcRequest(path);if(meta&&hcMeta&&meta.episode===episode)hcMeta=meta}catch(_){}
  hcImageRev++;await hcShowFrame(hcFrame,true);hcEnable();if(typeof loadJobs==='function')loadJobs();
 }
 hcEditControls();
 const summary='일괄 적용 '+(hcBatch.stop?'중지':'완료')+' · 카메라 '+(cam+1)+' '+objName+' · 빈 프레임('+minPx+'px 미만) '+targets.length+'개 중 저장 '+saved+'개'+(chained?'(이웃 마스크로 이어 붙임 '+chained+'개)':'')+
  (notFound?' · SAM3 미검출 '+notFound+'개':'')+(clickOnly?' · "'+text+'"(으)로 못 찾아 건너뜀 '+clickOnly+'개':'')+(otherTarget?' · '+otherName+'과 겹쳐 건너뜀 '+otherTarget+'개':'')+(lowOverlap?' · 이웃 '+objName+'과 겹침 부족으로 건너뜀 '+lowOverlap+'개':'')+(changed?' · 그 사이 수정돼 건너뜀 '+changed+'개':'')+(failed.length?' · 실패: '+failed.join(', '):'')+
  (targets.length?'':' (범위 안에 빈 마스크 프레임이 없습니다)')+
  (left.length?' · 적용되지 않은 '+left.length+'개 프레임은 정리 도구의 ① 빈 마스크 ◀ 이전 / 다음 ▶ 버튼으로 바로 이동할 수 있습니다.':'');
 hcWandMessage(summary,failed.length>0);hcBatch.stop=false;
}

// ---- 빈 마스크 찾기 · 이동 ----
// '빈 마스크 찾기'가 현재 대상(손/물체)의 전체 프레임을 한 번 조회해, 4개 카메라 중 하나라도 비어 있는(파일 없음 또는
// '빈 마스크 기준' px 미만) 프레임 목록을 만듭니다. 이전/다음 버튼은 조회 없이 그 목록 안에서만 이동합니다.
// 빈 마스크 일괄 적용이 끝나면 적용되지 않은 프레임이 이 목록이 되어(batch) 같은 버튼으로 바로 갈 수 있습니다.
// 목록: {gen, minPx, batch, items:[{frame, cams:[{cam, note}]}]} — 저장해서 채운 카메라는 목록에서 빠집니다.
function hcEmptyObjName(obj){return obj===0?'물체':hcMeta?.hand_sides?hcSideName():'손'}
// 지금 화면(에피소드·대상·빈 마스크 기준)에 맞는 목록. 없으면 null(다시 찾아야 함).
function hcEmptyList(){
 const list=hcEmptyNav.lists[$('hcEditObj').value];
 return list&&list.gen===hcLoadGeneration&&list.minPx===hcBatchMinPx()?list:null;
}
function hcEmptyNavControls(){
 const off=hcEmptyNav.running||hcBatch.running||!hcMeta||hcStage!=='mask',list=off?null:hcEmptyList(),items=list?.items||[];
 $('hcEmptyFind').disabled=off;$('hcEmptyFind').textContent=hcEmptyNav.running?'찾는 중…':list?'다시 찾기':'찾기';
 $('hcEmptyPrev').disabled=$('hcEmptyNext').disabled=!items.length;$('hcEmptyStop').hidden=!hcEmptyNav.running;
 const at=items.findIndex(x=>x.frame===hcFrame),label=list?.batch?'미적용 ':'';
 $('hcEmptyCount').textContent=!list?'':label+(at>=0?(at+1)+' / ':'')+items.length+'개';
 $('hcEmptyCount').classList.toggle('hcEmptyBatch',Boolean(list?.batch&&items.length));
}
// 프레임 구간의 마스크 픽셀 수(-1 = 파일 없음)를 서버에서 한 번에 받습니다: {카메라: [픽셀 수, ...]}. 옛 워커면 null.
async function hcAreas(obj,from,to,cams){
 if(hcEdit.legacyAreas)return null;
 try{return (await hcPost({op:'areas',obj,from,to,cams,...(obj===1?hcSideReq():{})})).areas}
 catch(err){if(!/Invalid mask coordinates/.test(err.message))throw err;hcEdit.legacyAreas=true;return null}
}
// 저장한 마스크가 기준 이상으로 채워졌으면 목록에서 뺍니다. 찾는 중에 저장한 것은 찾기가 끝난 뒤 반영합니다.
function hcEmptySaved(cam,obj,frame,area){
 if(hcEmptyNav.running)hcEmptyNav.saves.push([cam,obj,frame,area]);
 const list=hcEmptyNav.lists[obj],item=list&&list.gen===hcLoadGeneration?list.items.find(x=>x.frame===frame):null;
 if(!item||area<list.minPx)return;
 item.cams=item.cams.filter(x=>x.cam!==cam);
 if(!item.cams.length)list.items=list.items.filter(x=>x!==item);
}
function hcEmptyLabel(item,list,obj){
 const cams=item.cams.map(x=>'카메라 '+(x.cam+1)+'('+x.note+')').join(', ');
 return '프레임 '+(item.frame+1)+' · '+hcEmptyObjName(obj)+(list.batch?' 일괄 적용되지 않음: ':' 마스크가 비어 있는 카메라: ')+cams;
}
async function hcEmptyFind(){
 if(hcEmptyNav.running||hcBatch.running||!hcMeta||hcStage!=='mask')return;
 if(!await hcEditResolve('빈 마스크 찾기'))return;
 if(hcEmptyNav.running||hcBatch.running||!hcMeta||hcStage!=='mask')return;
 const obj=Number($('hcEditObj').value),objName=hcEmptyObjName(obj),minPx=hcBatchMinPx(),gen=hcLoadGeneration,path=hcPath,n=hcMeta.frames,items=[];
 const gone=()=>!hcMeta||hcLoadGeneration!==gen;
 hcEmptyNav.running=true;hcEmptyNav.stop=false;hcEmptyNav.saves=[];hcStop();hcEmptyNavControls();
 try{
  for(let a=0;a<n;){
   if(hcEmptyNav.stop||gone())break;
   hcStatus(objName+' 빈 마스크 찾는 중… 프레임 '+(a+1)+' / '+n);
   const b=hcEdit.legacyAreas?a:Math.min(n-1,a+199);
   const areas=await hcAreas(obj,a,b,[0,1,2,3]),last=areas?b:a;
   if(gone())break;
   for(let f=a;f<=last;f++){
    const cams=[];
    for(let cam=0;cam<4;cam++){
     let px=areas?.[cam]?.[f-a];
     if(!areas){const d=await hcRequest(path+'/edit?'+new URLSearchParams({cam,obj,frame:f}));px=d.missing?-1:await hcPngArea(d.mask_png)}
     if(px<minPx)cams.push({cam,note:px<0?'파일 없음':px+'px'});
    }
    if(cams.length)items.push({frame:f,cams});
   }
   a=last+1;
  }
 }catch(err){if(!gone())hcStatus('빈 마스크를 찾지 못했습니다: '+err.message,true);hcEmptyNav.stop=null}
 finally{hcEmptyNav.running=false;hcEmptyNavControls()}
 if(gone()||hcEmptyNav.stop===null)return;
 if(hcEmptyNav.stop){hcStatus('빈 마스크 찾기를 중지했습니다.');return}
 const list=hcEmptyNav.lists[obj]={gen,minPx,batch:false,items};
 hcEmptyNav.saves.forEach(x=>hcEmptySaved(...x));
 hcEmptyNavControls();
 const here=list.items.find(x=>x.frame===hcFrame);
 hcStatus(list.items.length?objName+' 빈 마스크(기준 '+minPx+'px 미만) 프레임 '+list.items.length+'개를 찾았습니다. 이전 / 다음 버튼으로 이동하세요.'+(here?' 지금 '+hcEmptyLabel(here,list,obj):''):objName+' 빈 마스크(기준 '+minPx+'px 미만)가 없습니다.');
}
async function hcGoEmpty(step){
 if(hcEmptyNav.running||hcBatch.running||!hcMeta||hcStage!=='mask'||hcFrameLoading||!hcEmptyList())return;
 hcStop();
 const list=hcEmptyList(),obj=Number($('hcEditObj').value);if(!list)return;
 hcEmptyNavControls();
 const ahead=list.items.filter(x=>step>0?x.frame>hcFrame:x.frame<hcFrame),item=step>0?ahead[0]:ahead[ahead.length-1];
 if(!item){
  const here=list.items.find(x=>x.frame===hcFrame),what=list.batch?'일괄 적용되지 않은 프레임이':'빈 마스크가';
  hcStatus(list.items.length?(step>0?'다음':'이전')+' 방향에는 '+what+' 더 없습니다.'+(here?' 지금 '+hcEmptyLabel(here,list,obj):''):'더 남은 '+what+' 없습니다.');return;
 }
 await hcShowFrame(item.frame);
 if(hcFrame!==item.frame)return;
 // 한 카메라만 크게 보고 있는데 그 카메라가 비어 있지 않으면 비어 있는 카메라로 바꿉니다.
 if(hcEdit.solo!==null&&!item.cams.some(x=>x.cam===hcEdit.solo))hcToggleSolo(item.cams[0].cam);
 hcStatus(hcEmptyLabel(item,list,obj));
}
$('hcEmptyFind').onclick=hcEmptyFind;$('hcEmptyPrev').onclick=()=>hcGoEmpty(-1);$('hcEmptyNext').onclick=()=>hcGoEmpty(1);
$('hcEmptyStop').onclick=()=>{hcEmptyNav.stop=true};
$('hcBatchMinPx').oninput=hcEmptyNavControls;

// ---- 승인 거부(누락·빈 마스크) 위치로 이동 ----
// 서버 메시지 끝의 [빈마스크:카메라,대상,프레임;...](0부터)를 읽습니다.
function hcParseMaskSpots(text){
 const m=/\[빈마스크:([^\]]*)\]/.exec(String(text||''));if(!m)return [];
 return m[1].split(';').map(x=>x.split(',').map(Number)).filter(x=>x.length===3&&x.every(Number.isInteger)).map(([cam,obj,frame])=>({cam,obj,frame}));
}
let hcMaskSpots=[],hcMaskSpotIndex=0;
function hcSpotLabel(s){return '카메라 '+(s.cam+1)+' · '+(s.obj===0?'물체':'손')+' · 프레임 '+(s.frame+1)}
// 대상(손/물체)을 위치에 맞추고, 원본 + 마스크 표시로 그 프레임을 연 뒤 해당 카메라를 크게 보여 줍니다.
async function hcGoMaskSpot(spots,index){
 hcMaskSpots=spots;hcMaskSpotIndex=Math.max(0,Math.min(spots.length-1,index));const s=spots[hcMaskSpotIndex];
 hcRenderMaskSpots();
 if(!s||!hcMeta||hcStage!=='mask')return;
 if(hcBatch.running){hcStatus('마법봉 일괄 적용이 끝난 뒤 이동할 수 있습니다.',true);return}
 if(hcEditDirty()&&!await hcEditResolve('이동'))return;
 if($('hcEditObj').value!==String(s.obj)){$('hcEditObj').value=hcEditObjValue=String(s.obj);hcEditReset();hcWandSyncName()}
 $('hcMaskMode').value='overlay';
 await hcShowFrame(s.frame,true);
 if(hcFrame!==s.frame)return;
 if(hcEdit.solo!==s.cam)hcToggleSolo(s.cam);  // 다시 더블클릭하거나 Esc로 2×2로 돌아갑니다.
 hcRenderMaskSpots();
}
// 승인 결과 아래에 위치 목록을 버튼으로 보여 줍니다. 버튼을 누르면 그 카메라·대상·프레임으로 바로 이동합니다.
function hcRenderMaskSpots(){
 const box=$('hcResult'),s=hcMaskSpots[hcMaskSpotIndex];if(!s)return;
 let nav=$('hcSpotNav');
 if(!nav){nav=document.createElement('div');nav.id='hcSpotNav';nav.className='hcSpotNav';box.after(nav)}
 const shown=hcMaskSpots.slice(0,60);
 nav.innerHTML='<div class="hcSpotHead"><strong>누락·빈 마스크 '+hcMaskSpots.length+'건</strong><span>현재 '+(hcMaskSpotIndex+1)+'번째: '+escape(hcSpotLabel(s))+'</span>'+
  '<button class="primary" data-go="'+hcMaskSpotIndex+'">이 위치로 이동</button><button class="smallbtn" data-go="'+(hcMaskSpotIndex-1)+'"'+(hcMaskSpotIndex?'':' disabled')+'>◀ 이전</button><button class="smallbtn" data-go="'+(hcMaskSpotIndex+1)+'"'+(hcMaskSpotIndex<hcMaskSpots.length-1?'':' disabled')+'>다음 ▶</button></div>'+
  '<div class="hcSpotList">'+shown.map((x,i)=>'<button class="smallbtn'+(i===hcMaskSpotIndex?' current':'')+'" data-go="'+i+'">'+escape(hcSpotLabel(x))+'</button>').join('')+(hcMaskSpots.length>shown.length?'<span class="help">외 '+(hcMaskSpots.length-shown.length)+'건</span>':'')+'</div>'+
  '<p class="help">비어 있는 게 맞으면(예: 손에 가려 물체가 보이지 않음) 검수 의견에 사유를 적고 승인하세요. 아니면 브러시·마법봉으로 칠하고 저장하세요.</p>';
 nav.querySelectorAll('[data-go]').forEach(b=>b.onclick=()=>hcGoMaskSpot(hcMaskSpots,Number(b.dataset.go)));
}

// ---- 손·물체 겹침 정리 ----
// 같은 카메라·프레임에서 손과 물체 마스크가 함께 칠한 픽셀을 고른 쪽(0=물체, 1=손)에서 지웁니다.
// 범위: 마법봉 일괄 영역의 프레임 구간(비우면 전체) × 카메라 4대. 먼저 겹침을 조회해 보여 주고 확인을 받은 뒤 워커에서 한 번에 저장합니다.
// single=true: 현재 프레임 하나만. 확인창 없이 바로 저장합니다(승인된 에피소드만 승인 해제를 묻습니다).
async function hcOverlapRun(single=false){
 if(hcBatch.running||hcEdit.saving||hcBusy||!hcMeta)return;
 const blocked=hcEditBlocked();if(blocked){hcStatus(blocked,true);return}
 if(!await hcEditResolve('겹침 정리'))return;
 const hand=hcMeta?.hand_sides?hcSideName():'손',drop=Number($('hcOverlapDrop').value),dropName=drop===0?'물체':hand,keepName=drop===0?hand:'물체',episode=hcMeta.episode;
 const [from,to]=single?[hcFrame,hcFrame]:hcBatchRange(),ranged=$('hcBatchFrom').value.trim()!==''||$('hcBatchTo').value.trim()!=='';
 const span=single?'프레임 '+(hcFrame+1)+' (현재 프레임)':'프레임 '+(from+1)+'~'+(to+1)+(ranged?' (마법봉 일괄 영역의 프레임 구간)':' (전체)');
 hcStatus(hand+'·물체 겹침 찾는 중… '+span);
 let scan;
 try{scan=await hcPost({op:'overlap_scan',from,to,...hcSideReq()})}catch(err){hcStatus('겹침을 찾지 못했습니다: '+err.message,true);return}
 if(!hcMeta||hcMeta.episode!==episode)return;
 if(!scan.frames.length){hcStatus(span+'에 손·물체 마스크가 겹친 곳이 없습니다.');return}
 const perCam=[0,0,0,0];let most=0;
 for(const f of scan.frames)for(const c of f.cams){perCam[c.cam]++;most=Math.max(most,c.px)}
 if(single?hcApproved()&&!await hcAsk('손·물체 겹침 정리 · 현재 프레임',span+'의 겹친 부분을 '+dropName+' 마스크에서 지웁니다.\n· 저장하면 기존 승인이 해제되고 다시 검수해야 합니다.','겹친 부분 '+dropName+'에서 지우기'):!await hcAsk('손·물체 겹침 정리',span+'\n겹친 프레임 '+scan.frames.length+'개 · 겹친 픽셀 합 '+scan.total_px.toLocaleString()+'px (한 장에 가장 많은 곳 '+most.toLocaleString()+'px)\n카메라별 겹친 프레임: '+perCam.map((n,i)=>(i+1)+'번 '+n+'개').join(' · ')+'\n\n겹친 부분을 '+dropName+' 마스크에서 지웁니다. '+keepName+' 마스크는 바뀌지 않습니다.\n· 이전 마스크는 수정 이력에 보관됩니다.'+(hcApproved()?'\n· 저장하면 기존 승인이 해제되고 다시 검수해야 합니다.':''),'겹친 부분 '+dropName+'에서 지우기'))return;
 if(!hcMeta||hcMeta.episode!==episode||hcBatch.running)return;
 hcBatch.running=true;hcBatch.leaveOk=false;hcEmptyNav.stop=true;hcStop();hcEditReset();hcEdit.saving=true;hcEditControls();
 let summary='',error=false;
 try{
  hcStatus('겹침 정리 중… '+dropName+' 마스크에서 지우는 중');
  const r=await hcPost({op:'overlap_clean',drop,from,to,...hcSideReq()});
  summary='겹침 정리 완료 · '+span+' · '+dropName+' 마스크 '+r.changed+'장('+r.frames+'개 프레임)에서 '+r.removed_px.toLocaleString()+'px 지움 · 결과를 넘겨 보며 확인하세요.';
 }catch(err){summary='겹침 정리 실패: '+err.message;error=true}
 finally{delete hcEmptyNav.lists[drop];hcBatch.running=false;hcEdit.saving=false}
 if(hcMeta&&hcMeta.episode===episode){
  try{const meta=await hcRequest(hcPath);if(meta&&hcMeta&&meta.episode===episode)hcMeta=meta}catch(_){}
  hcImageRev++;await hcShowFrame(hcFrame,true);hcEnable();if(typeof loadJobs==='function')loadJobs();
 }
 hcEditControls();hcStatus(summary,error);
}
// ---- 손목 경계 정리 · 손가락 사이 빈틈 채우기 · 바닥 그림자 지우기 (워커 CPU 다듬기) ----
// wrist: 손 마스크의 손목 경계를 팔 축에 수직인 직선으로 자르고 앞뒤 프레임과 위치·기울기를 맞춥니다(wrist_cut.py).
// gap: 손·물체 사이에 끼어 비어 있는 곳 중 물체 색인 픽셀을 물체 마스크로 채웁니다(gap_fill.py).
// shadow: 손가락 사이로 보이는 그림자 진 책상을 손 마스크에서 뺍니다(shadow_cut.py).
// 범위: 마법봉 일괄 영역의 프레임 구간(비우면 전체) × 카메라 4대. single=true: 현재 프레임 하나만, 확인창 없이 저장.
const HC_REFINE={
 wrist:{op:'wrist_clean',title:'손목 경계 정리',obj:1,target:'손 마스크',
  what:'손 마스크의 들쭉날쭉한 손목 경계를 팔 축에 수직인 직선으로 자르고, 앞뒤 프레임과 위치·기울기를 맞춥니다.\n· 손목이 안 보이거나 판단이 애매한 프레임은 그대로 둡니다. 물체 마스크는 바뀌지 않습니다.',
  none:'정리할 손목 경계가 없습니다(이미 고르거나, 손목이 보이지 않음).'},
 gap:{op:'gap_fill',title:'손가락 사이 빈틈 채우기',obj:0,target:'물체 마스크',
  what:'손과 물체 마스크 사이에 끼어 둘 다 비어 있는 곳(손 윤곽의 틈·손가락 사이) 가운데 색이 주변 물체와 가장 비슷한 픽셀을 물체 마스크로 채웁니다.\n· 피부색·배경색 픽셀은 채우지 않습니다. 손 마스크는 바뀌지 않습니다.',
  none:'채울 손·물체 사이 빈틈이 없습니다.'},
 shadow:{op:'shadow_cut',title:'바닥 그림자 지우기',obj:1,target:'손 마스크',
  what:'책상 위에서 물건을 집을 때 엄지·검지 사이(손가락 사이)로 보이는 그림자 진 책상을 SAM3가 손으로 잡은 곳을 손 마스크에서 뺍니다.\n· 피부보다 확연히 어둡고 손 바깥 책상 그림자 색에 가까운 덩어리만 뺍니다. 손이 물체 위에 있는 프레임은 대개 그대로입니다. 물체 마스크는 바뀌지 않습니다.',
  none:'지울 바닥 그림자가 없습니다.'},
 shadowUndo:{op:'shadow_undo',title:'그림자 지우기 되돌리기',obj:1,target:'손 마스크',noSide:true,
  what:'그림자 지우기(자동·수동)가 손 마스크에서 뺀 픽셀을 다시 손으로 되살립니다.\n· 그 뒤의 손목 정리·직접 고친 내용은 그대로 둡니다. 그 자리가 뒤에 물체로 칠해졌으면(빈틈 채우기 등) 물체 마스크에서 뺍니다.\n· 양손이면 두 손 모두 되돌립니다. 이미 되돌린 프레임은 다시 되돌리지 않습니다. 필요하면 되돌린 뒤 낮은 기준으로 다시 그림자 지우기를 하세요.',
  none:'되돌릴 그림자 지우기 기록이 없습니다(이 구간에 그림자 지우기를 한 적이 없거나 이미 되돌림).'}};
async function hcRefineRun(kind,single=false){
 const k=HC_REFINE[kind];
 if(hcBatch.running||hcEdit.saving||hcBusy||!hcMeta)return;
 const blocked=hcEditBlocked();if(blocked){hcStatus(blocked,true);return}
 if(!await hcEditResolve(k.title))return;
 const episode=hcMeta.episode;
 // 그림자: 칸의 기준값(%)을 먼저 PC 설정에 저장한 뒤 그 값으로 지웁니다.
 let extra={},note='';
 // 미리보기 줄이 열려 있으면 그 슬라이더 값(카메라별일 수 있음)을 씁니다. 카메라별이면 카메라마다 자기 기준으로 지웁니다.
 if(kind==='shadow'){const sv=hcShadowPv.open?await shadowDarksSave(hcShadowPvValues(),true):await shadowDarkSave($('hcShadowDark'));if(!sv)return;extra={dark:sv.dark??sv.darks};note=' · 기준 피부 밝기의 '+shadowDarkLabel(sv)}
 const [from,to]=single?[hcFrame,hcFrame]:hcBatchRange(),ranged=$('hcBatchFrom').value.trim()!==''||$('hcBatchTo').value.trim()!=='';
 const span=(single?'프레임 '+(hcFrame+1)+' (현재 프레임)':'프레임 '+(from+1)+'~'+(to+1)+(ranged?' (마법봉 일괄 영역의 프레임 구간)':' (전체)'))+note+(hcMeta?.hand_sides&&!k.noSide?' · '+hcSideName()+'만':'');
 if(single?hcApproved()&&!await hcAsk(k.title+' · 현재 프레임',span+'에 '+k.title+'를 적용합니다.\n· 저장하면 기존 승인이 해제되고 다시 검수해야 합니다.',k.title):!await hcAsk(k.title,span+' · 카메라 4대\n\n'+k.what+'\n· 이전 마스크는 수정 이력에 보관됩니다.'+(hcApproved()?'\n· 저장하면 기존 승인이 해제되고 다시 검수해야 합니다.':''),k.title))return;
 if(!hcMeta||hcMeta.episode!==episode||hcBatch.running)return;
 hcBatch.running=true;hcBatch.leaveOk=false;hcEmptyNav.stop=true;hcStop();hcEditReset();hcEdit.saving=true;hcEditControls();
 let summary='',error=false;
 try{
  hcStatus(k.title+' 중… '+span);
  // 워커가 계산·저장 진행 상황을 파일로 남기면 1초마다 읽어 상태줄에 보여 줍니다(요청은 끝날 때까지 기다림).
  let polling=true;
  const poll=(async()=>{
   while(polling){
    await new Promise(r=>setTimeout(r,1000));if(!polling)break;
    try{const pg=await hcRequest(hcPath+'/refine-progress');
     if(polling&&pg&&pg.kind===k.op){const sec=Math.round(Date.now()/1000-pg.started);hcStatus(k.title+' 중… '+span+' · '+pg.text+' · 전체 '+Math.round(pg.percent)+'% · '+sec+'초')}}
    catch(_){}
   }
  })();
  let r;
  try{r=await hcPost({op:k.op,from,to,...extra,...(k.noSide?{}:hcSideReq())})}finally{polling=false;await poll}
  summary=r.changed?k.title+' 완료 · '+span+' · '+k.target+' '+r.changed+'장('+r.frames+'개 프레임) · 카메라별 '+r.per_cam.map((n,i)=>(i+1)+'번 '+n+'장').join(' · ')+(r.object_changed?' · 물체 마스크 '+r.object_changed+'장에서 그 자리 뺌':'')+' · 결과를 넘겨 보며 확인하세요.':span+': '+k.none;
 }catch(err){summary=k.title+' 실패: '+err.message;error=true}
 finally{delete hcEmptyNav.lists[k.obj];if(k.op==='shadow_undo')delete hcEmptyNav.lists[0];hcBatch.running=false;hcEdit.saving=false}
 if(hcMeta&&hcMeta.episode===episode){
  try{const meta=await hcRequest(hcPath);if(meta&&hcMeta&&meta.episode===episode)hcMeta=meta}catch(_){}
  hcImageRev++;await hcShowFrame(hcFrame,true);hcEnable();if(typeof loadJobs==='function')loadJobs();
 }
 hcEditControls();hcStatus(summary,error);
}
// ---- 그림자 기준 미리보기 ----
// '② 그림자' 숫자 칸을 누르면 도구 줄 아래에 슬라이더 줄이 열리고, 지금 프레임의 카메라 4대에 '이 기준이면 지워질 곳'을 하늘색으로 겹쳐 보여 줍니다.
// 워커가 프레임마다 '픽셀이 처음 지워지는 기준(%)' 지도를 한 번 계산해 보내면(shadow_cut.py 미리보기), 슬라이더를 끄는 동안은 서버 없이 다시 칠하기만 합니다.
// 저장된 손 마스크 기준이며 마스크는 바뀌지 않습니다. 슬라이더를 놓으면 그 값이 이 PC 기준으로 저장됩니다(숫자 칸·실행 설정과 같은 값).
const hcShadowPv={open:false,key:null,maps:[null,null,null,null],seq:0,raf:0};
// 카메라별: 체크하면 카메라 1~4 슬라이더가 따로 나오고 각 카메라 화면·적용에 자기 값을 씁니다(끄면 슬라이더 하나가 4대 공통).
function hcShadowPvPerCam(){return !!$('hcShadowPerCam')?.checked}
function hcShadowPvValues(){
 if(hcShadowPvPerCam())return [0,1,2,3].map(cam=>Number($('hcShadowRange'+cam).value));
 const v=Number($('hcShadowRange').value);return [v,v,v,v];
}
function hcShadowPvSave(){shadowDarksSave(hcShadowPvValues(),true)}
function hcShadowPvPanel(){
 let p=$('hcShadowPanel');if(p)return p;
 p=document.createElement('div');p.id='hcShadowPanel';p.className='hcShadowPanel';p.hidden=true;
 const slider=(id,label)=>'<span class="hcSpvOne">'+label+'<span class="hcSpvScale">덜</span><input type="range" id="'+id+'" min="0" max="100" step="1"><span class="hcSpvScale">더</span><strong id="'+id+'Val"></strong></span>';
 p.innerHTML='<b>② 그림자 지우는 기준</b><label class="hcSpvPer" title="카메라마다 조명·그림자가 달라 기준을 따로 정할 때 켭니다. 각 카메라 화면과 적용·SAM3 후 자동 지우기에 카메라별 값을 씁니다."><input type="checkbox" id="hcShadowPerCam"> 카메라별</label>'+
  '<span id="hcShadowAll">'+slider('hcShadowRange','<span class="hcSpvScale">낮을수록 덜 지움</span>')+'</span>'+
  '<span id="hcShadowCams" hidden>'+[0,1,2,3].map(cam=>slider('hcShadowRange'+cam,'<em>'+(cam+1)+'번</em>')).join('')+'</span>'+
  '<span class="hcSpvLegend"><i></i>지워질 곳</span><span id="hcShadowPvInfo" class="hcSpvInfo" aria-live="polite"></span>'+
  '<button class="smallbtn" id="hcShadowPvApply" title="지금 기준(카메라별이면 카메라마다 자기 값)으로 이 프레임 4개 카메라의 손 마스크에서 그림자를 뺍니다.">이 프레임에 적용</button><button class="smallbtn" id="hcShadowPvClose" title="미리보기 닫기 (Esc)">닫기</button>';
 document.querySelector('.hcFixRow').after(p);
 $('hcShadowRange').oninput=()=>{$('hcShadowDark').value=$('hcShadowRange').value;$('hcShadowDark').placeholder='';for(let cam=0;cam<4;cam++)$('hcShadowRange'+cam).value=$('hcShadowRange').value;hcShadowPvSchedule()};
 $('hcShadowRange').onchange=hcShadowPvSave;
 for(let cam=0;cam<4;cam++){$('hcShadowRange'+cam).oninput=hcShadowPvSchedule;$('hcShadowRange'+cam).onchange=hcShadowPvSave}
 $('hcShadowPerCam').onchange=()=>{
  const per=hcShadowPvPerCam();$('hcShadowAll').hidden=per;$('hcShadowCams').hidden=!per;
  // 카메라별을 끄면 4대를 공통 슬라이더 값으로 맞춥니다.
  if(!per){for(let cam=0;cam<4;cam++)$('hcShadowRange'+cam).value=$('hcShadowRange').value;$('hcShadowDark').value=$('hcShadowRange').value;$('hcShadowDark').placeholder=''}
  hcShadowPvSchedule();hcShadowPvSave();
 };
 $('hcShadowPvApply').onclick=()=>hcRefineRun('shadow',true);
 $('hcShadowPvClose').onclick=hcShadowPvClose;
 return p;
}
function hcShadowPvCanvas(cam){
 let c=$('hcShadowPv'+cam);if(c)return c;
 const img=$('hcImage'+cam);if(!img)return null;
 c=document.createElement('canvas');c.id='hcShadowPv'+cam;c.className='hcShadowPvCanvas';img.parentElement.appendChild(c);return c;
}
function hcShadowPvOpen(){
 if(!hcMeta||hcStage!=='mask')return;
 const p=hcShadowPvPanel(),sv=typeof autoFix!=='undefined'&&autoFix.shadowCut?.darks,box=Number($('hcShadowDark').value);
 const darks=$('hcShadowDark').value.trim()!==''&&box>=0&&box<=100?[box,box,box,box]:sv||[30,30,30,30];
 for(let cam=0;cam<4;cam++)$('hcShadowRange'+cam).value=darks[cam];$('hcShadowRange').value=darks[0];
 $('hcShadowPerCam').checked=new Set(darks).size>1;$('hcShadowAll').hidden=$('hcShadowPerCam').checked;$('hcShadowCams').hidden=!$('hcShadowPerCam').checked;
 p.hidden=false;hcShadowPv.open=true;hcShadowPv.key=null;hcShadowPvLoad();
}
function hcShadowPvClose(){
 hcShadowPv.open=false;hcShadowPv.key=null;hcShadowPv.seq++;hcShadowPv.maps=[null,null,null,null];
 if($('hcShadowPanel'))$('hcShadowPanel').hidden=true;
 for(let cam=0;cam<4;cam++){const c=$('hcShadowPv'+cam);if(c)c.remove()}
}
async function hcShadowPvLoad(){
 if(!hcShadowPv.open||!hcMeta)return;
 const key=hcPath+'|'+hcFrame+'|'+hcImageRev+'|'+(hcMeta?.hand_sides?hcSide():'');if(key===hcShadowPv.key)return;
 hcShadowPv.key=key;const seq=++hcShadowPv.seq,frame=hcFrame;
 hcShadowPv.maps=[null,null,null,null];hcShadowPvRender();
 $('hcShadowPvInfo').textContent='프레임 '+(frame+1)+' 계산 중…';
 try{
  const r=await hcPost({op:'shadow_preview',frame,...hcSideReq()});
  const maps=await Promise.all(r.maps.map(async m=>{
   const im=await hcEditImage('data:image/png;base64,'+m.png);
   const c=document.createElement('canvas');c.width=m.width;c.height=m.height;const ctx=c.getContext('2d',{willReadFrequently:true});ctx.drawImage(im,0,0);
   const px=ctx.getImageData(0,0,m.width,m.height).data,lv=new Uint8Array(m.width*m.height);
   for(let i=0;i<lv.length;i++)lv[i]=px[i*4];
   return {cam:m.cam,width:m.width,height:m.height,lv};
  }));
  if(seq!==hcShadowPv.seq)return;
  for(const m of maps)hcShadowPv.maps[m.cam]=m;hcShadowPvRender();
 }catch(err){if(seq===hcShadowPv.seq){hcShadowPv.key=null;$('hcShadowPvInfo').textContent='미리보기 실패: '+err.message}}
}
function hcShadowPvSchedule(){if(!hcShadowPv.raf)hcShadowPv.raf=requestAnimationFrame(()=>{hcShadowPv.raf=0;hcShadowPvRender()})}
function hcShadowPvRender(){
 if(!hcShadowPv.open)return;
 const vs=hcShadowPvValues(),counts=[];$('hcShadowRangeVal').textContent=$('hcShadowRange').value+'%';
 for(let cam=0;cam<4;cam++)$('hcShadowRange'+cam+'Val').textContent=$('hcShadowRange'+cam).value+'%';
 for(let cam=0;cam<4;cam++){
  const v=vs[cam],m=hcShadowPv.maps[cam],c=hcShadowPvCanvas(cam);if(!c)continue;
  if(!m){c.getContext('2d').clearRect(0,0,c.width,c.height);continue}
  if(c.width!==m.width||c.height!==m.height){c.width=m.width;c.height=m.height}
  const ctx=c.getContext('2d'),img=ctx.createImageData(m.width,m.height),d=img.data,lv=m.lv;let n=0;
  for(let i=0;i<lv.length;i++){const l=lv[i];if(l&&l<=v){const j=i*4;d[j]=0;d[j+1]=229;d[j+2]=255;d[j+3]=235;n++}}
  ctx.putImageData(img,0,0);counts.push((cam+1)+'번 '+n.toLocaleString());
 }
 if(hcShadowPv.maps.some(Boolean))$('hcShadowPvInfo').textContent='프레임 '+(hcFrame+1)+' · 지워질 픽셀: '+counts.join(' · ');
}
$('hcShadowDark').onfocus=$('hcShadowDark').onclick=()=>{if(!hcShadowPv.open)hcShadowPvOpen()};
$('hcShadowDark').addEventListener('input',()=>{if(hcShadowPv.open){const n=Number($('hcShadowDark').value);if(n>=0&&n<=100){$('hcShadowRange').value=n;for(let cam=0;cam<4;cam++)$('hcShadowRange'+cam).value=n;$('hcShadowPerCam').checked=false;$('hcShadowAll').hidden=false;$('hcShadowCams').hidden=true;hcShadowPvSchedule()}}});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&hcShadowPv.open&&!document.querySelector('dialog[open]')){e.preventDefault();e.stopImmediatePropagation();hcShadowPvClose()}},true);
// ---- 추적 일괄 교체 ----
// 마지막으로 클릭한 카메라의 마법봉 결과(노란 영역)를 시드로, SAM3 트래커가 클릭한 프레임에서 앞뒤로 따라갑니다.
// 일괄 프레임 구간(비우면 전체)의 이 카메라 손/물체 마스크를 기존 마스크가 있어도 모두 새 결과로 교체합니다
// (추적 결과가 빈 프레임은 빈 마스크로). 이전 마스크는 워커 edit_history에 보관됩니다.
// forward=true: 클릭한 프레임부터 구간 끝까지만(정방향) 교체합니다. 이전 프레임은 그대로 둡니다.
async function hcTrackRun(forward,auto=false){
 if(hcBatch.running||hcEdit.saving||hcBusy)return;
 const blocked=hcEditBlocked();if(blocked){hcWandMessage(blocked,true);return}
 const e=hcWandEntry();
 if(e?.wand?.busy&&!await hcWandSettle(e,'일괄 교체')){hcWandMessage('마법봉 결과가 바뀌었습니다. 노란 결과를 확인한 뒤 다시 눌러 주세요.',true);return}
 if(!e?.wand?.mask){hcWandMessage('먼저 품질이 나쁜 프레임에서 마법봉으로 대상을 클릭해 노란 결과를 확인하세요. 그 결과를 시드로 추적합니다.',true);return}
 const body=hcWandRequestBody(e),obj=e.obj,path=hcPath,token=hcToken,episode=hcMeta.episode,objName=obj===0?'물체':hcMeta?.hand_sides?(hcSide()==='left'?'왼손':'오른손'):'손';  // 양손: 고른 손만 교체
 // 마법봉 결과를 만든 뒤 대상을 바꿨다면 진행하지 않습니다(대상 전환 시 점이 지워지지만 한 번 더 확인).
 if(String(obj)!==$('hcEditObj').value){hcWandMessage('마스크 수정 대상이 바뀌었습니다. 지금 대상으로 마법봉을 다시 클릭하세요.',true);return}
 const range=hcBatchRange(),to=range[1],from=forward?body.frame:range[0],label=forward?'현재 프레임 이후 일괄 교체':'전체 프레임 일괄 교체';
 if(body.frame<range[0]&&!forward||body.frame>to){hcWandMessage('클릭한 프레임('+(body.frame+1)+')이 일괄 프레임 구간('+(range[0]+1)+'~'+(to+1)+') 안에 있어야 합니다.',true);return}
 if(!auto&&!await hcAsk(label,'카메라 '+(body.cam+1)+' · '+objName+' 마스크 '+label+'\n(마스크 수정 대상: '+objName+' — 다른 대상의 마스크는 바뀌지 않습니다)\n\n프레임 '+(body.frame+1)+'의 마법봉 결과(노란 영역)를 시작점으로 SAM3가 '+(forward?'다음 프레임들을':'앞뒤 프레임을')+' 따라가며, 프레임 '+(from+1)+'~'+(to+1)+'('+(to-from+1)+'개)의 '+objName+' 마스크를 모두 새 결과로 바꿉니다.'+(forward&&from>0?' 프레임 1~'+from+'은 바꾸지 않습니다.':'')+'\n\n· 기존 마스크가 있어도 교체합니다. 추적에서 '+objName+'이 안 보인 프레임은 빈 마스크가 됩니다.\n· 이전 마스크는 수정 이력에 보관됩니다.\n· 프레임 수에 따라 수십 초~몇 분 걸립니다.'+(hcApproved()?'\n· 저장하면 기존 승인이 해제되고 다시 검수해야 합니다.':'')))return;
 if(!await hcEditResolve(label))return;
 if(!hcMeta||hcMeta.episode!==episode||hcBatch.running)return;
 hcBatch.running=true;hcBatch.leaveOk=false;hcBatch.track=true;hcEmptyNav.stop=true;hcStop();hcEditReset();hcEdit.saving=true;hcEditControls();
 const headers={'Content-Type':'application/json','X-CSRF-Token':token};let job=null,summary='',error=false;
 try{
  hcWandMessage(label+' · 시작하는 중…'+(hcEdit.wandLoaded?'':' 처음 한 번은 모델을 불러오느라 5~10초 걸립니다.'));
  // 양손: 교체할 손을 먼저 남깁니다(워커가 이 손만 교체하고 다른 손은 그대로 둠).
  const side=obj===1&&hcMeta?.hand_sides?hcSide():null;
  if(side)await hcRequest(path+'/edit',{method:'POST',headers,body:JSON.stringify({op:'track_side',cam:body.cam,obj,side})});
  job=await hcRequest(path+'/wand/track',{method:'POST',headers,body:JSON.stringify({...body,obj,from,to,...(side?{side}:{})})});
  for(;;){
   await new Promise(r=>setTimeout(r,1500));
   job=await hcRequest(path+'/wand/track/'+encodeURIComponent(job.id));
   if(job.state==='tracking'){const pg=job.progress||{};hcWandMessage(label+' · 카메라 '+(body.cam+1)+' '+objName+' · '+(pg.phase==='seed'||pg.phase==='load'?'시드 만드는 중…':'추적 중 '+(pg.done||0)+'/'+(pg.total||'?')+' 프레임'));continue}
   if(job.state==='applying'){hcWandMessage(label+' · 마스크 저장 중…');continue}
   break;
  }
  if(job.state==='done'){
   const r=job.result||{},t=job.track||{};
   summary=label+' 완료 · 카메라 '+(body.cam+1)+' '+objName+' · 프레임 '+(from+1)+'~'+(to+1)+' 중 교체 '+(r.changed||0)+'개'+(r.unchanged?' · 같아서 그대로 '+r.unchanged+'개':'')+((t.empty||[]).length?' · '+objName+'이 안 보여 빈 마스크 '+t.empty.length+'개':'')+' · 결과를 넘겨 보며 확인하세요.';
  }else{summary=label+' 실패: '+(job.error||job.state);error=true}
 }catch(err){summary=label+' 실패: '+err.message;error=true}
 finally{delete hcEmptyNav.lists[obj];hcBatch.running=false;hcBatch.track=false;hcEdit.saving=false;hcEdit.wandLoaded=true}
 if(hcMeta&&hcMeta.episode===episode){
  try{const meta=await hcRequest(path);if(meta&&hcMeta&&meta.episode===episode)hcMeta=meta}catch(_){}
  hcImageRev++;await hcShowFrame(hcFrame,true);hcEnable();if(typeof loadJobs==='function')loadJobs();
 }
 hcEditControls();hcWandMessage(summary,error);
}
// ---- 클릭 후 바로 실행 ----
// '클릭 후 바로 실행'을 고르면 마법봉으로 포함할 곳을 클릭했을 때 노란 결과 확인·버튼·확인창 없이,
// 분할이 끝나는 대로 고른 일괄 작업(빈 마스크 채우기 / 전체 프레임 교체 / 현재 프레임 이후만 교체)을 시작합니다.
// '기본값으로'를 켜 두면 고른 값을 이 브라우저에 저장해 다음에 검수 화면을 열 때도 그대로 씁니다.
const HC_BATCH_AUTO_KEY='kaistHcBatchAuto',HC_BATCH_AUTO_NAMES={empty:'빈 마스크 프레임만 채우기',all:'전체 프레임 교체',forward:'현재 프레임 이후만 교체'};
function hcBatchAutoMode(){const v=$('hcBatchAuto').value;return HC_BATCH_AUTO_NAMES[v]?v:'off'}
function hcBatchAutoSave(){
 try{if($('hcBatchAutoDefault').checked)localStorage.setItem(HC_BATCH_AUTO_KEY,$('hcBatchAuto').value);else localStorage.removeItem(HC_BATCH_AUTO_KEY)}catch(_){}
}
function hcBatchAutoShow(){
 const mode=hcBatchAutoMode();$('hcBatchAuto').classList.toggle('hcBatchAutoOn',mode!=='off');
 if(mode!=='off')hcWandMessage('클릭 후 바로 실행: '+HC_BATCH_AUTO_NAMES[mode]+' · 마법봉으로 대상을 클릭하면 결과 확인 없이 바로 시작합니다.');
}
(()=>{let saved=null;try{saved=localStorage.getItem(HC_BATCH_AUTO_KEY)}catch(_){}
 if(saved&&HC_BATCH_AUTO_NAMES[saved]){$('hcBatchAuto').value=saved;$('hcBatchAutoDefault').checked=true}
 else if(saved==='off')$('hcBatchAutoDefault').checked=true;
 $('hcBatchAuto').classList.toggle('hcBatchAutoOn',hcBatchAutoMode()!=='off');
})();
$('hcBatchAuto').onchange=()=>{hcBatchAutoSave();hcBatchAutoShow()};
$('hcBatchAutoDefault').onchange=hcBatchAutoSave;
async function hcBatchAutoRun(e){
 const mode=hcBatchAutoMode();if(mode==='off'||!e?.wand||e.wand.autoQueued)return;
 if(hcBatch.running||hcEdit.saving||hcBusy)return;
 const w=e.wand;w.autoQueued=true;
 hcWandMessage('클릭 후 바로 실행 · '+HC_BATCH_AUTO_NAMES[mode]+' · 분할이 끝나는 대로 시작합니다…');
 // 분할 중에 점을 더 찍으면 마지막 결과까지 기다립니다.
 try{while(w.busy)await w.done}catch(_){}
 if(hcEdit.cams[e.cam]!==e||e.wand!==w||hcBatchAutoMode()!==mode)return;
 if(!w.mask)return;  // 분할 실패: 이유는 이미 표시했습니다.
 if(mode==='empty')await hcBatchRun(true);
 else await hcTrackRun(mode==='forward',true);
}
