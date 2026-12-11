import json
from pathlib import Path

import pytest

from video_filter import app as video_filter


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(video_filter, 'BASE_DIR', tmp_path)
    video_filter.current_task.update(task_name=None, trajectories={},
                                     progress={'processed': [], 'accepted': []},
                                     accept_needed=0, requirements='')
    (tmp_path / 'Task_Requirement').mkdir()
    (tmp_path / 'Task_Requirement/demo.yaml').write_text('requirements: [test]\ntarget_count: 2\n')
    root = tmp_path / 'videos/demo'
    for name in ('traj_10_videos', 'traj_2_videos', 'traj_1_videos'):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / 'head_camera.MP4').write_bytes(b'0123456789')
    (root / 'traj_2_videos/front_camera.webm').write_bytes(b'preferred alias')
    (root / 'traj_2_videos/front_camera.mp4').write_bytes(b'preferred format')
    (root / 'traj_2_videos/left_camera.ogv').write_bytes(b'left')
    (root / 'traj_2_videos/right_camera.ogg').write_bytes(b'right')
    (root / 'traj_0_videos').mkdir()
    (root / 'traj_0_videos/unrelated.mp4').write_bytes(b'ignored')
    (root / 'other').mkdir()
    video_filter.app.config.update(TESTING=True)
    with video_filter.app.test_client() as test_client:
        yield test_client


def load(client):
    return client.post('/api/load-task', json={'task_name': 'demo'})


@pytest.fixture(params=['absolute', 'relative'])
def linked_task(client, request):
    base = video_filter.BASE_DIR
    target = base / 'external_data/demo'
    target.parent.mkdir()
    link = base / 'videos/demo'
    link.rename(target)
    destination = target if request.param == 'absolute' else Path('../external_data/demo')
    link.symlink_to(destination, target_is_directory=True)
    return target


def test_linked_task_load_stream_and_resume(client, linked_task):
    response = load(client)
    assert response.status_code == 200, response.json
    assert response.json['total_trajectories'] == 3
    video = client.get('/api/current-trajectory').json['videos']['head']
    response = client.get('/api/video/' + video, headers={'Range': 'bytes=2-5'})
    assert response.status_code == 206
    assert response.data == b'2345'
    response.close()
    response = client.post('/api/mark-accept', json={'trajectory': 'traj_1_videos'})
    assert response.status_code == 200
    saved = json.loads((linked_task / 'progress.json').read_text())
    assert saved == {'processed': ['traj_1_videos'], 'accepted': ['traj_1_videos']}
    assert not (linked_task / 'progress.json.tmp').exists()
    assert load(client).json['accepted_count'] == 1
    assert client.get('/api/current-trajectory').json['trajectory'] == 'traj_2_videos'


def test_linked_task_rejects_nested_links_outside_task(client, linked_task):
    outside = video_filter.BASE_DIR / 'other_task'
    outside.mkdir()
    video = outside / 'front_camera.mp4'
    video.write_bytes(b'outside task')
    (linked_task / 'traj_3_videos').symlink_to(outside, target_is_directory=True)
    hidden = linked_task / 'traj_0_videos/front_camera.mp4'
    hidden.symlink_to(video)
    response = load(client)
    assert response.status_code == 200, response.json
    assert response.json['total_trajectories'] == 3
    assert client.get('/api/video/traj_3_videos/front_camera.mp4').status_code == 403
    assert client.get('/api/video/traj_0_videos/front_camera.mp4').status_code == 403
    # Recheck the boundary when serving a video that changed after discovery.
    known_video = linked_task / 'traj_1_videos/head_camera.MP4'
    known_video.unlink()
    known_video.symlink_to(video)
    assert client.get('/api/video/traj_1_videos/head_camera.MP4').status_code == 403


@pytest.mark.parametrize('filename', ['progress.json', 'progress.json.tmp'])
def test_linked_task_rejects_progress_links_outside_task(client, linked_task, filename):
    response = load(client)
    assert response.status_code == 200, response.json
    outside = video_filter.BASE_DIR / 'outside.json'
    outside.write_text('{"processed": [], "accepted": []}')
    original = outside.read_bytes()
    (linked_task / filename).symlink_to(outside)
    response = client.post('/api/mark-accept', json={'trajectory': 'traj_1_videos'})
    assert response.status_code == 500
    assert video_filter.current_task['progress']['processed'] == []
    assert outside.read_bytes() == original
    if filename == 'progress.json':
        assert load(client).status_code == 400


