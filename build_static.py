"""Build an offline-capable public demo using ONLY generated synthetic records."""
from pathlib import Path
import json
import shutil
import sqlite3
import tempfile
from generate_demo import generate_demo
from schema import ensure_schema

ROOT=Path(__file__).resolve().parent

def make_seed(path, sample_path=None):
    generate_demo(path, sample_path)
    con=sqlite3.connect(path);con.row_factory=sqlite3.Row
    try:
        ensure_schema(con)
        con.commit()
        meta={r['key']:r['value'] for r in con.execute('SELECT * FROM import_meta')}
        if meta.get('source_sha256')!='synthetic':
            raise RuntimeError('Refusing to bundle a non-synthetic database')
        # Never publish user/session/audit tables, even from the demo DB.
        animals=[dict(r) for r in con.execute('SELECT * FROM animals ORDER BY id')]
        events=[]
        for r in con.execute('SELECT * FROM events WHERE source_sheet != ?',('Ручной ввод',)):
            e=dict(r);e['data']=json.loads(e.pop('data_json'));events.append(e)
        quarantine=[]
        for r in con.execute('SELECT * FROM quarantine'):
            q=dict(r);q['raw']=json.loads(q.pop('raw_json'));quarantine.append(q)
        seed={'synthetic':True,'version':'boviid-demo-v2','meta':{'as_of':meta['as_of'],'source':'Искусственный демонстрационный набор','imported_at':meta['imported_at']},'animals':animals,'events':events,'quarantine':quarantine,'quality':[dict(r) for r in con.execute('SELECT * FROM quality_issues')],'bulls':[dict(r) for r in con.execute('SELECT * FROM bulls ORDER BY code')]}
    finally:
        con.close()
    return seed

def build():
    # Build from a new, private temporary directory; never reuse a mutable demo DB.
    out=ROOT/'dist';(out/'static').mkdir(parents=True,exist_ok=True)
    (out/'downloads').mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='boviid-static-build-') as tmp:
        seed=make_seed(Path(tmp)/'synthetic.db',Path(tmp)/'demo.xlsx')
        shutil.copyfile(Path(tmp)/'demo.xlsx',out/'downloads'/'demo.xlsx')
    validation=ROOT/'docs'/'data-validation.json'
    if validation.is_file():
        shutil.copyfile(validation,out/'downloads'/'data-validation.json')
    # Relative paths so the demo also works from a sub-path such as https://user.github.io/BoviID/
    fixes={'demo-api.js':[("fetch('/static/demo-seed.json'","fetch('static/demo-seed.json'")],
           'workflows.js':[('href=\\"/downloads/','href=\\"downloads/'),('href="/downloads/','href="downloads/')]}
    for name in ('app.js','styles.css','demo-api.js','workflows.js'):
        text=(ROOT/'static'/name).read_text(encoding='utf-8')
        for a,b in fixes.get(name,[]):text=text.replace(a,b)
        (out/'static'/name).write_text(text,encoding='utf-8',newline='')
    index=(ROOT/'static'/'index.html').read_text(encoding='utf-8')
    index=index.replace('/static/','static/')
    index=index.replace('<script src="static/app.js"','<script src="static/demo-api.js"></script>\n<script src="static/app.js"')
    if 'demo-api.js' not in index:
        raise RuntimeError('Could not inject static adapter')
    (out/'index.html').write_text(index,encoding='utf-8')
    (out/'static'/'demo-seed.json').write_text(json.dumps(seed,ensure_ascii=False,separators=(',',':')),encoding='utf-8')
    (out/'.nojekyll').write_text('',encoding='utf-8')
    print(f"Built synthetic demo: {len(seed['animals'])} passports, {len(seed['events'])} events, {len(seed['quarantine'])} quarantined records")

if __name__=='__main__':build()
