"""Explicitly public, synthetic sample assets; never serves database files."""
from functools import lru_cache
from pathlib import Path
import tempfile
import json


@lru_cache(maxsize=1)
def workbook_bytes():
    from generate_demo import _write_workbook
    with tempfile.TemporaryDirectory(prefix='boviid-sample-') as folder:
        path = Path(folder)/'demo.xlsx'
        _write_workbook(path)
        return path.read_bytes()


def serve_sample(handler, path):
    if path == '/downloads/demo.xlsx':
        handler.reply(workbook_bytes(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                      headers={'Content-Disposition': 'attachment; filename="boviid-synthetic.xlsx"'})
        return True
    if path == '/downloads/data-validation.json':
        report = Path(__file__).parent/'docs'/'data-validation.json'
        if report.is_file():
            handler.reply(json.loads(report.read_text(encoding='utf-8')), content_type='application/json; charset=utf-8',
                          headers={'Content-Disposition': 'attachment; filename="data-validation.json"'})
            return True
    return False
