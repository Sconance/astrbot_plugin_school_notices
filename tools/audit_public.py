"""Recheck recorded public columns; --online makes actual safe HTTP requests."""
import argparse
import asyncio
import csv
import hashlib
import json
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.support import load_plugin
m=load_plugin()
from school_under_test.fetcher import PublicFetcher
from school_under_test.scheduler import error_category
from school_under_test.parser import _soup

ROOT=Path(__file__).resolve().parents[1]
FIX=ROOT/'tests/fixtures'


def template(raw, articles):
    text=raw.decode('utf-8',errors='ignore')
    if 'wp_paging' in text or any('/page.psp' in a['url'] or '/page.htm' in a['url'] for a in articles):return 'WebPlus-like'
    if 'createPageHTML' in text:return 'TRS-like'
    if any('/info/' in a['url'] for a in articles):return 'VSB-like'
    return 'HTML/JSON (unclassified)'

async def run(online, output):
    schools=json.loads((FIX/'school-211-audit/schools.json').read_text('utf-8'))
    previous=json.loads((FIX/'school-research-work/deep-results.json').read_text('utf-8'))
    http=PublicFetcher();gate=asyncio.Semaphore(4);results=[]
    async def check(school):
        name=school['name'];old=previous.get(name,{})
        url=old.get('url') or old.get('requested')
        row={'school':name,'column':old.get('title',''),'url':url,'test':'online' if online else 'recorded HTML',
             'tested_at':time.strftime('%Y-%m-%d %H:%M:%S%z'),'is985':school.get('is985',False),'is211':school.get('is211',False),
             'double_first_class':school.get('isDoubleFirstClass',False)}
        if not url:
            row.update(result='not tested',reason='没有已记录的栏目网址');results.append(row);return
        async with gate:
            started=time.monotonic()
            bot=object.__new__(m.SchoolNotices);bot.config={'max_pages':2};bot.state={'sources':{},'pending':{},'sent':{}};bot.parsing_status={};bot._http=http
            rule={'name':name,'id':str(school['id']),'url':url,'advanced':{'complete_metadata':False}}
            try:
                if online:
                    raw=await asyncio.wait_for(bot.fetch_page(url),90)
                    actual=bot.response_urls.get(url,url)
                else:
                    raw=(FIX/'school-research-work/evidence'/f"{school['id']}-list.html").read_bytes();actual=url
                reason=m.public_page_reason(_soup(raw))
                if reason:raise ValueError(reason)
                row['sha256']=hashlib.sha256(raw).hexdigest()
                try:
                    articles,info=m.parse_page(raw,actual)
                except ValueError:
                    if online and (m.ajax_list_spec(raw) or m.json_list_url(raw,actual)):
                        articles=await asyncio.wait_for(bot.fetch_dynamic(raw,actual,rule,None,2),90)
                        info=bot.parsing_status[rule['id']]
                    else:raise
                following=m.next_page(raw,actual)
                row.update(result='list parsed',final_url=actual,template=template(raw,articles),recognition=info,
                    count=len(articles),dated=sum(bool(a.get('date')) for a in articles),titles=all(bool(a.get('title')) for a in articles),
                    links=all(a['url'].startswith(('http://','https://')) for a in articles),first=articles[:1],last=articles[-1:],
                    pagination_url=following,pagination='link identified, not fetched' if following else 'not identified or single page')
                if following and online:
                    try:
                        second_raw=await asyncio.wait_for(bot.fetch_page(following),45)
                        second=m.parse_articles(second_raw,bot.response_urls.get(following,following))
                        overlap={a['url'] for a in articles}&{a['url'] for a in second}
                        new={a['url'] for a in second}-{a['url'] for a in articles}
                        row.update(pagination='second page parsed' if new else 'repeat page',second_count=len(second),second_new=len(new),second_overlap=len(overlap))
                    except Exception as exc:
                        row.update(pagination='failed',pagination_error=f'{type(exc).__name__}: {exc}')
                row['reason']=''
            except FileNotFoundError:
                row.update(result='not tested',category='fixture',reason='缺少原始页面快照')
            except Exception as exc:
                if not online and m.json_list_url(raw,url):
                    row.update(result='requires data fixture',category='fixture',reason='动态列表壳页，需要配套JSON样本；另有专门回归测试')
                else:
                    row.update(result='failed',category=error_category(exc),reason=f'{type(exc).__name__}: {exc}')
            row['duration']=round(time.monotonic()-started,3)
            results.append(row)
            print(name,row['result'],row.get('count',0),row.get('pagination',''),flush=True)
            output.write_text(json.dumps(results,ensure_ascii=False,indent=2),'utf-8')
    try:await asyncio.gather(*(check(school) for school in schools))
    finally:await http.close()
    fields=['school','column','url','test','tested_at','template','result','count','dated','titles','links','pagination','pagination_url','reason','pagination_error']
    with output.with_suffix('.csv').open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fields,extrasaction='ignore');writer.writeheader();writer.writerows(results)
    print('SUMMARY',len(results),sum(r['result']=='list parsed' for r in results),'lists parsed; inspect dates and pagination independently')

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--online',action='store_true');parser.add_argument('--output',default='docs/adaptation-offline.json');args=parser.parse_args()
    output=ROOT/args.output;output.parent.mkdir(exist_ok=True,parents=True)
    asyncio.run(run(args.online,output))
