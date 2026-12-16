"""Existing experience-library CLI, backed by the private bridge's local search socket."""
from collections import Counter
from pathlib import Path
import sys

from private_memory import Conflict, Memory
from private_recall import request


def lookup(memory, queries):
    questions = list(dict.fromkeys(q.strip() for q in queries if q.strip()))
    if not questions:
        raise Conflict('lookup.py 原问题 [改写 ...]')
    scores, rows, notes = Counter(), {}, set()
    for q in questions:
        fields = dict(query=q, mode='hybrid', corpus='knowledge')
        for page in range(3):
            data = request(memory,'search',None,fields,8)
            if data.get('error'):
                raise Conflict(data['error'])
            if data['coverage']['state']=='unavailable':
                raise Conflict(data['note'])
            if data['note'] and data['note'] not in notes:
                print(data['note'])
                notes.add(data['note'])
            for i,row in enumerate(data['items']):
                key = row['ref']
                if key in rows and rows[key]['revision']!=row['revision']:
                    raise Conflict('检索时资料已变化，请重查。')
                scores[key] += 1/(8+5*page+i)
                rows[key] = row
            if not data['next']:
                break
            fields['cursor'] = data['next']
    print('经验库候选，仅作线索；须按文件、卡号和行号回读正文。')
    for key,_ in scores.most_common(12):
        row = rows[key]
        print(row['label'],row['match'],row['text'][:160])


def main():
    try:
        lookup(Memory(Path.home()/'.agentsbot/brain'),sys.argv[1:])
    except Conflict as exc:
        sys.exit(str(exc))
    except (OSError,ValueError,KeyError) as exc:
        sys.exit('助手本机检索服务不可用：'+type(exc).__name__)


if __name__=='__main__':
    main()
