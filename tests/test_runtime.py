import copy
import json
import sqlite3
import time
from pathlib import Path
import pytest
from zakupki.config import ROOT
from zakupki.store import Store, digest, encode
from zakupki.ai import Analyzer, Deferred, validate
from zakupki.app import worker_one, handle_update, summary
from zakupki.telegram import authorized, deliver_one
from zakupki.sources import page_guard, signals
from zakupki.documents import read_document


@pytest.fixture
def cfg(tmp_path):
    c = json.loads((ROOT/'config.example.json').read_text())
    c.update(api_key='test-only', data_dir=str(tmp_path))
    c['telegram'] = {'bot_token':'fake', 'chat_id':'42', 'user_id':'42'}
    return c


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path/'test.sqlite3')


def item(**extra):
    base=dict(source='mos',source_id='123',name='Обслуживание компьютеров в здании',price=100,
              url='https://zakupki.mos.ru/auction/123')
    base.update(extra)
    return base


def test_retry_send_without_losing_purchase(cfg,store,monkeypatch):
    pid=store.upsert(item(),cfg['profile_version'])
    store.send('notice',{'text':'notice'})
    import zakupki.telegram as tg
    monkeypatch.setattr(tg,'api',lambda *a: (_ for _ in ()).throw(RuntimeError('offline')))
    assert deliver_one(cfg,store)
    row=store.db.execute('SELECT * FROM outbox').fetchone()
    assert row['state']=='pending' and store.get(pid)
    store.db.execute('UPDATE outbox SET available=0')
    monkeypatch.setattr(tg,'api',lambda *a: {'message_id':7})
    assert deliver_one(cfg,store)
    assert store.db.execute('SELECT state FROM outbox').fetchone()[0]=='done'


def test_recover_expired_job_after_restart(cfg,store,tmp_path):
    store.upsert(item(),cfg['profile_version'])
    first=store.claim('jobs')
    store.db.execute('UPDATE jobs SET lease=0')
    reopened=Store(tmp_path/'test.sqlite3')
    second=reopened.claim('jobs')
    assert second['id']==first['id'] and second['token']!=first['token']
    reopened.finish('jobs',first)
    assert reopened.db.execute('SELECT state FROM jobs').fetchone()[0]=='running'


def test_changed_notice_and_filter_version(cfg,store):
    pid=store.upsert(item(),cfg['profile_version'])
    old=store.get(pid)['version']
    changed=item();changed['price']=9000000
    store.upsert(changed,cfg['profile_version'])
    assert store.get(pid)['version']!=old
    store.upsert(changed,'new-profile')
    assert store.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]==3


def test_cross_platform_dedup(cfg,store):
    a=item(reg_number='1234567890123456789',lot='2')
    b=dict(a,source='eis',source_id='other',url='https://zakupki.gov.ru')
    assert store.upsert(a,'v')==store.upsert(b,'v')
    assert store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0]==1
    assert store.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]==1
    b['lot']='3'
    store.upsert(b,'v')
    assert store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0]==2


def test_budget_atomic_across_connections(store,tmp_path):
    assert store.reserve(9,10)
    other=Store(tmp_path/'test.sqlite3')
    assert other.reserve(2,10) is None
    assert other.spent()==9


def response(fragments):
    text=fragments[0]['text']
    return {'relevance':'relevant','execution':'self','summary':'short',
            'facts':[{'field':'work','value':'Обслуживание компьютеров',
                     'source':fragments[0]['source'],'quote':text[:20]},
                     {'field':'location','value':'Москва', 'source':fragments[0]['source'],'quote':text}],
            'unknowns':[]}


def test_ai_cache_and_real_cost(cfg,store):
    calls=[]
    def transport(url,payload,key,timeout):
        calls.append(payload)
        fr=json.loads(payload['messages'][1]['content'])['fragments']
        return {'choices':[{'finish_reason':'stop','message':{'content':encode(response(fr))}}],
                'usage':{'cost':0.001,'prompt_tokens':50,'completion_tokens':50}}
    a=Analyzer(cfg,store,transport)
    f=[{'source':'ТЗ','text':'Обслуживание компьютеров в Москве, дистанционно'}]
    a.call(f);a.call(f)
    assert len(calls)==1 and store.spent()==.001
    assert calls[0]['provider']['require_parameters'] is True


def test_uncertain_network_keeps_reserve(cfg,store):
    a=Analyzer(cfg,store,lambda *args: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(TimeoutError): a.call([{'source':'ТЗ','text':'test'}])
    assert store.spent()>0


def test_exhausted_budget_no_api_call(cfg,store):
    cfg['ai']['monthly_limit_usd']=10
    store.reserve(10,10)
    a=Analyzer(cfg,store,lambda *a: pytest.fail('API must not run'))
    with pytest.raises(Deferred): a.call([{'source':'ТЗ','text':'test'}])


def test_unsupported_quotes_removed():
    r={'relevance':'relevant','execution':'self','summary':'x',
       'facts':[{'field':'payment','value':'50% аванс','source':'ТЗ','quote':'выдуманная цитата'}],'unknowns':[]}
    checked=validate(r,[{'source':'ТЗ','text':'Аванс отсутствует'}])
    assert checked['relevance']=='review' and checked['facts']==[]


def test_documents_only_match_and_mixed_contract(cfg,store):
    assert signals(item(),cfg)['soft_stops'] and signals(item(),cfg)['positive']
    a=Analyzer(cfg,store)
    a.call=lambda fragments: response(fragments)
    r=a.analyze([{'source':'ТЗ','text':'В здании выполнить обслуживание компьютеров, место — Москва.'}],[])
    assert r['relevance']=='relevant'
    assert 'Стоимость контракта не подтверждена' in ' '.join(r['unknowns'])


def test_all_chunks_analyzed_and_late_requirement(cfg,store):
    cfg['ai']['max_input_bytes']=12400
    a=Analyzer(cfg,store); calls=[]
    def fake(f):
        calls.append(f)
        return {'relevance':'review','execution':'unknown','summary':'x','facts':[], 'unknowns':[]}
    a.call=fake
    a.analyze([{'source':'ТЗ','text':'x'*250+'Обязательное очное присутствие'}],[])
    assert len(calls)==3
    assert 'присутствие' in calls[-1][0]['text']


def test_unread_document_forces_review(cfg,store):
    a=Analyzer(cfg,store);a.call=lambda f: response(f)
    r=a.analyze([{'source':'ТЗ','text':'Обслуживание компьютеров, место Москва'}],['Не прочитан файл'])
    assert r['relevance']=='review'


def test_authorization_and_foreign_callbacks(cfg,store):
    assert authorized(cfg,{'from':{'id':42},'message':{'chat':{'id':42}}})
    assert not authorized(cfg,{'from':{'id':99},'message':{'chat':{'id':42}}})
    handle_update(cfg,store,{'update_id':1,'callback_query':{'from':{'id':99},'message':{'chat':{'id':42}},'data':'yes:fake'}})
    assert store.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]==0


def test_pagination_detects_repeated_page():
    seen=set()
    page_guard([{'source_id':'a'}],seen)
    page_guard([{'source_id':'b'}],seen)
    with pytest.raises(RuntimeError): page_guard([{'source_id':'a'}],seen)


def test_docx_table_read(cfg,tmp_path):
    from docx import Document
    d=Document();d.add_paragraph('Основной текст');t=d.add_table(rows=1,cols=1)
    t.cell(0,0).text='Обязательно присутствие инженера в Москве'
    p=tmp_path/'requirements.docx';d.save(p)
    text,warnings=read_document(p,cfg['documents'])
    assert 'Обязательно присутствие' in text and not warnings


def test_archive_traversal_does_not_escape(cfg,tmp_path):
    import zipfile
    p=tmp_path/'docs.zip'
    with zipfile.ZipFile(p,'w') as z:z.writestr('../../escape.txt','Сервисное обслуживание компьютеров')
    text,notes=read_document(p,cfg['documents'])
    assert 'Сервисное' in text and not (tmp_path.parent/'escape.txt').exists()


def test_unavailable_ocr_explicit(cfg,tmp_path,monkeypatch):
    p=tmp_path/'scan.png';p.write_bytes(b'fake')
    monkeypatch.setattr('zakupki.documents.shutil.which',lambda n:None)
    text,notes=read_document(p,cfg['documents'])
    assert not text and 'OCR недоступен' in notes[0]


def test_deferred_job_kept_and_card_queued(cfg,store):
    cfg['notifications']['auto_send']=True
    cfg['api_key']=''
    store.upsert(item(),cfg['profile_version'])
    assert worker_one(cfg,store)
    assert store.db.execute('SELECT state FROM jobs').fetchone()[0]=='pending'
    assert store.db.execute('SELECT bucket FROM purchases').fetchone()[0]=='deferred'
    assert store.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]==1


def test_old_result_not_used_after_notice_update(cfg,store):
    pid=store.upsert(item(),'v')
    old=store.get(pid)['version']
    store.db.execute('UPDATE purchases SET result=?,result_version=? WHERE id=?',('old',old,pid))
    data=item();data['price']=200
    store.upsert(data,'v')
    assert store.get(pid)['result_version']!=store.get(pid)['version']


def test_manual_url_never_overwrites_richer_record(cfg,store):
    pid=store.upsert(item(),'v')
    before=store.get(pid)['data']
    handle_update(cfg,store,{'update_id':55,'message':{'from':{'id':42},'chat':{'id':42},'text':'https://zakupki.mos.ru/auction/123'}})
    assert store.get(pid)['data']==before


