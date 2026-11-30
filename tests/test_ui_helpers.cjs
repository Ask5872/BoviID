'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const code=fs.readFileSync(path.join(__dirname,'../static/app.js'),'utf8').replace(/\nstart\(\);\s*$/,'');
const context={document:{addEventListener(){}},window:{addEventListener(){}}};
vm.createContext(context);vm.runInContext(code,context,{filename:'app.js'});

test('spreadsheet dates and localized numbers remain editable without losing values',()=>{
 assert.equal(context.formValue('date','2026-05-01T00:00:00'),'2026-05-01');
 assert.equal(context.formValue('date','2.5.2026'),'2026-05-02');
 assert.equal(context.formValue('date','2026-02-30'),'');
 assert.equal(context.formValue('date','31.04.2026'),'');
 assert.ok(context.fieldsHTML('insemination',{'Бык':'B-1','Дата УЗИ':'2026-02-30'}).includes('data-keep-original="true"'));
 assert.equal(context.formValue('number','1 234,50'),'1234.5');
 assert.equal(context.formValue('number',0),'0');
 assert.equal(context.formValue('number',null),'');
 const html=context.fieldsHTML('insemination',{'Бык':'B-1','Дата УЗИ':'2026-05-01T00:00:00'});
 assert.ok(html.includes('value="2026-05-01"'));
});

test('correction preserves an unparsed original instead of silently clearing it',()=>{
 const html=context.fieldsHTML('insemination',{'Бык':'B-1','Дата УЗИ':'уточнить у специалиста'});
 assert.ok(html.includes('data-keep-original="true"'));
 const form={querySelectorAll(){return[
  {dataset:{key:'Дата УЗИ',keepOriginal:'true'},value:'',type:'date'},
  {dataset:{key:'Бык'},value:'B-2',type:'text'},
 ];}};
 const result=context.readEventData(form,{'Дата УЗИ':'уточнить у специалиста','Бык':'B-1',_normalized:{date:null}});
 assert.equal(result['Дата УЗИ'],'уточнить у специалиста');assert.equal(result['Бык'],'B-2');
 assert.equal(result._normalized,undefined);
});

test('explicitly clearing a recognized optional field remains possible and zero remains numeric',()=>{
 const form={querySelectorAll(){return[
  {dataset:{key:'Fat (%)'},value:'',type:'number'},
  {dataset:{key:'Milk (kg)'},value:'0',type:'number'},
 ];}};
 const result=context.readEventData(form,{'Fat (%)':3.8,'Milk (kg)':25});
 assert.equal(result['Fat (%)'],null);assert.equal(result['Milk (kg)'],0);
});
