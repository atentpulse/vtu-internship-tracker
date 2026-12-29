"""Exercise rollback against actual committed V1 Python files, never production.

Usage: python -B -m scripts.verify_v21_rollback --revision 96d957f
Only a synthetic temporary database is ever written. Both Telegram and API are mocked.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.models import CompanyRecord, InternshipRecord
from vtu_tracker.eligibility import seed_existing_eligibility
from vtu_tracker.telegram_notifier import TelegramNotifier
from vtu_tracker.v2 import Result
from vtu_tracker.v21 import AdaptiveCoordinator, migrate


LEGACY_CHECK = r"""
import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from vtu_tracker.config import TrackerConfig
from vtu_tracker.db import Database
from vtu_tracker.eligibility import seed_existing_eligibility
from vtu_tracker.monitor import _process_internship_record, RunSummary, _portal_cooldown
from vtu_tracker.models import utc_now_iso
from vtu_tracker.telegram_notifier import TelegramNotifier
p=Path(sys.argv[2]); cfg=TrackerConfig(sqlite_db_path=p,monitoring_end_date=None,
    telegram_bot_token='mock',telegram_chat_id='mock')
msgs=[]
class Response:
    status_code=200
    def json(self):return {'ok':True}
def post(url,json,timeout):
    msgs.append(json['text']); return Response()
with Database(p) as db:
    def rows(t): return [tuple(r) for r in db._conn.execute(f'SELECT * FROM {t} ORDER BY rowid')]
    # Real V1 implementation opens the SAME additive DB and sees cooldown.
    preserved={t:rows(t) for t in ('companies','internships','change_events','notifications','monitoring_runs','v2_attempts','v2_tasks','feed_coverage','internship_freshness')}
    eligibility={i:db.eligibility_state(i) for i in (101,102,103)}
    assert [eligibility[i]['delivery'] for i in (101,102,103)]==['sent','uncertain','pending']
    assert _portal_cooldown(db)>0
    assert seed_existing_eligibility(db,cfg)==0
    assert db.recover_interrupted_deliveries()==0
    # Re-observe the same records using the old V1 processor, without GETs.
    run=db.start_run('incremental'); summary=RunSummary(run,'completed')
    for i in (101,102,103):
        _process_internship_record(db,cfg,run,db.get_internship(i),summary,is_baseline=False,now=utc_now_iso(),observed=False)
    n=TelegramNotifier(cfg,db,post_fn=post)
    assert n.deliver_pending()==1 and n.deliver_pending()==0
    assert len(msgs)==1 and 'Rollback Opportunity 103' in msgs[0]
    assert all(db.eligibility_state(i)['period']==eligibility[i]['period'] for i in (101,102,103))
    assert db.eligibility_state(101)==eligibility[101] and db.eligibility_state(102)==eligibility[102]
    assert db.eligibility_state(103)['delivery']=='sent'
    for t,old in preserved.items():
        assert rows(t)[:len(old)]==old,t
    assert db._conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    assert not db._conn.execute('PRAGMA foreign_key_check').fetchall()
    print(json.dumps({'legacy_row_prefixes_preserved':True,'sent_receipts_preserved':True,'uncertain_preserved':True,
        'periods_preserved':True,'pending_delivered_once_in_mock':True,'duplicate_mock_sends':0,'rollback_cooldown_visible':True,
        'integrity':'ok','foreign_key_violations':0}))
"""


def verify_rollback(revision):
    root=Path(__file__).resolve().parents[1]
    def git(*args):
        return subprocess.check_output(["git",*args],cwd=root)
    rev=git("rev-parse","--verify",revision+"^{commit}").decode().strip()
    with tempfile.TemporaryDirectory(prefix="v21-rollback-") as folder:
        folder=Path(folder); old=folder/"legacy"; old.mkdir()
        for name in git("ls-tree","-r","--name-only",rev,"vtu_tracker").decode().splitlines():
            # Export only tracked Python source from the verified revision.
            if not name.startswith("vtu_tracker/") or not name.endswith(".py"):
                continue
            target=old/name
            if not target.resolve().is_relative_to(old.resolve()): raise ValueError("Invalid export path")
            target.parent.mkdir(parents=True,exist_ok=True)
            target.write_bytes(git("show",rev+":"+name))
        p=folder/"synthetic.db"
        cfg=TrackerConfig(sqlite_db_path=p,monitoring_end_date=None,telegram_bot_token="mock",telegram_chat_id="mock")
        raw_company={"id":1,"name":"Rollback Company","slug":"rollback-company","status":{"label":"Published"},"is_under_scrutiny":False,"is_application_enabled":True}
        def raw(i):return {"id":i,"title":f"Rollback Opportunity {i}","company_id":1,"company":raw_company,"type":"Free","fee":"0","deadline":"2099-12-31"}
        def forbidden(*args,**kwargs): raise AssertionError("No external GET permitted")
        sent=[]
        class Response:
            status_code=200
            def json(self):return {"ok":True}
        def post(url,json,timeout):
            sent.append(json["text"])
            if "Rollback Opportunity 102" in json["text"]:raise TimeoutError("mock ambiguous receipt")
            return Response()
        with Database(p) as db:
            db.upsert_company(CompanyRecord.from_api(raw_company))
            db.upsert_internship(InternshipRecord.from_api(raw(100)))
            db.set_state("baseline_completed",True); seed_existing_eligibility(db,cfg)
            migrate(db)
            notifier=TelegramNotifier(cfg,db,post_fn=post)
            co=AdaptiveCoordinator(cfg,db,notifier,transport=forbidden,mocked=True)
            co.initialize()
            # Claim the ordinary internship page explicitly: this test concerns
            # post-cutover data and receipts, not scheduling order.
            row=db._conn.execute("SELECT * FROM v2_tasks WHERE task_key='internships:filter_0:1'").fetchone()
            from vtu_tracker.v21 import _task
            task=_task(row)
            seq,now=co.rate.admit(task)
            co.complete(task,seq,now,Result(200,{}, {"data":[raw(i) for i in (101,102,103)],"meta":{"pagination":{"current_page":1,"total_pages":1}}},.1),deliver=False)
            assert notifier.deliver_pending(only={(101,1),(102,1)})==1
            assert len(sent)==2
            co.rate.pause(180)
            co.client.close()
        # Isolated Python import path ensures the selected revision, not the
        # working tree, supplies legacy logic. No external calls are made.
        result=subprocess.run([sys.executable,"-I","-B","-c",LEGACY_CHECK,str(old),str(p)],cwd=folder,
                              capture_output=True,text=True)
        if result.returncode:
            raise RuntimeError("Synthetic rollback check failed: "+result.stderr)
        return {"legacy_revision":rev,**json.loads(result.stdout.splitlines()[-1])}


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision",required=True)
    print(json.dumps(verify_rollback(parser.parse_args().revision)))
