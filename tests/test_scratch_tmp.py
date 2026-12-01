import os
import sys

import pytest

import board as B
from conftest import directive


@pytest.mark.parametrize('access,override', [('write', None), ('read', None), ('write', 'TMP'),
                                              pytest.param('write', 'tmp', marks=pytest.mark.skipif(
                                                  os.name != 'nt', reason='Windows case-insensitive environment'))])
def test_temp_override_and_writable_turn_directory(hub, proj, sess, access, override):
    sid = sess['id']
    code = ("import os; print('|'.join(os.environ.get(k,'') for k in ('TMP','TEMP','TMPDIR')))")
    ads = B.read_json(hub / 'adapters.json')
    ads['env-test'] = {'exe': [[sys.executable, '-c', code]], 'new': [], 'parser': 'text',
                       'access': {'read': {'lock':'shared'}, 'write': {}}}
    B.write_json_atomic(hub / 'adapters.json', ads)
    B.add_seat(sid, {'id':'w', 'harness':'env-test', 'access':access,
                     'env':{override: str(proj)} if override else {}})
    t = B.start_turn(sid, 'w', text='check')
    td = B.tdir_of(sid, t['id'])
    reply = next(r for r in B.get_log(sid) if r['seq'] == t['reply_seq'])
    paths = reply['text'].strip().split('|')
    if access == 'read':
        assert paths == [os.environ.get(k, '') for k in ('TMP','TEMP','TMPDIR')]
        assert not (td / 'scratch').exists()
    else:
        scratch = td / 'scratch' / 'tmp'
        assert scratch.is_dir()
        assert paths == [str(proj) if override else str(scratch), str(scratch), str(scratch)]


def test_read_seat_only_claims_its_output(sess, proj):
    sid = sess['id']
    B.add_seat(sid, {'id':'r', 'harness':'fake-codex', 'access':'read'})
    t = B.start_turn(sid, 'r', text=directive(write={'path': str(proj/'a.txt'), 'content':'changed'}))
    assert t['probe_scope'] == [B.norm_path(B.tdir_of(sid,t['id'])/'out')]
