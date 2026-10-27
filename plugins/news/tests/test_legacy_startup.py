import json
import sqlite3

import pytest

from backend.world.models import CardCreate
from oaw_pack_news_agents import PREFIX, store
from test_workflow import action


@pytest.mark.asyncio
@pytest.mark.parametrize('suffix', ['library', 'source', 'mail'])
async def test_legacy_cards_do_not_block_real_startup_or_change_data(environment, suffix):
    services, business = environment
    old = await services.create_card(CardCreate(type=f'{PREFIX}.{suffix}'))
    path = business.entry(old.id)['path']
    store.remove_files(path)
    path.mkdir(exist_ok=True)
    marker = path / 'legacy.sqlite3'
    marker.write_bytes(b'old user data')
    config = {'description': '', 'provider_key': 'aiera', 'limit': 10, 'status': 'available'}
    raw = json.dumps(config)
    with services.database.locked() as db:
        db.execute('UPDATE cards SET config_json=? WHERE id=?', (raw, old.id))
        db.commit()
    await services.startup()
    try:
        assert old.id not in business.nodes
        state = await action(services, old, 'storage_status')
        assert state['ready'] is False and '新建' in state['message']
        assert marker.read_bytes() == b'old user data'
        assert not (path / store.FILE).exists()
        with services.database.locked() as db:
            assert db.execute('SELECT config_json FROM cards WHERE id=?', (old.id,)).fetchone()[0] == raw
        assert services.plugins.catalog().node_types
        fresh = await services.create_card(CardCreate(type=f'{PREFIX}.library'))
        assert (await action(services, fresh, 'storage_status'))['ready'] is True
        assert (await action(services, fresh, 'view'))['total'] == 0
        # Explicit desktop deletion still works for an incompatible old card.
        await services.delete_card(old.id)
        assert all(n.id != old.id for n in services.world.list_cards())
        assert marker.read_bytes() == b'old user data'
    finally:
        await services.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['config', 'corrupt', 'version', 'record'])
async def test_unreadable_card_is_isolated_and_recovery_rolls_back(environment, failure):
    services, business = environment
    old = await services.create_card(CardCreate(type=f'{PREFIX}.source'))
    path = business.entry(old.id)['path']
    if failure == 'config':
        with services.database.locked() as db:
            db.execute('UPDATE cards SET config_json=? WHERE id=?', ('{"provider_key":"aiera"}', old.id))
            db.commit()
    elif failure == 'corrupt':
        store.remove_files(path)
        path.mkdir(exist_ok=True)
        (path / store.FILE).write_bytes(b'not a database')
    else:
        with store.connect(path) as db:
            if failure == 'version':
                db.execute('PRAGMA user_version=99')
            else:
                store.put(db, 'task', {'id': 'active', 'status': 'active'})
                store.put(db, 'delivery', {'id': 'malformed', 'status': 'sending'})
    await services.startup()
    try:
        assert old.id not in business.nodes
        assert not (await action(services, old, 'storage_status'))['ready']
        if failure == 'record':
            with store.connect(path) as db:
                assert store.get(db, 'task', 'active')['status'] == 'active'
        with pytest.raises(ValueError, match='此卡片'):
            # It cannot silently fall back to valid defaults via a resource call.
            business.entry(old.id)
    finally:
        await services.shutdown()


def test_reading_missing_storage_never_creates_database(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        with store.connect(tmp_path):
            pass
    assert not (tmp_path / store.FILE).exists()
