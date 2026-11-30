'use strict';
// Run: node --test tests/test_demo_api.cjs
// No browser, network, filesystem mutations, or private dataset required.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const project = path.resolve(__dirname, '..');
const seed = JSON.parse(fs.readFileSync(path.join(project, 'dist/static/demo-seed.json'), 'utf8'));
const sandbox = {URL};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(project, 'static/demo-api.js'), 'utf8'), sandbox, {filename:'demo-api.js'});
const DemoStore = sandbox.BoviIDDemoStore;
const NOW = Date.UTC(2026,10,28);
const DAY = '2026-11-28';
const EIGHT_HOURS = 8 * 3600 * 1000;
const plain = value => JSON.parse(JSON.stringify(value));
const roleRead = {
 manager:['insemination','calving','milk','treatment','vaccination','movement','exit'],
 vet:['insemination','calving','milk','treatment','vaccination','movement','exit'],
 zootechnician:['insemination','calving','milk','movement','exit'],
 operator:['milk','movement'],
};
const roleWrite = {manager:[],vet:['treatment','vaccination'],zootechnician:['insemination','calving','movement','exit'],operator:['milk']};
const samples = {
 insemination:{'Бык':'DEMO-TEST-BULL','Техник':'Демонстрационный техник'},
 calving:{'№ лактации':3,'Ход отёла':'Учебный пример'},
 milk:{'Milk (kg)':31.234,'Fat (%)':3.8,'Protein (%)':3.3,'SCC (x1000/ml)':100,DIM:230},
 treatment:{'Диагноз':'Учебная запись','Препарат':'Демо-препарат','Курс, дн.':3,'Ожидание по молоку, дн.':2},
 vaccination:{'Мероприятие':'Учебное мероприятие','Препарат / метод':'Демо-метод'},
 movement:{'Откуда':'Дойное 1','Куда':'Тестовая группа','Основание':'Проверка сценария'},
 exit:{'Вид выбытия':'Продажа','Причина':'Учебная запись'},
};

function memoryStorage(){
 const values=new Map();
 return {values,getItem:key=>values.has(key)?values.get(key):null,setItem:(key,value)=>values.set(key,String(value)),removeItem:key=>values.delete(key)};
}
function make(options={}){
 const storage=options.storage||memoryStorage();
 const time=options.time||{now:NOW};
 const store=new DemoStore(options.seed||seed,storage,()=>time.now);
 return {store,storage,time};
}
function post(store,route,body={}){return store.request(route,{method:'POST',body:JSON.stringify(body)});}
function login(store,role='manager'){return post(store,'/api/demo-login',{role});}
function add(store,kind,data=samples[kind],id=1,eventDate=DAY){return post(store,`/api/animals/${id}/events`,{kind,event_date:eventDate,data});}
function isolatedSeed(){const local=plain(seed);local.animals=[{...local.animals[0],source_group:'Дойное 1'}];local.events=[];local.quality=[];local.quarantine=[];return local;}
function csvRows(csv){
 const rows=[];let row=[],cell='',quoted=false;
 for(let i=csv.charCodeAt(0)===0xfeff?1:0;i<csv.length;i++){
  const c=csv[i];
  if(c==='"'){if(quoted&&csv[i+1]==='"'){cell+='"';i++;}else quoted=!quoted;}
  else if(c===';'&&!quoted){row.push(cell);cell='';}
  else if(c==='\r'&&csv[i+1]==='\n'&&!quoted){row.push(cell);rows.push(row);row=[];cell='';i++;}
  else cell+=c;
 }
 row.push(cell);rows.push(row);return rows;
}