def test_evaluation_requires_real_labelled_examples(tmp_path):
    from zakupki.report import evaluate
    p=tmp_path/'labels.json';p.write_text(encode([{'id':1,'expected_relevant':True,'predicted':'relevant'}]))
    with pytest.raises(ValueError):evaluate(p)


def test_auth_rejection_releases_reservation(cfg,store):
    import urllib.error
    def reject(*args):raise urllib.error.HTTPError('https://openrouter.ai',401,'Unauthorized',{},None)
    with pytest.raises(Deferred):Analyzer(cfg,store,reject).call([{'source':'ТЗ','text':'test'}])
    assert store.spent()==0


def test_outside_moscow_onsite_requires_review(cfg,store):
    a=Analyzer(cfg,store)
    def r(f):
        out=response(f);out['facts'][1]['value']='Вологда';out['facts'][1]['quote']=f[0]['text']
        return out
    a.call=r
    out=a.analyze([{'source':'ТЗ','text':'Работы на территории заказчика: Вологда. Требуется очное присутствие.'}],[])
    assert out['relevance']=='review'


def test_remote_outside_moscow_allowed(cfg,store):
    a=Analyzer(cfg,store);a.call=lambda f:response(f)
    out=a.analyze([{'source':'ТЗ','text':'Обслуживание компьютеров, исполнение исключительно удалённо. Заказчик — Казань.'}],[])
    assert out['relevance']=='relevant'


def test_forbidden_remote_requires_review(cfg,store):
    a=Analyzer(cfg,store);a.call=lambda f:response(f)
    out=a.analyze([{'source':'ТЗ','text':'Работы в Казани. Не допускается удалённое исполнение договора.'}],[])
    assert out['relevance']=='review'


def test_summary_includes_analysis_completed_later(cfg,store):
    pid=store.upsert(item(),'v')
    store.set_meta('summary-since',time.time()-5)
    store.db.execute("UPDATE purchases SET updated=?,evaluated=?,bucket='review',result=? WHERE id=?",
                     (time.time()-86400,time.time(),encode({'unknowns':['условия неизвестны']}),pid))
    summary(cfg,store,force=True)
    text=' '.join(r[0] for r in store.db.execute('SELECT payload FROM outbox'))
    assert 'Обслуживание компьютеров' in text


def test_mos_pagination_reads_beyond_first_page(cfg):
    from zakupki.sources import BrowserSources
    import urllib.parse
    cfg['sources']['mos']['page_size']=2
    source=BrowserSources(cfg)
    records=[{'auctionId':i,'name':'Обслуживание компьютеров','customers':[]} for i in (1,2,3)]
    skips=[]
    def fetch(url):
        dto=json.loads(urllib.parse.parse_qs(urllib.parse.urlparse(url).query)['queryDto'][0])
        skips.append(dto['skip'])
        return {'items':records[dto['skip']:dto['skip']+dto['take']]}
    source.mos_fetch=fetch
    assert len(list(source.collect_mos()))==3 and skips==[0,2]


def test_worker_to_durable_notification(cfg,store,monkeypatch):
    cfg['notifications']['auto_send']=True
    pid=store.upsert(item(),'v')
    class Source:
        def __init__(self,cfg):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def enrich(self,item,with_documents=True,with_card=True):return [{'source':'ТЗ','text':'Обслуживание компьютеров в Москве, место исполнения Москва'}],[]
    class AI:
        def __init__(self,cfg,store):pass
        def analyze(self,fragments,warnings):
            r=response(fragments);r['profile_version']=cfg['profile_version'];return r
    assert worker_one(cfg,store,Source,AI)
    assert store.get(pid)['bucket']=='relevant'
    assert store.db.execute('SELECT state FROM jobs').fetchone()[0]=='done'
    assert store.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]==1


def test_priority_keeps_manual_analysis_responsive(store):
    store.upsert(item(),'v')
    store.enqueue('manual','v','docs')
    store.db.execute("UPDATE jobs SET priority=100 WHERE purchase_id='manual'")
    assert store.claim('jobs')['purchase_id']=='manual'

class FakeClient:
    """Минимальная замена BrowserSources для проверки отбора без сети."""
    def __init__(self, cfg, items=(), closed=()):
        self.items, self.closed_items = list(items), list(closed)
        self.closed_called = 0
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def collect(self, source, days=0):
        yield from self.items
    def collect_mos_closed(self, hours=24):
        self.closed_called += 1
        yield from self.closed_items


class FakeSource:
    def __init__(self, cfg): pass
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def enrich(self, item, with_documents=True, with_card=True):
        return [{'source': 'ТЗ', 'text': 'Обслуживание компьютеров в Москве, дистанционно'}], []


class FakeAI:
    def __init__(self, score): self.score = score
    def analyze(self, fragments, warnings):
        r = response(fragments)
        r['score'] = self.score
        r['profile_version'] = 'ooo-it-2026-10-25-v2'
        return r


def test_keyword_prefilter_blocks_paid_analysis(cfg, store, monkeypatch):
    import zakupki.app as app
    relevant = item(source_id='1', name='Сопровождение информационных систем')
    junk = item(source_id='2', name='Бумага туалетная LAIMA')
    fake = FakeClient(cfg, [relevant, junk])
    monkeypatch.setattr(app, 'BrowserSources', lambda c: fake)
    assert app.collect(cfg, store, 'mos')
    assert store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0] == 2
    assert store.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 1
    assert store.db.execute('SELECT purchase_id FROM jobs').fetchone()[0] == 'mos:1'


def test_closed_sessions_catchup_collected(cfg, store, monkeypatch):
    import zakupki.app as app
    closed = item(source_id='3', name='Сопровождение серверов', historical=True, closed=True, outcome='проведена')
    fake = FakeClient(cfg, [], [closed])
    monkeypatch.setattr(app, 'BrowserSources', lambda c: fake)
    assert app.collect(cfg, store, 'mos')
    assert fake.closed_called == 1
    assert store.db.execute("SELECT COUNT(*) FROM purchases WHERE id='mos:3'").fetchone()[0] == 1
    assert store.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 1


def test_score_floor_blocks_weak_match(cfg, store):
    store.upsert(item(), cfg['profile_version'])
    assert worker_one(cfg, store, FakeSource, lambda c, s: FakeAI(2))
    assert store.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0] == 0


def test_score_floor_allows_strong_match(cfg, store):
    cfg['notifications']['auto_send']=True
    store.upsert(item(), cfg['profile_version'])
    assert worker_one(cfg, store, FakeSource, lambda c, s: FakeAI(5))
    assert store.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0] == 1


def test_paid_answer_is_kept_when_vocabulary_differs():
    """Оплаченный ответ не выбрасывается из-за нестандартного значения поля."""
    frag = [{'source': 'ТЗ', 'text': 'текст'}]
    base = {'relevance': 'review', 'execution': 'unknown', 'summary': 'x', 'facts': [], 'unknowns': []}
    assert validate(dict(base, score=4), frag)['score'] == 4
    out = validate(dict(base, score=7, execution='смешанный', relevance='надо уточнить'), frag)
    assert out['score'] is None and out['execution'] == 'unknown' and out['relevance'] == 'review'
    assert any('нестандартное значение' in u for u in out['unknowns'])
    out2 = validate(dict(base, score='5', effort_days='три дня',
                         contract={'amount_rub': 'много', 'amount_source': 'из головы'}), frag)
    assert out2['score'] is None and out2['effort_days'] is None
    assert out2['contract']['amount_rub'] is None and out2['contract']['amount_source'] == 'неизвестно'
    legacy = validate(dict(base, profit={'amount_rub': 1000, 'per_day_rub': 500}), frag)
    assert legacy['contract']['amount_rub'] == 1000 and 'profit' not in legacy
    with pytest.raises(ValueError):
        validate({'relevance': 'review'}, frag)


def test_total_document_limit_marks_incomplete(cfg, store):
    cfg['ai']['max_total_document_chars'] = 40
    a = Analyzer(cfg, store)
    calls = []
    a.call = lambda f: (calls.append(f) or {'relevance': 'review', 'execution': 'unknown',
                                            'summary': 'x', 'facts': [], 'unknowns': []})
    out = a.analyze([{'source': 'ТЗ', 'text': 'x' * 100}, {'source': 'ТЗ2', 'text': 'y' * 100}], [])
    assert 'Суммарный объём документов превысил лимит' in ' '.join(out['unknowns'])
    assert sum(len(c[0]['text']) for c in calls) <= 40


def test_prompt_loaded_from_file(cfg):
    from zakupki.ai import system_prompt
    text = system_prompt(cfg)
    assert 'score' in text and len(text) > 500


def test_page_limit_is_partial_not_failure(cfg, store, monkeypatch):
    import zakupki.app as app
    from zakupki.sources import PartialPass

    class Limited:
        def __init__(self, c): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def collect(self, source, days=0):
            yield item(source_id='9', name='Сопровождение информационных систем')
            raise PartialPass('лимит страниц ЕИС')

    monkeypatch.setattr(app, 'BrowserSources', lambda c: Limited(c))
    assert app.collect(cfg, store, 'eis') is True
    row = store.db.execute("SELECT ok,detail FROM health WHERE source='eis'").fetchone()
    assert row['ok'] == 1 and 'неполный проход' in row['detail']
    assert store.db.execute('SELECT COUNT(*) FROM purchases').fetchone()[0] == 1
    assert store.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0] == 0


