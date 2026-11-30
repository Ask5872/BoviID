"""Transactional cattle records, revisions and human-confirmed review workflow."""
from __future__ import annotations
import json
import math
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from schema import EVENT_FIELDS, event_identity, bump_data_revision

WRITE = {'manager': [], 'zootechnician': ['insemination','calving','movement','exit'],
         'vet': ['treatment','vaccination'], 'operator': ['milk']}
ANIMAL_FIELDS = {'inventory','inj','name','sex','breed','birth_date','arrival_date','mother','father',
                 'origin','source_group','note','foreign_identifier','mother_animal_id','father_bull_code'}
RANGES = {'Milk (kg)':(0,150),'Fat (%)':(0,20),'Protein (%)':(0,20),'SCC (x1000/ml)':(0,100000),
          'DIM':(0,2000),'№ лактации':(1,30),'Курс, дн.':(1,366),'Ожидание по молоку, дн.':(0,366),
          'Вес телёнка, кг':(1,150),'Живой вес, кг':(1,2000)}
INTEGER_FIELDS = {'DIM','№ лактации','Курс, дн.','Ожидание по молоку, дн.'}
REQUIRED = {'insemination':['Бык'],'calving':['№ лактации'],'milk':['Milk (kg)'],
            'treatment':['Диагноз','Препарат','Курс, дн.','Ожидание по молоку, дн.'],
            'vaccination':['Мероприятие'],'movement':['Куда'],'exit':['Вид выбытия','Причина']}


