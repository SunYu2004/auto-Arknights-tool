import json
import shutil
import sys
from pathlib import Path

root = Path(__file__).resolve().parent
src = root.parent / 'OperationReplicator'
dest = root / 'F07'
dest.mkdir(exist_ok=True)
for filename in ('repl-app.exe','bindings.json','config.json'):
    target = dest / filename
    if not target.exists():
        shutil.copyfile(src / filename, target)
config = dest / 'config.json'
settings = json.loads(config.read_text(encoding='utf-8-sig'))
settings['ruler_ws_url'] = 'ws://127.0.0.1:2607/'
config.write_text(json.dumps(settings, indent=2), encoding='utf8')
job = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8-sig'))
assert [x['frame'] for x in job['actions']] == [315,633,1005,2778]
job['actions'].append(dict(job['actions'][-1],frame=4923,doc='第3次开启莫菲丝三技能'))
job['doc'] = dict(title='6-2 双人 v2 专二 F07',details='1倍速，F4923 自动开第三次莫菲丝三技能，末动作后尝试恢复。')
(dest/'6-2_F07.json').write_text(json.dumps(job,ensure_ascii=False,indent=2),encoding='utf8')