def test_page_and_static_assets(client):
    response = client.get('/')
    assert response.status_code == 200
    assert b'/static/css/style.css' in response.data
    assert b'/static/js/app.js' in response.data
    for path, mimetype in (('/static/css/style.css', 'text/css'),
                           ('/static/js/app.js', 'text/javascript')):
        response = client.get(path)
        assert response.status_code == 200
        assert response.mimetype == mimetype
        assert response.data
        response.close()


def test_discovery_aliases_and_format_priority(client):
    response = load(client)
    assert response.status_code == 200
    assert response.json['total_trajectories'] == 3
    assert response.json['requirements'] == '1. test'
    assert list(video_filter.current_task['trajectories']) == ['traj_1_videos', 'traj_2_videos', 'traj_10_videos']
    assert client.get('/api/current-trajectory').json['videos'] == {
        'head': 'traj_1_videos/head_camera.MP4', 'left': None, 'right': None,
    }
    assert video_filter.current_task['trajectories']['traj_2_videos'] == {
        'head': 'traj_2_videos/front_camera.mp4',
        'left': 'traj_2_videos/left_camera.ogv',
        'right': 'traj_2_videos/right_camera.ogg',
    }


def test_mark_resume_duplicates_and_completion(client):
    load(client)
    result = client.post('/api/mark-accept', json={'trajectory': 'traj_1_videos'})
    assert result.json == {'processed_count': 1, 'accepted_count': 1, 'target_count': 2}
    assert client.post('/api/mark-accept', json={'trajectory': 'traj_1_videos'}).json == result.json
    changed = client.post('/api/mark-reject', json={'trajectory': 'traj_1_videos'})
    assert changed.status_code == 200
    assert changed.json['processed_count'] == 1
    assert changed.json['accepted_count'] == 0
    assert client.post('/api/mark-accept', json={'trajectory': 'traj_1_videos'}).json == result.json
    assert client.get('/api/current-trajectory').json['trajectory'] == 'traj_2_videos'
    client.post('/api/mark-reject', json={'trajectory': 'traj_2_videos'})
    resumed = load(client).json
    assert (resumed['processed_count'], resumed['accepted_count']) == (2, 1)
    assert client.get('/api/current-trajectory').json['trajectory'] == 'traj_10_videos'
    client.post('/api/mark-accept', json={'trajectory': 'traj_10_videos'})
    assert client.get('/api/current-trajectory').json['trajectory'] is None
    saved = json.loads((video_filter.BASE_DIR / 'videos/demo/progress.json').read_text())
    assert saved['processed'] == ['traj_1_videos', 'traj_2_videos', 'traj_10_videos']
    assert saved['accepted'] == ['traj_1_videos', 'traj_10_videos']
    assert (video_filter.BASE_DIR / 'videos/demo/traj_2_videos/head_camera.MP4').exists()


def test_browse_trajectories_without_changing_progress(client):
    load(client)
    first = client.get('/api/current-trajectory').json
    assert first['previous_trajectory'] is None
    assert first['next_trajectory'] == 'traj_2_videos'
    assert first['processed'] is False
    middle = client.get('/api/current-trajectory?trajectory=traj_2_videos').json
    assert middle['trajectory'] == 'traj_2_videos'
    assert middle['previous_trajectory'] == 'traj_1_videos'
    assert middle['next_trajectory'] == 'traj_10_videos'
    last = client.get('/api/current-trajectory?trajectory=traj_10_videos').json
    assert last['next_trajectory'] is None
    assert video_filter.current_task['progress'] == {'processed': [], 'accepted': []}
    assert not (video_filter.BASE_DIR / 'videos/demo/progress.json').exists()
    assert client.get('/api/current-trajectory').json['trajectory'] == 'traj_1_videos'
    assert client.get('/api/current-trajectory?trajectory=missing').status_code == 404