test('public configuration and metadata are explicitly synthetic; no role is selected implicitly',()=>{
 const {store}=make();const config=store.request('/api/config');
 assert.equal(config.public_demo,true);assert.equal(config.storage,'browser');assert.equal(config.session_hours,8);
 assert.equal(config.import_available,false);assert.equal(config.as_of,seed.meta.as_of);
 assert.deepEqual(Object.keys(config.roles).sort(),Object.keys(roleRead).sort());
 assert.throws(()=>store.request('/api/session'),/Выберите роль/);
 assert.throws(()=>store.request('/api/animals'),/Выберите роль/);
 assert.throws(()=>new DemoStore({...seed,synthetic:false},memoryStorage(),()=>NOW),/искусственные/);
 login(store);const overview=store.request('/api/overview');
 assert.deepEqual(plain(overview.meta),seed.meta);
 assert.equal(overview.counts.animals,seed.animals.length);assert.equal(overview.counts.events,seed.events.length);
 assert.equal(overview.groups.reduce((sum,g)=>sum+g.count,0),overview.counts.active);
 assert.equal(overview.counts.quarantine,seed.quarantine.length);
});

test('all four roles have the documented read and write restrictions',()=>{
 for(const role of Object.keys(roleRead)){
  const {store}=make();login(store,role);
  assert.equal(store.request('/api/session').user.role,role);
  for(const animal of seed.animals){
   const detail=store.request(`/api/animals/${animal.id}`);
   assert.deepEqual(plain(detail.permissions),roleWrite[role]);
   assert.ok(detail.events.every(event=>roleRead[role].includes(event.kind)),`${role}: inaccessible event returned`);
  }
  assert.ok(store.request('/api/overview').recent.every(event=>roleRead[role].includes(event.kind)));
  if(role==='manager')assert.ok(Array.isArray(store.request('/api/audit').items));
  else assert.throws(()=>store.request('/api/audit'),/недоступно/);
  if(role==='operator')assert.throws(()=>store.request('/api/quality'),/недоступно/);
  else assert.ok(Array.isArray(store.request('/api/quality').items));
  if(['manager','zootechnician'].includes(role))assert.ok(store.csv().startsWith('\uFEFF'));
  else assert.throws(()=>store.csv(),/недоступно/);
  assert.throws(()=>post(store,'/api/import',{}),/локальной серверной версии/);
  assert.throws(()=>post(store,'/api/login',{}),/локальной серверной версии/);
  for(const kind of Object.keys(samples)){
   const isolated=make({seed:isolatedSeed()}).store;login(isolated,role);
   if(roleWrite[role].includes(kind))assert.equal(add(isolated,kind).kind,kind,`${role}: ${kind}`);
   else assert.throws(()=>add(isolated,kind),/недоступно/,`${role}: ${kind}`);
  }
 }
 const {store}=make();assert.throws(()=>login(store,'administrator'),/Неизвестная роль/);
});

test('a reconstructed store restores the same role, manual event, and audit from its storage',()=>{
 const {store,storage,time}=make();login(store,'operator');const event=add(store,'milk');
 const restored=make({storage,time}).store;
 assert.equal(restored.request('/api/session').user.role,'operator');
 assert.ok(restored.request('/api/animals/1').events.some(item=>item.id===event.id));
 assert.equal(restored.request('/api/overview').counts.events,seed.events.length+1);
 login(restored,'manager');
 const entry=restored.request('/api/audit').items.find(item=>item.action==='Добавление события');
 assert.equal(entry.actor,'demo-operator');assert.equal(entry.details.event_id,event.id);
 assert.equal(entry.timestamp,'2026-11-28T00:00:00.000Z');
});

test('separate browser storage is isolated; logout preserves local edits but removes role',()=>{
 const a=make(),b=make();login(a.store,'operator');const event=add(a.store,'milk');
 assert.throws(()=>b.store.request('/api/session'),/Выберите роль/);login(b.store,'manager');
 assert.equal(b.store.request('/api/overview').counts.events,seed.events.length);
 assert.ok(!b.store.request('/api/animals/1').events.some(item=>item.id===event.id));
 post(a.store,'/api/logout');assert.throws(()=>a.store.request('/api/session'),/Выберите роль/);
 login(a.store,'manager');assert.equal(a.store.request('/api/overview').counts.events,seed.events.length+1);
 assert.equal(b.store.request('/api/audit').items.length,1);
});