def test_proxy_config_optional_and_quiet(cfg):
    from zakupki.sources import proxy_config
    assert proxy_config({}) is None
    assert proxy_config({'proxy': {'server': ''}}) is None
    proxied = proxy_config({'proxy': {'server': 'http://127.0.0.1:8080', 'username': 'u', 'password': 'p'}})
    assert proxied == {'server': 'http://127.0.0.1:8080', 'username': 'u', 'password': 'p'}
    doctor = __import__('zakupki.app', fromlist=['doctor']).doctor({**cfg, 'proxy': {'server': 'http://127.0.0.1:8080'}})
    assert doctor['proxy_configured'] is True
    assert 'password' not in json.dumps(doctor) and '127.0.0.1' not in json.dumps(doctor)


def test_contract_per_day_is_computed_from_amount(cfg, store):
    a = Analyzer(cfg, store)
    a.call = lambda f: {'relevance': 'relevant', 'execution': 'self', 'score': 4, 'effort_days': 4,
                        'contract': {'amount_rub': 200000, 'amount_source': 'нмц', 'per_day_rub': 1},
                        'summary': 's', 'unknowns': [],
                        'facts': [{'field': 'work', 'value': 'Сопровождение', 'source': 'ТЗ', 'quote': 'Сопровождение ИС'},
                                  {'field': 'location', 'value': 'Москва', 'source': 'ТЗ', 'quote': 'Москва'}]}
    out = a.analyze([{'source': 'ТЗ', 'text': 'Сопровождение ИС'}], [])
    assert out['contract']['amount_rub'] == 200000
    assert out['contract']['per_day_rub'] == 50000


def test_brief_does_not_repeat_same_value(cfg, store):
    from zakupki.telegram import format_brief
    dup = [{'field': 'work', 'value': 'Сопровождение ИС', 'quote': 'q', 'source': 's'},
           {'field': 'work', 'value': 'Сопровождение ИС ', 'quote': 'q2', 'source': 's'}]
    text = format_brief({'name': 'X', 'price': 100}, {'facts': dup, 'unknowns': [], 'relevance': 'relevant'})
    assert text.count('Сопровождение ИС') == 1


def test_cli_accepts_any_source_from_config(cfg):
    from zakupki.app import build_parser
    args = build_parser().parse_args(['collect', '--source', 'etpgpb', '--loop'])
    assert args.source == 'etpgpb' and args.loop is True
    assert 'etpgpb' in cfg['sources'] and cfg['sources']['etpgpb']['enabled'] is True


def test_gpb_price_and_deadline_parsing():
    from zakupki.sources_etp import parse_price, parse_deadline, utc_to_moscow
    assert parse_price('1 188 376,38 ₽') == 1188376.38
    assert parse_price('2 175 000 ₽') == 2175000.0
    assert parse_price('') is None
    assert parse_deadline('12 ноября 2026, 10:00') == '12.11.2026 10:00'
    assert parse_deadline('6 ноября 2026') == '06.11.2026 23:59'
    assert parse_deadline('нет даты') is None
    assert utc_to_moscow('12.11.2026 07:00') == '12.11.2026 10:00'


def test_gpb_card_parsing_and_eis_dedup():
    from zakupki.sources_etp import parse_gpb_card
    text = ('№ 0325200023626000150\nЗапрос котировок\nЛоты: 1\n'
            'Оказание услуг по сопровождению информационных систем\n'
            'Секция\nЗакупки.Гос44\nРегионы\nМосква\nОрганизатор\nГБУЗ "Тест"\n'
            'Начальная цена\n1 188 376,38 ₽\nПодача заявок до\n12 ноября 2026, 07:00\nZ\n'
            'Дата публикации\n27 октября 2026, 16:51\nZ')
    anchors = [('№ 0325200023626000150', 'https://gos.etpgpb.ru/front/procedure/view/abc'),
               ('Оказание услуг по сопровождению информационных систем', 'https://gos.etpgpb.ru/front/procedure/view/abc')]
    item = parse_gpb_card(text, anchors[0][1], anchors)
    assert item['source'] == 'etpgpb'
    assert item['reg_number'] == '0325200023626000150'
    assert item['price'] == 1188376.38
    assert item['deadline'] == '12.11.2026 10:00'
    assert item['customer'] == 'ГБУЗ "Тест"'
    assert 'сопровождению' in item['name']

    commercial = text.replace('0325200023626000150', '32616516435')
    item2 = parse_gpb_card(commercial, 'https://etpgpb.ru/procedures/etp/1303225/', [('№ 32616516435', 'x')])
    assert 'reg_number' not in item2, 'короткий номер не должен склеиваться с ЕИС'
    assert item2['source_id'] == '32616516435'


TEK_CARD = """№ 0318200068026000121
Приём заявок
Государственные закупки
Оказание услуг по сопровождению программного продукта
Организатор
ГКУ КК "ЦЕНТР"
Начальная цена
4 265 ₽
Дата публикации
21.10.2026
08:06
GMT+3
Дата окончания приема заявок
28.10.2026
08:00
GMT+3"""


def test_tektorg_card_parsing():
    from zakupki.sources_etp import parse_tektorg_card, _date_after
    item = parse_tektorg_card(TEK_CARD, 'https://www.tektorg.ru/44-fz/procedures/20075313')
    assert item['source'] == 'tektorg'
    assert item['reg_number'] == '0318200068026000121'
    assert item['price'] == 4265.0
    assert item['deadline'] == '28.10.2026 08:00'
    assert item['customer'] == 'ГКУ КК "ЦЕНТР"'
    assert item['status'] == 'Приём заявок'
    assert item['section'] == 'Государственные закупки'
    assert 'сопровождению' in item['name']
    assert item['url'].endswith('/20075313')

    # без номера карточка не разбирается
    assert parse_tektorg_card('Организатор\nЦена', 'https://x/1') is None
    # короткий номер не склеивается с ЕИС
    short = parse_tektorg_card(TEK_CARD.replace('0318200068026000121', '32616516435'),
                               'https://www.tektorg.ru/44-fz/procedures/1')
    assert 'reg_number' not in short and short['source_id'] == '32616516435'
    # срок без времени -> конец дня
    lines = ['Дата окончания приема заявок', '28.10.2026']
    assert _date_after(lines, 'дата окончания приема заявок') == '28.10.2026 23:59'
    assert _date_after(['нет тут даты'], 'дата окончания приема заявок') is None


class FakeTektorgPage:
    def __init__(self, pages):
        self.pages, self.gotos, self.waits = list(pages), [], []
    def goto(self, url, **kw): self.gotos.append(url)
    def wait_for_selector(self, sel, state=None, timeout=0): pass
    def wait_for_timeout(self, ms): self.waits.append(ms)
    def evaluate(self, js): return self.pages.pop(0) if self.pages else []


def test_tektorg_collect_pagination_and_guard(cfg):
    from zakupki.sources_etp import collect_tektorg
    def card(n):
        return {'text': TEK_CARD.replace('0318200068026000121', f'0318200068026{n:05d}'),
                'href': f'https://www.tektorg.ru/44-fz/procedures/{n}'}
    cfg2 = {'queries': ['x'], 'sources': {'tektorg': {'sections': ['44-fz'], 'queries': ['аудит'],
            'max_pages': 3, 'delay_ms': 0}}}
    page = FakeTektorgPage([[card(i) for i in range(15)], [card(i) for i in range(100, 105)]])
    items = list(collect_tektorg(page, cfg2))
    assert len(items) == 20 and len(page.gotos) == 2
    assert '44-fz/procedures' in page.gotos[0] and 'name=' in page.gotos[0]
    assert all(i['source'] == 'tektorg' for i in items)

    repeat = FakeTektorgPage([[card(1)], [card(1)], [card(1)]])
    assert len(list(collect_tektorg(repeat, cfg2))) == 1

    assert list(collect_tektorg(FakeTektorgPage([[]]), cfg2)) == []


def test_otc_card_parsing():
    from zakupki.sources_etp import parse_otc_card
    from datetime import datetime
    from zoneinfo import ZoneInfo
    text = ("Тендер ID 2059494 44-ФЗ\n0\n0\n27.10.2026\n"
            "Поставка электротехнических товаров\n46 928,00 ₽\n"
            "Волгоградская обл МОУ СШ № 93\nЗакупка с использованием электронного магазина\n"
            "2 дня 09:31:22 осталось для подачи заявки\nПодробнее")
    now = datetime(2026, 10, 27, 20, 0, tzinfo=ZoneInfo('Europe/Moscow'))
    item = parse_otc_card(text, 'https://etp.otc.ru/tender/90680938', now=now)
    assert item['source'] == 'otc'
    assert item['source_id'] == '2059494'
    assert item['price'] == 46928.0
    assert item['name'] == 'Поставка электротехнических товаров'
    assert item['deadline'] == '30.10.2026 05:31'
    assert 'Волгоградская' in item['customer']
    assert item['url'].startswith('https://etp.otc.ru/tender/')
    assert parse_otc_card('нет идентификатора', 'https://x') is None


