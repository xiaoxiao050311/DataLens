"""Run the real sidebar with synthetic data at http://127.0.0.1:8012/."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import uvicorn


async def demo_runner(question, *, event_sink=None, **_):
    answer = '这是一条侧栏演示回复。可以继续重命名、置顶或移动这个会话。'
    if event_sink:
        event_sink({'type': 'delta', 'text': answer})
    return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text=answer)]}]}


def create_demo(root):
    from sql_agent.history import HistoryStore
    from sql_agent.model_catalog import ModelCatalogStore
    from sql_agent.sources import SourceStore
    from sql_agent.web import create_app

    source = SourceStore(root / 'sources').import_file(
        'demo.csv', b'category,amount\nA,10\nB,20\nC,30\n', name='侧栏演示数据',
    )
    store = HistoryStore(root / 'history.db')
    store.initialize()

    def add(title, *, group_id=None, pinned=False):
        turn = store.append(
            None, None, title, '这是一条合成演示记录。', [], [],
            source_id=source['id'], source_name=source['name'], group_id=group_id,
        )
        if pinned:
            store.update_session_meta(turn['session_id'], pinned=True)

    for title in ('本周经营总览', '异常指标核对'):
        add(title, pinned=True)
    folders = {
        '电商': ('周销售趋势', '商品类别排行'),
        '库存': ('补货优先级', '慢动库存'),
        '客户': ('复购概览', '活跃客户变化'),
    }
    for name, titles in folders.items():
        group = store.create_group(name)
        for title in titles:
            add(title, group_id=group['id'])
    for title in ('每日订单明细', '各类别收入', '付款方式分布', '跨月趋势比较', '检查字段缺失情况'):
        add(title)

    ModelCatalogStore(root / 'model_settings.json').upsert(
        pid=None, name='本地演示', protocol='openai',
        base_url='http://127.0.0.1:8012/v1', models=['demo-sidebar'],
        api_key=None, keep_api_key=False,
    )
    return create_app(store.path, agent_runner=demo_runner)


if __name__ == '__main__':
    os.environ['PYTHON_DOTENV_DISABLED'] = '1'
    with TemporaryDirectory(prefix='datalens-sidebar-demo-') as directory:
        uvicorn.run(create_demo(Path(directory)), host='127.0.0.1', port=8012)
