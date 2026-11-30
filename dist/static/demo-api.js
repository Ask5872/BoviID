/* Synthetic browser demo. Real authentication and shared farm data live in Python.
 * Mutations run under a Web Lock. Without Web Locks tabs use isolated sessionStorage.
 */
(function(root){
 'use strict';
 const roles={manager:'Руководитель',zootechnician:'Зоотехник',vet:'Ветврач',operator:'Оператор'};
 const labels={insemination:'Осеменение',calving:'Отёл',milk:'Контрольная дойка',treatment:'Лечение',vaccination:'Ветмероприятие',movement:'Перемещение',exit:'Выбытие'};
 const kinds=Object.keys(labels);
 const read={manager:kinds,vet:kinds,zootechnician:['insemination','calving','milk','movement','exit'],operator:['milk','movement']};
 const write={manager:[],vet:['treatment','vaccination'],zootechnician:['insemination','calving','movement','exit'],operator:['milk']};
 const sourceKind={'Осеменения':'insemination','Отёлы':'calving','Контрольные дойки':'milk','Ветжурнал':'treatment','Ветмероприятия':'vaccination','Перемещения':'movement','Выбытие':'exit'};
 const required={insemination:['Бык'],calving:['№ лактации'],milk:['Milk (kg)'],treatment:['Диагноз','Препарат','Курс, дн.','Ожидание по молоку, дн.'],vaccination:['Мероприятие'],movement:['Куда'],exit:['Вид выбытия','Причина']};
 const fields={insemination:['Бык','Семя с заданным полом','Техник','Как выявили готовность','Дата УЗИ','Результат УЗИ'],calving:['№ лактации','Ход отёла','Пол телёнка','Вес телёнка, кг','Инв. № телёнка','Примечание'],milk:['Milk (kg)','Fat (%)','Protein (%)','SCC (x1000/ml)','DIM'],treatment:['Диагноз','Препарат','Доза','Способ введения','Курс, дн.','Ожидание по молоку, дн.','Ветврач'],vaccination:['Мероприятие','Препарат / метод','Серия','Результат'],movement:['Откуда','Куда','Основание'],exit:['Вид выбытия','Причина','Живой вес, кг','Акт №']};
 const ranges={'Milk (kg)':[0,150],'Fat (%)':[0,20],'Protein (%)':[0,20],'SCC (x1000/ml)':[0,100000],DIM:[0,2000],'№ лактации':[1,30],'Курс, дн.':[1,366],'Ожидание по молоку, дн.':[0,366],'Вес телёнка, кг':[1,150],'Живой вес, кг':[1,2000]};
 const integers=['DIM','№ лактации','Курс, дн.','Ожидание по молоку, дн.'];
 const animalFields=['inventory','inj','name','sex','breed','birth_date','arrival_date','mother','father','origin','source_group','note','foreign_identifier','mother_animal_id','father_bull_code'];
 const fieldLabels={'Milk (kg)':'Молоко, кг','Fat (%)':'Жир, %','Protein (%)':'Белок, %','SCC (x1000/ml)':'Соматические клетки, тыс./мл',DIM:'Дней в лактации','Animal ID':'Инв. №','Test date':'Дата контрольной дойки'};
 const key='boviid.synthetic.v2',roleKey='boviid.role.v2',ttl=8*3600000;
 const copy=x=>JSON.parse(JSON.stringify(x));
 const num=v=>v===null||v===''||v===undefined||typeof v==='boolean'?null:(Number.isFinite(Number(String(v).replace(',','.').replaceAll(' ','')))?Number(String(v).replace(',','.').replaceAll(' ','')):null);
 const esc=v=>String(v??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 const canonical=o=>JSON.stringify(Object.fromEntries(Object.entries(o).sort(([a],[b])=>a.localeCompare(b))));
 const plusDays=(date,n)=>{const d=new Date(date+'T00:00:00Z');d.setUTCDate(d.getUTCDate()+n);return d.toISOString().slice(0,10);};
 const cleanFields=data=>Object.entries(data||{}).filter(([k,v])=>!k.startsWith('_')&&v!==null&&v!=='');
 function fail(message,status=400){const e=Error(message);e.status=status;throw e;}
 function reason(value){if(typeof value!=='string'||value.trim().length<3||value.length>2000)fail('Укажите причину или результат проверки (3–2000 символов)');return value.trim();}
 function expectRevision(record,value){if(!Number.isInteger(value)||value!==(record.revision||1))fail('Запись уже изменена или версия не указана. Обновите карточку',409);}
 const sourceDate=value=>typeof value==='string'?(value.trim().match(/^\d{4}-\d{2}-\d{2}/)?.[0]||(value.trim().match(/^(\d{2})\.(\d{2})\.(\d{4})$/)?.slice(1).reverse().join('-'))||value.trim()):value;
 function identity(e){const values={};for(const k of fields[e.kind]||[]){let v=e.data[k];if(v===undefined||v===null||v==='')continue;if(k in ranges)v=num(v);else if(typeof v==='string')v=v.trim();if(k==='Дата УЗИ')v=sourceDate(v);values[k]=v;}return canonical({animal_id:e.animal_id,kind:e.kind,event_date:e.event_date,data:canonical(values)});}
 class DemoStore{
  constructor(seed,storage,clock=()=>Date.now(),options={}){
   if(seed.synthetic!==true)fail('Открытое демо принимает только искусственные данные');
   this.seed=copy(seed);this.storage=storage;this.clock=clock;this.roleStorage=options.roleStorage||null;this.storageMode=options.storageMode||'browser';this.state=null;this.sync();
  }
  today(){return new Date(this.clock()).toISOString().slice(0,10);}
  fresh(){return {version:this.seed.version,expires:this.clock()+ttl,epoch:String(this.clock())+'-'+Math.random().toString(36).slice(2),role:null,events:[],animals:[],animalChanges:{},eventChanges:{},resolutions:{},reviews:{},versions:[],audit:[]};}
  sync(){let raw,saved;try{raw=this.storage.getItem(key);}catch{fail('Браузер не разрешил чтение локальных данных. Разрешите хранение и повторите попытку');}try{saved=raw?JSON.parse(raw):null;}catch{fail('Локальные данные повреждены. Сохраните их копию перед очисткой хранилища браузера');}if(!saved||saved.version!==this.seed.version||saved.expires<=this.clock()){this.state=this.fresh();this.save();}else this.state=saved;this.committed=copy(this.state);}
  save(){try{this.storage.setItem(key,JSON.stringify(this.state));this.committed=copy(this.state);}catch{if(this.committed)this.state=copy(this.committed);fail('Браузер не смог сохранить изменения. Проверьте локальное хранение и свободное место');}}
  role(){if(!this.roleStorage)return this.state.role;try{const r=JSON.parse(this.roleStorage.getItem(roleKey));return r?.epoch===this.state.epoch&&r.expires>this.clock()?r.role:null;}catch{return null;}}
  setRole(role){if(this.roleStorage)this.roleStorage.setItem(roleKey,JSON.stringify({role,epoch:this.state.epoch,expires:this.state.expires}));else this.state.role=role;}
  check(){if(this.state.expires<=this.clock()){this.state=this.fresh();this.save();}}
  user(){this.check();const role=this.role();if(!Object.hasOwn(roles,role))fail('Сессия завершилась. Выберите роль для входа в демо',401);return {username:'demo-'+role,name:roles[role],role};}
  permit(list){if(!list.includes(this.user().role))fail('Для этой роли действие недоступно',403);}
  audit(action,details){this.state.audit.unshift({timestamp:new Date(this.clock()).toISOString(),actor:this.user().username,action,details:copy(details)});}
  reset(){this.state=this.fresh();this.setRole(null);}
  rawAnimals(){return this.seed.animals.concat(this.state.animals).map(a=>({...a,revision:a.revision||1,...this.state.animalChanges[a.id]}));}
  rawAnimal(id){const a=this.rawAnimals().find(a=>a.id===id);if(!a)fail('Животное не найдено',404);return a;}
  events(id,includeVoid=false){return this.seed.events.concat(this.state.events).map(e=>({...copy(e),revision:e.revision||1,...this.state.eventChanges[e.id]})).filter(e=>(!id||e.animal_id===id)&&(includeVoid||!e.is_void)).sort((a,b)=>b.event_date.localeCompare(a.event_date)||b.id-a.id);}
  rawEvent(id){const e=this.events(null,true).find(e=>e.id===id);if(!e)fail('Событие не найдено',404);return e;}
  animal(raw){
   const a=copy(raw),events=this.events(a.id),movement=events.find(e=>e.kind==='movement');
   const group=String(movement?.data?.Куда||a.source_group||'').trim();a.group=({'дойная гр. 1':'Дойное 1','дойн.1':'Дойное 1','дойная гр. 2':'Дойное 2','сухостойные':'Сухостой','тёлки 6-12 мес.':'Тёлки 6-12 мес','телки 6-12 мес':'Тёлки 6-12 мес'})[group.toLowerCase()]||group||'Не указана';
   if(events.some(e=>e.kind==='exit'))a.status='выбыл';
   a.active=a.status==='в стаде';a.issues=[];
   if(!a.inj)a.issues.push('Не указан ИНЖ');if(!a.birth_date)a.issues.push('Нет даты рождения');
   if(!a.source_row&&!a.created_by)a.issues.push('Нет записи в реестре');
   if(a.active&&a.group==='Не указана')a.issues.push('Не указана группа');
   a.quality=this.allQualityIssues().filter(q=>q.animal_id===a.id);
   const warning=a.quality.filter(q=>q.status==='open'&&q.severity!=='info');
   if(warning.length)a.issues.push('Требуют проверки: '+warning.length);
   a.needs_review=Boolean(a.issues.length);a.warning_count=warning.length;a.info_count=a.quality.filter(q=>q.status==='open'&&q.severity==='info').length;
   if(a.mother_animal_id){const m=this.rawAnimals().find(x=>x.id===a.mother_animal_id);if(m){a.mother_record={id:m.id,inventory:m.inventory,inj:m.inj,name:m.name};a.mother=a.mother||[m.inventory,m.name].filter(Boolean).join(' · ');}}
   if(a.father_bull_code){a.father_record=copy((this.seed.bulls||[]).find(b=>b.code===a.father_bull_code)||null);if(a.father_record)a.father=a.father||a.father_record.name;}
   return a;
  }
  animals(){return this.rawAnimals().map(a=>this.animal(a));}
  overview(){
   const animals=this.animals(),active=animals.filter(a=>a.active),events=this.events(),groups={},milk={};
   for(const a of active)groups[a.group]=(groups[a.group]||0)+1;
   const lastMilk=events.find(e=>e.kind==='milk')?.event_date;let cutoff='';if(lastMilk){const first=new Date(lastMilk.slice(0,7)+'-01T00:00:00Z');first.setUTCMonth(first.getUTCMonth()-11);cutoff=first.toISOString().slice(0,10);}
   for(const e of events.filter(e=>e.kind==='milk'&&e.event_date>=cutoff)){const n=num(e.data['Milk (kg)']);if(n!==null&&n>=0&&n<=150)(milk[e.event_date.slice(0,7)]??=[]).push(n);}
   const q=this.quarantines().filter(q=>q.status==='open').length;
   return {counts:{animals:animals.length,active:active.length,exited:animals.filter(a=>!a.active&&a.status!=='неизвестно').length,events:events.length,void_events:this.events(null,true).filter(e=>e.is_void).length,quarantine:q,missing_inj:animals.filter(a=>!a.inj).length},groups:Object.entries(groups).map(([name,count])=>({name,count})).sort((a,b)=>b.count-a.count),milk:Object.entries(milk).sort(([a],[b])=>a.localeCompare(b)).slice(-12).map(([m,v])=>({date:m+'-01',avg_kg:Math.round(v.reduce((a,b)=>a+b,0)/v.length*100)/100,count:v.length})),meta:{...this.seed.meta,as_of:[this.seed.meta.as_of,events[0]?.event_date||''].sort().at(-1)},issues:[{code:'quarantine',label:'События требуют сопоставления',count:q},{code:'incomplete',label:'Неполные истории и ошибки',count:animals.filter(a=>a.needs_review).length}],recent:events.filter(e=>read[this.user().role].includes(e.kind)).slice(0,8).map(e=>({...e,inventory:animals.find(a=>a.id===e.animal_id)?.inventory,name:animals.find(a=>a.id===e.animal_id)?.name}))};
  }
  lactations(events){
   const calvings=events.filter(e=>e.kind==='calving'&&!e.is_void).sort((a,b)=>a.event_date.localeCompare(b.event_date)||a.id-b.id),out=new Map();
   for(const e of events.filter(e=>e.kind==='milk'&&!e.is_void)){
    const kg=num(e.data['Milk (kg)']);if(kg===null)continue;
    const c=calvings.filter(c=>c.event_date<=e.event_date).at(-1),id=c?.id??null,n=num(c?.data['№ лактации']);
    if(!out.has(id))out.set(id,{calving_event_id:id,number:Number.isInteger(n)&&n>0?String(n):'Не определена',start_date:c?.event_date??null,values:[]});out.get(id).values.push(kg);
   }
   return [...out.values()].map(({values,...r})=>({...r,tests:values.length,avg_kg:Math.round(values.reduce((a,b)=>a+b,0)/values.length*100)/100,max_kg:Math.max(...values)}));
  }
  paginate(items,page){const pages=Math.max(1,Math.ceil(items.length/50));page=Math.min(pages,Math.max(1,Number(page)||1));return{items:items.slice((page-1)*50,page*50),total:items.length,page,pages};}
  tasks(){
   const as_of=[this.seed.meta.as_of,this.events()[0]?.event_date||'',this.today()].sort().at(-1),items=[],role=this.user().role;
   for(const a of this.animals()){
    if(a.active&&['manager','zootechnician'].includes(role)&&(!a.inj||!a.birth_date))items.push({animal_id:a.id,inventory:a.inventory,name:a.name,type:'identity',title:'Уточнить реквизиты паспорта',due_date:as_of,status:'open',review_status:'pending',overdue:false,reason:'Отсутствует ИНЖ или дата рождения.'});
    if(['manager','vet','operator'].includes(role))for(const e of this.events(a.id).filter(e=>e.kind==='treatment')){
     const course=num(e.data['Курс, дн.']),wait=num(e.data['Ожидание по молоку, дн.']),review=this.state.reviews[e.id+':'+e.revision];
     const complete=Number.isInteger(course)&&course>=1&&Number.isInteger(wait)&&wait>=0,due=complete?plusDays(e.event_date,course+wait):e.event_date;
     if(complete&&wait===0)continue;
     const publicReview=review?{...review,note:role==='operator'?null:review.note}:null;
     items.push({event_id:e.id,treatment_event_id:e.id,event_revision:e.revision,expected_revision:e.revision,revision:e.revision,animal_id:a.id,animal_status:a.status,inventory:a.inventory,name:a.name,type:'milk_review',title:complete?'Проверить окончание ограничений по молоку':'Уточнить срок ожидания по молоку',due_date:due,status:review?'reviewed':due<as_of?'overdue':'open',review_status:review?'reviewed':'pending',overdue:!review&&due<as_of,reviewed_by:review?.reviewed_by||null,reviewed_at:review?.reviewed_at||null,note:publicReview?.note||null,review:publicReview,can_review:role==='vet'&&!review,reason:'Учебное напоминание. Задача остаётся открытой до проверки ветврачом. Расчётная дата не разрешает сдачу молока.'});
    }
   }
   return {as_of,items:items.sort((a,b)=>a.due_date.localeCompare(b.due_date)),note:'Проверенные задачи сохраняются в истории. Расчёт не является допуском продукции.'};
  }
  quarantines(){return this.seed.quarantine.map(q=>({...copy(q),status:q.status||'open',revision:q.revision||1,...this.state.resolutions[q.id]}));}
  quality(status='open'){
   this.permit(['manager','zootechnician','vet']);const role=this.user().role;
   const all=this.quarantines().filter(q=>!sourceKind[q.source_sheet]||read[role].includes(sourceKind[q.source_sheet]));
   const items=all.filter(q=>status==='all'||q.status===status).map(q=>({...q,can_resolve:q.status==='open'&&(sourceKind[q.source_sheet]&&write[role].includes(sourceKind[q.source_sheet]))}));
   const counts={};for(const q of items)counts[q.reason]=(counts[q.reason]||0)+1;
   return {items,summary:Object.entries(counts).map(([reason,count])=>({reason,count})),open_count:all.filter(q=>q.status==='open').length,resolved_count:all.filter(q=>q.status==='resolved').length};
  }
  detail(id){
   const animal=this.animal(this.rawAnimal(id)),full=this.events(id,true),role=this.user().role;
   animal.quality=animal.quality.filter(q=>!sourceKind[q.source_sheet]||read[role].includes(sourceKind[q.source_sheet]));
   const versions=this.state.versions.filter(v=>v.animal_id===id&&(!v.kind||read[role].includes(v.kind)));
   animal.history=versions.filter(v=>v.record_type==='animal').map(v=>({...v,snapshot_json:JSON.stringify(v.before)}));
   const events=full.filter(e=>read[role].includes(e.kind)).map(e=>({...e,history:versions.filter(v=>v.event_id===e.id).map(v=>({...v,snapshot:{...v.before,data_json:JSON.stringify(v.before.data)}})),reviews:Object.values(this.state.reviews).filter(r=>r.event_id===e.id)}));
   return {animal,events,lactations:this.lactations(full),permissions:write[role],can_edit:role==='zootechnician',bulls:this.seed.bulls||[],versions,voided_events:events.filter(e=>e.is_void)};
  }
  csv(){this.permit(['manager','zootechnician']);const rows=[['ID','Инв. №','ИНЖ','Иностранный номер','Кличка','Порода','Дата рождения','Мать ID','Отец код','Группа','Статус','Версия'],...this.animals().map(a=>[a.id,a.inventory,a.inj,a.foreign_identifier,a.name,a.breed,a.birth_date,a.mother_animal_id,a.father_bull_code,a.group,a.status,a.revision])];return '\uFEFF'+rows.map(r=>r.map(v=>{let s=String(v??'');if(/^[=+@\-\t\r\n]/.test(s))s="'"+s;return '"'+s.replace(/"/g,'""')+'"';}).join(';')).join('\r\n');}
  passport(id){
   const d=this.detail(id),a=d.animal,props=[['inventory','Инв. №'],['inj','ИНЖ'],['foreign_identifier','Номер страны происхождения'],['name','Кличка'],['birth_date','Дата рождения'],['arrival_date','Дата поступления'],['breed','Порода'],['sex','Пол'],['mother','Мать'],['mother_animal_id','ID матери'],['father','Отец'],['father_bull_code','Код быка'],['origin','Происхождение'],['group','Группа'],['status','Статус'],['revision','Версия паспорта'],['note','Примечание']];
   const table=(heads,rows)=>'<table><thead><tr>'+heads.map(x=>'<th>'+esc(x)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(x=>'<td>'+esc(x)+'</td>').join('')+'</tr>').join('')+'</tbody></table>';
   const eventRows=[];
   for(const e of d.events){
    eventRows.push([e.event_date,labels[e.kind]+' · '+(e.is_void?'Отменено':'Действует')+' · версия '+e.revision,cleanFields(e.data).map(([k,v])=>(fieldLabels[k]||k)+': '+v).join('; '),(e.source_sheet||'—')+', строка '+(e.source_row??'—')+' / '+(e.created_by||'—')]);
    for(const v of e.history)eventRows.push([v.changed_at,'Предыдущая версия '+v.revision,cleanFields(v.before.data).map(([k,x])=>(fieldLabels[k]||k)+': '+x).join('; '),v.actor+' / '+v.reason]);
    for(const r of e.reviews)eventRows.push([r.reviewed_at,'Проверка врача; версия '+r.reviewed_revision,r.note,r.reviewed_by]);
   }
   const animalRows=d.animal.history.map(v=>[v.changed_at,v.revision,props.map(([k,l])=>l+': '+(v.before[k]??'—')).join('; '),v.actor+' / '+v.reason]);
   return '<!doctype html><html lang="ru"><meta charset="utf-8"><title>BoviID — паспорт '+esc(a.inventory)+'</title><style>body{font:14px Arial;max-width:1100px;margin:30px auto;color:#17332f}dl{display:grid;grid-template-columns:210px 1fr;gap:8px}dt{font-weight:bold}dd{margin:0}table{width:100%;border-collapse:collapse;font-size:11px}td,th{padding:8px;text-align:left;border-bottom:1px solid #ccc;vertical-align:top}tr{break-inside:avoid}thead{display:table-header-group}@media print{body{margin:0}.hint{display:none}}</style><h1>BoviID · '+esc(a.name||a.inventory)+'</h1><p>Искусственные данные. Внутренняя выписка; не ветеринарный документ. Роль: '+esc(roles[this.user().role])+'</p><p class="hint">Печать / сохранение PDF: Ctrl+P.</p><dl>'+props.map(([k,l])=>'<dt>'+esc(l)+'</dt><dd>'+esc(a[k])+'</dd>').join('')+'</dl><h2>Контрольные удои по отдельным циклам лактации</h2><p>Среднее контрольных измерений не является общим надоем за лактацию.</p>'+table(['Лактация','ID отёла','Начало цикла','Контролей','Среднее, кг','Максимум, кг'],d.lactations.map(l=>[l.number,l.calving_event_id,l.start_date,l.tests,l.avg_kg,l.max_kg]))+'<h2>История событий и исправлений</h2>'+table(['Дата','Событие / статус','Сведения','Источник / автор / причина'],eventRows)+'<h2>История реквизитов паспорта</h2>'+table(['Дата','Версия','Прежние значения','Автор / причина'],animalRows)+'<h2>Качество данных</h2><p>'+esc(a.issues.join('; ')||'Базовые проверки пройдены')+'</p>'+table(['Важность','Статус','Замечание'],a.quality.map(q=>[q.severity,q.status,q.message]))+'</html>';
  }
  validDate(value,label='Дата события',optional=false){
   if(optional&&(value===null||value===undefined||value===''))return null;
   if(typeof value!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(value)||isNaN(Date.parse(value))||new Date(value).toISOString().slice(0,10)!==value||value>this.today())fail(label+': укажите корректную дату фактического события');return value;
  }
  validateHistory(id){
   const a=this.rawAnimal(id),events=this.events(id),lower=[a.birth_date||'',a.arrival_date||''].sort().at(-1),exits=events.filter(e=>e.kind==='exit');
   if(events.some(e=>e.event_date<lower))fail('Событие раньше рождения или поступления животного',409);
   if(exits.length>1)fail('Выбытие уже зарегистрировано',409);
   if(exits.length&&events.some(e=>e.event_date>exits[0].event_date))fail('После указанного выбытия уже есть события. Исправьте конфликтующие даты',409);
  }
  validateAnimal(input,current={}){
   if(!input||typeof input!=='object'||Array.isArray(input)||Object.keys(input).some(k=>!animalFields.includes(k)))fail('Неверные поля паспорта');
   const a={...current};
   for(const[k,v]of Object.entries(input)){
    if(k==='mother_animal_id'){if(v===null||v==='')a[k]=null;else if(typeof v!=='boolean'&&Number.isInteger(Number(v))&&Number(v)>0)a[k]=Number(v);else fail('Выберите мать из реестра');}
    else{if(v!==null&&!['string','number'].includes(typeof v))fail('Неверное поле '+k);a[k]=v===null?null:String(v).trim()||null;if(a[k]?.length>(k==='note'?2000:200))fail('Слишком длинное поле '+k);}
   }
   for(const k of ['birth_date','arrival_date'])a[k]=this.validDate(a[k],k==='birth_date'?'Дата рождения':'Дата поступления',true);
   if(a.birth_date&&a.arrival_date&&a.arrival_date<a.birth_date)fail('Поступление не может быть раньше рождения');
   if(!a.inventory&&!a.inj)fail('Укажите ИНЖ или инвентарный номер');
   if(a.inj)a.inj=a.inj.replace(/\s+/g,'').toUpperCase();
   if(a.inj&&a.inj!==current.inj&&this.rawAnimals().some(x=>x.id!==a.id&&String(x.inj||'').replace(/\s+/g,'').toUpperCase()===a.inj))fail('ИНЖ уже принадлежит другому паспорту',409);
   if(a.inventory&&['inventory','birth_date','arrival_date'].some(k=>a[k]!==current[k]))this.checkInventory(a);
   if(a.mother_animal_id){let parent=a.mother_animal_id;const seen=new Set([a.id]);while(parent){if(seen.has(parent))fail('Родословная не может содержать цикл',409);seen.add(parent);const m=this.rawAnimal(parent);if(a.birth_date&&m.birth_date&&m.birth_date>=a.birth_date)fail('Мать должна родиться раньше потомка',409);parent=m.mother_animal_id;}}
   if(a.father_bull_code&&!(this.seed.bulls||[]).some(b=>b.code===a.father_bull_code))fail('Выберите отца из справочника быков');return a;
  }
  checkInventory(a){
   if(!a.inventory)return;
   const start=[a.birth_date||'',a.arrival_date||''].sort().at(-1),end=a.id?this.events(a.id).find(e=>e.kind==='exit')?.event_date:null;
   for(const b of this.rawAnimals().filter(b=>b.id!==a.id&&b.inventory===a.inventory)){
    const otherStart=[b.birth_date||'',b.arrival_date||''].sort().at(-1),otherEnd=this.events(b.id).find(e=>e.kind==='exit')?.event_date;
    if(!((end&&otherStart&&end<otherStart)||(start&&otherEnd&&otherEnd<start)))fail('Номер уже используется; даты жизни пересекаются или не подтверждены',409);
   }
  }
  createAnimal(input,internal=false){
   if(!internal)this.permit(['zootechnician']);if(this.state.animals.length>=500)fail('Лимит демо: 500 новых животных');
   const a=this.validateAnimal(input),id=Math.max(0,...this.rawAnimals().map(a=>a.id))+1;
   Object.assign(a,{id,status:'в стаде',revision:1,source_row:null,created_by:this.user().username});this.state.animals.push(a);this.audit('Создание паспорта',{animal_id:id,after:a});return copy(a);
  }
  patchAnimal(id,values,why){const before=this.rawAnimal(id);this.state.versions.push({animal_id:id,record_type:'animal',revision:before.revision,before:copy(before),reason:why,actor:this.user().username,changed_at:new Date(this.clock()).toISOString()});this.state.animalChanges[id]={...(this.state.animalChanges[id]||{}),...values,revision:before.revision+1,created_by:before.created_by||this.user().username};return this.rawAnimal(id);}
  updateAnimal(id,p){
   this.permit(['zootechnician']);const before=this.rawAnimal(id);expectRevision(before,p.expected_revision);const why=reason(p.reason),a=this.validateAnimal(p.fields,before);
   if(a.source_group!==before.source_group&&this.events(id).some(e=>e.kind==='movement'))fail('Группу изменяют событием перемещения',409);
   const birthEvent=this.events(null).find(e=>e.child_animal_id===id);if(birthEvent&&(a.birth_date!==birthEvent.event_date||a.mother_animal_id!==birthEvent.animal_id))fail('Измените дату или мать через связанный отёл',409);
   this.patchAnimal(id,a,why);this.validateHistory(id);
   for(const child of this.rawAnimals().filter(c=>c.mother_animal_id===id))if(child.birth_date&&a.birth_date&&child.birth_date<=a.birth_date)fail('Новая дата противоречит рождению потомка',409);
   for(const issue of this.allQualityIssues().filter(q=>q.animal_id===id&&q.status==='open'&&(q.code==='missing_registry'||q.code==='missing_inj'&&a.inj)))(this.state.issueResolutions??={})[issue.id]={status:'resolved',revision:issue.revision+1,resolved_by:this.user().username,resolved_at:new Date(this.clock()).toISOString(),resolution_note:why};
   this.audit('Изменение паспорта',{animal_id:id,before,after:a,reason:why});return this.rawAnimal(id);
  }
  validateEvent(id,p){
   if(!Object.hasOwn(required,p.kind))fail('Неизвестный тип события');const a=this.rawAnimal(id),dt=this.validDate(p.event_date);
   if((a.birth_date&&dt<a.birth_date)||(a.arrival_date&&dt<a.arrival_date))fail('Событие раньше рождения или поступления животного');
   if(!p.data||typeof p.data!=='object'||Array.isArray(p.data)||Object.keys(p.data).length>40)fail('Неверные поля события');
   const data={};for(const[k,v]of Object.entries(p.data)){if(k.startsWith('_')||k==='child')continue;if(k.length>100||String(v).length>1000||v!==null&&!['string','number'].includes(typeof v)||typeof v==='number'&&!Number.isFinite(v))fail('Некорректные поля события');data[k]=v;}
   for(const k of required[p.kind])if(data[k]===null||data[k]===undefined||String(data[k]).trim()==='')fail('Заполните поле «'+k+'»');
   for(const[k,[lo,hi]]of Object.entries(ranges))if(data[k]!==undefined&&data[k]!==null&&data[k]!==''){const v=num(data[k]);if(v===null||v<lo||v>hi||integers.includes(k)&&!Number.isInteger(v))fail('Недопустимое значение «'+k+'»');data[k]=v;}
   if(p.kind==='insemination'&&data['Дата УЗИ']&&this.validDate(data['Дата УЗИ'],'Дата УЗИ')<dt)fail('УЗИ не может быть раньше осеменения');
   return {animal_id:id,kind:p.kind,event_date:dt,data};
  }
  duplicate(e,ignore=null){if(this.events(e.animal_id).some(x=>x.id!==ignore&&identity(x)===identity(e)))fail('Такое событие уже существует',409);}
  refreshAnimal(id,restoreActive=false){const a=this.rawAnimal(id),hasExit=this.events(id).some(e=>e.kind==='exit');this.state.animalChanges[id]={...(this.state.animalChanges[id]||{}),status:hasExit?'выбыл':restoreActive?'в стаде':a.status,revision:a.revision+1};}
  add(id,p){
   this.permit(Object.keys(write).filter(r=>write[r].includes(p.kind)));const e=this.validateEvent(id,p);this.duplicate(e);
   if(this.state.events.length>=500)fail('В демо можно добавить до 500 событий. Сбросьте демо');
   let child=p.child||p.data?.child;
   if(child){if(p.kind!=='calving'||typeof child!=='object'||Array.isArray(child))fail('Потомок создаётся вместе с отёлом');if(child.birth_date&&child.birth_date!==e.event_date)fail('Дата рождения потомка должна совпадать с отёлом');child=this.createAnimal({...child,birth_date:e.event_date,arrival_date:child.arrival_date||e.event_date,mother_animal_id:id},true);e.child_animal_id=child.id;e.data['Инв. № телёнка']=child.inventory;e.data['Пол телёнка']=child.sex;this.duplicate(e);}
   Object.assign(e,{id:Math.max(0,...this.events(null,true).map(e=>e.id))+1,revision:1,is_void:0,source_sheet:'Ручной ввод',source_row:null,created_by:this.user().username,created_at:new Date(this.clock()).toISOString()});
   this.state.events.push(e);this.validateHistory(id);if(e.kind==='exit')this.checkInventory(this.rawAnimal(id));this.refreshAnimal(id);this.audit('Добавление события',{animal_id:id,event_id:e.id,kind:e.kind,event_date:e.event_date,data:e.data});return {...copy(e),...(child?{child}: {})};
  }
  changeEvent(id,p,voided=false){
   const before=this.rawEvent(id);this.permit(Object.keys(write).filter(r=>write[r].includes(before.kind)));expectRevision(before,p.expected_revision);if(before.is_void)fail('Событие уже отменено',409);const why=reason(p.reason);
   const e=voided?copy(before):{...before,...this.validateEvent(before.animal_id,{kind:before.kind,event_date:p.event_date,data:p.data})};
   if(!voided)this.duplicate(e,id);
   if(before.child_animal_id){
    const child=this.rawAnimal(before.child_animal_id);
    if(voided){
     if(p.detach_child!==true)fail('Подтвердите отмену связи с телёнком; его паспорт сохранится',409);
     this.patchAnimal(child.id,{mother_animal_id:null,mother:null},why);
     (this.state.qualityIssues??=[]).push({id:Math.max(0,...this.allQualityIssues().map(q=>q.id))+1,animal_id:child.id,event_id:id,code:'voided_birth_link',severity:'warning',status:'open',revision:1,message:'Исходный отёл отменён. Паспорт сохранён; подтвердите происхождение и дату рождения.'});
    }else{
     e.data['Инв. № телёнка']=child.inventory??null;e.data['Пол телёнка']=child.sex??null;this.duplicate(e,id);
     if(e.event_date!==before.event_date){const changes={birth_date:e.event_date};if(child.arrival_date===before.event_date)changes.arrival_date=e.event_date;const updated=this.validateAnimal(changes,child);this.patchAnimal(child.id,updated,why);this.validateHistory(child.id);}
    }
   }
   e.is_void=Number(voided);e.revision=before.revision+1;
   this.state.versions.push({animal_id:e.animal_id,event_id:id,kind:e.kind,record_type:'event',revision:before.revision,before,reason:why,actor:this.user().username,changed_at:new Date(this.clock()).toISOString()});this.state.eventChanges[id]=e;this.validateHistory(e.animal_id);
   if(before.kind==='exit')this.checkInventory(this.rawAnimal(e.animal_id));
   this.refreshAnimal(e.animal_id,voided&&before.kind==='exit');this.audit(voided?'Отмена события':'Исправление события',{animal_id:e.animal_id,event_id:id,before,after:e,reason:why});return copy(e);
  }
  review(id,p){this.permit(['vet']);const e=this.rawEvent(id);if(e.kind!=='treatment'||e.is_void)fail('Действующая запись лечения не найдена',404);if(p.expected_revision!==undefined)expectRevision(e,p.expected_revision);const note=reason(p.note),k=id+':'+e.revision;if(this.state.reviews[k])fail('Эта версия записи уже проверена',409);const review={event_id:id,reviewed_revision:e.revision,reviewed_by:this.user().username,note,reviewed_at:new Date(this.clock()).toISOString()};this.state.reviews[k]=review;this.audit('Проверка ограничения по молоку',review);return {ok:true,review};}
  resolveQuarantine(id,p){
   const q=this.quarantines().find(q=>q.id===id);if(!q)fail('Строка не найдена',404);const kind=sourceKind[q.source_sheet];this.permit(['treatment','vaccination'].includes(kind)?['vet']:['zootechnician']);const why=reason(p.reason);if(why.length<5)fail('Основание должно содержать не менее 5 символов');this.rawAnimal(Number(p.animal_id));
   if(q.status==='resolved'){
    if(q.resolved_animal_id!==Number(p.animal_id))fail('Строка уже сопоставлена с другим паспортом',409);
    const existing=q.resolved_event_id?this.rawEvent(q.resolved_event_id):null;
    if(existing&&(p.event_date&&sourceDate(p.event_date)!==existing.event_date||p.data&&identity({...existing,data:{...(q.raw||q.data||{}),...p.data}})!==identity(existing)))fail('Решение уже сохранено; исправьте существующее событие',409);
    return {quarantine_id:id,animal_id:q.resolved_animal_id,event_id:q.resolved_event_id,status:'resolved',already_resolved:true};
   }
   if(p.expected_revision!==undefined)expectRevision(q,p.expected_revision);if(q.status!=='open')fail('Строка уже обработана',409);
   const raw=q.raw||q.data||{},data={...raw,...(p.data||{})};let dt=sourceDate(p.event_date||q.event_date||raw['Дата']||raw['Test date']||raw['Дата отёла']);
   if(!kind)fail('Неизвестный тип исходной строки');
   // Reconciliation is a specialist action, including imported milk records.
   const e=this.validateEvent(Number(p.animal_id),{kind,event_date:dt,data});this.duplicate(e);Object.assign(e,{id:Math.max(0,...this.events(null,true).map(e=>e.id))+1,revision:1,is_void:0,source_sheet:q.source_sheet,source_row:q.source_row,created_by:this.user().username,created_at:new Date(this.clock()).toISOString()});this.state.events.push(e);this.validateHistory(e.animal_id);if(e.kind==='exit')this.checkInventory(this.rawAnimal(e.animal_id));this.refreshAnimal(e.animal_id);
   this.state.resolutions[id]={status:'resolved',revision:q.revision+1,resolved_animal_id:e.animal_id,resolved_event_id:e.id,resolved_by:this.user().username,resolved_at:new Date(this.clock()).toISOString(),resolution_note:why};this.audit('Сопоставление карантина',{quarantine_id:id,event_id:e.id,animal_id:e.animal_id,reason:why});return {ok:true,quarantine_id:id,animal_id:e.animal_id,event_id:e.id,status:'resolved',already_resolved:false,event:e,quarantine:{...q,...this.state.resolutions[id]}};
  }
  allQualityIssues(){return (this.seed.quality||[]).concat(this.state.qualityIssues||[]).map(q=>({...q,status:q.status||'open',revision:q.revision||1,...(this.state.issueResolutions||{})[q.id],record_type:'issue'}));}
  qualityIssues(status='open'){
   this.permit(['manager','zootechnician','vet']);const role=this.user().role;return this.allQualityIssues().filter(q=>(status==='all'||q.status===status)&&(!sourceKind[q.source_sheet]||read[role].includes(sourceKind[q.source_sheet]))).map(q=>({...q,can_resolve:q.status==='open'&&(['treatment','vaccination'].includes(sourceKind[q.source_sheet])?role==='vet':role==='zootechnician')}));
  }
  dispatch(path,method,p){
   const u=new URL(path,'https://boviid.invalid'),route=u.pathname,q=u.searchParams;
   if(route==='/api/config')return {public_demo:true,storage:this.storageMode,storage_mode:this.storageMode,session_hours:8,import_available:false,as_of:this.seed.meta.as_of,roles,synthetic:true};
   if(method==='POST'&&route==='/api/demo-login'){if(!Object.hasOwn(roles,p.role))fail('Неизвестная роль');this.setRole(p.role);this.audit('Вход в демо',{role:p.role});return {user:this.user()};}
   if(method==='POST'&&route==='/api/logout'){this.setRole(null);return {ok:true};}
   if(method==='POST'&&route==='/api/demo-reset'){this.reset();return {reset:true};}
   if(route==='/api/login'||route.startsWith('/api/import'))fail('Импорт и персональный вход доступны в локальной серверной версии');
   const user=this.user();if(route==='/api/session')return {user};
   if(method==='GET'){
    if(route==='/api/overview')return this.overview();
    if(route==='/api/bulls')return {items:copy(this.seed.bulls||[])};
    if(route==='/api/animals'){let items=this.animals(),search=(q.get('q')||'').toLocaleLowerCase();if(search)items=items.filter(a=>[a.inventory,a.inj,a.name,a.foreign_identifier].some(v=>String(v||'').toLocaleLowerCase().includes(search)));if(q.get('group'))items=items.filter(a=>a.group===q.get('group'));if(q.get('status')==='active')items=items.filter(a=>a.active);if(q.get('status')==='exited')items=items.filter(a=>a.status==='выбыл');if(q.get('needs_review')==='1')items=items.filter(a=>a.needs_review);return this.paginate(items,q.get('page'));}
    if(route==='/api/tasks'){const result=this.tasks(),status=q.get('status')||'pending';if(!['pending','open','reviewed','all'].includes(status))fail('Неизвестный статус задачи');if(status!=='all')result.items=result.items.filter(t=>status==='reviewed'?t.review_status==='reviewed':t.review_status==='pending');result.pending=result.items.filter(t=>t.review_status==='pending').length;return result;}
    if(route==='/api/quality'){const status=q.get('status')||'open',severity=q.get('severity');if(!['open','resolved','all'].includes(status))fail('Неизвестный статус проверки');if(severity&&!['info','warning','error'].includes(severity))fail('Неизвестная важность замечания');if(q.get('kind')==='issues'){let items=this.qualityIssues(status).map(i=>({...i,reason:i.message,raw:{}}));if(severity)items=items.filter(i=>i.severity===severity);return {...this.paginate(items,q.get('page')),kind:'issues'};}const result=this.quality(status);const items=result.items.map(q=>({...q,record_type:'quarantine',severity:'error'})).filter(i=>!severity||i.severity===severity);return {...result,...this.paginate(items,q.get('page')),kind:'quarantine'};}
    if(route==='/api/audit'){this.permit(['manager']);return this.paginate(copy(this.state.audit),q.get('page'));}
    if(route==='/api/export.csv')return this.csv();
    let m=route.match(/^\/api\/animals\/(\d+)(\/export)?$/);if(m)return m[2]?this.passport(Number(m[1])):this.detail(Number(m[1]));
   }
   if(method==='POST'){
    if(route==='/api/animals')return {animal:this.createAnimal(p.fields)};
    let m=route.match(/^\/api\/animals\/(\d+)\/(events|update)$/);if(m)return m[2]==='events'?this.add(Number(m[1]),p):{animal:this.updateAnimal(Number(m[1]),p)};
    m=route.match(/^\/api\/events\/(\d+)\/(correct|void)$/);if(m)return this.changeEvent(Number(m[1]),p,m[2]==='void');
    m=route.match(/^\/api\/tasks\/(\d+)\/review$/);if(m)return this.review(Number(m[1]),p);
    m=route.match(/^\/api\/quarantine\/(\d+)\/resolve$/);if(m)return this.resolveQuarantine(Number(m[1]),p);
    m=route.match(/^\/api\/quality\/issues\/(\d+)\/resolve$/);if(m){const issue=this.qualityIssues('all').find(i=>i.id===Number(m[1]));if(!issue)fail('Замечание не найдено',404);this.permit(['treatment','vaccination'].includes(sourceKind[issue.source_sheet])?['vet']:['zootechnician']);expectRevision(issue,p.expected_revision);if(issue.status==='resolved')fail('Замечание уже обработано',409);const why=reason(p.reason);(this.state.issueResolutions??={})[issue.id]={status:'resolved',revision:issue.revision+1,resolution_note:why,resolved_by:user.username,resolved_at:new Date(this.clock()).toISOString()};this.audit('Проверка замечания',{issue_id:issue.id,reason:why});return {ok:true,issue:{...issue,...this.state.issueResolutions[issue.id]}};}
   }
   fail('Действие не найдено',404);
  }
  request(path,options={}){
   this.sync();const before=copy(this.state),roleBefore=this.roleStorage?.getItem(roleKey),method=(options.method||'GET').toUpperCase();let p={};try{if(options.body)p=typeof options.body==='string'?JSON.parse(options.body):options.body;if(!p||typeof p!=='object'||Array.isArray(p))fail('Неверный запрос');const result=this.dispatch(path,method,p);if(method==='POST')this.save();return copy(result);}catch(error){this.state=before;this.committed=copy(before);if(this.roleStorage){try{if(roleBefore===null)this.roleStorage.removeItem(roleKey);else this.roleStorage.setItem(roleKey,roleBefore);}catch{}}throw error;}
  }
 }
 root.BoviIDDemoStore=DemoStore;
 if(typeof document==='undefined')return;
 let seedPromise;
 function loadSeed(){if(!seedPromise)seedPromise=fetch('/static/demo-seed.json',{cache:'no-cache'}).then(r=>{if(!r.ok)throw Error('Не удалось загрузить демонстрационные данные. Повторите попытку');return r.json();}).catch(e=>{seedPromise=null;throw e;});return seedPromise;}
 async function run(path,options){const seed=await loadSeed();const shared=Boolean(root.navigator?.locks?.request),execute=()=>new DemoStore(seed,shared?root.localStorage:root.sessionStorage,()=>Date.now(),{roleStorage:root.sessionStorage,storageMode:shared?'browser':'tab'}).request(path,options);return shared?root.navigator.locks.request(key,execute):execute();}
 root.BOVIID_STATIC_API=run;
 document.addEventListener('click',async event=>{
  const link=event.target.closest?.('a[href]');if(!link)return;const path=link.getAttribute('href');if(path!=='/api/export.csv'&&!/^\/api\/animals\/\d+\/export$/.test(path))return;event.preventDefault();
  try{
   const content=await run(path),csv=path.endsWith('.csv');
   const download=()=>{const blob=new Blob([content],{type:csv?'text/csv;charset=utf-8':'text/html;charset=utf-8'}),url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=csv?'BoviID-реестр.csv':'BoviID-паспорт.html';document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000);};
   if(csv){download();return;}
   // Keep the preview in the current tab: embedded browsers can block blob popups.
   const dialog=document.createElement('dialog');dialog.setAttribute('aria-label','Печатная выписка BoviID');dialog.style.cssText='position:fixed;inset:10px;width:calc(100% - 20px);height:calc(100% - 20px);max-width:none;max-height:none;margin:0;padding:0;border:1px solid #456;border-radius:12px;background:white;z-index:99999';
   const toolbar=document.createElement('div');toolbar.style.cssText='display:flex;flex-wrap:wrap;gap:12px;padding:12px;background:#edf5ee';
   const frame=document.createElement('iframe');frame.title='Печатный паспорт животного';frame.style.cssText='width:100%;height:calc(100% - 70px);border:0';frame.srcdoc=content;
   const button=(text,action)=>{const b=document.createElement('button');b.type='button';b.textContent=text;b.style.cssText='padding:10px 16px;font:14px Arial;cursor:pointer';b.addEventListener('click',action);toolbar.appendChild(b);return b;};
   const print=button('Печать / сохранить PDF',()=>{frame.contentWindow.focus();frame.contentWindow.print();});print.disabled=true;frame.addEventListener('load',()=>{print.disabled=false;});
   button('Скачать HTML',download);const close=()=>{dialog.close();dialog.remove();link.focus();};button('Закрыть выписку',close);dialog.addEventListener('cancel',()=>dialog.remove());dialog.append(toolbar,frame);document.body.appendChild(dialog);dialog.showModal();
  }catch(error){root.alert(error.message);}
 },true);
})(typeof window==='undefined'?globalThis:window);
