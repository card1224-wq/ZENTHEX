'use strict';
const el=id=>document.getElementById(id);
let inspection=null, flatInspection=null, restored=false, busy=false;
const session=()=>localStorage.getItem('zx_token');
const initialSession=session();
function reset(){flatInspection=null;el('flat-close').disabled=true;inspection=null;restored=false;el('restore').disabled=true;el('protect').disabled=true;el('result').textContent='다시 조회해 주세요.';}
['access','secret'].forEach(id=>el(id).addEventListener('input',reset));
window.addEventListener('storage',e=>{if(e.key==='zx_token'){reset();el('access').value='';el('secret').value='';}});
async function post(action,body){
 if(!session()||session()!==initialSession)throw Error('대표 계정으로 로그인한 후 페이지를 다시 여세요.');
 const r=await fetch('/api/finance/recovery/'+action,{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json','Authorization':'Bearer '+session()},body:JSON.stringify(body)});
 const d=await r.json().catch(()=>({detail:'서버 응답 형식을 확인하지 못했습니다.'}));
 if(!r.ok)throw Error(typeof d.detail==='string'?d.detail:'입력값 또는 서버 상태를 확인하세요.');return d;
}
function credentials(){const accessKey=el('access').value.trim(),secretKey=el('secret').value.trim();if(!accessKey||!secretKey)throw Error('Access Key와 Secret Key를 모두 입력해 주세요.');return {accessKey,secretKey};}
async function run(fn,resultId='result'){
 if(busy)return;
 busy=true;el('inspect').disabled=true;el('flat-inspect').disabled=true;
 el('message').textContent='조회 중입니다. 잠시 기다려 주세요.';
 el(resultId).textContent='조회 중입니다. 잠시 기다려 주세요.';
 try{await fn();}
 catch(e){const message=e.message||'조회에 실패했습니다. 다시 시도해 주세요.';el('message').textContent=message;el(resultId).textContent=message;}
 finally{if(el(resultId).textContent==='조회 중입니다. 잠시 기다려 주세요.')el(resultId).textContent=el('message').textContent;busy=false;el('inspect').disabled=false;el('flat-inspect').disabled=false;}
}
el('inspect').onclick=()=>run(async()=>{reset();inspection=await post('inspect',credentials());el('result').textContent=`종목: ${inspection.ticker}\n자동 대조한 체결·가용 수량: ${inspection.quantity}\n평균 체결가: ${inspection.averagePrice}원\n매수 대금: ${inspection.funds}원\n매수 수수료: ${inspection.buyFee}원\n수수료 포함 원가: ${inspection.entryCost}원\n주문 상태: ${inspection.orderState}\n과거 최고가: 복원 불가`;el('restore').disabled=false;el('message').textContent='업비트 체결량과 현재 가용 수량이 일치합니다. 수량은 자동 조회했으며 주문과 엔진은 변경하지 않았습니다.';});
el('restore').onclick=()=>run(async()=>{if(!inspection)return;if(!confirm('조회한 보유분을 엔진에 복구합니다. 신규 주문 없이 정지 상태를 유지할까요?'))return;await post('restore',{...credentials(),inspectionId:inspection.inspectionId,accepted:true});restored=true;el('protect').disabled=false;el('restore').disabled=true;el('message').textContent='보유분 복구 완료. 엔진은 정지 상태입니다. 자동 보호는 아직 시작하지 않았습니다.';});
el('protect').onclick=()=>run(async()=>{if(!restored)return;for(const id of ['start','drop','stop'])if(!el(id).value.trim())throw Error('추적 시작·하락폭·손절 기준을 모두 입력하세요.');const a=Number(el('start').value),b=Number(el('drop').value),c=Number(el('stop').value);if(![a,b,c].every(Number.isFinite)||a<=0||b<0.15||b>=a||c>=0||c< -50)throw Error('하락폭은 시작 수익률보다 작게, 손절은 음수로 입력하세요.');if(!confirm(`추적 시작 +${a}%, 최고 수익률 대비 ${b}%p 하락 또는 손절 ${c}% 조건으로 실제 자동 매도를 허용합니다. 현재 조건에 따라 곧 매도될 수도 있습니다. 새 매수·재진입은 하지 않습니다. 시작할까요?`))return;await post('protect',{trailingStartYield:1+a/100,trailingDropPct:b/100,stopLossYield:1+c/100,accepted:true});el('protect').disabled=true;el('access').value='';el('secret').value='';el('message').textContent='보유분 자동 매도 감시를 시작했습니다. 트레이딩 화면에서 HOLDING 상태를 확인하세요. 오류가 나면 자동 보호가 중지될 수 있습니다.';});

el('flat-inspect').onclick=()=>run(async()=>{reset();flatInspection=await post('flat/inspect',credentials());el('flat-result').textContent=`종목: ${flatInspection.ticker}\n현재 보유·잠긴 수량: 0\n미체결·예약 주문: 없음\n매수 주문: 종결 확인\n외부 정리 손익: 미확정 · 자동매매 성적 제외`;el('flat-close').disabled=false;el('message').textContent='조회만 완료했습니다. 원본 기록과 엔진은 변경하지 않았습니다.';},'flat-result');
el('flat-close').onclick=()=>run(async()=>{if(!flatInspection)return;if(!confirm('거래소에 다시 조회해 보유 0·미체결 없음을 확인한 뒤 원본 기록을 보관하고 복구 잠금을 정리합니다. 매매는 실행하지 않고 정지를 유지합니다. 진행할까요?'))return;const result=await post('flat/close',{...credentials(),inspectionId:flatInspection.inspectionId,accepted:true});reset();el('access').value='';el('secret').value='';el('message').textContent=result.message;el('flat-result').textContent=result.message;},'flat-result');