class DomainError(Exception):
    def __init__(self,status,message):
        self.status,self.message=status,message
        super().__init__(message)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def dumps(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def number(value):
    if value in (None,'') or isinstance(value,bool):
        return None
    try:
        value=float(str(value).replace(',','.').replace(' ',''))
        return value if math.isfinite(value) else None
    except (TypeError,ValueError):
        return None


def begin(db):
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')


def require(user,roles):
    if user['role'] not in roles:
        raise DomainError(403,'Для вашей роли это действие недоступно')


def reason(value):
    if not isinstance(value,str) or not 3 <= len(value.strip()) <= 2000:
        raise DomainError(400,'Укажите содержательную причину или результат проверки (3–2000 символов)')
    return value.strip()


def revision(row,value):
    if isinstance(value,bool) or not isinstance(value,int) or value!=row['revision']:
        raise DomainError(409,'Запись уже изменена или версия не указана. Обновите карточку и повторите действие')


def audit(db,user,action,details):
    db.execute('INSERT INTO audit(timestamp,actor,action,details) VALUES(?,?,?,?)',
               (stamp(),user['username'],action,dumps(details)))


def date_value(value,label,optional=False):
    if optional and value in (None,''):
        return None
    try:
        parsed=date.fromisoformat(value)
    except (ValueError,TypeError):
        raise DomainError(400,f'«{label}»: требуется дата ГГГГ-ММ-ДД')
    if parsed>date.today():
        raise DomainError(400,f'«{label}»: фактическая дата не может быть в будущем')
    return parsed.isoformat()


def parse_event(payload,animal):
    if not isinstance(payload,dict) or payload.get('kind') not in REQUIRED:
        raise DomainError(400,'Неизвестный тип события')
    kind=payload['kind']; day=date_value(payload.get('event_date'),'Дата события')
    for field,label in [('birth_date','рождения'),('arrival_date','поступления')]:
        if animal.get(field) and day<animal[field]:
            raise DomainError(400,f'Событие раньше даты {label}')
    raw=payload.get('data')
    if not isinstance(raw,dict) or len(raw)>40:
        raise DomainError(400,'Неверные поля события')
    data={k:v for k,v in raw.items() if k!='child'}
    # Old source coordinates may be round-tripped by the correction form.
    for key,value in list(data.items()):
        if not isinstance(key,str): raise DomainError(400,'Название поля должно быть строкой')
        if key.startswith('_'):
            del data[key]; continue
        if (not isinstance(key,str) or len(key)>100 or isinstance(value,bool)
            or not isinstance(value,(str,int,float,type(None))) or len(str(value))>1000
            or isinstance(value,float) and not math.isfinite(value)):
            raise DomainError(400,'Некорректное значение события')
    for key in REQUIRED[kind]:
        if data.get(key) is None or str(data.get(key)).strip()=='':
            raise DomainError(400,f'Заполните поле «{key}»')
    for key,(lo,hi) in RANGES.items():
        if data.get(key) not in (None,''):
            value=number(data[key])
            if value is None or not lo<=value<=hi or key in INTEGER_FIELDS and not value.is_integer():
                raise DomainError(400,f'«{key}»: допустимо {lo}–{hi}'+(' (целое)' if key in INTEGER_FIELDS else ''))
            data[key]=int(value) if key in INTEGER_FIELDS else value
    if kind=='insemination' and data.get('Дата УЗИ'):
        ultrasound=date_value(data['Дата УЗИ'],'Дата УЗИ')
        if ultrasound<day:
            raise DomainError(400,'УЗИ не может быть раньше осеменения')
        data['Дата УЗИ']=ultrasound
    return kind,day,data


def validate_history(db,animal_id):
    animal=db.execute('SELECT * FROM animals WHERE id=?',(animal_id,)).fetchone()
    if not animal:
        raise DomainError(404,'Животное не найдено')
    rows=db.execute('SELECT kind,event_date FROM events WHERE animal_id=? AND is_void=0 ORDER BY event_date',
                    (animal_id,)).fetchall()
    lower=max(animal['birth_date'] or '',animal['arrival_date'] or '')
    if any(r['event_date']<lower for r in rows):
        raise DomainError(409,'Изменение противоречит истории: есть событие раньше рождения или поступления')
    exits=[r['event_date'] for r in rows if r['kind']=='exit']
    if len(exits)>1:
        raise DomainError(409,'Для животного уже зарегистрировано действующее выбытие')
    if exits and any(r['event_date']>exits[0] for r in rows):
        raise DomainError(409,'После указанного выбытия уже есть события. Исправьте дату или конфликтующие записи')


def _animal_fields(db,fields,current=None,*,validate_period=False):
    if not isinstance(fields,dict) or set(fields)-ANIMAL_FIELDS:
        raise DomainError(400,'Переданы неизвестные поля паспорта')
    out=dict(current or {})
    for key,value in fields.items():
        if key=='mother_animal_id':
            if value in (None,''):
                value=None
            elif isinstance(value,bool) or not str(value).isdigit():
                raise DomainError(400,'Выберите мать из реестра')
            else:
                value=int(value)
        else:
            if value is not None and not isinstance(value,(str,int)):
                raise DomainError(400,f'Некорректное поле «{key}»')
            value=str(value).strip() if value is not None else None
            if value=='': value=None
            if value and len(value)>(2000 if key=='note' else 200):
                raise DomainError(400,f'Слишком длинное поле «{key}»')
        out[key]=value
    for field,label in [('birth_date','Дата рождения'),('arrival_date','Дата поступления')]:
        out[field]=date_value(out.get(field),label,True)
    if out.get('birth_date') and out.get('arrival_date') and out['arrival_date']<out['birth_date']:
        raise DomainError(400,'Поступление не может быть раньше рождения')
    if out.get('inj'):
        out['inj']=re.sub(r'\s+','',out['inj']).upper()
    if not out.get('inventory') and not out.get('inj'):
        raise DomainError(400,'Укажите хотя бы инвентарный номер или ИНЖ')
    aid=out.get('id',-1)
    if out.get('inj') and (not current or out['inj']!=current.get('inj')):
        if db.execute("SELECT id FROM animals WHERE UPPER(REPLACE(inj,' ',''))=? AND id!=?",(out['inj'],aid)).fetchone():
            raise DomainError(409,'ИНЖ уже принадлежит другому паспорту')
    if out.get('inventory') and (validate_period or not current or any(out.get(k)!=current.get(k) for k in ('inventory','birth_date','arrival_date'))):
        lower=max(out.get('birth_date') or '',out.get('arrival_date') or '')
        own_end=db.execute("SELECT MIN(event_date) FROM events WHERE animal_id=? AND kind='exit' AND is_void=0",(aid,)).fetchone()[0] if current else None
        for other in db.execute('SELECT id FROM animals WHERE inventory=? AND id!=?',(out['inventory'],aid)):
            end=db.execute("SELECT MIN(event_date) FROM events WHERE animal_id=? AND kind='exit' AND is_void=0",(other['id'],)).fetchone()[0]
            other_dates=db.execute('SELECT birth_date,arrival_date FROM animals WHERE id=?',(other['id'],)).fetchone()
            other_start=max(other_dates['birth_date'] or '',other_dates['arrival_date'] or '')
            disjoint=(lower and end and lower>end) or (own_end and other_start and own_end<other_start)
            if not disjoint:
                raise DomainError(409,'Номер уже используется. Для повторного использования нужны подтверждённое выбытие и непересекающиеся даты')
    parent=out.get('mother_animal_id')
    if parent:
        visited={aid}
        while parent:
            if parent in visited:
                raise DomainError(409,'Родословная не может содержать цикл')
            visited.add(parent)
            row=db.execute('SELECT id,inventory,name,birth_date,mother_animal_id FROM animals WHERE id=?',(parent,)).fetchone()
            if not row:
                raise DomainError(400,'Выбранная мать не найдена')
            if out.get('birth_date') and row['birth_date'] and row['birth_date']>=out['birth_date']:
                raise DomainError(409,'Мать должна родиться раньше потомка')
            parent=row['mother_animal_id']
    if out.get('father_bull_code') and not db.execute('SELECT code FROM bulls WHERE code=?',(out['father_bull_code'],)).fetchone():
        raise DomainError(400,'Выберите отца из справочника быков')
    return out


def create_animal(db,user,fields,*,internal=False):
    if not internal: require(user,['zootechnician'])
    begin(db); values=_animal_fields(db,fields)
    names=sorted(ANIMAL_FIELDS)
    cursor=db.execute(f"INSERT INTO animals({','.join(names)},status,revision,created_by,updated_at) VALUES({','.join('?' for _ in names)},'в стаде',1,?,?)",
                      [values.get(k) for k in names]+[user['username'],stamp()])
    result=dict(db.execute('SELECT * FROM animals WHERE id=?',(cursor.lastrowid,)).fetchone())
    audit(db,user,'Создание паспорта',{'animal_id':result['id'],'after':result})
    bump_data_revision(db)
    return result


def update_animal(db,user,aid,payload,*,linked_calving_update=False):
    require(user,['zootechnician']); begin(db)
    row=db.execute('SELECT * FROM animals WHERE id=?',(aid,)).fetchone()
    if not row: raise DomainError(404,'Животное не найдено')
    revision(row,payload.get('expected_revision')); why=reason(payload.get('reason'))
    old=dict(row); fields=payload.get('fields')
    if isinstance(fields,dict) and fields.get('source_group')!=old.get('source_group') and 'source_group' in fields:
        if db.execute("SELECT id FROM events WHERE animal_id=? AND kind='movement' AND is_void=0 LIMIT 1",(aid,)).fetchone():
            raise DomainError(409,'Группу изменяют событием перемещения, чтобы сохранить историю')
    new=_animal_fields(db,fields,old)
    if not linked_calving_update:
        linked=db.execute("SELECT event_date,animal_id FROM events WHERE child_animal_id=? AND is_void=0 AND kind='calving'",(aid,)).fetchone()
        if linked and (new.get('birth_date')!=linked['event_date'] or new.get('mother_animal_id')!=linked['animal_id']):
            raise DomainError(409,'Дата рождения и мать связаны с отёлом. Исправьте или отмените соответствующий отёл с подтверждением связи')
    db.execute('INSERT INTO animal_versions(animal_id,revision,snapshot_json,actor,reason,changed_at) VALUES(?,?,?,?,?,?)',
               (aid,row['revision'],dumps(old),user['username'],why,stamp()))
    names=sorted(ANIMAL_FIELDS)
    db.execute(f"UPDATE animals SET {','.join(k+'=?' for k in names)},revision=revision+1,updated_at=?,created_by=COALESCE(created_by,?) WHERE id=?",
               [new.get(k) for k in names]+[stamp(),user['username'],aid])
    validate_history(db,aid)
    # A changed parent's birth date must remain earlier than every linked child.
    if new.get('birth_date') and db.execute('SELECT id FROM animals WHERE mother_animal_id=? AND birth_date<=?',(aid,new['birth_date'])).fetchone():
        raise DomainError(409,'Новая дата рождения противоречит связанному потомку')
    result=dict(db.execute('SELECT * FROM animals WHERE id=?',(aid,)).fetchone())
    resolved=['missing_registry']
    if result.get('inj'): resolved.append('missing_inj')
    db.execute("UPDATE quality_issues SET status='resolved',resolved_by=?,resolved_at=?,resolution_note=?,revision=revision+1 WHERE animal_id=? AND status='open' AND code IN ("+','.join('?' for _ in resolved)+')',
               [user['username'],stamp(),why,aid]+resolved)
    audit(db,user,'Изменение паспорта',{'animal_id':aid,'reason':why,'before':old,'after':result})
    bump_data_revision(db)
    return result


def _check_duplicate(db,aid,kind,day,data,ignore=None):
    identity=event_identity(aid,kind,day,data)
    for row in db.execute('SELECT id,data_json FROM events WHERE animal_id=? AND kind=? AND event_date=? AND is_void=0',
                          (aid,kind,day)):
        if row['id']!=ignore and event_identity(aid,kind,day,json.loads(row['data_json']))==identity:
            raise DomainError(409,'Такое действующее событие уже существует')
    return identity


def _state_after_events(db,aid,restore_active=False):
    exit_row=db.execute("SELECT id FROM events WHERE animal_id=? AND kind='exit' AND is_void=0 LIMIT 1",(aid,)).fetchone()
    if exit_row:
        status='выбыл'
    else:
        current=db.execute('SELECT status FROM animals WHERE id=?',(aid,)).fetchone()[0]
        status='в стаде' if restore_active else current
    db.execute('UPDATE animals SET status=?,revision=revision+1,updated_at=? WHERE id=?',(status,stamp(),aid))


def validate_inventory_period(db,aid):
    """An exit correction cannot reopen an already reused collar's lifetime."""
    animal=dict(db.execute('SELECT * FROM animals WHERE id=?',(aid,)).fetchone())
    if not animal.get('inventory'): return
    # Force the existing shared-identifier interval validation with the new exit.
    _animal_fields(db,{},animal,validate_period=True)


def add_event(db,user,aid,payload):
    require(user,[r for r,kinds in WRITE.items() if payload.get('kind') in kinds]); begin(db)
    row=db.execute('SELECT * FROM animals WHERE id=?',(aid,)).fetchone()
    if not row: raise DomainError(404,'Животное не найдено')
    animal=dict(row); kind,day,data=parse_event(payload,animal)
    exit_day=db.execute("SELECT MIN(event_date) FROM events WHERE animal_id=? AND kind='exit' AND is_void=0",(aid,)).fetchone()[0]
    if exit_day and day>exit_day: raise DomainError(400,'Событие позже подтверждённого выбытия')
    if kind=='exit' and exit_day: raise DomainError(409,'Выбытие уже зарегистрировано')
    identity=_check_duplicate(db,aid,kind,day,data)
    child=payload.get('child') or (payload.get('data') or {}).get('child')
    child_record=None
    if child:
        if kind!='calving' or not isinstance(child,dict): raise DomainError(400,'Потомок создаётся только вместе с отёлом')
        child=dict(child)
        if child.get('birth_date') not in (None,'',day): raise DomainError(400,'Дата рождения потомка должна совпадать с отёлом')
        child.update(birth_date=day,arrival_date=child.get('arrival_date') or day,mother_animal_id=aid)
        child_record=create_animal(db,user,child,internal=True)
        data['Инв. № телёнка']=child_record.get('inventory')
        data['Пол телёнка']=child_record.get('sex')
        identity=_check_duplicate(db,aid,kind,day,data)
    cursor=db.execute('''INSERT INTO events(animal_id,kind,event_date,data_json,source_sheet,source_row,
                       created_by,created_at,revision,is_void,event_identity,child_animal_id)
                       VALUES(?,?,?,?,?,NULL,?,?,1,0,?,?)''',
                      (aid,kind,day,dumps(data),'Ручной ввод',user['username'],stamp(),identity,
                       child_record['id'] if child_record else None))
    validate_history(db,aid)
    if kind=='exit': validate_inventory_period(db,aid)
    _state_after_events(db,aid)
    result=dict(db.execute('SELECT * FROM events WHERE id=?',(cursor.lastrowid,)).fetchone())
    result['data']=json.loads(result.pop('data_json'))
    if child_record: result['child']=child_record
    audit(db,user,'Добавление события',{'animal_id':aid,'event_id':result['id'],'kind':kind,'event_date':day,'data':data})
    bump_data_revision(db)
    return result


def change_event(db,user,eid,payload,*,void=False):
    begin(db)
    row=db.execute('SELECT * FROM events WHERE id=?',(eid,)).fetchone()
    if not row: raise DomainError(404,'Событие не найдено')
    require(user,[r for r,kinds in WRITE.items() if row['kind'] in kinds])
    revision(row,payload.get('expected_revision')); why=reason(payload.get('reason'))
    if row['is_void']: raise DomainError(409,'Событие уже отменено')
    old=dict(row); aid=row['animal_id']; animal=dict(db.execute('SELECT * FROM animals WHERE id=?',(aid,)).fetchone())
    if row['child_animal_id'] and void and payload.get('detach_child') is not True:
        raise DomainError(409,'У отёла есть паспорт потомка. Подтвердите detach_child=true: паспорт сохранится, производная связь будет помечена для проверки')
    if void:
        day=row['event_date']; data=json.loads(row['data_json']); identity=None
    else:
        _,day,data=parse_event({'kind':row['kind'],'event_date':payload.get('event_date'),'data':payload.get('data')},animal)
        identity=_check_duplicate(db,aid,row['kind'],day,data,eid)
    if row['child_animal_id']:
        child=dict(db.execute('SELECT * FROM animals WHERE id=?',(row['child_animal_id'],)).fetchone())
        if not void:
            # The linked passport is authoritative for the child's identifiers.
            data['Инв. № телёнка']=child.get('inventory')
            data['Пол телёнка']=child.get('sex')
            identity=_check_duplicate(db,aid,row['kind'],day,data,eid)
        if void:
            fields={'mother_animal_id':None,'mother':None}
        elif day!=row['event_date']:
            fields={'birth_date':day}
            if child.get('arrival_date')==row['event_date']: fields['arrival_date']=day
        else: fields=None
        if fields:
            update_animal(db,user,child['id'],{'expected_revision':child['revision'],'reason':why,'fields':fields},linked_calving_update=True)
        if void:
            db.execute("INSERT INTO quality_issues(animal_id,event_id,code,severity,message,status) VALUES(?,?,?,'warning',?,'open')",
                       (child['id'],eid,'voided_birth_link','Исходный отёл отменён. Паспорт сохранён; подтвердите происхождение и дату рождения.'))
    db.execute('INSERT INTO event_versions(event_id,revision,snapshot_json,actor,reason,changed_at) VALUES(?,?,?,?,?,?)',
               (eid,row['revision'],dumps(old),user['username'],why,stamp()))
    db.execute('UPDATE events SET event_date=?,data_json=?,is_void=?,revision=revision+1,updated_at=?,event_identity=? WHERE id=?',
               (day,dumps(data),int(void),stamp(),identity,eid))
    validate_history(db,aid)
    if row['kind']=='exit': validate_inventory_period(db,aid)
    _state_after_events(db,aid,restore_active=void and row['kind']=='exit')
    result=dict(db.execute('SELECT * FROM events WHERE id=?',(eid,)).fetchone())
    audit(db,user,'Отмена события' if void else 'Исправление события',{'animal_id':aid,'event_id':eid,'reason':why,'before':old,'after':result})
    bump_data_revision(db); result['data']=json.loads(result.pop('data_json'))
    return result


def review_treatment(db,user,eid,payload):
    require(user,['vet']); begin(db)
    row=db.execute("SELECT * FROM events WHERE id=? AND kind='treatment' AND is_void=0",(eid,)).fetchone()
    if not row: raise DomainError(404,'Действующая запись лечения не найдена')
    if payload.get('expected_revision') is not None: revision(row,payload['expected_revision'])
    note=reason(payload.get('note'))
    if db.execute('SELECT 1 FROM treatment_reviews WHERE event_id=? AND reviewed_revision=?',(eid,row['revision'])).fetchone():
        raise DomainError(409,'Эта версия записи лечения уже проверена')
    db.execute('INSERT INTO treatment_reviews VALUES(?,?,?,?,?)',(eid,row['revision'],user['username'],note,stamp()))
    review=dict(db.execute('SELECT * FROM treatment_reviews WHERE event_id=? AND reviewed_revision=?',(eid,row['revision'])).fetchone())
    audit(db,user,'Проверка ограничения по молоку',review); bump_data_revision(db)
    return {'ok':True,'review':review}


def lactations(events):
    live=[e for e in events if not e.get('is_void')]
    calvings=sorted([e for e in live if e['kind']=='calving'],key=lambda e:(e['event_date'],e['id']))
    cycles={}
    for event in live:
        if event['kind']!='milk': continue
        kg=number(event['data'].get('Milk (kg)'))
        if kg is None: continue
        prior=[c for c in calvings if c['event_date']<=event['event_date']]
        calving=prior[-1] if prior else None
        cycle_id=calving['id'] if calving else None
        n=number(calving['data'].get('№ лактации')) if calving else None
        valid=n is not None and n.is_integer() and n>=1
        record=cycles.setdefault(cycle_id,{'calving_event_id':cycle_id,'number':str(int(n)) if valid else 'Не определена',
                                         'start_date':calving['event_date'] if calving else None,'values':[]})
        record['values'].append(kg)
    return [{**{k:v for k,v in record.items() if k!='values'},'tests':len(record['values']),
             'avg_kg':round(sum(record['values'])/len(record['values']),2),'max_kg':max(record['values'])}
            for record in cycles.values()]


GROUP_ALIASES={'дойная гр. 1':'Дойное 1','дойн.1':'Дойное 1','дойная гр. 2':'Дойное 2',
               'сухостойные':'Сухостой','тёлки 6-12 мес.':'Тёлки 6-12 мес','телки 6-12 мес':'Тёлки 6-12 мес'}
GROUP_SQL="group_name(COALESCE((SELECT json_extract(m.data_json,'$.\"Куда\"') FROM events m WHERE m.animal_id=a.id AND m.kind='movement' AND m.is_void=0 ORDER BY m.event_date DESC,m.id DESC LIMIT 1),a.source_group))"
ISSUE_SQL="(a.inj IS NULL OR a.inj='' OR a.birth_date IS NULL OR (a.source_row IS NULL AND a.created_by IS NULL) OR (a.status='в стаде' AND "+GROUP_SQL+"='Не указана') OR EXISTS(SELECT 1 FROM quality_issues q WHERE q.animal_id=a.id AND q.status='open' AND q.severity!='info'))"


def group_name(value):
    value=str(value or '').strip()
    return GROUP_ALIASES.get(value.lower(),value) or 'Не указана'


def meta(db):
    values={r['key']:r['value'] for r in db.execute('SELECT * FROM import_meta')}
    original=values.get('as_of') or values.get('latest_event_date')
    latest=db.execute('SELECT MAX(event_date) FROM events WHERE is_void=0').fetchone()[0]
    values['source_as_of']=original
    values['as_of']=max(x for x in (original,latest) if x) if original or latest else None
    values['source']=values.get('source_file') or 'Локальный набор данных'
    return values


def prepare_queries(db):
    db.create_function('casefold',1,lambda x:str(x or '').casefold(),deterministic=True)
    db.create_function('group_name',1,group_name,deterministic=True)
    db.create_function('metric_number',1,number,deterministic=True)


def animal_dict(db,row,detailed=False):
    animal=dict(row)
    if '_group' not in animal:
        movement=db.execute("SELECT data_json FROM events WHERE animal_id=? AND kind='movement' AND is_void=0 ORDER BY event_date DESC,id DESC LIMIT 1",(animal['id'],)).fetchone()
        animal['_group']=json.loads(movement[0]).get('Куда') if movement else animal.get('source_group')
    animal['group']=group_name(animal.pop('_group')); animal['active']=animal.get('status')=='в стаде'
    animal['issues']=[]
    if not animal.get('inj'): animal['issues'].append('Не указан ИНЖ')
    if not animal.get('birth_date'): animal['issues'].append('Нет даты рождения')
    if not animal.get('source_row') and not animal.get('created_by'): animal['issues'].append('Нет записи в реестре')
    if animal['active'] and animal['group']=='Не указана': animal['issues'].append('Не указана группа')
    count=animal.pop('_quality_count',None)
    if count is None:
        count=db.execute("SELECT COUNT(*) FROM quality_issues WHERE animal_id=? AND status='open' AND severity!='info'",(animal['id'],)).fetchone()[0]
    if count: animal['issues'].append(f'Открытых замечаний: {count}')
    if detailed:
        animal['quality']=[dict(r) for r in db.execute("SELECT * FROM quality_issues WHERE animal_id=? ORDER BY CASE severity WHEN 'error' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,id",(animal['id'],))]
        if animal.get('mother_animal_id'):
            mother=db.execute('SELECT id,inventory,inj,name,birth_date FROM animals WHERE id=?',(animal['mother_animal_id'],)).fetchone()
            animal['mother_animal']=dict(mother) if mother else None
            animal['mother_record']=animal['mother_animal']
        if animal.get('father_bull_code'):
            bull=db.execute('SELECT * FROM bulls WHERE code=?',(animal['father_bull_code'],)).fetchone()
            animal['father_bull']=dict(bull) if bull else None
            animal['father_record']=animal['father_bull']
        animal['history']=[dict(r) for r in db.execute('SELECT revision,actor,reason,changed_at,snapshot_json FROM animal_versions WHERE animal_id=? ORDER BY revision DESC',(animal['id'],))]
    return animal


def query_animals(db,query):
    prepare_queries(db); get=lambda key,default='':query.get(key,[default])[0]
    clauses=[]; values=[]; q=str(get('q')).strip()[:100]
    if q:
        clauses.append('(casefold(a.name) LIKE ? OR a.inventory LIKE ? OR casefold(a.inj) LIKE ? OR casefold(a.foreign_identifier) LIKE ?)')
        values+=['%'+q.casefold()+'%']*4
    status=get('status')
    if status in ('active','в стаде'): clauses.append("a.status='в стаде'")
    elif status in ('exited','выбыл'): clauses.append("a.status NOT IN ('в стаде','неизвестно')")
    if get('needs_review') in ('1','true'): clauses.append(ISSUE_SQL)
    if get('group'): clauses.append(GROUP_SQL+'=?'); values.append(get('group'))
    where=' WHERE '+' AND '.join(clauses) if clauses else ''
    total=db.execute('SELECT COUNT(*) FROM animals a'+where,values).fetchone()[0]
    try: page=max(1,int(get('page','1')))
    except ValueError: raise DomainError(400,'Некорректная страница')
    pages=max(1,math.ceil(total/50)); page=min(page,pages)
    sql=('SELECT a.*,'+GROUP_SQL+" AS _group,(SELECT COUNT(*) FROM quality_issues q WHERE q.animal_id=a.id AND q.status='open' AND q.severity!='info') AS _quality_count FROM animals a"+where+' ORDER BY CAST(a.inventory AS INTEGER),a.id LIMIT 50 OFFSET ?')
    return {'items':[animal_dict(db,r) for r in db.execute(sql,values+[(page-1)*50])],
            'total':total,'page':page,'pages':pages}


def build_tasks(db,role,status='pending',reference_date=None):
    if status not in ('pending','open','reviewed','all'):
        raise DomainError(400,'Неизвестный статус задачи')
    reference=(reference_date.isoformat() if isinstance(reference_date,date) else reference_date) or date.today().isoformat()
    latest=db.execute('SELECT MAX(event_date) FROM events WHERE is_void=0').fetchone()[0]
    as_of=max(reference,latest or reference,meta(db).get('as_of') or reference); items=[]
    if role in ('vet','manager','operator'):
        rows=db.execute("""SELECT e.*,a.inventory,a.name,a.status AS animal_status,
          r.note AS review_note,r.reviewed_by,r.reviewed_at FROM events e JOIN animals a ON a.id=e.animal_id
          LEFT JOIN treatment_reviews r ON r.event_id=e.id AND r.reviewed_revision=e.revision
          WHERE e.kind='treatment' AND e.is_void=0 ORDER BY e.event_date,e.id""")
        for row in rows:
            data=json.loads(row['data_json']); course=number(data.get('Курс, дн.')); wait=number(data.get('Ожидание по молоку, дн.'))
            known=course is not None and wait is not None and course>=1 and wait>=0 and course.is_integer() and wait.is_integer()
            if known and wait==0: continue
            reviewed=bool(row['reviewed_at']); state='reviewed' if reviewed else 'pending'
            if status not in ('all',state) and not(status=='open' and state=='pending'): continue
            due=(date.fromisoformat(row['event_date'])+timedelta(days=int(course+wait))).isoformat() if known else row['event_date']
            items.append({'animal_id':row['animal_id'],'inventory':row['inventory'],'name':row['name'],
              'animal_status':row['animal_status'],'treatment_event_id':row['id'],'event_revision':row['revision'],
              'review_status':state,'reviewed_by':row['reviewed_by'],'reviewed_at':row['reviewed_at'],'note':row['review_note'] if role!='operator' else None,
              'type':'milk_review','title':'Проверить окончание ограничений по молоку' if known else 'Уточнить срок ожидания по молоку',
              'due_date':due,'overdue':not reviewed and due<as_of,
              'reason':'Задача остаётся открытой до записи результата проверки ветврачом. Расчётная дата не разрешает сдачу молока.'})
    if role in ('manager','zootechnician') and status in ('pending','open','all'):
        for row in db.execute("SELECT id,inventory,name FROM animals WHERE status='в стаде' AND (inj IS NULL OR inj='' OR birth_date IS NULL OR birth_date='')"):
            items.append({'animal_id':row['id'],'inventory':row['inventory'],'name':row['name'],'type':'identity',
              'title':'Уточнить реквизиты паспорта','due_date':as_of,'review_status':'pending','overdue':False,
              'reason':'Отсутствует ИНЖ или дата рождения. Исправьте реквизиты паспорта с указанием причины.'})
    items.sort(key=lambda x:(x['due_date'],str(x['inventory'])))
    return {'items':items,'as_of':as_of,'pending':sum(x['review_status']=='pending' for x in items),
            'note':'Просроченные проверки сохраняются до подтверждения ветврачом; исправление лечения открывает проверку новой версии.'}


def overview(db,allowed_kinds):
    prepare_queries(db)
    stats=db.execute("""SELECT COUNT(*) AS animals,COALESCE(SUM(status='в стаде'),0) AS active,
      COALESCE(SUM(status NOT IN ('в стаде','неизвестно')),0) AS exited,
      COALESCE(SUM(inj IS NULL OR inj=''),0) AS missing_inj FROM animals""").fetchone()
    counts=dict(stats)
    counts['events']=db.execute('SELECT COUNT(*) FROM events WHERE is_void=0').fetchone()[0]
    counts['void_events']=db.execute('SELECT COUNT(*) FROM events WHERE is_void=1').fetchone()[0]
    counts['quarantine']=db.execute("SELECT COUNT(*) FROM quarantine WHERE status='open'").fetchone()[0]
    incomplete=db.execute('SELECT COUNT(*) FROM animals a WHERE '+ISSUE_SQL).fetchone()[0]
    groups=[dict(r) for r in db.execute('SELECT grouped.group_value AS name,COUNT(*) AS count FROM (SELECT '+GROUP_SQL+" AS group_value FROM animals a WHERE a.status='в стаде') grouped GROUP BY grouped.group_value ORDER BY count DESC")]
    last=db.execute("SELECT MAX(event_date) FROM events WHERE kind='milk' AND is_void=0").fetchone()[0]
    milk=[]
    if last:
        milk=[dict(r) for r in db.execute("""SELECT substr(event_date,1,7)||'-01' AS date,
          ROUND(AVG(metric_number(json_extract(data_json,'$."Milk (kg)"'))),2) AS avg_kg,COUNT(*) AS count
          FROM events WHERE kind='milk' AND is_void=0 AND event_date>=date(?,'start of month','-11 months')
          AND metric_number(json_extract(data_json,'$."Milk (kg)"')) BETWEEN 0 AND 150
          GROUP BY substr(event_date,1,7) ORDER BY date""",(last,))]
    recent=[]
    for row in db.execute('SELECT e.*,a.inventory,a.name FROM events e JOIN animals a ON a.id=e.animal_id WHERE e.is_void=0 AND e.kind IN ('+','.join('?' for _ in allowed_kinds)+') ORDER BY e.event_date DESC,e.id DESC LIMIT 8',allowed_kinds):
        item=dict(row);item['data']=json.loads(item.pop('data_json'));recent.append(item)
    return {'counts':counts,'groups':groups,'milk':milk,'recent':recent,'meta':meta(db),
            'issues':[{'code':'quarantine','label':'Несопоставленные строки','count':counts['quarantine']},
                      {'code':'inj','label':'Паспорта без ИНЖ','count':counts['missing_inj']},
                      {'code':'incomplete','label':'Паспорта требуют проверки','count':incomplete}]}


def resolve_quality_issue(db,user,issue_id,payload):
    begin(db)
    row=db.execute('SELECT * FROM quality_issues WHERE id=?',(issue_id,)).fetchone()
    if not row: raise DomainError(404,'Замечание не найдено')
    require(user,['vet'] if row['source_sheet'] in ('Ветжурнал','Ветмероприятия') else ['zootechnician'])
    revision(row,payload.get('expected_revision')); why=reason(payload.get('reason'))
    if row['status']=='resolved': raise DomainError(409,'Замечание уже обработано')
    db.execute("UPDATE quality_issues SET status='resolved',revision=revision+1,resolved_by=?,resolved_at=?,resolution_note=? WHERE id=?",
               (user['username'],stamp(),why,issue_id))
    audit(db,user,'Разбор замечания',{'issue_id':issue_id,'animal_id':row['animal_id'],'reason':why})
    bump_data_revision(db)
    return {'ok':True,'issue':dict(db.execute('SELECT * FROM quality_issues WHERE id=?',(issue_id,)).fetchone())}