def test_b2b_card_parsing_and_eis_number():
    from zakupki.sources_etp import parse_b2b_card
    text = ("Опубликовано: 27.10.2026 20:26 мск\nПодать заявку до: 6.11.2026 08:00 мск | Осталось 9 дней\n"
            "Закупка №0432200000826005512 в ЕИС\nЦ-9198_Закупка медицинских изделий\n"
            "ПОДРОБНЕЕ\nНачальная цена\n99 164,00 ₽\nОрганизатор\nГП НО \"ФАРМАЦИЯ\"\n44-ФЗ\nРТС-ТЕНДЕР")
    links = [('Закупка №0432200000826005512 в ЕИС', 'http://zakupki.gov.ru/epz/order/notice/view/common-info.html?regNumber=0432200000826005512'),
             ('Подробнее', 'https://www.b2b-center.ru/search/number/l0432200000826005512-1/')]
    item = parse_b2b_card(text, links)
    assert item['source'] == 'b2b'
    assert item['reg_number'] == '0432200000826005512'
    assert item['deadline'] == '06.11.2026 08:00', item['deadline']
    assert item['price'] == 99164.0
    assert item['law'] == '44-ФЗ' and item['platform'] == 'РТС-ТЕНДЕР'
    assert item['url'].endswith('l0432200000826005512-1/')
    assert 'ФАРМАЦИЯ' in item['customer']

    commercial = (text.replace(' в ЕИС', '').replace('0432200000826005512', '4658722')
                  .replace('44-ФЗ', 'Коммерческие'))
    item2 = parse_b2b_card(commercial, [('Подробнее', 'https://www.b2b-center.ru/search/number/l4658722-4/')])
    assert 'reg_number' not in item2, 'без пометки «в ЕИС» номер не склеивается'
    assert item2['source_id'] == '4658722'


def test_telegram_falls_back_to_dc_ip(cfg, monkeypatch):
    import zakupki.telegram as tg
    seen = []

    def blocked(*args, **kwargs):
        raise OSError('direct route blocked')

    def fake_ip(ip, token, method, body, timeout=45):
        seen.append(ip)
        return {'ok': True, 'result': {'id': 1}}

    monkeypatch.setattr(tg.urllib.request, 'urlopen', blocked)
    monkeypatch.setattr(tg, '_via_ip', fake_ip)
    assert tg.api(cfg, 'getMe', {}) == {'id': 1}
    assert seen == ['149.154.167.99']


def test_telegram_honours_configured_api_ip(cfg, monkeypatch):
    import zakupki.telegram as tg
    seen = []
    cfg['telegram']['api_ip'] = '10.0.0.7'

    def blocked(*args, **kwargs):
        raise OSError('direct route blocked')

    def fake_ip(ip, token, method, body, timeout=45):
        seen.append(ip)
        return {'ok': True, 'result': {'message_id': 5}}

    monkeypatch.setattr(tg.urllib.request, 'urlopen', blocked)
    monkeypatch.setattr(tg, '_via_ip', fake_ip)
    assert tg.api(cfg, 'sendMessage', {'text': 'x'}) == {'message_id': 5}
    assert seen == ['10.0.0.7']


def test_zakazrf_row_parsing():
    from zakupki.sources_etp import parse_zakazrf_row
    cells = ['44-ФЗ', '0171200001926004877', 'Идет подача заявок на участие', 'Аукцион',
             'Оказание услуг по сопровождению информационных систем', '1 219 653,49',
             'МИНИСТЕРСТВО КОНКУРЕНТНОЙ ПОЛИТИКИ', 'ГБУЗ "ОКБ"', 'ИВАНОВ И.И.',
             '28.10.2026', '28.10.2026', '05.11.2026 08:00 (МСК)', '', '', '']
    item = parse_zakazrf_row(cells, '/NotificationEx/id/2103088')
    assert item['source'] == 'zakazrf'
    assert item['source_id'] == '0171200001926004877'
    assert item['reg_number'] == '0171200001926004877'
    assert item['price'] == 1219653.49
    assert item['deadline'] == '05.11.2026 08:00'
    assert item['published'] == '28.10.2026 23:59'
    assert item['customer'] == 'ГБУЗ "ОКБ"'
    assert item['law'] == '44-ФЗ' and item['method'] == 'Аукцион'
    assert item['url'] == 'https://zakazrf.ru/NotificationEx/id/2103088'

    commercial = ['Коммерческие', '4658722', 'Прием заявок', 'Запрос предложений',
                  'Услуги связи', '10 000,00', 'Организатор', '', '', '27.10.2026',
                  '27.10.2026', '30.10.2026', '', '', '']
    item2 = parse_zakazrf_row(commercial, '/NotificationEx/id/1')
    assert 'reg_number' not in item2 and item2['deadline'] == '30.10.2026 23:59'
    assert parse_zakazrf_row([], '') is None


class FakeZakazrfPage:
    def __init__(self, rows):
        self.rows, self.gotos = rows, []
    def goto(self, url, **kw): self.gotos.append(url)
    def wait_for_selector(self, sel, state=None, timeout=0): pass
    def wait_for_timeout(self, ms): pass
    def evaluate(self, js): return self.rows


def test_zakazrf_collect(cfg):
    from zakupki.sources_etp import collect_zakazrf
    row = {'cells': ['44-ФЗ', '0171200001926004877', '', 'Аукцион', 'Сопровождение ИС',
                     '100 000,00', 'Организатор', 'Заказчик', '', '27.10.2026', '',
                     '05.11.2026 10:00 (МСК)', '', '', ''],
           'href': '/NotificationEx/id/1'}
    cfg2 = {'queries': ['сопровождение'], 'sources': {'zakazrf': {'queries': ['сопровождение'], 'max_pages': 1, 'delay_ms': 0}}}
    page = FakeZakazrfPage([row])
    items = list(collect_zakazrf(page, cfg2))
    assert len(items) == 1 and items[0]['source'] == 'zakazrf'
    assert 'OrderName=' in page.gotos[0]
    assert list(collect_zakazrf(FakeZakazrfPage([]), cfg2)) == []


def test_sberbank_card_parsing():
    from zakupki.sources_etp import parse_sberbank_item
    src = {'purchID': '11162120', 'purchCode': '0173100008726000068',
           'purchName': 'Сопровождение информационной системы',
           'purchAmountRUB': '2800022', 'purchStateName': 'Подача заявок',
           'PublicDate': '28.10.2026 18:15', 'RequestAcceptDate': '01.01.2079 00:00',
           'EndDate': '05.11.2026', 'CustomerFullName': 'СЧЕТНАЯ ПАЛАТА',
           'RegionName': 'Москва',
           'objectHrefTerm': 'https://44.sberbank-ast.ru/ZK/purchaseview.aspx?id=11162120'}
    item = parse_sberbank_item(src)
    assert item['source'] == 'sberbank_ast'
    assert item['source_id'] == '11162120'
    assert item['reg_number'] == '0173100008726000068'
    assert item['law'] == '44-ФЗ'
    assert item['price'] == 2800022.0
    assert item['deadline'] == '05.11.2026'
    assert item['customer'] == 'СЧЕТНАЯ ПАЛАТА' and item['region'] == 'Москва'
    assert parse_sberbank_item({}) is None


class FakeSberbankPage:
    def __init__(self, responses):
        self.responses, self.gotos, self.payloads = list(responses), [], []
    def goto(self, url, **kw): self.gotos.append(url)
    def wait_for_timeout(self, ms): pass
    def evaluate(self, js, payload=None):
        self.payloads.append(payload)
        return self.responses.pop(0) if self.responses else {'PurchaseList': []}


def test_sberbank_collect_dict_and_pagination(cfg):
    from zakupki.sources_etp import collect_sberbank
    src = {'purchID': '1', 'purchCode': '0173100008726000068',
           'purchName': 'Сопровождение ИС', 'purchAmountRUB': '100',
           'objectHrefTerm': 'https://44.sberbank-ast.ru/ZK/view?id=1'}
    cfg2 = {'queries': ['x'], 'sources': {'sberbank_ast': {'queries': ['сопровождение'],
            'max_pages': 1, 'page_size': 1}}}
    page = FakeSberbankPage([{'PurchaseList': {'_source': src}, 'Total': 1}])
    items = list(collect_sberbank(page, cfg2))
    assert len(items) == 1 and items[0]['source_id'] == '1'
    assert 'mainInput' in page.payloads[0]['filterBody']
    assert list(collect_sberbank(FakeSberbankPage([{'PurchaseList': []}]), cfg2)) == []


def test_brief_is_clean_and_has_verdict(cfg, store):
    from zakupki.telegram import format_brief
    item = {'name': 'Сопровождение ИС', 'price': 6051150.0, 'deadline': '05.11.2026 10:00:00',
            'url': 'https://example.test/1'}
    text = format_brief(item, {'relevance': 'relevant', 'score': 4, 'effort_days': 3,
                               'contract': {'amount_rub': 6051150, 'amount_source': 'нмц'},
                               'facts': [{'field': 'work', 'value': 'Сопровождение', 'source': 'ТЗ', 'quote': 'q'}],
                               'unknowns': [], 'summary': 'Подходит по профилю'})
    assert '✅ ПОДХОДИТ' in text
    assert 'Срок подачи заявки: 05.11.2026 10:00' in text
    assert '6 051 150 ₽' in text
    assert 'None' not in text and 'none' not in text
    assert '6051150.0' not in text


