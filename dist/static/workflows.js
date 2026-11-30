/* Reviewable import plans and quality decisions. No automatic application. */
'use strict';
const workflowKinds={'Осеменения':'insemination','Отёлы':'calving','Контрольные дойки':'milk','Ветжурнал':'treatment','Ветмероприятия':'vaccination','Перемещения':'movement','Выбытие':'exit'};
const qualityFilters={kind:'quarantine',status:'open',severity:''};
const workflowLabel={add:'Новая строка',update:'Исправление',relocate:'Перенос строки',keep_missing:'Сохранить прежнюю историю'};
function qualityMayResolve(item){return item.status==='open'&&(item.record_type==='issue'||workflowKinds[item.source_sheet])&&(['Ветжурнал','Ветмероприятия'].includes(item.source_sheet)?state.user.role==='vet':state.user.role==='zootechnician');}
function workflowDate(value){
 const text=String((typeof formValue==='function'?formValue('date',value):value)??'').trim(),iso=/^(\d{4})-(\d{2})-(\d{2})(?:T.*)?$/.exec(text),local=/^(\d{1,2})\.(\d{1,2})\.(\d{4})$/.exec(text);
 const parts=iso?iso.slice(1):local?[local[3],local[2].padStart(2,'0'),local[1].padStart(2,'0')]:null;
 if(!parts)return '';const day=parts.join('-'),parsed=new Date(day+'T00:00:00Z');return Number.isFinite(parsed.getTime())&&parsed.toISOString().slice(0,10)===day?day:'';
}
function workflowFieldValue(value,type){if(type==='date')return workflowDate(value);if(typeof formValue==='function')return formValue(type,value);if(type==='number'){const number=String(value??'').trim().replace(',','.');return number&&Number.isFinite(Number(number))?number:'';}return value??'';}
function workflowReason(value){const reason=String(value??'').trim();if(reason.length<5)throw Error('Укажите содержательное основание решения: не менее 5 символов');return reason;}
function rawFields(raw){return `<dl class="quality-raw">${Object.entries(raw||{}).filter(([k])=>!k.startsWith('_')).map(([k,v])=>`<dt>${h(fieldLabel(k))}</dt><dd>${h(display(v))}</dd>`).join('')}</dl>`;}
async function loadQuality(){
 const data=await api('/api/quality?'+new URLSearchParams({...qualityFilters,page:state.qualityPage}));if(!state.user||state.tab!=='quality')return;
 $('#main').innerHTML=pageHeader('Качество данных','Исходная строка сохраняется. Специалист фиксирует соответствие или результат проверки с основанием.')+`<section class="card"><div class="filter-bar"><label for="quality-kind">Раздел</label><select id="quality-kind" class="select"><option value="quarantine">Карантин импорта</option><option value="issues">Замечания к паспортам</option></select><label for="quality-status">Статус</label><select id="quality-status" class="select"><option value="open">Открытые</option><option value="resolved">Проверенные</option><option value="all">Все</option></select><label for="quality-severity">Важность</label><select id="quality-severity" class="select"><option value="">Все уровни</option><option value="error">Ошибка</option><option value="warning">Предупреждение</option><option value="info">Информация</option></select></div><div class="card-body"><p>Информационные записи не считаются ошибками. Неполные реквизиты исправляйте в паспорте; решение по замечанию сохраняет историю проверки.</p></div>${data.items.length?`<div class="table-scroll"><table><thead><tr><th>Источник</th><th>Причина</th><th>Статус</th><th>Действие</th></tr></thead><tbody>${data.items.map((item,index)=>`<tr><td>${h(item.source_sheet||'Паспорт')}<div class="cell-secondary">${item.source_row?'Строка '+num(item.source_row):''}</div>${item.animal_id?`<button class="link-button" data-animal="${h(item.animal_id)}">Открыть паспорт</button>`:''}</td><td>${h(item.reason||item.message)}<div>${badge(({info:'Информация',warning:'Предупреждение',error:'Ошибка'})[item.severity]||'Ошибка',item.severity==='info'?'blue':'amber')}</div></td><td>${item.status==='resolved'?'Проверено':item.status==='superseded'?'Заменено при импорте':'Открыто'}${item.resolved_by?`<div class="cell-secondary">${h(item.resolved_by)}</div>`:''}</td><td><button class="btn btn-secondary" data-quality-detail="${index}">${qualityMayResolve(item)?'Разобрать':'Посмотреть'}</button></td></tr>`).join('')}</tbody></table></div>`:empty('Записей нет','Для выбранных фильтров замечаний не найдено.','check')}${pagination(data)}</section>`;
 for(const key of ['kind','status','severity']){const select=$('#quality-'+key);select.value=qualityFilters[key];select.addEventListener('change',()=>{qualityFilters[key]=select.value;state.qualityPage=1;loadQuality().catch(e=>toast(e.message,true));});}
 $$('[data-quality-detail]').forEach(button=>button.addEventListener('click',()=>qualityDialog(data.items[Number(button.dataset.qualityDetail)])));
}
async function qualityDialog(item){
 const editable=qualityMayResolve(item),isIssue=item.record_type==='issue',kind=workflowKinds[item.source_sheet],raw=item.raw||{};
 const dateKey=item.source_sheet==='Отёлы'?'Дата отёла':item.source_sheet==='Контрольные дойки'?'Test date':'Дата';
 const guessedDate=workflowDate(item.event_date||raw[dateKey]);
 showDialog(isIssue?'Проверка замечания':'Сопоставление исходной строки',`<p><strong>${h(item.reason||item.message)}</strong></p><p>${h(item.source_sheet||'Паспорт')} · строка ${h(item.source_row||'—')}</p>${isIssue?'':`<details open><summary>Сохранённые исходные сведения</summary>${rawFields(raw)}</details>`}${item.resolution_note?`<div class="notice">Результат: ${h(item.resolution_note)} · ${h(item.resolved_by||'')}</div>`:''}${editable?`<form id="quality-resolve"><div class="form-error" role="alert"></div>${isIssue?'':`<div class="field"><label for="quality-search">Найдите подтверждённый паспорт по ИНЖ или номеру</label><input id="quality-search" type="search" placeholder="Например, 9001" autocomplete="off"><button class="btn btn-secondary" type="button" id="quality-find">Найти паспорт</button></div><div class="field"><label for="quality-animal">Выбранное животное</label><select id="quality-animal" required><option value="">Сначала выполните поиск</option></select></div><div class="field"><label for="quality-date">Уточнённая дата события</label><input id="quality-date" type="date" value="${h(String(guessedDate).slice(0,10))}" required></div><details><summary>Уточнить поля события</summary><p>Пустые необязательные поля сохранят исходное значение.</p><div class="field-grid">${(eventFields[kind]||[]).map(([key,label,type,required,min,max],i)=>`<div class="field"><label for="quality-field-${i}">${h(label)}</label><input id="quality-field-${i}" data-quality-key="${h(key)}" type="${h(type)}" value="${h(workflowFieldValue(raw[key],type))}" ${required?'required':''} ${type==='number'?`step="any" ${min!==undefined?`min="${min}"`:''} ${max!==undefined?`max="${max}"`:''}`:''}></div>`).join('')}</div></details>`}<div class="field"><label for="quality-reason">Основание решения / результат проверки</label><textarea id="quality-reason" required minlength="5" maxlength="2000" rows="3"></textarea></div><button type="submit" class="btn btn-primary">${isIssue?'Зафиксировать проверку':'Связать и сохранить событие'}</button></form>`:'<p>Решение вносит специалист соответствующей службы. Руководителю доступен просмотр.</p>'}`);
 if(!editable)return;
 if(!isIssue)$('#quality-find').addEventListener('click',async()=>{try{const result=await api('/api/animals?q='+encodeURIComponent($('#quality-search').value));$('#quality-animal').innerHTML='<option value="">Выберите паспорт</option>'+result.items.map(a=>`<option value="${a.id}">${h([a.inventory,a.inj,a.name,date(a.birth_date)].filter(Boolean).join(' · '))}</option>`).join('');if(!result.items.length)toast('Паспорт не найден',true);}catch(e){toast(e.message,true);}});
 bindMutation($('#quality-resolve'),async()=>{const payload={expected_revision:item.revision||1,reason:workflowReason($('#quality-reason').value)};if(!isIssue){payload.animal_id=Number($('#quality-animal').value);payload.event_date=$('#quality-date').value;payload.data={};$$('[data-quality-key]').forEach(input=>{if(input.value!=='')payload.data[input.dataset.qualityKey]=input.type==='number'?Number(input.value):input.value;});}await api(isIssue?`/api/quality/issues/${item.id}/resolve`:`/api/quarantine/${item.id}/resolve`,{method:'POST',body:JSON.stringify(payload)});toast('Решение сохранено с автором и основанием');await refreshAfterMutation();});
}
function renderImport(){
 const links=`<div class="header-actions"><a class="btn btn-secondary" href="/downloads/demo.xlsx" download>Скачать учебный Excel</a><a class="btn btn-secondary" href="/downloads/data-validation.json" target="_blank" rel="noopener">Отчёт сверки набора</a></div>`;
 $('#main').innerHTML=pageHeader('Импорт данных','Девять таблиц → предварительный план → проверка соответствий → применение.',links)+`<section class="card"><div class="card-body"><p>Ручные записи сохраняются. Изменившаяся книга сравнивается с предыдущими исходными строками. Перенос строки не считается новым событием; спорные изменения требуют решения.</p>${publicDemo()?'<div class="notice">В демо импорт отключён. Скачайте учебную книгу и проверьте перенос в постоянной серверной версии по инструкции запуска.</div>':`<form id="import-form"><div class="field"><label for="import-file">Файл Excel с таблицами кейса</label><input id="import-file" type="file" accept=".xlsx" required></div><div class="form-error" role="alert"></div><button type="submit" class="btn btn-primary">Построить план изменений</button></form><div id="import-result" aria-live="polite"></div>`}</div></section>`;
 if(publicDemo())return;
 bindMutation($('#import-form'),async()=>{const file=$('#import-file').files[0];if(!file||!file.name.toLowerCase().endsWith('.xlsx'))throw Error('Выберите файл .xlsx');const form=new FormData();form.append('file',file);const result=await api('/api/import',{method:'POST',body:form});renderImportPlan(result.plan||result);toast('План готов. Рабочие записи ещё не изменены');});
}
// Candidate lists include duplicate conflicts even when automatic matching has
// omitted the corresponding row from the change list. IDs always come from API.
function importDecisionModel(plan){
 const changes=plan.changes||[],old=new Map(),incoming=new Map();
 const oldRow=c=>({id:c.source_record_id,source_sheet:c.source_sheet,source_row:c.source_row,before:c.before,keep:c.action==='keep_missing',acknowledged:c.match_reason==='explicit_keep'});
 for(const c of changes){if(c.action==='keep_missing')old.set(c.source_record_id,oldRow(c));if(c.action==='add')incoming.set(c.source_sheet+'!'+c.source_row,{key:c.source_sheet+'!'+c.source_row,...c});}
 for(const conflict of plan.conflicts||[]){
  if(conflict.code!=='duplicate_count_changed')continue;
  for(const id of conflict.old_sources||[]){if(!old.has(id)){const change=changes.find(c=>c.source_record_id===id);old.set(id,change?oldRow(change):{id,source_sheet:conflict.source_sheet,source_row:null,before:null,keep:false});}}
  for(const key of conflict.new_rows||[]){if(!incoming.has(key)){const split=key.lastIndexOf('!'),sheet=key.slice(0,split),row=Number(key.slice(split+1)),change=changes.find(c=>c.source_sheet===sheet&&c.source_row===row&&c.action!=='keep_missing');incoming.set(key,{key,source_sheet:sheet,source_row:row,raw:change?.raw||null});}}
 }
 return {old:[...old.values()],incoming:[...incoming.values()].filter(row=>[...old.values()].some(source=>source.source_sheet===row.source_sheet))};
}
function importDecisionPayload(model,selections,kept){
 const row_mappings={},used=new Set();
 for(const [key,id] of Object.entries(selections)){
  if(!id)continue;
  const row=model.incoming.find(item=>item.key===key),source=model.old.find(item=>item.id===id);
  if(!row||!source||row.source_sheet!==source.source_sheet)throw Error('Выберите исходную строку того же листа');
  if(used.has(id))throw Error('Одну прежнюю строку нельзя связать с двумя новыми. Проверьте соответствия');
  used.add(id);row_mappings[key]=id;
 }
 const keep_missing=[...new Set(kept)].filter(id=>!used.has(id));
 if(keep_missing.some(id=>!model.old.some(row=>row.id===id&&row.keep)))throw Error('Неизвестная строка для сохранения истории');
 return {row_mappings,keep_missing};
}
function sourceChoiceLabel(source){
 const identifiers=Object.entries(source.before||{}).filter(([key])=>/инв|инж|date|дата|клич|код/i.test(key)).map(([key,value])=>key+': '+value).join(' · ');
 return (source.source_row?'Прежняя строка '+source.source_row:'Прежний источник')+' · '+source.id.slice(-12)+(identifiers?' · '+identifiers:'');
}
function renderImportPlan(plan){
 const changes=plan.changes||[],conflicts=plan.conflicts||[],model=importDecisionModel(plan),canApply=plan.can_apply===true&&conflicts.length===0;
 const canRemap=!canApply&&(model.incoming.length||model.old.some(source=>source.keep));
 const mappingHTML=canRemap?`<h3>Уточнить соответствия</h3><p>Если строка исчезла из книги, подтвердите сохранение прежней истории либо свяжите новую строку с прежней. Одинаковые исходные строки различаются кодом источника; каждую можно выбрать только один раз. Ничего не удаляется автоматически.</p>${model.old.filter(source=>source.keep).map(source=>`<label class="checkbox-row"><input type="checkbox" data-keep-source="${h(source.id)}" ${source.acknowledged?'checked':''}>Сохранить прежнюю историю: ${h(source.source_sheet)} · ${h(sourceChoiceLabel(source))}</label>`).join('')}${model.incoming.map((row,index)=>`<div class="field"><label for="import-map-${index}">Строка новой книги ${h(row.source_sheet)} · ${h(row.source_row)} соответствует</label><select id="import-map-${index}" data-map-row="${h(row.key)}"><option value="">Отдельная новая запись / автоматическое сопоставление</option>${model.old.filter(source=>source.source_sheet===row.source_sheet).map(source=>`<option value="${h(source.id)}">${h(sourceChoiceLabel(source))}</option>`).join('')}</select>${row.raw?`<details><summary>Сведения новой строки</summary>${rawFields(row.raw)}</details>`:''}</div>`).join('')}`:'';
 $('#import-result').innerHTML=`<div class="import-result"><h2>План изменений</h2><p>Не изменились: ${num(plan.unchanged_rows||0)} строк. Противоречий: ${num(conflicts.length)}.</p><div class="quality-pills">${Object.entries(plan.counts||{}).map(([key,count])=>`<div class="quality-pill">${h(workflowLabel[key]||key)}<strong>${num(count)}</strong></div>`).join('')}</div>${!canApply?`<div class="notice notice-amber"><div><strong>Применение заблокировано до разбора</strong><ul>${conflicts.map(c=>`<li>${h(c.message)} ${h(c.source_sheet||'')}${c.source_row?' · строка '+h(c.source_row):''}</li>`).join('')}</ul><p>Если запись вручную исправлена в приложении или нарушена хронология, согласуйте данные в исходной книге и создайте новый план.</p></div></div>`:''}<details ${changes.length<20?'open':''}><summary>Просмотреть изменения (${num(changes.length)})</summary><div class="table-scroll"><table><thead><tr><th>Лист / строка</th><th>Действие</th><th>Было</th><th>В новой книге</th></tr></thead><tbody>${changes.map(c=>`<tr><td>${h(c.source_sheet)} · ${h(c.source_row)}</td><td>${h(workflowLabel[c.action]||c.action)}</td><td>${rawFields(c.before)}</td><td>${rawFields(c.raw)}</td></tr>`).join('')}</tbody></table></div></details>${canApply||canRemap?`<form id="import-decision"><div class="form-error" role="alert"></div>${mappingHTML}<div class="field"><label for="import-reason">Основание переноса / решения</label><textarea id="import-reason" minlength="5" maxlength="2000" rows="3" required></textarea></div>${canApply?`<label class="checkbox-row"><input id="import-confirm" type="checkbox" required>Изменения просмотрены, подтверждаю применение этого плана</label><button type="submit" class="btn btn-primary">Применить план к общей базе</button>`:`<button type="submit" class="btn btn-secondary">Пересчитать план с решениями</button>`}</form>`:'<p>Исправьте противоречия в исходной книге и постройте новый план.</p>'}</div>`;
 const form=$('#import-decision');if(!form)return;
 // Choosing a mapping excludes the same source from missing-history decisions.
 const syncChoices=()=>{const selected=new Set($$('[data-map-row]',form).map(input=>input.value).filter(Boolean));$$('[data-keep-source]',form).forEach(input=>{input.disabled=selected.has(input.dataset.keepSource);if(input.disabled)input.checked=false;});};
 $$('[data-map-row]',form).forEach(input=>input.addEventListener('change',syncChoices));syncChoices();
 bindMutation(form,async()=>{
  const reason=workflowReason($('#import-reason').value);
  if(!canApply){
   const selections=Object.fromEntries($$('[data-map-row]',form).map(input=>[input.dataset.mapRow,input.value]));
   const decisions=importDecisionPayload(model,selections,$$('[data-keep-source]:checked',form).map(input=>input.dataset.keepSource));
   if(!Object.keys(decisions.row_mappings).length&&!decisions.keep_missing.length)throw Error('Выберите подтверждённые соответствия или сохранение истории. Для остальных конфликтов исправьте книгу и создайте новый план');
   const result=await api('/api/import/remap',{method:'POST',body:JSON.stringify({plan_id:plan.plan_id,reason,...decisions})});
   renderImportPlan(result.plan||result);toast('План пересчитан; проверьте его перед применением');
  }else{
   if(!$('#import-confirm').checked)throw Error('Подтвердите просмотр изменений');
   const result=await api('/api/import/apply',{method:'POST',body:JSON.stringify({plan_id:plan.plan_id,expected_revision:plan.expected_revision,reason})});
   if(!result.applied){if(result.plan_id){renderImportPlan(result.plan||result);toast('Требуется проверить и подтвердить новый план');return;}throw Error('Изменения не применены; создайте новый план');}
   state.overview=null;$('#import-result').innerHTML='<div class="notice">План применён. Ручные записи сохранены, исходные версии и автор решения записаны в журнал.</div>';toast('Перенос завершён');
  }
 });
}
