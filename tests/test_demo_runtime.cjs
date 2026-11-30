'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const base=path.resolve(__dirname,'..');
const source=fs.readFileSync(path.join(base,'static/demo-api.js'),'utf8');
const seed=JSON.parse(fs.readFileSync(path.join(base,'dist/static/demo-seed.json'),'utf8'));
function memory(){const map=new Map();return {getItem:k=>map.get(k)??null,setItem:(k,v)=>map.set(k,String(v)),removeItem:k=>map.delete(k),map};}
function locks(){let queue=Promise.resolve();return {request:(name,fn)=>{const result=queue.then(()=>fn());queue=result.catch(()=>{});return result;}};}
function browser(options={}){let calls=0;const context={URL,Date,console,document:{addEventListener(){}},navigator:options.locks?{locks:options.locks}:{},localStorage:options.localStorage||memory(),sessionStorage:memory(),fetch:async()=>{calls++;if(options.failFirst&&calls===1)throw Error('network failed');return {ok:true,json:async()=>JSON.parse(JSON.stringify(seed))};}};vm.createContext(context);vm.runInContext(source,context);return {...context,calls:()=>calls,api:context.BOVIID_STATIC_API};}
const post=(b,p,data={})=>b.api(p,{method:'POST',body:JSON.stringify(data)});
test('seed load failure can be retried without reloading the page',async()=>{const b=browser({failFirst:true});await assert.rejects(b.api('/api/config'),/network failed/);assert.equal((await b.api('/api/config')).synthetic,true);await b.api('/api/config');assert.equal(b.calls(),2);});
test('Web Locks merge writes from tabs with independent roles and reject stale versions',async()=>{
 const shared=memory(),lock=locks(),a=browser({locks:lock,localStorage:shared}),b=browser({locks:lock,localStorage:shared});
 await Promise.all([post(a,'/api/demo-login',{role:'operator'}),post(b,'/api/demo-login',{role:'zootechnician'})]);
 const day=new Date().toISOString().slice(0,10);
 const [milk,movement]=await Promise.all([post(a,'/api/animals/1/events',{kind:'milk',event_date:day,data:{'Milk (kg)':29.12345}}),post(b,'/api/animals/1/events',{kind:'movement',event_date:day,data:{Куда:'Проверка двух вкладок'}})]);
 assert.notEqual(milk.id,movement.id);const d=await b.api('/api/animals/1');assert.ok(d.events.some(e=>e.id===milk.id));assert.ok(d.events.some(e=>e.id===movement.id));
 assert.equal((await a.api('/api/session')).user.role,'operator');assert.equal((await b.api('/api/session')).user.role,'zootechnician');
 await post(b,'/api/animals/1/update',{expected_revision:d.animal.revision,reason:'Проверка конкурентной правки',fields:{name:'Новое имя'}});
 await assert.rejects(post(b,'/api/animals/1/update',{expected_revision:d.animal.revision,reason:'Устаревшая правка',fields:{name:'Потерянное имя'}}),e=>e.status===409);
});
test('without Web Locks each tab uses explicitly isolated session storage',async()=>{
 const shared=memory(),a=browser({localStorage:shared}),b=browser({localStorage:shared});assert.equal((await a.api('/api/config')).storage,'tab');await post(a,'/api/demo-login',{role:'operator'});await post(b,'/api/demo-login',{role:'manager'});
 const count=(await b.api('/api/overview')).counts.events;await post(a,'/api/animals/1/events',{kind:'milk',event_date:new Date().toISOString().slice(0,10),data:{'Milk (kg)':29.321}});assert.equal((await b.api('/api/overview')).counts.events,count);assert.equal(shared.map.size,0);
});
test('read errors and corrupt saved JSON do not replace persisted data',()=>{
 const context={URL};vm.createContext(context);vm.runInContext(source,context);const storage=memory();storage.setItem('boviid.synthetic.v2','{broken');assert.throws(()=>new context.BoviIDDemoStore(seed,storage),/повреждены/);assert.equal(storage.getItem('boviid.synthetic.v2'),'{broken');let writes=0;assert.throws(()=>new context.BoviIDDemoStore(seed,{getItem(){throw Error('blocked');},setItem(){writes++;}}),/чтение/);assert.equal(writes,0);
});