def test_trajectory_overview_preserves_order_and_sparse_marks(client):
    initial = load(client).json
    names = ['traj_1_videos', 'traj_2_videos', 'traj_10_videos']
    assert initial['trajectories'] == names
    assert initial['processed_trajectories'] == []
    client.post('/api/mark-accept', json={'trajectory': names[2]})
    client.post('/api/mark-reject', json={'trajectory': names[0]})
    resumed = load(client).json
    assert resumed['trajectories'] == names
    assert set(resumed['processed_trajectories']) == {names[0], names[2]}
    assert resumed['processed_count'] == 2
    assert client.get('/api/current-trajectory').json['trajectory'] == names[1]
    client.post('/api/mark-reject', json={'trajectory': names[2]})
    assert set(load(client).json['processed_trajectories']) == {names[0], names[2]}
    client.post('/api/mark-accept', json={'trajectory': names[1]})
    assert set(load(client).json['processed_trajectories']) == set(names)


def test_browse_processed_trajectories_and_completed_task(client):
    load(client)
    client.post('/api/mark-accept', json={'trajectory': 'traj_1_videos'})
    first = client.get('/api/current-trajectory?trajectory=traj_1_videos').json
    assert first['processed'] is True
    assert first['accepted'] is True
    client.post('/api/mark-reject', json={'trajectory': 'traj_2_videos'})
    rejected = client.get('/api/current-trajectory?trajectory=traj_2_videos').json
    assert rejected['processed'] is True
    assert rejected['accepted'] is False
    client.post('/api/mark-accept', json={'trajectory': 'traj_10_videos'})
    completed = client.get('/api/current-trajectory').json
    assert completed['trajectory'] is None
    assert completed['previous_trajectory'] == 'traj_10_videos'
    assert completed['next_trajectory'] is None
    assert client.get('/api/current-trajectory?trajectory=traj_10_videos').json['processed'] is True


@pytest.mark.parametrize('initial_accept', [True, False])
def test_remark_persists_result_without_double_counting(client, initial_accept):
    load(client)
    name = 'traj_1_videos'
    initial = '/api/mark-accept' if initial_accept else '/api/mark-reject'
    opposite = '/api/mark-reject' if initial_accept else '/api/mark-accept'
    first = client.post(initial, json={'trajectory': name})
    assert client.post(initial, json={'trajectory': name}).json == first.json
    changed = client.post(opposite, json={'trajectory': name})
    assert changed.status_code == 200
    assert changed.json['processed_count'] == 1
    assert changed.json['accepted_count'] == int(not initial_accept)
    assert client.post(opposite, json={'trajectory': name}).json == changed.json
    saved = json.loads((video_filter.BASE_DIR / 'videos/demo/progress.json').read_text())
    assert saved == {'processed': [name], 'accepted': [] if initial_accept else [name]}
    assert load(client).json['accepted_count'] == int(not initial_accept)
    reviewed = client.get(f'/api/current-trajectory?trajectory={name}').json
    assert reviewed['processed'] is True
    assert reviewed['accepted'] is not initial_accept


def test_failed_remark_keeps_previous_result(client, monkeypatch):
    load(client)
    name = 'traj_1_videos'
    client.post('/api/mark-accept', json={'trajectory': name})
    path = video_filter.BASE_DIR / 'videos/demo/progress.json'
    saved = path.read_bytes()

    def fail_save(*args):
        raise OSError('disk full')

    monkeypatch.setattr(video_filter, 'save_progress', fail_save)
    assert client.post('/api/mark-reject', json={'trajectory': name}).status_code == 500
    reviewed = client.get(f'/api/current-trajectory?trajectory={name}').json
    assert reviewed['accepted'] is True
    assert path.read_bytes() == saved


def test_stale_and_malformed_progress(client):
    path = video_filter.BASE_DIR / 'videos/demo/progress.json'
    path.write_text(json.dumps({'processed': ['traj_1_videos', 'traj_1_videos', 'gone', None],
                                'accepted': ['traj_1_videos', 'gone']}))
    assert load(client).json['processed_count'] == 1
    assert load(client).json['accepted_count'] == 1
    path.write_text('not json')
    assert load(client).json['processed_count'] == 0
    path.write_text(json.dumps({'processed': {}, 'accepted': [None, 'traj_2_videos']}))
    assert load(client).json['processed_count'] == 1


