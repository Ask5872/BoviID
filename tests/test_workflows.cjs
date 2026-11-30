'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../static/workflows.js'),'utf8');
const plain=value=>JSON.parse(JSON.stringify(value));
function setup(){
 const output={innerHTML:''},form={},reason={value:'Проверено по исходному журналу'},confirm={checked:true},calls=[];
 const sandbox={Date,Map,Set,state:{user:{role:'manager'},tab:'import'},h:v=>String(v??''),num:v=>v,fieldLabel:v=>v,display:v=>String(v??''),toast:()=>{},
  $:selector=>selector==='#import-result'?output:selector==='#import-decision'?(output.innerHTML.includes('id="import-decision"')?form:null):selector==='#import-reason'?reason:selector==='#import-confirm'?confirm:null,
  $$:()=>[],bindMutation:(_,handler)=>{sandbox.handler=handler;},api:async(url,options)=>{calls.push({url,body:JSON.parse(options.body)});return sandbox.response;}};
 vm.createContext(sandbox);vm.runInContext(source,sandbox);return {sandbox,output,form,reason,confirm,calls};
}
test('duplicate conflicts expose API-provided old IDs and incoming coordinates without change rows',()=>{
 const {sandbox:s}=setup(),model=s.importDecisionModel({changes:[],conflicts:[{code:'duplicate_count_changed',source_sheet:'Перемещения',old_sources:['old-one','old-two'],new_rows:['Перемещения!8']}]});
 assert.deepEqual(plain(model.old.map(row=>row.id)),['old-one','old-two']);
 assert.equal(model.incoming[0].key,'Перемещения!8');
 assert.deepEqual(plain(s.importDecisionPayload(model,{'Перемещения!8':'old-two'},[])),{row_mappings:{'Перемещения!8':'old-two'},keep_missing:[]});
});
test('mapping direction is new coordinate to old ID; mapped rows are excluded from keep_missing',()=>{
 const {sandbox:s}=setup(),model=s.importDecisionModel({changes:[{action:'keep_missing',source_record_id:'old',source_sheet:'Отёлы',source_row:2},{action:'add',source_record_id:'new',source_sheet:'Отёлы',source_row:7}]});
 assert.deepEqual(plain(s.importDecisionPayload(model,{'Отёлы!7':'old'},['old'])),{row_mappings:{'Отёлы!7':'old'},keep_missing:[]});
 model.incoming.push({key:'Отёлы!9',source_sheet:'Отёлы',source_row:9});
 assert.throws(()=>s.importDecisionPayload(model,{'Отёлы!7':'old','Отёлы!9':'old'},[]),/двумя/);
 assert.throws(()=>s.importDecisionPayload(model,{'Другой лист!7':'old'},[]),/того же листа/);
});
test('can_apply false never renders or calls application even with empty conflicts',()=>{
 const {sandbox:s,output,calls}=setup();s.renderImportPlan({can_apply:false,conflicts:[],changes:[],counts:{}});
 assert.ok(!output.innerHTML.includes('id="import-confirm"'));assert.equal(s.handler,undefined);assert.equal(calls.length,0);
});
test('apply sends the reviewed revision, and a returned plan needs a fresh confirmation',async()=>{
 const {sandbox:s,calls,output,confirm}=setup();s.response={applied:false,plan_id:'replacement',expected_revision:8,can_apply:true,changes:[],conflicts:[]};
 s.renderImportPlan({plan_id:'reviewed',expected_revision:7,can_apply:true,changes:[],conflicts:[]});
 await s.handler();assert.equal(calls.length,1);assert.equal(calls[0].url,'/api/import/apply');assert.equal(calls[0].body.expected_revision,7);
 assert.match(output.innerHTML,/подтверждаю применение/);assert.doesNotMatch(output.innerHTML,/План применён/);
 confirm.checked=false;await assert.rejects(s.handler(),/Подтвердите/);assert.equal(calls.length,1);
});
test('quality dates and numeric values preserve valid source formats without rolling invalid dates',()=>{
 const {sandbox:s}=setup();assert.equal(s.workflowDate('28.11.2026'),'2026-11-28');assert.equal(s.workflowDate('2026-11-28T00:00:00'),'2026-11-28');
 assert.equal(s.workflowDate('31.02.2026'),'');assert.equal(s.workflowFieldValue('32,4','number'),'32.4');assert.throws(()=>s.workflowReason('  abc  '),/5 символов/);
 s.state.user.role='zootechnician';assert.equal(s.qualityMayResolve({status:'superseded',source_sheet:'Перемещения'}),false);
});