test('session expires exactly at eight hours, including after reconstruction',()=>{
 const {store,storage,time}=make();login(store,'operator');add(store,'milk');
 time.now=NOW+EIGHT_HOURS-1;
 assert.equal(make({storage,time}).store.request('/api/session').user.role,'operator');
 time.now=NOW+EIGHT_HOURS;
 assert.throws(()=>store.request('/api/session'),/Выберите роль/);
 assert.throws(()=>make({storage,time}).store.request('/api/session'),/Выберите роль/);
 login(store,'manager');assert.equal(store.request('/api/overview').counts.events,seed.events.length);
 assert.equal(store.request('/api/audit').items.filter(item=>item.action==='Добавление события').length,0);
});

test('reset discards manual changes, role, and audit and restarts the eight-hour clock',()=>{
 const {store,storage,time}=make();login(store,'operator');add(store,'milk');time.now+=3600000;
 const result=post(store,'/api/demo-reset');assert.equal(result.reset,true);
 assert.throws(()=>store.request('/api/session'),/Выберите роль/);
 const resetState=JSON.parse([...storage.values.values()][0]);
 assert.equal(resetState.expires,time.now+EIGHT_HOURS);assert.equal(resetState.events.length,0);assert.equal(resetState.audit.length,0);
 login(store,'manager');assert.equal(store.request('/api/overview').counts.events,seed.events.length);
});

test('movement and exit update the passport, group counts, events, and audit',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'zootechnician');
 const before=store.request('/api/overview');const moved=add(store,'movement');
 const middle=store.request('/api/overview');
 assert.equal(store.request('/api/animals/1').animal.group,'Тестовая группа');
 assert.equal(middle.groups.find(g=>g.name==='Тестовая группа').count,1);
 assert.equal(middle.groups.some(g=>g.name==='Дойное 1'),false);
 assert.equal(middle.counts.events,before.counts.events+1);
 assert.equal(moved.source_sheet,'Ручной ввод');assert.equal(moved.source_row,null);assert.equal(moved.created_by,'demo-zootechnician');
 const exited=add(store,'exit');const after=store.request('/api/overview');
 assert.equal(after.counts.active,before.counts.active-1);assert.equal(after.counts.exited,before.counts.exited+1);
 assert.equal(after.counts.events,before.counts.events+2);assert.equal(after.groups.length,0);
 assert.equal(store.request('/api/animals/1').animal.status,'выбыл');
 login(store,'manager');const edits=store.request('/api/audit').items.filter(item=>item.action==='Добавление события');
 assert.equal(edits.length,2);assert.equal(edits[0].details.event_id,exited.id);assert.equal(edits[1].details.event_id,moved.id);
});

test('valid decimal commas and zero milk are kept as numbers; invalid events do not mutate data',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'operator');
 assert.equal(add(store,'milk',{'Milk (kg)':'31,5'}).data['Milk (kg)'],31.5);
 assert.equal(add(store,'milk',{'Milk (kg)':0}).data['Milk (kg)'],0);
 const before=store.request('/api/overview').counts.events;
 const bad=[
  ()=>add(store,'milk',{'Milk (kg)':151}),
  ()=>add(store,'milk',{'Milk (kg)':-1}),
  ()=>add(store,'milk',{'Milk (kg)':'нет значения'}),
  ()=>add(store,'milk',{'Milk (kg)':20,DIM:1.5}),
  ()=>add(store,'milk',{}),
  ()=>add(store,'milk',{'Milk (kg)':20},1,'2026-02-30'),
  ()=>add(store,'milk',{'Milk (kg)':20},1,'2026-11-29'),
  ()=>add(store,'milk',{'Milk (kg)':20},1,'2020-01-01'),
  ()=>add(store,'milk',{'Milk (kg)':31.5}),
 ];
 bad.forEach(check=>assert.throws(check));
 assert.equal(store.request('/api/overview').counts.events,before);
});

