"""Counterfactual replay: hide AFA R receipts. No input or network."""
from collections import Counter
from datetime import datetime
from f06_metrics import analyze,save_json,save_csv
from f06_v2_replay import ROOT,live
from f06c_core import Controller
from test_f06c_v12 import replay,points

def audit():
    out=ROOT/datetime.now().strftime('F06C-v12-audit-%Y%m%d-%H%M%S-%f')
    out.mkdir()
    rows=[]
    for folder in sorted(ROOT.glob('F06-live-20261231-*')):
        pts,acts,_=live(folder)
        ids={p.fid:i for i,p in enumerate(pts)}
        for e in analyze(pts,acts):
            if e['op']!='pulse' or e['status']!='ok':continue
            i=ids[e['pre_id']]
            c=Controller()
            c.last=pts[i]
            c.target=c.last.ref+4
            c.propose('R')
            decision='incomplete'
            for p in pts[i+1:i+65]:
                k=c.feed(p)
                if k or c.terminal:
                    decision='continue' if k else c.reason
                    break
            rows.append(dict(folder=folder.name,fid=pts[i].fid,cycle=pts[i].cycle,
                             delta=e['delta'],decision=decision))
    save_csv(out/'pulses.csv',rows)
    opening=list(points('092110-190820'))
    data=dict(opening_valid_rows=len(opening),opening_last_id=opening[-1].fid,
              missing_packet_saved=False,actual_prefix_until_next_proposal=replay().events,
              hidden_receipt_trials=len(rows),by_delta_and_decision=Counter(
                  str(r['delta'])+' '+r['decision'] for r in rows))
    save_json(out/'summary.json',data)
    print(out,data['by_delta_and_decision'])
if __name__=='__main__':audit()