@pytest.mark.parametrize('target', ['0', '-1', '4', 'true', '1.5', 'abc', 'null'])
def test_invalid_target(client, target):
    (video_filter.BASE_DIR / 'Task_Requirement/demo.yaml').write_text(f'target_count: {target}\n')
    assert load(client).status_code == 400
    assert video_filter.current_task['task_name'] is None


def test_validation_and_unloaded_endpoints(client):
    assert client.get('/api/current-trajectory').status_code == 400
    assert client.get('/api/video/traj_1_videos/head_camera.MP4').status_code == 400
    assert client.post('/api/mark-accept', json={}).status_code == 400
    for data in ({}, [], {'task_name': 1}, {'task_name': '../demo'}, {'task_name': 'a\\b'}, {'task_name': '\x00'}):
        assert client.post('/api/load-task', json=data).status_code == 400
    assert client.post('/api/load-task', json={'task_name': 'missing'}).status_code == 404
    (video_filter.BASE_DIR / 'Task_Requirement/empty.yaml').write_text('target_count: 1')
    assert client.post('/api/load-task', json={'task_name': 'empty'}).status_code == 404
    load(client)
    for data in ({}, {'image': 'old.jpg'}, {'trajectory': '../outside'}, {'trajectory': []}):
        assert client.post('/api/mark-accept', json=data).status_code == 400
    assert client.get('/api/current-image').status_code == 404


def test_video_range_and_path_restrictions(client):
    load(client)
    assert client.get('/api/video/traj_1_videos/head_camera.MP4?task_name=other').status_code == 409
    response = client.get('/api/video/traj_1_videos/head_camera.MP4', headers={'Range': 'bytes=2-5'})
    assert response.status_code == 206
    assert response.data == b'2345'
    assert response.headers['Content-Range'] == 'bytes 2-5/10'
    assert response.mimetype == 'video/mp4'
    response.close()
    assert client.get('/api/video/traj_1_videos/head_camera.MP4', headers={'Range': 'bytes=99-100'}).status_code == 416
    for path in ('../demo/progress.json', 'traj_0_videos/unrelated.mp4', 'traj_2_videos/head_camera.MP4'):
        assert client.get('/api/video/' + path).status_code == 403
    directory = video_filter.BASE_DIR / 'videos/demo/traj_1_videos'
    video = directory / 'head_camera.MP4'
    video.unlink()
    video.symlink_to(video_filter.BASE_DIR / 'Task_Requirement/demo.yaml')
    assert client.get('/api/video/traj_1_videos/head_camera.MP4').status_code == 403


def test_symlink_discovery_and_failed_save(client, monkeypatch):
    root = video_filter.BASE_DIR / 'videos/demo'
    (root / 'traj_3_videos').symlink_to(video_filter.BASE_DIR / 'Task_Requirement', target_is_directory=True)
    assert load(client).json['total_trajectories'] == 3
    def fail_save(*args):
        raise OSError('disk full')
    monkeypatch.setattr(video_filter, 'save_progress', fail_save)
    assert client.post('/api/mark-accept', json={'trajectory': 'traj_1_videos'}).status_code == 500
    assert client.get('/api/current-trajectory').json['trajectory'] == 'traj_1_videos'
    assert video_filter.current_task['progress']['processed'] == []


def test_real_stack_blocks_read_only(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    if not (root / 'videos/stack_blocks').exists():
        pytest.skip('Local sample videos are not installed')
    monkeypatch.setattr(video_filter, 'BASE_DIR', root)
    monkeypatch.setattr(video_filter, 'load_yaml_config', lambda _: {'target_count': 1, 'requirements': ['test']})
    # Never read or write sample progress; this check only discovers and streams.
    monkeypatch.setattr(video_filter, 'load_progress', lambda *args: {'processed': [], 'accepted': []})
    with video_filter.app.test_client() as client:
        response = client.post('/api/load-task', json={'task_name': 'stack_blocks'})
        assert response.status_code == 200, response.json
        assert response.json['total_trajectories'] > 0
        videos = client.get('/api/current-trajectory').json['videos']
        assert all(videos.values())
        for video in videos.values():
            response = client.get('/api/video/' + video, headers={'Range': 'bytes=0-31'})
            assert response.status_code == 206
            assert len(response.data) == 32
            assert b'ftyp' in response.data
            response.close()