test('CSV has BOM, quoted delimiters/newlines, escaped quotes, and formula-prefix neutralization',()=>{
 const local=isolatedSeed();Object.assign(local.animals[0],{inventory:'=HYPERLINK("bad")',inj:'+1',name:'@SUM(1;2)',breed:'-2+3',source_group:'Группа "A";\r\nвторая строка'});
 const {store}=make({seed:local});login(store);const csv=store.csv(),rows=csvRows(csv);
 assert.equal(csv.charCodeAt(0),0xfeff);assert.equal(rows.length,2);assert.equal(rows[0].length,12);assert.equal(rows[1].length,12);
 assert.deepEqual([rows[1][1],rows[1][2],rows[1][4],rows[1][5]],['\'=HYPERLINK("bad")','\'+1',"'@SUM(1;2)","'-2+3"]);
 assert.equal(rows[1][9],'Группа "A";\r\nвторая строка');assert.ok(csv.includes('""bad""'));
 for(const prefix of ['=','+','@','-','\t','\r','\n']){
  const fixture=isolatedSeed();fixture.animals[0].name=prefix+'TEST';const current=make({seed:fixture}).store;login(current);
  assert.equal(csvRows(current.csv())[1][4],"'"+prefix+'TEST');
 }
});

test('passport escapes animal and event content, hides internal fields, and respects role reads',()=>{
 const local=isolatedSeed();local.animals[0].name='<img src=x onerror="x">';local.animals[0].inventory='"><script>alert(1)</script>';
 local.events=[
  {id:1,animal_id:1,kind:'milk',event_date:DAY,data:{'Milk (kg)':20,'<b>label</b>':'<script>event()</script>',_normalized:{hidden:'INTERNAL_ONLY'}},source_sheet:'<svg onload=x>',source_row:2},
  {id:2,animal_id:1,kind:'treatment',event_date:DAY,data:{Диагноз:'VET_ONLY','Препарат':'Демо','Курс, дн.':1,'Ожидание по молоку, дн.':1},source_sheet:'Ветжурнал',source_row:3},
 ];
 const {store}=make({seed:local});login(store,'operator');const operatorHTML=store.passport(1);
 assert.ok(operatorHTML.includes('&lt;img'));assert.ok(operatorHTML.includes('&lt;script&gt;event()&lt;/script&gt;'));
 assert.ok(operatorHTML.includes('&lt;b&gt;label&lt;/b&gt;'));assert.ok(operatorHTML.includes('&lt;svg onload=x&gt;'));
 assert.ok(!operatorHTML.includes('<script>'));assert.ok(!operatorHTML.includes('<img '));
 assert.ok(!operatorHTML.includes('INTERNAL_ONLY'));assert.ok(!operatorHTML.includes('_normalized'));
 assert.ok(!operatorHTML.includes('VET_ONLY'));assert.ok(operatorHTML.includes('Искусственные данные'));
 login(store,'vet');assert.ok(store.passport(1).includes('VET_ONLY'));
});

test('lactations use the most recent prior calving and preserve unassigned control milk',()=>{
 const local=isolatedSeed();let id=0;
 const event=(kind,event_date,data)=>({id:++id,animal_id:1,kind,event_date,data,source_sheet:'Демонстрация',source_row:id+1});
 local.events=[event('milk','2024-01-01',{'Milk (kg)':10}),event('calving','2025-01-01',{'№ лактации':1}),event('milk','2025-02-01',{'Milk (kg)':20}),event('milk','2025-03-01',{'Milk (kg)':30}),event('calving','2026-01-01',{'№ лактации':2}),event('milk','2026-02-01',{'Milk (kg)':40}),event('milk','2026-03-01',{'Milk (kg)':50})];
 const {store}=make({seed:local});login(store,'manager');
 const lactations=store.request('/api/animals/1').lactations;
 const byNumber=Object.fromEntries(lactations.map(item=>[item.number,plain(item)]));
 assert.deepEqual(byNumber['Не определена'],{calving_event_id:null,start_date:null,number:'Не определена',tests:1,avg_kg:10,max_kg:10});
 assert.deepEqual(byNumber['1'],{calving_event_id:2,start_date:'2025-01-01',number:'1',tests:2,avg_kg:25,max_kg:30});
 assert.deepEqual(byNumber['2'],{calving_event_id:5,start_date:'2026-01-01',number:'2',tests:2,avg_kg:45,max_kg:50});
});

