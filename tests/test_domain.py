"""Regression tests for audited chronology, versioning and record integrity."""
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import domain
from import_data import SCHEMA
from schema import ensure_schema,event_identity

ZO={'username':'zoe','role':'zootechnician'}
VET={'username':'vera','role':'vet'}
OP={'username':'oleg','role':'operator'}


class DomainTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='boviid-domain-test-')
        self.path=Path(self.temp.name)/'test.sqlite'
        self.db=self.connection()
        self.db.executescript(SCHEMA); ensure_schema(self.db); self.db.commit()
        with self.db:
            self.animal=domain.create_animal(self.db,ZO,{'inventory':'100','inj':'KZT100','name':'Тестовая',
                 'birth_date':'2020-01-01','arrival_date':'2021-01-01','source_group':'Дойное 1'})
        self.aid=self.animal['id']

    def connection(self):
        db=sqlite3.connect(self.path,timeout=20); db.row_factory=sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON'); return db

    def tearDown(self):
        self.db.close(); self.temp.cleanup()

    def add(self,kind,day,data,**extra):
        user=VET if kind in ('treatment','vaccination') else OP if kind=='milk' else ZO
        with self.db:
            return domain.add_event(self.db,user,self.aid,{'kind':kind,'event_date':day,'data':data,**extra})

    def animal_now(self,aid=None):
        return dict(self.db.execute('SELECT * FROM animals WHERE id=?',(aid or self.aid,)).fetchone())

    def correct(self,event,data=None,day=None,user=ZO,**extra):
        with self.db:
            return domain.change_event(self.db,user,event['id'],{'expected_revision':event['revision'],
              'reason':'Проверено по первичному документу','event_date':day or event['event_date'],
              'data':data if data is not None else event['data'],**extra})

    def assert_error(self,status,fn):
        with self.assertRaises(domain.DomainError) as error:
            with self.db: fn()
        self.assertEqual(error.exception.status,status)

    def test_backdated_exit_cannot_precede_existing_event(self):
        self.add('milk','2026-05-02',{'Milk (kg)':30})
        self.assert_error(409,lambda:self.add('exit','2026-05-01',{'Вид выбытия':'Продажа','Причина':'Договор'}))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0],1)
        self.assertEqual(self.animal_now()['status'],'в стаде')

    def test_correcting_exit_or_birth_cannot_break_history(self):
        self.add('milk','2026-05-02',{'Milk (kg)':30})
        exit_event=self.add('exit','2026-05-10',{'Вид выбытия':'Продажа','Причина':'Договор'})
        self.assert_error(409,lambda:self.correct(exit_event,day='2026-05-01'))
        current=self.animal_now()
        self.assert_error(409,lambda:domain.update_animal(self.db,ZO,self.aid,{'expected_revision':current['revision'],
           'reason':'Дата уточнена','fields':{'birth_date':'2026-05-03','arrival_date':'2026-05-03'}}))
        self.assertEqual(self.db.execute('SELECT event_date FROM events WHERE id=?',(exit_event['id'],)).fetchone()[0],'2026-05-10')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM event_versions').fetchone()[0],0)

    def test_optimistic_revision_preserves_winner(self):
        with self.db:
            edited=domain.update_animal(self.db,ZO,self.aid,{'expected_revision':1,'reason':'Внесён иностранный номер',
                'fields':{'foreign_identifier':'DE-123','name':'Исправленная'}})
        self.assertEqual(edited['revision'],2)
        self.assert_error(409,lambda:domain.update_animal(self.db,ZO,self.aid,{'expected_revision':1,
           'reason':'Устаревший экран','fields':{'name':'Потерянное изменение'}}))
        self.assertEqual(self.animal_now()['name'],'Исправленная')
        history=self.db.execute('SELECT * FROM animal_versions').fetchone()
        self.assertEqual(json.loads(history['snapshot_json'])['name'],'Тестовая')

    def test_roles_enforce_animal_and_event_mutations(self):
        self.assert_error(403,lambda:domain.create_animal(self.db,VET,{'inventory':'200'}))
        event=self.add('milk','2026-05-01',{'Milk (kg)':30})
        self.assert_error(403,lambda:self.correct(event,user=ZO))
        self.assert_error(403,lambda:domain.review_treatment(self.db,OP,event['id'],{'note':'Проверено'}))

    def test_void_or_delayed_exit_cannot_overlap_reused_inventory(self):
        event=self.add('exit','2024-01-01',{'Вид выбытия':'Продажа','Причина':'Документ'})
        with self.db: domain.create_animal(self.db,ZO,{'inventory':'100','birth_date':'2024-01-02'})
        self.assert_error(409,lambda:domain.change_event(self.db,ZO,event['id'],{'expected_revision':1,'reason':'Отмена продажи'},void=True))
        self.assert_error(409,lambda:self.correct(event,day='2024-01-03'))
        self.assertEqual(self.animal_now()['status'],'выбыл')

    def test_direct_child_birth_edit_cannot_bypass_linked_calving(self):
        event=self.add('calving','2026-03-01',{'№ лактации':2},child={'inventory':'CALF1'})
        child_id=event['child']['id']
        self.assert_error(409,lambda:domain.update_animal(self.db,ZO,child_id,{'expected_revision':1,
          'reason':'Дата уточнена','fields':{'birth_date':'2026-02-28'}}))
        self.assert_error(409,lambda:domain.update_animal(self.db,ZO,child_id,{'expected_revision':1,
          'reason':'Родитель уточнён','fields':{'mother_animal_id':None}}))

    def test_pedigree_links_and_cycle_rejection(self):
        with self.db:
            self.db.execute("INSERT INTO bulls VALUES('B1','Бык','Голштинская','Поставщик','KZ')")
            child=domain.create_animal(self.db,ZO,{'inventory':'200','birth_date':'2026-01-01',
                 'mother_animal_id':self.aid,'father_bull_code':'B1'})
        detail=domain.animal_dict(self.db,self.db.execute('SELECT * FROM animals WHERE id=?',(child['id'],)).fetchone(),True)
        self.assertEqual(detail['mother_animal']['id'],self.aid)
        self.assertEqual(detail['father_bull']['code'],'B1')
        self.assert_error(409,lambda:domain.update_animal(self.db,ZO,self.aid,{'expected_revision':1,'reason':'Проверка цикла',
            'fields':{'mother_animal_id':child['id'],'birth_date':None,'arrival_date':None}}))

    def test_reused_inventory_date_edit_cannot_overlap(self):
        self.add('exit','2024-01-01',{'Вид выбытия':'Продажа','Причина':'Документ'})
        with self.db:
            later=domain.create_animal(self.db,ZO,{'inventory':'100','inj':'KZT200','birth_date':'2024-01-02','arrival_date':'2024-01-02'})
        self.assert_error(409,lambda:domain.update_animal(self.db,ZO,later['id'],{'expected_revision':1,'reason':'Перепроверка даты',
           'fields':{'birth_date':'2023-01-01','arrival_date':'2023-01-01'}}))

    def test_correction_and_void_preserve_versions_and_metrics(self):
        event=self.add('milk','2026-05-01',{'Milk (kg)':30})
        edited=self.correct(event,{'Milk (kg)':35},user=OP)
        with self.db:
            canceled=domain.change_event(self.db,OP,event['id'],{'expected_revision':edited['revision'],'reason':'Ошибочная запись'},void=True)
        self.assertEqual(canceled['revision'],3); self.assertEqual(canceled['is_void'],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM event_versions').fetchone()[0],2)
        summary=domain.overview(self.db,['milk'])
        self.assertEqual(summary['counts']['events'],0); self.assertEqual(summary['counts']['void_events'],1)
        self.assertEqual(summary['milk'],[])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM audit WHERE action IN ('Исправление события','Отмена события')").fetchone()[0],2)

    def test_void_exit_restores_active_status(self):
        event=self.add('exit','2026-05-01',{'Вид выбытия':'Продажа','Причина':'Документ'})
        with self.db:
            domain.change_event(self.db,ZO,event['id'],{'expected_revision':1,'reason':'Продажа отменена'},void=True)
        self.assertEqual(self.animal_now()['status'],'в стаде')

    def test_historical_event_does_not_reactivate_incomplete_exited_registry(self):
        with self.db: self.db.execute("UPDATE animals SET status='выбыл' WHERE id=?",(self.aid,))
        event=self.add('milk','2026-01-01',{'Milk (kg)':30})
        self.assertEqual(self.animal_now()['status'],'выбыл')
        self.correct(event,{'Milk (kg)':31},user=OP)
        self.assertEqual(self.animal_now()['status'],'выбыл')

    def test_overdue_task_persists_review_is_revision_scoped(self):
        data={'Диагноз':'Проверка','Препарат':'Тест','Курс, дн.':2,'Ожидание по молоку, дн.':7}
        event=self.add('treatment','2025-01-01',data)
        tasks=domain.build_tasks(self.db,'vet',reference_date='2026-12-01')
        self.assertEqual(len(tasks['items']),1); self.assertTrue(tasks['items'][0]['overdue'])
        self.assertEqual(tasks['items'][0]['due_date'],'2025-01-10')
        with self.db: domain.review_treatment(self.db,VET,event['id'],{'note':'Проверка выполнена по документам','expected_revision':1})
        self.assertEqual(domain.build_tasks(self.db,'vet')['items'],[])
        self.assertEqual(domain.build_tasks(self.db,'vet','all')['items'][0]['review_status'],'reviewed')
        edited=self.correct(event,{**data,'Ожидание по молоку, дн.':8},user=VET)
        reopened=domain.build_tasks(self.db,'vet')['items'][0]
        self.assertEqual(reopened['event_revision'],edited['revision']); self.assertEqual(reopened['review_status'],'pending')

    def test_lactation_cycles_use_calving_identity(self):
        def ev(eid,kind,day,data,void=0):
            return dict(id=eid,kind=kind,event_date=day,data=data,is_void=void)
        events=[ev(1,'calving','2024-01-01',{'№ лактации':2}),ev(2,'milk','2024-02-01',{'Milk (kg)':20}),
            ev(3,'calving','2025-01-01',{'№ лактации':2}),ev(4,'milk','2025-02-01',{'Milk (kg)':40}),
            ev(5,'calving','2026-01-01',{'№ лактации':0}),ev(6,'milk','2026-02-01',{'Milk (kg)':25}),
            ev(7,'milk','2026-03-01',{'Milk (kg)':100},1)]
        cycles=domain.lactations(events)
        self.assertEqual([c['calving_event_id'] for c in cycles],[1,3,5])
        self.assertEqual([c['avg_kg'] for c in cycles],[20,40,25])
        self.assertEqual(cycles[2]['number'],'Не определена')

    def test_calving_child_correction_and_explicit_detach(self):
        event=self.add('calving','2026-03-01',{'№ лактации':2},child={'inventory':'CALF1','sex':'тёлка'})
        child_id=event['child']['id']
        self.assertEqual(self.animal_now(child_id)['mother_animal_id'],self.aid)
        edited=self.correct(event,day='2026-03-02')
        child=self.animal_now(child_id)
        self.assertEqual(child['birth_date'],'2026-03-02'); self.assertEqual(child['arrival_date'],'2026-03-02')
        self.assert_error(409,lambda:domain.change_event(self.db,ZO,event['id'],{'expected_revision':2,'reason':'Ошибка отёла'},void=True))
        with self.db:
            domain.change_event(self.db,ZO,event['id'],{'expected_revision':2,'reason':'Ошибка отёла','detach_child':True},void=True)
        self.assertIsNone(self.animal_now(child_id)['mother_animal_id'])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM quality_issues WHERE code='voided_birth_link'").fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM animal_versions WHERE animal_id=?',(child_id,)).fetchone()[0],2)

    def test_failed_calving_rolls_back_child_creation(self):
        self.add('exit','2026-01-01',{'Вид выбытия':'Продажа','Причина':'Документ'})
        self.assert_error(400,lambda:self.add('calving','2026-02-01',{'№ лактации':2},child={'inventory':'CALF1'}))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM animals').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM animal_versions').fetchone()[0],0)

    def test_child_date_correction_rolls_back_if_existing_history_conflicts(self):
        event=self.add('calving','2026-03-01',{'№ лактации':2},child={'inventory':'CALF1'})
        with self.db:
            domain.add_event(self.db,VET,event['child']['id'],{'kind':'vaccination','event_date':'2026-03-02',
                'data':{'Мероприятие':'Первичный осмотр'}})
        self.assert_error(409,lambda:self.correct(event,day='2026-03-03'))
        self.assertEqual(self.animal_now(event['child']['id'])['birth_date'],'2026-03-01')
        self.assertEqual(self.db.execute('SELECT revision FROM events WHERE id=?',(event['id'],)).fetchone()[0],1)

    def test_pagination_executes_bounded_queries_and_filters_quality(self):
        with self.db:
            for i in range(120):
                self.db.execute("INSERT INTO animals(inventory,inj,birth_date,status,source_row,source_group) VALUES(?,?,'2020-01-01','в стаде',2,'Дойное 1')",(str(200+i),'KZT'+str(200+i)))
            self.db.execute("INSERT INTO quality_issues(animal_id,code,severity,message) VALUES(?,'notice','info','Информация')",(self.aid,))
        traced=[]; self.db.set_trace_callback(traced.append)
        page=domain.query_animals(self.db,{'page':['2']})
        self.db.set_trace_callback(None)
        self.assertEqual(page['total'],121); self.assertEqual(len(page['items']),50)
        self.assertEqual(sum(s.lstrip().upper().startswith('SELECT') for s in traced),2)
        self.assertEqual(domain.query_animals(self.db,{'needs_review':['1']})['total'],0)
        with self.db:
            cursor=self.db.execute("INSERT INTO quality_issues(animal_id,code,severity,message) VALUES(?,'conflict','warning','Проверить')",(self.aid,))
        self.assertEqual(domain.query_animals(self.db,{'needs_review':['1']})['total'],1)
        with self.db:
            domain.resolve_quality_issue(self.db,ZO,cursor.lastrowid,{'expected_revision':1,'reason':'Проверено по журналу'})
        self.assertEqual(domain.query_animals(self.db,{'needs_review':['1']})['total'],0)

    def test_overview_groups_by_group_not_animal_name(self):
        """SQL output alias 'name' must not resolve to the animal's name column."""
        with self.db:
            for index in range(11):
                self.db.execute("INSERT INTO animals(inventory,name,source_group,status) VALUES(?,?,?,'в стаде')",
                    (str(200+index),'Уникальная кличка '+str(index),'дойная гр. 1' if index%2 else 'Дойное 1'))
            for index in range(3):
                self.db.execute("INSERT INTO animals(inventory,name,source_group,status) VALUES(?,?,'Телята','в стаде')",
                    (str(300+index),'Телёнок '+str(index)))
            self.db.execute("INSERT INTO animals(inventory,name,source_group,status) VALUES('999','Выбывшая','Телята','выбыл')")
        overview=domain.overview(self.db,['milk'])
        groups=overview['groups']
        self.assertEqual(len(groups),len({group['name'] for group in groups}))
        self.assertEqual({group['name']:group['count'] for group in groups},{'Дойное 1':12,'Телята':3})
        self.assertEqual(sum(group['count'] for group in groups),overview['counts']['active'])

    def test_simultaneous_identical_event_writes_commit_once(self):
        barrier=threading.Barrier(2)
        def write():
            db=self.connection()
            try:
                barrier.wait()
                with db:
                    domain.add_event(db,OP,self.aid,{'kind':'milk','event_date':'2026-05-01','data':{'Milk (kg)':30}})
                return 201
            except domain.DomainError as error: return error.status
            finally: db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:write(),range(2)))
        self.assertEqual(sorted(results),[201,409])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM events').fetchone()[0],1)

    def test_simultaneous_animal_revision_updates_have_one_winner(self):
        barrier=threading.Barrier(2)
        def write(index):
            db=self.connection()
            try:
                barrier.wait()
                with db:
                    domain.update_animal(db,ZO,self.aid,{'expected_revision':1,'reason':'Параллельное уточнение','fields':{'name':str(index)}})
                return 200
            except domain.DomainError as error: return error.status
            finally: db.close()
        with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(write,range(2)))
        self.assertEqual(sorted(results),[200,409]); self.assertEqual(self.animal_now()['revision'],2)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM animal_versions').fetchone()[0],1)

    def test_semantic_duplicate_normalizes_source_numbers_and_ultrasound_dates(self):
        first={'Бык':'B1','Дата УЗИ':'2026-04-01T00:00:00'}
        second={'Бык':' B1 ','Дата УЗИ':'01.04.2026'}
        self.assertEqual(event_identity(self.aid,'insemination','2026-03-01',first),event_identity(self.aid,'insemination','2026-03-01',second))
        self.assertEqual(event_identity(self.aid,'milk','2026-03-01',{'Milk (kg)':'30,0','Animal ID':'100'}),
                         event_identity(self.aid,'milk','2026-03-01',{'Milk (kg)':30}))


if __name__=='__main__': unittest.main()