def test_deadline_expiry_and_document_hosts():
    from zakupki.telegram import expired
    from zakupki.sources import document_host_allowed
    assert expired({'deadline': '11.01.2022'}) is True
    assert expired({'deadline': '05.11.2099 10:00'}) is False
    assert document_host_allowed('44.fabrikant.ru') is True
    assert document_host_allowed('www.tektorg.ru') is True
    assert document_host_allowed('zakazrf.ru') is True
    assert document_host_allowed('evil.example') is False


def test_market_offers_and_report(cfg, store):
    from zakupki.market import _clean_offers, build_report
    data = {'offers': [
        {'title': 'Сервер DEPO', 'price_rub': 100000, 'url': 'https://shop.example/server/1', 'shop': 'Shop'},
        {'title': 'Категория', 'price_rub': 1, 'url': 'https://shop.example/servers/', 'shop': 'Shop'},
        {'title': 'Без цены', 'price_rub': None, 'url': 'https://shop.example/2', 'shop': 'Shop'},
    ]}
    offers = _clean_offers(data)
    assert len(offers) == 1 and offers[0]['price'] == 100000
    text = build_report({'name': 'Сервер', 'price': 150000, 'url': 'https://zakupki.example/1'},
                        {'contract': {'amount_rub': 150000}}, offers, 'тест')
    assert '💰 ЭКОНОМИКА' in text and '100 000 ₽' in text and '50 000 ₽' in text
    assert 'https://shop.example/server/1' in text and 'не гарантия маржи' in text


def test_keyboard_has_econ_button(cfg, store):
    from zakupki.telegram import keyboard
    markup = keyboard(store, 'eis:1')
    assert any(b['callback_data'].startswith('econ:') for row in markup['inline_keyboard'] for b in row)


def test_otc_estimated_deadline_does_not_create_new_version(cfg, store):
    base = {'source': 'otc', 'source_id': '90681612', 'name': 'Сопровождение 1С',
            'price': 100000, 'url': 'https://etp.otc.ru/tender/90681612',
            'deadline': '05.11.2026 10:00', 'deadline_estimated': True}
    pid = store.upsert(base, cfg['profile_version'])
    v1 = store.get(pid)['version']
    store.upsert({**base, 'deadline': '05.11.2026 09:55'}, cfg['profile_version'])
    assert store.get(pid)['version'] == v1


def test_notice_digest_ignores_version_but_tracks_verdict(cfg):
    from zakupki.app import notice_digest
    item = {'deadline': '05.11.2026 10:00'}
    base = {'relevance': 'review', 'score': 3, 'contract': {'amount_rub': 100},
            'execution': 'self', 'unknowns': []}
    assert notice_digest(item, base) == notice_digest(item, dict(base))
    assert notice_digest(item, base) != notice_digest(item, {**base, 'score': 4})


def test_period_report_and_keyboard(cfg, store, monkeypatch):
    from zakupki.app import period_report
    from zakupki.telegram import period_keyboard
    import time as _time
    fresh = item(source_id='fresh', name='Сопровождение информационных систем', price=1000,
                 deadline='05.11.2099 10:00')
    old = item(source_id='old', name='Администрирование серверов', price=2000,
               deadline='05.11.2099 10:00')
    p1 = store.upsert(fresh, cfg['profile_version'], enqueue=False)
    p2 = store.upsert(old, cfg['profile_version'], enqueue=False)
    store.db.execute('UPDATE purchases SET first_seen=? WHERE id=?', (_time.time() - 10 * 3600, p2))
    text = period_report(cfg, store, 4)
    assert 'Сопровождение информационных систем' in text and 'Администрирование серверов' not in text
    assert 'За последние 4 ч' in text
    junk = item(source_id='junk', name='Поставка игрушек', price=1000,
                deadline='05.11.2099 10:00')
    store.upsert(junk, cfg['profile_version'], enqueue=False)
    assert 'Поставка игрушек' not in period_report(cfg, store, 4)
    keys = [b['callback_data'] for row in period_keyboard()['inline_keyboard'] for b in row]
    assert keys == ['niche:demining', 'niche:construction', 'niche:power', 'niche:servers',
                    'niche:it', 'niche:ai', 'niche:cctv', 'niche:skud', 'niche:dev',
                    'sources', 'b2b', 'empty', 'refresh', 'link', 'research:menu']


def test_item_from_link_223():
    from zakupki.app import item_from_link
    url = ('https://zakupki.gov.ru/epz/order/notice/notice223/documents.html?'
           'purchaseNoticeNumber=32616533014&noticeGuid=7c376638-f76b-4ff6-805a-eb61480d9de8')
    item = item_from_link(url)
    assert item and item['source'] == 'eis'
    assert item['reg_number'] == '32616533014'
    assert item['url'] == url
    assert item_from_link('https://example.com/x') is None


def test_period_keyboard_has_link_button():
    from zakupki.telegram import period_keyboard
    keys = [b['callback_data'] for row in period_keyboard()['inline_keyboard'] for b in row]
    assert 'link' in keys


def test_shortlist_filters_score_and_value(cfg, store):
    from zakupki.app import shortlist_report
    good = item(source_id='good', name='Сопровождение ИС', price=200000,
                deadline='05.11.2099 10:00')
    weak = item(source_id='weak', name='Слабая закупка', price=200000,
                deadline='05.11.2099 10:00')
    pg = store.upsert(good, cfg['profile_version'], enqueue=False)
    pw = store.upsert(weak, cfg['profile_version'], enqueue=False)
    store.db.execute("UPDATE purchases SET result=?, result_version=version, bucket='relevant' WHERE id=?",
                     (json.dumps({'relevance': 'relevant', 'score': 4,
                                  'contract': {'amount_rub': 200000, 'per_day_rub': 50000},
                                  'facts': [], 'unknowns': []}), pg))
    store.db.execute("UPDATE purchases SET result=?, result_version=version, bucket='review' WHERE id=?",
                     (json.dumps({'relevance': 'review', 'score': 2,
                                  'contract': {'amount_rub': 200000, 'per_day_rub': 5000},
                                  'facts': [], 'unknowns': []}), pw))
    text = shortlist_report(cfg, store, 24)
    assert 'Сопровождение ИС' in text and 'Слабая закупка' not in text
    assert 'Подходящие за 24 ч' in text


def test_auto_send_off_no_notice(cfg, store):
    cfg['notifications']['auto_send'] = False
    store.upsert(item(), cfg['profile_version'])
    assert worker_one(cfg, store, FakeSource, lambda c, s: FakeAI(5))
    assert store.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0] == 0


def test_research_callback_enqueues_details(cfg, store, monkeypatch):
    import zakupki.app as app
    url = json.loads((ROOT / 'docs' / 'ai-research-map.json').read_text())['9']
    store.upsert(item(source_id='res9', name='Видеоаналитика с ИИ', url=url),
                 cfg['profile_version'], enqueue=False)
    monkeypatch.setattr(app, 'api', lambda *a, **k: {})
    update = {'update_id': 1, 'callback_query': {
        'id': 'cb1', 'data': 'research:9', 'from': {'id': '42'},
        'message': {'chat': {'id': '42'}}}}
    handle_update(cfg, store, update)
    assert store.db.execute("SELECT kind,state FROM jobs WHERE kind='details'").fetchone()
    assert store.db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0] == 1


def test_deadline_report_filters_expiration_window(cfg, store):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from zakupki.app import deadline_report
    now = datetime.now(ZoneInfo('Europe/Moscow'))
    def stamp(delta):
        return (now + delta).strftime('%d.%m.%Y %H:%M')
    store.upsert(item(source_id='soon', name='Сопровождение информационных систем',
                      deadline=stamp(timedelta(days=1))), cfg['profile_version'], enqueue=False)
    store.upsert(item(source_id='far', name='Администрирование серверов',
                      deadline=stamp(timedelta(days=10))), cfg['profile_version'], enqueue=False)
    store.upsert(item(source_id='junk', name='Поставка игрушек',
                      deadline=stamp(timedelta(days=1))), cfg['profile_version'], enqueue=False)
    text = deadline_report(cfg, store, 2)
    assert 'Сопровождение информационных систем' in text
    assert 'Администрирование серверов' not in text
    assert 'Поставка игрушек' not in text
    assert 'ближайшие 2 дн.' in text


def test_effort_report_filters_long_contracts(cfg, store):
    from zakupki.app import effort_report
    short = store.upsert(item(source_id='short', name='Сопровождение информационных систем',
                              deadline='05.11.2099 10:00'), cfg['profile_version'], enqueue=False)
    long = store.upsert(item(source_id='long', name='Администрирование серверов',
                            deadline='05.11.2099 10:00'), cfg['profile_version'], enqueue=False)
    for pid, effort in ((short, 3), (long, 30)):
        store.db.execute(
            'UPDATE purchases SET result=?, result_version=version, bucket=? WHERE id=?',
            (json.dumps({'relevance': 'relevant', 'score': 4, 'effort_days': effort,
                         'contract': {'amount_rub': 100000, 'per_day_rub': 30000},
                         'facts': [], 'unknowns': []}), 'relevant', pid))
    text = effort_report(cfg, store, 10)
    assert 'Сопровождение информационных систем' in text
    assert 'Администрирование серверов' not in text
    assert 'до 10 дн.' in text


def test_cancelled_job_can_be_reenqueued(store):
    pid = store.upsert(item(), 'v', enqueue=False)
    store.enqueue(pid, store.get(pid)['version'], 'analyze')
    store.db.execute("UPDATE jobs SET state='cancelled' WHERE purchase_id=?", (pid,))
    store.enqueue(pid, store.get(pid)['version'], 'analyze')
    row = store.db.execute("SELECT state FROM jobs WHERE purchase_id=?", (pid,)).fetchone()
    assert row[0] == 'pending'