test('tasks use the snapshot and expose only relevant checks for each role',()=>{
 const local=isolatedSeed();local.animals[0].inj=null;
 local.events=[{id:1,animal_id:1,kind:'treatment',event_date:'2026-11-27',data:{'Курс, дн.':3,'Ожидание по молоку, дн.':2},source_sheet:'Ветжурнал',source_row:2}];
 for(const role of Object.keys(roleRead)){
  const {store}=make({seed:local});login(store,role);const tasks=store.request('/api/tasks');
  assert.equal(tasks.as_of,DAY);
  assert.equal(tasks.items.some(item=>item.type==='identity'),['manager','zootechnician'].includes(role));
  const milk=tasks.items.find(item=>item.type==='milk_review');
  if(['manager','vet','operator'].includes(role)){assert.equal(milk.due_date,'2026-12-02');assert.match(milk.reason,/не разрешает сдачу молока/);}
  else assert.equal(milk,undefined);
 }
});

test('search, status/group filtering, and page boundaries operate on current animal records',()=>{
 const {store}=make();login(store);const active=store.request('/api/animals?status=active');
 assert.ok(active.items.every(item=>item.active));
 const found=store.request('/api/animals?q=DEMO-0001');assert.equal(found.total,1);assert.equal(found.items[0].id,1);
 const group=store.request('/api/animals?group='+encodeURIComponent('Дойное 1'));assert.ok(group.items.every(item=>item.group==='Дойное 1'));
 assert.equal(store.request('/api/animals?page=-10').page,1);
 const end=store.request('/api/animals?page=99999');assert.equal(end.page,end.pages);
 assert.equal(store.request('/api/animals?q=no-such-animal').total,0);
});

test('prototype property names cannot be selected as demonstration roles',()=>{
 const {store,storage}=make();login(store,'manager');
 const before=plain(store.state),persisted=[...storage.values.entries()];
 for(const role of ['constructor','toString','__proto__','valueOf','hasOwnProperty']){
  assert.throws(()=>login(store,role),/Неизвестная роль/);
  assert.equal(store.request('/api/session').user.role,'manager');
 }
 assert.deepEqual(plain(store.state),before);
 assert.deepEqual([...storage.values.entries()],persisted);
});

test('missing or expired role returns status 401, and logout remains available without a role',()=>{
 const {store,time}=make();
 const unauthorized=error=>error.status===401&&/Выберите роль/.test(error.message);
 assert.throws(()=>store.request('/api/session'),unauthorized);
 assert.throws(()=>store.request('/api/animals'),unauthorized);
 assert.equal(post(store,'/api/logout').ok,true);
 login(store,'operator');time.now+=EIGHT_HOURS;
 assert.throws(()=>store.request('/api/overview'),unauthorized);
 assert.throws(()=>store.request('/api/session'),unauthorized);
 assert.equal(post(store,'/api/logout').ok,true);
 assert.throws(()=>store.request('/api/session'),unauthorized);
});

test('a failed localStorage write rolls back the in-memory event and audit as well as persisted state',()=>{
 const storage=memoryStorage(),write=storage.setItem;let failWrites=false;
 storage.setItem=(key,value)=>{if(failWrites)throw Error('QuotaExceededError');write(key,value);};
 const {store,time}=make({storage});login(store,'operator');
 const before=plain(store.state),persisted=[...storage.values.entries()];
 failWrites=true;
 assert.throws(()=>add(store,'milk'),/не смог сохранить изменения/);
 assert.deepEqual(plain(store.state),before);
 assert.deepEqual([...storage.values.entries()],persisted);
 assert.equal(store.request('/api/overview').counts.events,seed.events.length);
 const reconstructed=make({storage,time}).store;
 assert.deepEqual(plain(reconstructed.state),before);
 assert.equal(reconstructed.request('/api/overview').counts.events,seed.events.length);
 failWrites=false;
 const saved=add(store,'milk');
 assert.equal(store.request('/api/overview').counts.events,seed.events.length+1);
 assert.equal(store.state.events.length,1);
 assert.equal(store.state.audit.filter(entry=>entry.action==='Добавление события').length,1);
 assert.equal(store.state.events[0].id,saved.id);
});

