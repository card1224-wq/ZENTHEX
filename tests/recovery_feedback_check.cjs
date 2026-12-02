'use strict';
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
function page({token='test-session',failure=null}={}){
  const elements=new Map(),calls=[];
  function el(id){if(!elements.has(id))elements.set(id,{value:'',textContent:'',disabled:false,addEventListener(){}});return elements.get(id);}
  el('access').value='fake-access';el('secret').value='fake-secret';
  const context={document:{getElementById:el},localStorage:{getItem:()=>token},
    window:{addEventListener(){}},confirm:()=>true,
    fetch:async(url,options)=>{calls.push(url);return {ok:!failure,json:async()=>failure?{detail:failure}:{ticker:'KRW-TRUMP',quantity:0,inspectionId:'proof',ordersSubmitted:false,message:'정리 완료 · 정지 유지'}};}};
  vm.createContext(context);vm.runInContext(fs.readFileSync('static/recovery.js','utf8'),context);
  return {el,calls};
}
(async()=>{
  for(const button of ['inspect','flat-inspect']){
    const target=button==='inspect'?'result':'flat-result';
    const test=page({failure:'매수 주문 대조 오류'});
    await test.el(button).onclick();
    assert.equal(test.el(target).textContent,'매수 주문 대조 오류');
    assert.equal(test.el('message').textContent,'매수 주문 대조 오류');
    assert.equal(test.el(button).disabled,false);
    assert.equal(test.calls.length,1);
  }
  const loggedOut=page({token:null});await loggedOut.el('flat-inspect').onclick();
  assert.match(loggedOut.el('flat-result').textContent,/로그인/);assert.equal(loggedOut.calls.length,0);
  const missing=page();missing.el('access').value='';await missing.el('flat-inspect').onclick();
  assert.match(missing.el('flat-result').textContent,/모두 입력/);assert.equal(missing.calls.length,0);
  const success=page();await success.el('flat-inspect').onclick();
  assert.match(success.el('flat-result').textContent,/현재 보유/);assert.equal(success.el('flat-close').disabled,false);
  await success.el('flat-close').onclick();
  assert.equal(success.el('flat-result').textContent,'정리 완료 · 정지 유지');
  assert.equal(success.el('access').value,'');assert.equal(success.el('secret').value,'');
  assert.deepEqual(success.calls,['/api/finance/recovery/flat/inspect','/api/finance/recovery/flat/close']);
  console.log('Recovery feedback checks passed: local errors, login, missing keys, flat confirmation; mocked requests only');
})().catch(error=>{console.error(error);process.exitCode=1;});