def test_unlimited_budget_and_menu_button(store,cfg):
    from zakupki.telegram import keyboard
    assert store.reserve(1000, None)
    markup = keyboard(store, 'x')
    keys = [b['callback_data'] for row in markup['inline_keyboard'] for b in row]
    assert 'menu' in keys


def test_niche_filters_select_repairs_and_demining(cfg):
    from zakupki.sources import selects
    assert selects(item(name='Выполнение работ по текущему ремонту помещений здания'), cfg)[0]
    assert selects(item(name='Обследование места на наличие взрывоопасных предметов'), cfg)[0]
    assert not selects(item(name='Ремонт картриджей и принтеров'), cfg)[0]


def test_niche_keyboard_has_hours_days_and_shortcuts():
    from zakupki.telegram import niche_keyboard
    keys = [b['callback_data'] for row in niche_keyboard('power')['inline_keyboard'] for b in row]
    for key in ('niche:power:1', 'niche:power:3', 'niche:power:24', 'niche:power:120', 'niche:power:168', 'niche:power:240',
                'niche:power:shortlist', 'niche:power:effort', 'menu'):
        assert key in keys


def test_parse_roseltorg_card():
    from zakupki.sources_etp import parse_roseltorg_card
    card = {
        'text': 'Закупка серверного оборудования: сервер 1 шт',
        'title': 'Закупка серверного оборудования: сервер 1 шт',
        'href': '/procedure/RT03112600006/1',
        'lot': 'RT03112600006 (Лот 1)',
        'section': 'ПАО «Ростелеком» и подведомственные организации',
        'region': '77. г. Москва',
        'customer': 'АКЦИОНЕРНОЕ ОБЩЕСТВО "ЭЛВИС-ПЛЮС"',
        'price': '4 520 375 ,00 ₽',
        'type': 'Запрос цен',
        'deadline': '09.11.2026 в 16:30',
        'status': 'Прием заявок 5 дн.',
        'tags': ['сервер с GPU', 'сервер amd epyc']
    }
    item = parse_roseltorg_card(card, 'https://www.roseltorg.ru')
    assert item['source'] == 'roseltorg'
    assert item['source_id'] == 'RT03112600006'
    assert item['name'] == 'Закупка серверного оборудования: сервер 1 шт'
    assert item['price'] == 4520375.0
    assert item['deadline'] == '09.11.2026 16:30'
    assert item['customer'] == 'АКЦИОНЕРНОЕ ОБЩЕСТВО "ЭЛВИС-ПЛЮС"'
    assert item['section'] == 'ПАО «Ростелеком» и подведомственные организации'
    assert item['region'] == '77. г. Москва'
    assert item['procedure_type'] == 'Запрос цен'
    assert item['url'] == 'https://www.roseltorg.ru/procedure/RT03112600006/1'
    assert item['tags'] == ['сервер с GPU', 'сервер amd epyc']


def test_parse_roseltorg_card_empty():
    from zakupki.sources_etp import parse_roseltorg_card
    card = {'href': '', 'title': 'Test'}
    assert parse_roseltorg_card(card, 'https://www.roseltorg.ru') is None
    card2 = {'href': '/procedure/123/1', 'title': 'Test', 'price': '0 ,00 ₽'}
    item = parse_roseltorg_card(card2, 'https://www.roseltorg.ru')
    assert item is not None
    assert item['price'] is None

def test_excluded_site_blocks_domain():
    from zakupki.sources import excluded_site
    cfg = {'excluded': {'sites': ['rts-tender.ru', 'fabrikant.ru']}}
    assert excluded_site({'url': 'https://www.rts-tender.ru/procedure/1'}, cfg)
    assert excluded_site({'url': 'https://fabrikant.ru/v2/trades/1'}, cfg)
    # Поддомены тоже закрываем.
    assert excluded_site({'url': 'https://api.rts-tender.ru/x'}, cfg)
    assert not excluded_site({'url': 'https://zakupki.gov.ru/epz/order/1'}, cfg)
    # Пустой список — ничего не блокируем.
    assert not excluded_site({'url': 'https://fabrikant.ru/x'}, {'excluded': {}})


def test_region_allowed_only_moscow_for_power():
    from zakupki.sources import region_allowed
    cfg = {'geography': {'niche_regions': {'power': ['Москва', 'Московская область']}}}
    # Москва и область — проходят.
    assert region_allowed({'name': 'Поставка аккумуляторных батарей', 'customer': 'ГБУЗ г. Москвы'}, cfg)
    assert region_allowed({'name': 'Поставка ИБП', 'region': '50. Московская область'}, cfg)
    # Другой регион — блокируется.
    assert not region_allowed({'name': 'Поставка ИБП', 'region': '54. Новосибирская область'}, cfg)
    assert not region_allowed({'name': 'Поставка аккумуляторных батарей', 'customer': 'МУП г. Иркутска'}, cfg)
    # Не ИБП — регион не важен.
    assert region_allowed({'name': 'Разработка сайта', 'region': '54. Новосибирская область'}, cfg)
    # Строгий режим: без признака Москвы/области не пропускаем — ехать далеко.
    assert not region_allowed({'name': 'Поставка ИБП'}, cfg)
    soft = {'geography': {'niche_regions': {'power': ['Москва', 'Московская область']},
                          'strict_niches': False}}
    assert region_allowed({'name': 'Поставка ИБП'}, soft)


def test_selects_applies_exclusion_and_region():
    from zakupki.sources import selects
    cfg = {
        'positive_patterns': [r'ибп|аккумулятор'],
        'soft_stop_patterns': [r'оргтехник'],
        'excluded': {'sites': ['rts-tender.ru']},
        'geography': {'niche_regions': {'power': ['Москва', 'Московская область']}},
    }
    ok, _ = selects({'name': 'Поставка аккумуляторных батарей', 'region': 'Москва',
                     'url': 'https://zakupki.gov.ru/1'}, cfg)
    assert ok
    blocked, sig = selects({'name': 'Поставка ИБП', 'url': 'https://rts-tender.ru/1'}, cfg)
    assert not blocked and sig.get('excluded_site') is True
    regional, sig2 = selects({'name': 'Поставка ИБП', 'url': 'https://zakupki.gov.ru/2',
                              'region': '54. Новосибирская область'}, cfg)
    assert not regional and sig2.get('region_blocked') is True

def test_extract_price_from_json_ld_and_microdata():
    from zakupki.prices import extract_price
    assert extract_price('{"@type":"Product","offers":{"price":"1267"}}') == 1267
    assert extract_price('<meta itemprop="price" content="2790.00">') == 2790
    assert extract_price('<div>Цена: 1 864 руб.</div>') == 1864
    assert extract_price('<div>нет цены</div>') is None


def test_is_product_url_rejects_categories():
    from zakupki.prices import is_product_url
    assert is_product_url('https://www.ups-mag.ru/catalog/battery/star/star-djw/star-djw12-5-4-f2')
    assert is_product_url('https://comparema.ru/akkumulyator-leoch-djw-12-5-4-397765')
    assert not is_product_url('https://www.ups-mag.ru/catalog/battery/star/')
    assert not is_product_url('https://akbekb.ru/akkumulyatornyie-batarei-1/841')
    assert not is_product_url('https://www.dns-shop.ru/search/?q=ибп')

def test_profile_hard_stop_blocks_offprofile_names():
    from zakupki.app import PROFILE_HARD_STOP
    blocked = [
        'Выполнение работ по разработке проектов систем автоматической пожарной сигнализации',
        'Техническое обслуживание топливной аппаратуры газобаллонного оборудования OMVL',
        'Размещение рекламно-информационных материалов на рекламных стендах',
        'Поставка системного блока для проектирования программных комплексов',
    ]
    for name in blocked:
        assert PROFILE_HARD_STOP.search(name), name
    for name in ('Сопровождение информационной системы заказчика',
                 'Оказание услуг по техническому обслуживанию ИБП'):
        assert not PROFILE_HARD_STOP.search(name), name


def test_niche_report_skips_blocked_and_low_score(cfg, store):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from zakupki.app import niche_report

    deadline = (datetime.now(ZoneInfo('Europe/Moscow')) + timedelta(days=3)).strftime('%d.%m.%Y %H:%M')
    cases = [
        (item(source='eis', source_id='blk', name='Разработка проектов систем автоматической пожарной сигнализации',
              deadline=deadline, url='https://zakupki.gov.ru/1'), 'review', 1),
        (item(source='eis', source_id='low', name='Сопровождение информационной системы заказчика',
              deadline=deadline, price=100000, url='https://zakupki.gov.ru/2'), 'review', 1),
        (item(source='eis', source_id='ok', name='Обследование информационной системы заказчика',
              deadline=deadline, price=900000, url='https://zakupki.gov.ru/3'), 'relevant', 4),
    ]
    for data, relevance, score in cases:
        pid = store.upsert(data, cfg['profile_version'])
        row = store.get(pid)
        store.db.execute('UPDATE purchases SET result=?, result_version=? WHERE id=?',
                         (encode({'relevance': relevance, 'score': score}), row['version'], pid))

    text = niche_report(cfg, store, 'it', 240)
    assert 'Обследование информационной системы' in text
    assert 'пожарной сигнализации' not in text
    assert 'Сопровождение информационной системы' not in text