test('backdated exit rejects a later event and rolls back status, audit and revisions',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'operator');add(store,'milk',samples.milk,1,'2026-05-02');login(store,'zootechnician');
 const before=plain(store.state);
 assert.throws(()=>add(store,'exit',samples.exit,1,'2026-05-01'),error=>error.status===409);
 assert.deepEqual(plain(store.state),before);assert.equal(store.request('/api/animals/1').animal.status,'в стаде');
});

test('historical milk does not reactivate exited registry without an exit event',()=>{
 const local=isolatedSeed();local.animals[0].status='выбыл';const {store}=make({seed:local});login(store,'operator');
 const event=add(store,'milk',samples.milk,1,'2026-05-01');assert.equal(store.request('/api/animals/1').animal.status,'выбыл');
 post(store,`/api/events/${event.id}/correct`,{expected_revision:1,reason:'Сверка журнала',event_date:event.event_date,data:{'Milk (kg)':32}});
 assert.equal(store.request('/api/animals/1').animal.status,'выбыл');
});

test('repeated and invalid lactation numbers remain separate calving cycles',()=>{
 const local=isolatedSeed();local.events=[
  {id:1,animal_id:1,kind:'calving',event_date:'2024-01-01',data:{'№ лактации':2}},
  {id:2,animal_id:1,kind:'milk',event_date:'2024-02-01',data:{'Milk (kg)':20}},
  {id:3,animal_id:1,kind:'calving',event_date:'2025-01-01',data:{'№ лактации':2}},
  {id:4,animal_id:1,kind:'milk',event_date:'2025-02-01',data:{'Milk (kg)':40}},
  {id:5,animal_id:1,kind:'calving',event_date:'2026-01-01',data:{'№ лактации':0}},
  {id:6,animal_id:1,kind:'milk',event_date:'2026-02-01',data:{'Milk (kg)':25}},
  {id:7,animal_id:1,kind:'milk',event_date:'2026-03-01',data:{'Milk (kg)':100},is_void:1},
 ];
 const {store}=make({seed:local});login(store);const cycles=plain(store.request('/api/animals/1').lactations).sort((a,b)=>a.calving_event_id-b.calving_event_id);
 assert.deepEqual(cycles.map(c=>c.calving_event_id),[1,3,5]);assert.deepEqual(cycles.map(c=>c.avg_kg),[20,40,25]);assert.equal(cycles[2].number,'Не определена');
});

test('overdue tasks survive animal exit until vet review and reopen for corrected treatment',()=>{
 const local=isolatedSeed();local.animals[0].status='выбыл';local.events=[{id:1,animal_id:1,kind:'treatment',event_date:'2026-01-01',data:samples.treatment}];
 const {store}=make({seed:local});login(store,'vet');let task=store.request('/api/tasks').items[0];
 assert.equal(task.event_revision,1);assert.equal(task.review_status,'pending');assert.equal(task.overdue,true);assert.equal(task.due_date,'2026-01-06');
 post(store,'/api/tasks/1/review',{expected_revision:1,note:'Приватное заключение врача'});
 assert.equal(store.request('/api/tasks').items.length,0);assert.equal(store.request('/api/tasks?status=reviewed').items.length,1);
 login(store,'operator');assert.equal(store.request('/api/tasks?status=reviewed').items[0].note,null);
 assert.equal(store.request('/api/tasks?status=reviewed').items[0].review.note,null);
 assert.throws(()=>post(store,'/api/tasks/1/review',{expected_revision:1,note:'Попытка оператора'}),e=>e.status===403);
 login(store,'vet');post(store,'/api/events/1/correct',{expected_revision:1,reason:'Курс уточнён',event_date:'2026-01-01',data:{...samples.treatment,'Курс, дн.':4}});
 task=store.request('/api/tasks').items[0];assert.equal(task.event_revision,2);assert.equal(task.review_status,'pending');assert.equal(task.overdue,true);
});

