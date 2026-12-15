"""New lean bot_live_delivery admission rows carry their own ``admitted_at`` UTC ISO instant (t-9f37c9975c).

Before this change, a lean admission file in ``runtime/bot_live_delivery/<id>.json`` carried no
timestamp of its own, leaving the inode ``mtime`` as the sole witness of when delivery landed.
``_admit`` now stamps ``admitted_at`` at admission; readers never synthesize it for older rows.
"""
from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from tui_gateway.contracts.canonical_projections import CanonicalBotDeliverResult

pytest_plugins = ['tests.gateway.test_session_bot_retry']

KEY = 'a' * 32
OLD_KEY = 'b' * 32


@pytest.mark.asyncio
async def test_new_admission_writes_admitted_at_matching_mtime(bot):
    from gateway.session_bot import deliver

    bot.authority._schedule = lambda ref: None
    result = await deliver(bot.connection, dict(id=KEY, profile='default', message='ping'))

    path = bot.home / 'runtime' / 'bot_live_delivery' / f'{KEY}.json'
    on_disk = json.loads(path.read_text(encoding='utf-8'))

    assert 'admitted_at' in on_disk
    assert isinstance(on_disk['admitted_at'], str)
    assert result.get('admitted_at') == on_disk['admitted_at']

    validated = CanonicalBotDeliverResult.model_validate(result)
    assert validated.admitted_at == on_disk['admitted_at']

    parsed = datetime.fromisoformat(on_disk['admitted_at'])
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)

    mtime_utc = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    assert abs((parsed - mtime_utc).total_seconds()) <= 2.0


@pytest.mark.asyncio
async def test_replay_preserves_original_admitted_at(bot):
    from gateway.session_bot import deliver

    bot.authority._schedule = lambda ref: None
    first = await deliver(bot.connection, dict(id=KEY, profile='default', message='ping'))
    time.sleep(0.05)
    replay = await deliver(bot.connection, dict(id=KEY, profile='default', message='ping'))

    path = bot.home / 'runtime' / 'bot_live_delivery' / f'{KEY}.json'
    on_disk = json.loads(path.read_text(encoding='utf-8'))

    assert first['admitted_at'] == replay['admitted_at'] == on_disk['admitted_at']


def test_reader_does_not_fabricate_admitted_at_for_pre_existing_row(tmp_path):
    from tools.bot_live_delivery import read_delivery_result, read_public_delivery_result

    root = tmp_path / 'runtime' / 'bot_live_delivery'
    root.mkdir(parents=True)
    legacy_lean = {
        'admission_id': 'adm-old',
        'delivery_id': OLD_KEY,
        'message': 'before fix',
        'principal_id': 'uid:1000',
        'profile_home': str(tmp_path.resolve()),
        'session_id': 'sess-1',
        'status': 'queued',
    }
    (root / f'{OLD_KEY}.json').write_text(json.dumps(legacy_lean), encoding='utf-8')

    raw = read_delivery_result(tmp_path, OLD_KEY)
    pub = read_public_delivery_result(tmp_path, OLD_KEY)
    assert raw is not None and 'admitted_at' not in raw
    assert pub is not None and 'admitted_at' not in pub