def test_new_niches_match_and_are_not_blocked():
    from zakupki.app import NICHE_PATTERNS, PROFILE_HARD_STOP, NICHE_TITLES
    cases = {
        'ai': ['Внедрение искусственного интеллекта', 'Разработка чат-бота на LLM'],
        'cctv': ['Монтаж системы видеонаблюдения', 'Поставка видеокамер и видеорегистраторов'],
        'skud': ['Система контроля доступа', 'Установка турникетов и домофонов'],
        'dev': ['Разработка программного обеспечения', 'Создание веб-приложения'],
    }
    for slug, names in cases.items():
        assert slug in NICHE_TITLES, slug
        for name in names:
            assert NICHE_PATTERNS[slug].search(name), (slug, name)
            assert not PROFILE_HARD_STOP.search(name), (slug, name)


def test_menu_has_new_niche_buttons():
    from zakupki.telegram import period_keyboard
    rows = period_keyboard()['inline_keyboard']
    callbacks = [b['callback_data'] for row in rows for b in row]
    for slug in ('ai', 'cctv', 'skud', 'dev'):
        assert f'niche:{slug}' in callbacks, callbacks

def test_each_new_niche_has_at_least_fifty_terms():
    from zakupki.niches import counts
    sizes = counts()
    for slug in ('ai', 'cctv', 'skud', 'dev'):
        assert sizes[slug] >= 50, sizes

def test_refresh_reports_progress_and_handles_failures(cfg, store, monkeypatch):
    import zakupki.app as app

    seen = []

    def fake_collect_source(cfg, store, source, timeout):
        seen.append((source, timeout))
        if source == 'mos':
            return 'error'
        if source == 'otc':
            return 'timeout'
        store.upsert(item(source=source, source_id=f'{source}-1',
                          name='Сопровождение информационных систем'),
                     cfg['profile_version'], enqueue=False)
        return 'ok'

    monkeypatch.setattr(app, '_collect_source', fake_collect_source)
    store.set_meta('refresh:running', time.time())
    app.refresh(cfg, store)

    import json as _json
    texts = [_json.loads(r['payload'])['text']
             for r in store.db.execute('SELECT payload FROM outbox')]
    assert any(text.startswith('🔄 Сбор 1/') for text in texts)
    assert any('завершён' in text for text in texts)
    assert any('таймаут' in text for text in texts), texts
    assert any('По таймауту пропущены' in text for text in texts)
    assert any('Ошибки' in text for text in texts)
    assert all(isinstance(timeout, int) and timeout > 0 for _, timeout in seen)
    assert any(source == 'mos' for source, _ in seen)
    assert not app.refresh_busy(store)


def test_stale_refresh_lock_is_ignored(cfg, store):
    import zakupki.app as app
    store.set_meta('refresh:running', time.time() - 3600)
    assert not app.refresh_busy(store)
    store.set_meta('refresh:running', time.time())
    assert app.refresh_busy(store)

def test_b2b_report_only_active_b2b(cfg, store):
    from zakupki.app import b2b_report
    active = item(source='b2b', source_id='b2b-1', name='Поставка ИБП для филиала',
                  region='Москва', deadline='05.11.2099 10:00', price=500000,
                  url='https://www.b2b-center.ru/a/1')
    expired = item(source='b2b', source_id='b2b-2', name='Обслуживание серверов',
                   deadline='01.01.2020 10:00', price=100, url='https://www.b2b-center.ru/a/2')
    other = item(source='eis', source_id='eis-1', name='Сопровождение информационных систем',
                 deadline='05.11.2099 10:00', price=900000, url='https://zakupki.gov.ru/x')
    for data in (active, expired, other):
        store.upsert(data, cfg['profile_version'], enqueue=False)

    text = b2b_report(cfg, store)
    assert 'Поставка ИБП для филиала' in text
    assert 'Обслуживание серверов' not in text
    assert 'Сопровождение информационных систем' not in text
    assert 'B2B-Center' in text


def test_refresh_skips_sources_marked_refresh_false(cfg, store, monkeypatch):
    import zakupki.app as app

    cfg['sources'].setdefault('b2b', {})['enabled'] = True
    cfg['sources']['b2b']['refresh'] = False
    seen = []
    monkeypatch.setattr(app, '_collect_source',
                        lambda cfg, store, source, timeout: seen.append(source) or 'ok')
    store.set_meta('refresh:running', time.time())
    app.refresh(cfg, store)
    assert 'b2b' not in seen, seen

def test_region_filter_covers_cctv_and_skud(cfg):
    from zakupki.sources import region_allowed
    cases = [
        ('Монтаж системы видеонаблюдения', 'Новосибирская обл.', False),
        ('Монтаж системы видеонаблюдения', 'Москва', True),
        ('Монтаж системы видеонаблюдения', 'Московская область', True),
        ('Монтаж системы видеонаблюдения', '', True),
        ('Установка турникетов и СКУД', 'Республика Татарстан', False),
        ('Установка турникетов и СКУД', 'г. Москва', True),
        ('Установка турникетов и СКУД', 'Казань', False),
        ('Монтаж системы видеонаблюдения', 'Россия', True),
        ('ТО ИБП', 'Челябинская обл.', False),
        ('ТО ИБП', 'Москва', True),
        # Удалённые направления регионом не ограничены
        ('Внедрение искусственного интеллекта', 'Новосибирская обл.', True),
        ('Разработка веб-приложения', 'Красноярский край', True),
    ]
    for name, region, expected in cases:
        assert region_allowed({'name': name, 'region': region}, cfg) is expected, (name, region)


def test_niche_report_hides_out_of_region_cctv(cfg, store):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from zakupki.app import niche_report
    deadline = (datetime.now(ZoneInfo('Europe/Moscow')) + timedelta(days=3)).strftime('%d.%m.%Y %H:%M')
    msk = item(source='eis', source_id='msk', name='Монтаж системы видеонаблюдения',
               region='Москва', deadline=deadline, price=300000,
               url='https://zakupki.gov.ru/msk')
    nsk = item(source='eis', source_id='nsk', name='Монтаж системы видеонаблюдения',
               region='Новосибирская обл.', deadline=deadline, price=300000,
               url='https://zakupki.gov.ru/nsk')
    for data in (msk, nsk):
        store.upsert(data, cfg['profile_version'], enqueue=False)

    text = niche_report(cfg, store, 'cctv', 240)
    assert 'zakupki.gov.ru/msk' in text or 'Москва' in text
    assert 'zakupki.gov.ru/nsk' not in text

def test_strict_region_keeps_remote_niches_open(cfg):
    from zakupki.sources import region_allowed
    strict = json.loads(json.dumps(cfg))
    strict['geography']['strict_niches'] = True
    # Строгий режим: нужен явный признак Москвы
    assert not region_allowed({'name': 'Монтаж системы видеонаблюдения', 'region': ''}, strict)
    assert not region_allowed({'name': 'ТО системы видеонаблюдения на объектах ГБУЗ НСО',
                               'region': ''}, cfg)
    assert region_allowed({'name': 'Монтаж системы видеонаблюдения', 'region': 'Москва'}, strict)
    # Удалённые направления не ограничены
    assert region_allowed({'name': 'Разработка веб-приложения', 'region': 'Красноярский край'}, cfg)

    # Мягкий режим: неизвестный регион пропускается
    soft = json.loads(json.dumps(cfg))
    soft['geography']['strict_niches'] = False
    assert region_allowed({'name': 'Монтаж системы видеонаблюдения', 'region': ''}, soft)

def test_empty_lots_report_only_moscow_services(cfg, store):
    from zakupki.app import empty_lots_report
    msk = item(source='sberbank_ast', source_id='e1', name='Оказание услуг по администрированию ЛВС',
               region='Москва', price=240000, deadline='01.12.2026 10:00',
               url='https://www.sberbank-ast.ru/ZK/purchaseview.aspx?id=1')
    msk['status'] = 'Не состоялась'
    spb = item(source='sberbank_ast', source_id='e2', name='Сопровождение ЕСЭДД Санкт-Петербурга',
               region='Санкт-Петербург', price=489000, deadline='01.12.2026 10:00',
               url='https://www.sberbank-ast.ru/ZK/purchaseview.aspx?id=2')
    spb['status'] = 'Не состоялась'
    goods = item(source='sberbank_ast', source_id='e3', name='Поставка камеры и периферии',
                 region='Москва', price=270000, deadline='01.12.2026 10:00',
                 url='https://www.sberbank-ast.ru/ZK/purchaseview.aspx?id=3')
    goods['status'] = 'Не состоялась'
    for data in (msk, spb, goods):
        store.upsert(data, cfg['profile_version'], enqueue=False)

    text = empty_lots_report(cfg, store)
    assert 'администрированию ЛВС' in text
    assert 'Санкт-Петербурга' not in text
    assert 'Поставка камеры' not in text