test('event correction and void enforce role and optimistic revision and retain printable history',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'operator');const event=add(store,'milk',{'Milk (kg)':30});
 const payload={expected_revision:1,reason:'Измерение уточнено <source>',event_date:DAY,data:{'Milk (kg)':35}};
 login(store,'zootechnician');assert.throws(()=>post(store,`/api/events/${event.id}/correct`,payload),e=>e.status===403);
 login(store,'operator');const corrected=post(store,`/api/events/${event.id}/correct`,payload);assert.equal(corrected.revision,2);
 assert.throws(()=>post(store,`/api/events/${event.id}/correct`,payload),e=>e.status===409);
 post(store,`/api/events/${event.id}/void`,{expected_revision:2,reason:'Ошибочная запись'});
 const detail=store.request('/api/animals/1');assert.equal(detail.events[0].is_void,1);assert.equal(detail.events[0].history.length,2);assert.equal(detail.lactations.length,0);
 assert.equal(store.request('/api/overview').counts.events,0);const print=store.passport(1);assert.match(print,/Отменено/);assert.match(print,/Предыдущая версия/);assert.match(print,/&lt;source&gt;/);
});

test('animal creation and revision conflict preserve linked pedigree and foreign identifier',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'manager');assert.throws(()=>post(store,'/api/animals',{fields:{inventory:'NEW'}}),e=>e.status===403);
 login(store,'zootechnician');const a=post(store,'/api/animals',{fields:{inventory:'NEW',inj:'KZTNEW',foreign_identifier:'DE-NEW',birth_date:'2026-01-01',mother_animal_id:1}}).animal;
 assert.equal(store.request(`/api/animals/${a.id}`).animal.mother_record.id,1);
 const payload={expected_revision:1,reason:'Уточнено в паспорте',fields:{name:'Новая кличка'}};
 const updated=post(store,`/api/animals/${a.id}/update`,payload).animal;assert.equal(updated.revision,2);
 assert.throws(()=>post(store,`/api/animals/${a.id}/update`,payload),e=>e.status===409);
 assert.equal(store.request(`/api/animals/${a.id}`).animal.foreign_identifier,'DE-NEW');assert.equal(store.request(`/api/animals/${a.id}`).animal.history.length,1);
 assert.throws(()=>post(store,'/api/animals/1/update',{expected_revision:1,reason:'Попытка цикла',fields:{mother_animal_id:a.id,birth_date:null,arrival_date:null}}),e=>e.status===409);
});

test('calving creates child atomically; correction synchronizes birth and void requires explicit detach',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'zootechnician');
 const event=post(store,'/api/animals/1/events',{kind:'calving',event_date:'2026-05-01',data:samples.calving,child:{inventory:'CALF1',sex:'тёлка'}}),child=event.child;
 assert.equal(child.mother_animal_id,1);
 assert.throws(()=>post(store,`/api/animals/${child.id}/update`,{expected_revision:1,reason:'Изменение матери',fields:{mother_animal_id:null}}),e=>e.status===409);
 const corrected=post(store,`/api/events/${event.id}/correct`,{expected_revision:1,reason:'Дата рождения уточнена',event_date:'2026-05-02',data:{...samples.calving,'Инв. № телёнка':'WRONG'}});
 assert.equal(corrected.data['Инв. № телёнка'],'CALF1');let c=store.request(`/api/animals/${child.id}`).animal;
 assert.equal(c.birth_date,'2026-05-02');assert.equal(c.arrival_date,'2026-05-02');assert.equal(c.history.length,1);
 assert.throws(()=>post(store,`/api/events/${event.id}/void`,{expected_revision:2,reason:'Запись отменена'}),e=>e.status===409);
 post(store,`/api/events/${event.id}/void`,{expected_revision:2,reason:'Запись отменена',detach_child:true});
 c=store.request(`/api/animals/${child.id}`).animal;assert.equal(c.mother_animal_id,null);assert.equal(c.history.length,2);assert.ok(c.quality.some(q=>q.code==='voided_birth_link'));
});

test('failed child date correction and failed calving leave no partial child or audit mutation',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'zootechnician');
 const event=post(store,'/api/animals/1/events',{kind:'calving',event_date:'2026-05-01',data:samples.calving,child:{inventory:'CALF1'}});
 login(store,'vet');add(store,'vaccination',samples.vaccination,event.child.id,'2026-05-02');login(store,'zootechnician');
 const before=plain(store.state);
 assert.throws(()=>post(store,`/api/events/${event.id}/correct`,{expected_revision:1,reason:'Дата уточнена',event_date:'2026-05-03',data:samples.calving}),e=>e.status===409);
 assert.deepEqual(plain(store.state),before);
 assert.throws(()=>post(store,'/api/animals/1/events',{kind:'calving',event_date:'2026-06-01',data:samples.calving,child:{inventory:'CALF1'}}),e=>e.status===409);
 assert.deepEqual(plain(store.state),before);
});

