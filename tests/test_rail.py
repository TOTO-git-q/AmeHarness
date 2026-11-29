"""The file rail (§8.19): deliverables only, grouped by the work that made them.

The person (2026-11-29): "数据的分发和右边的那些文件是解耦的…文件的排布也很懵逼全部文件都在这而且找个文件翻半天" —
4,827 files hung on the rail, almost all of them test temp, caches and code copies a worker made in its out/ folder."""
import board as B
from conftest import directive


def test_scratch_stays_off_the_rail_and_files_hang_under_their_turn(sess, proj):
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-claude'})
    keep = B.norm_path(proj / 'src' / 'model.py')
    temp = B.norm_path(proj / '.pytest_cache' / 'v' / 'lastfailed')
    tmpd = B.norm_path(proj / 'tmpab12cd34' / 'x.json')
    t = B.start_turn(sid, 'w', text='## Make **the** [model](http://x)\n' + directive(
        reply='ok', write={'path': keep, 'content': 'm'},
        artifact={'name': 'report.md', 'content': 'r'}))
    for p in (temp, tmpd):  # scratch written by the same turn's tests
        (proj / p.split(B.norm_path(proj) + '/', 1)[1]).parent.mkdir(parents=True, exist_ok=True)
        open(p, 'w').write('x')
    out = B.sdir(sid) / 'turns' / t['id'] / 'out'
    (out / 'pytest-work' / 'case').mkdir(parents=True)
    (out / 'pytest-work' / 'case' / 'deep.txt').write_text('scratch', encoding='utf-8')
    B.manual_step(sid, 'after')
    topo = B.topology(sid)
    paths = {a['path'] for a in topo['artifacts']}
    report = B.norm_path(out / 'report.md')
    assert keep in paths and report in paths
    assert not any('.pytest_cache' in p or 'tmpab12cd34' in p or 'pytest-work' in p for p in paths)
    task = next(k for k in topo['tasks'] if k['turn'] == t['id'])
    assert task['seat'] == 'w' and keep in task['files'] and report in task['files']
    assert task['title'] == 'Make the model'  # the first line of what asked for it, as plain words
    listed = {x['path'] for x in B.targets(sid)['targets'] if x.get('kind') == 'file'}
    assert keep in listed and report in listed and not any('pytest-work' in p for p in listed)


def test_a_project_living_under_a_scratch_looking_folder_is_still_shown(sess, proj):
    # pytest itself keeps this project under .../pytest-of-<user>/...: patterns only apply inside watched folders
    assert 'pytest-of-' in B.norm_path(proj)
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-claude'})
    f = B.norm_path(proj / 'a.txt')
    B.start_turn(sid, 'w', text=directive(reply='ok', write={'path': f, 'content': 'v2'}))
    assert f in {a['path'] for a in B.topology(sid)['artifacts']}


def test_what_the_rail_hides_is_data(sess, proj, hub):
    import json
    (hub / 'defaults.json').write_text(json.dumps({'rail': {'ignore': ['*.txt'], 'out_depth': 0}}), encoding='utf-8')
    sid = sess['id']
    B.add_seat(sid, {'id': 'w', 'harness': 'fake-claude'})
    f = B.norm_path(proj / 'a.txt')
    B.start_turn(sid, 'w', text=directive(reply='ok', write={'path': f, 'content': 'v2'}))
    assert f not in {a['path'] for a in B.topology(sid)['artifacts']}