def test_panel_feed_and_statuses(tmp_path, monkeypatch):
    import json as _json
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from zakupki.store import Store
    from zakupki.config import load
    import zakupki.panel as panel

    monkeypatch.setenv('ZAKUPKI_DATA', str(tmp_path))
    cfg = load()
    store = Store(tmp_path / 'monitor.sqlite3')
    deadline = (datetime.now(ZoneInfo('Europe/Moscow')) + timedelta(days=3)).strftime('%d.%m.%Y %H:%M')

    good = store.upsert(dict(source='eis', source_id='p1', name='Сопровождение информационных систем',
                             price=300000, region='Москва', deadline=deadline, url='https://e/1'),
                        cfg['profile_version'], enqueue=False)
    junk = store.upsert(dict(source='eis', source_id='p2', name='Поставка игрушек',
                             price=100, region='Москва', deadline=deadline, url='https://e/2'),
                        cfg['profile_version'], enqueue=False)
    store.db.execute('UPDATE purchases SET result=?, result_version=version WHERE id=?',
                     (_json.dumps({'relevance': 'relevant', 'score': 4, 'effort_days': 3,
                                   'contract': {'amount_rub': 300000}, 'facts': ['факт']}), good))
    store.db.commit()

    items = panel.load_items()
    names = [i['name'] for i in items]
    assert 'Сопровождение информационных систем' in names
    assert 'Поставка игрушек' not in names
    first = next(i for i in items if i['name'].startswith('Сопровождение'))
    assert first['score'] == 4
    assert isinstance(first['id'], str)

    panel.set_status(good, 'pool')
    pool = panel.load_items(status='pool')
    assert [i['id'] for i in pool] == [good]
    assert panel.stats()['statuses']['pool'] == 1

    panel.set_margin(good, 40)
    money = panel.stats()['portfolio']
    assert money['count'] == 1 and money['contracts_sum'] == 300000
    assert money['net_profit'] == 120000 and money['target'] == 6000000
    assert panel.load_items(status='portfolio')[0]['net_profit'] == 120000
    panel.set_margin(good, None)
    assert panel.stats()['portfolio']['without_margin'] == 1

    exported = panel.export_crm()
    assert exported['count'] == 1
    from pathlib import Path as _Path
    assert _Path(exported['json']).exists() and _Path(exported['csv']).exists()

    try:
        panel.set_status(good, 'nonsense')
    except ValueError:
        pass
    else:
        raise AssertionError('неизвестный статус должен падать')

def test_deep_analysis_caches_and_stores(tmp_path, monkeypatch):
    from zakupki.store import Store
    from zakupki.config import load
    import zakupki.deep as deep

    monkeypatch.setenv('ZAKUPKI_DATA', str(tmp_path))
    cfg = load()
    store = Store(tmp_path / 'monitor.sqlite3')
    pid = store.upsert(dict(source='eis', source_id='d1', name='Сопровождение информационных систем',
                            price=300000, region='Москва', deadline='01.12.2026 10:00',
                            url='https://example/1'), cfg['profile_version'], enqueue=False)

    monkeypatch.setattr(deep, 'document_text', lambda item, cfg: ('Техническое задание. ' * 40, []))
    calls = []

    def fake_analyze(text, cfg, model=deep.MODEL):
        calls.append(1)
        return ({'place_of_work': 'у себя', 'remote_ok': True, 'must_have': ['лицензия'],
                 'acceptance_docs': ['ТОРГ-12'], 'guarantees': '12 месяцев',
                 'scheme': 'без аванса', 'risks': ['штраф 5%'], 'checklist': ['проверить допуск']},
                {'model': 'test/model', 'prompt_tokens': 1000, 'completion_tokens': 500,
                 'cost': 0.0042, 'seconds': 1.0})

    monkeypatch.setattr(deep, 'analyze_text', fake_analyze)

    first = deep.run_deep(pid, cfg=cfg, store=store)
    assert first['data']['place_of_work'] == 'у себя'
    assert abs(first['cost'] - 0.0042) < 1e-9
    assert first['cached'] is False

    second = deep.run_deep(pid, cfg=cfg, store=store)
    assert second['cached'] is True
    assert second['cost'] == 0.0
    assert len(calls) == 1, 'повторный разбор не должен звать модель'

    saved = deep.last_result(pid, cfg)
    assert saved and saved['data']['remote_ok'] is True

def test_coverage_parse_and_report(tmp_path, monkeypatch):
    from zakupki.store import Store
    from zakupki.config import load
    import zakupki.coverage as coverage

    monkeypatch.setenv('ZAKUPKI_DATA', str(tmp_path))
    cfg = load()

    assert coverage.parse_total('<div class="search-results__total">более 77 000 записей</div>') == (77000, True)
    assert coverage.parse_total('<div class="search-results__total">233 записи</div>') == (233, False)
    assert coverage.parse_total('<html>ничего</html>') == (None, False)

    store = Store(tmp_path / 'monitor.sqlite3')
    for i, name in enumerate(['Сопровождение информационных систем',
                              'Техническое сопровождение информационных систем',
                              'Поставка игрушек']):
        store.upsert(dict(source='eis', source_id=f'c{i}', name=name, price=1000,
                          region='Москва', deadline='01.12.2026 10:00', url=f'https://e/{i}'),
                     cfg['profile_version'], enqueue=False)

    assert coverage.our_count(store, 'сопровождение информационных систем', days=7) == 2
    assert coverage.our_count(store, 'сопровождение информационных систем', days=0) == 0

    cfg_queries = dict(cfg)
    cfg_queries['queries'] = ['сопровождение информационных систем', 'поставка игрушек']
    monkeypatch.setattr(coverage, 'eis_total',
                        lambda query, days=7, timeout=45, places=None: (10, False, None))
    rows = coverage.report(cfg_queries, store, days=7, limit=2, pause=0)
    assert len(rows) == 2
    assert all(r['percent'] is not None for r in rows)
    text = coverage.format_report(rows, days=7)
    assert 'Москва и область' in text and '%' in text


def test_validate_keeps_relevant_when_extra_fact_invalid():
    """Одна неточная цитата не должна переворачивать вердикт в review."""
    frag = [{'source': 'ТЗ', 'text': 'Оказание услуг по сопровождению информационной системы'}]
    res = {'relevance': 'relevant', 'execution': 'self', 'score': 4, 'summary': 'x',
           'facts': [
               {'field': 'work', 'value': 'сопровождение ИС', 'source': 'ТЗ',
                'quote': 'сопровождению информационной системы'},
               {'field': 'location', 'value': 'Москва', 'source': 'ТЗ', 'quote': 'Москва'},
           ], 'unknowns': []}
    out = validate(res, frag)
    assert out['relevance'] == 'relevant'
    assert len(out['facts']) == 1
    assert any('Удалено фактов' in u for u in out['unknowns'])


def test_validate_normalizes_quote_case_and_spaces():
    frag = [{'source': 'ТЗ', 'text': 'Оказание услуг по сопровождению информационной системы'}]
    res = {'relevance': 'relevant', 'execution': 'self', 'score': 4, 'summary': 'x',
           'facts': [{'field': 'work', 'value': 'сопровождение', 'source': 'ТЗ',
                      'quote': 'СОПРОВОЖДЕНИЮ  информационной системы'}], 'unknowns': []}
    out = validate(res, frag)
    assert out['relevance'] == 'relevant' and len(out['facts']) == 1


def test_niche_gate_drops_goods_and_keeps_services():
    from zakupki.app import niche_gate
    assert not niche_gate({'name': 'Поставка компьютеров и комплектующих'})
    assert not niche_gate({'name': 'Оказание услуг по адаптации и сопровождению экземпляров Систем КонсультантПлюс'})
    assert niche_gate({'name': 'Оказание услуг по сопровождению информационной системы'})
    assert niche_gate({'name': 'Техническое обслуживание и ремонт компьютерной техники'})


def test_panel_collect_starts_once(tmp_path, monkeypatch):
    from zakupki.config import load
    import zakupki.panel as panel

    monkeypatch.setenv('ZAKUPKI_DATA', str(tmp_path))
    load()

    class Dummy:
        pid = 12345

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    calls = []
    monkeypatch.setattr(panel.subprocess, 'Popen', lambda *a, **k: calls.append(a) or Dummy())
    monkeypatch.setattr(panel, '_collect_proc', None)
    assert panel.start_collect() is True
    assert panel.start_collect() is False
    assert len(calls) == 1
    assert panel.collect_state()['state'] == 'running'


def test_analyzer_does_not_flip_relevant_without_location(cfg):
    """Отсутствие location не должно превращать подходящую ИТ-услугу в review."""
    from zakupki.ai import Analyzer

    class Fake(Analyzer):
        def call(self, fragments):
            return {'relevance': 'relevant', 'execution': 'remote', 'score': 4,
                    'summary': 'Сопровождение ИС', 'effort_days': 10,
                    'contract': {'amount_rub': 1_000_000, 'amount_source': 'нмц'},
                    'facts': [{'field': 'work', 'value': 'сопровождение ИС',
                               'source': fragments[0]['source'],
                               'quote': 'сопровождению информационной системы'}],
                    'unknowns': []}

    out = Fake(cfg, None).analyze(
        [{'source': 'карточка', 'text': 'Оказание услуг по сопровождению информационной системы'}], [])
    assert out['relevance'] == 'relevant'
    assert out['execution'] == 'remote'
    assert any('Место исполнения не подтверждено' in u for u in out['unknowns'])


def test_telegram_ready_without_optional_api_ip(cfg):
    from zakupki.app import doctor
    from zakupki.config import telegram_ready
    cfg['telegram'] = {'bot_token': 'fake', 'chat_id': '42', 'user_id': '42', 'api_ip': ''}
    assert telegram_ready(cfg)
    assert doctor(cfg)['telegram_configured'] is True