test('reuse of an inventory number blocks overlapping birth edit and reversal of the earlier exit',()=>{
 const {store}=make({seed:isolatedSeed()});login(store,'zootechnician');const original=store.request('/api/animals/1').animal;
 const exit=add(store,'exit',samples.exit,1,'2025-01-01');
 const a=post(store,'/api/animals',{fields:{inventory:original.inventory,birth_date:'2025-01-02'}}).animal;
 assert.throws(()=>post(store,`/api/animals/${a.id}/update`,{expected_revision:1,reason:'Дата уточнена',fields:{birth_date:'2024-12-31'}}),e=>e.status===409);
 assert.throws(()=>post(store,`/api/events/${exit.id}/void`,{expected_revision:1,reason:'Отмена продажи'}),e=>e.status===409);
 assert.equal(store.request('/api/animals/1').animal.status,'выбыл');
});

test('quality filters distinguish information, open warning and resolved decision',()=>{
 const local=isolatedSeed();local.quality=[{id:1,animal_id:1,source_sheet:'Реестр',code:'notice',severity:'info',message:'Информация'},{id:2,animal_id:1,source_sheet:'Реестр',code:'conflict',severity:'warning',message:'Проверка'}];
 const {store}=make({seed:local});login(store,'zootechnician');assert.equal(store.request('/api/animals?needs_review=1').total,1);
 assert.equal(store.request('/api/quality?kind=issues&severity=warning').total,1);
 post(store,'/api/quality/issues/2/resolve',{expected_revision:1,reason:'Проверено по первичному реестру'});
 assert.equal(store.request('/api/animals?needs_review=1').total,0);
 assert.equal(store.request('/api/quality?kind=issues&severity=warning').total,0);assert.equal(store.request('/api/quality?kind=issues&status=resolved').total,1);
 assert.equal(store.request('/api/animals/1').animal.info_count,1);
});

test('quarantine decision is role-bound, idempotent and leaves original raw source intact',()=>{
 const local=isolatedSeed();local.quarantine=[{id:1,source_sheet:'Ветжурнал',source_row:2,reason:'Неоднозначный номер',raw:{'Дата':'01.05.2026',...samples.treatment}}];
 const {store}=make({seed:local});login(store,'zootechnician');const p={animal_id:1,expected_revision:1,reason:'Сверено по первичному документу',data:{'Курс, дн.':4}};
 assert.throws(()=>post(store,'/api/quarantine/1/resolve',p),e=>e.status===403);
 login(store,'vet');const first=post(store,'/api/quarantine/1/resolve',p);const second=post(store,'/api/quarantine/1/resolve',p);
 assert.equal(first.already_resolved,false);assert.equal(second.already_resolved,true);assert.equal(first.event_id,second.event_id);
 assert.equal(first.event.data['Курс, дн.'],4);assert.equal(first.event.data['Препарат'],samples.treatment['Препарат']);
 assert.equal(store.request('/api/overview').counts.events,1);assert.deepEqual(plain(store.seed.quarantine[0].raw),local.quarantine[0].raw);
 assert.equal(store.request('/api/quality?status=resolved').total,1);assert.equal(store.request('/api/quality?status=all&severity=warning').total,0);
});

test('source semantic duplicate normalizes ultrasound dates and rejects repeat entry',()=>{
 const local=isolatedSeed();local.events=[{id:1,animal_id:1,kind:'insemination',event_date:'2026-04-01',data:{'Бык':'B1','Дата УЗИ':'2026-05-01T00:00:00','Инв. №':'ignored'}}];
 const {store}=make({seed:local});login(store,'zootechnician');assert.throws(()=>add(store,'insemination',{'Бык':' B1 ','Дата УЗИ':'2026-05-01'},1,'2026-04-01'),e=>e.status===409);
});
