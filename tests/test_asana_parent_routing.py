from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, MagicMock, patch

import pytest
from auto_asana import main as m


def parent_record(**changes):
    return dict(gid='555', name='【A2适配】CP适配 & 巡检（26.11-12）',
                completed=False, workspace={'gid': m.WORKSPACE_GID}, parent=None) | changes


@pytest.mark.parametrize(('title', 'start', 'end'), [
    ('【A2适配】CP适配 & 巡检（26.11-12）', date(2026, 11, 1), date(2026, 12, 31)),
    ('【A2适配】CP适配&巡检(2028.1-2)', date(2028, 1, 1), date(2028, 2, 29)),
])
def test_parse_a2_month_range_without_hardcoding_task_gid(title, start, end):
    parsed = m.parse_asana_adaptation_parent_task(dict(gid='555', name=title))
    assert (parsed.gid, parsed.start_date, parsed.end_date) == ('555', start, end)


@pytest.mark.parametrize('title', [
    '【A2适配】CP适配 & 巡检（26.0-12）', '【A2适配】CP适配 & 巡检（26.11-13）',
    '【A2适配】CP适配 & 巡检（26.12-11）', '普通任务（26.11-12）',
])
def test_invalid_title_is_not_a_valid_parent(title):
    assert m.parse_asana_adaptation_parent_task(dict(gid='555', name=title)) is None


def test_explicit_parent_wins_over_weekly_search():
    client = MagicMock()
    client.tasks.get_task.return_value = parent_record()
    chosen = m.find_matching_adaptation_parent_task(client, date(2026, 11, 6), preferred_parent_gid='555')
    assert chosen.gid == '555'
    client.tasks.search_tasks_for_workspace.assert_not_called()


def test_explicit_weekly_parent_can_be_nested_under_monthly_overview():
    client = MagicMock()
    client.tasks.get_task.return_value = parent_record(
        name='【2026.11.09-11.13】聚合/动作适配', parent={'gid':'333'})
    chosen = m.find_matching_adaptation_parent_task(client, date(2026,11,9), preferred_parent_gid='555')
    assert chosen.gid == '555'
    assert chosen.start_date == date(2026,11,9)
    client.tasks.search_tasks_for_workspace.assert_not_called()


@pytest.mark.parametrize('parent', [{'gid':'555'}, {'gid':''}, {}, '333'])
def test_invalid_container_reference_never_falls_back(parent):
    client = MagicMock()
    client.tasks.get_task.return_value = parent_record(parent=parent)
    with pytest.raises(RuntimeError, match='校验失败'):
        m.find_matching_adaptation_parent_task(client,date(2026,11,6),preferred_parent_gid='555')
    client.tasks.search_tasks_for_workspace.assert_not_called()


@pytest.mark.parametrize('change', [
    {'workspace': {'gid': 'different'}}, {'workspace': None}, {'completed': True},
    {'completed': None}, {'gid': '666'}, {'parent': {'gid': 'other'}}, {'name': '普通任务'},
])
def test_invalid_explicit_parent_never_falls_back_or_writes(change):
    client = MagicMock()
    client.tasks.get_task.return_value = parent_record(**change)
    with pytest.raises(RuntimeError, match='校验失败'):
        m.find_matching_adaptation_parent_task(client, date(2026, 11, 6), preferred_parent_gid='555')
    client.tasks.search_tasks_for_workspace.assert_not_called()
    client.tasks.create_task.assert_not_called()


@pytest.mark.parametrize('day', [date(2026, 10, 31), date(2027, 1, 1)])
def test_expired_or_future_explicit_parent_stops_sync(day):
    client = MagicMock()
    client.tasks.get_task.return_value = parent_record()
    with pytest.raises(RuntimeError, match='日期不匹配'):
        m.find_matching_adaptation_parent_task(client, day, preferred_parent_gid='555')
    client.tasks.search_tasks_for_workspace.assert_not_called()


def setup_sync():
    gs, client = MagicMock(), MagicMock()
    gs.spreadsheets().values().get().execute.return_value = {'values': [
        ['包名', '聚合适配', '完成时间', '任务链接'], ['com.example.new', 'rain', '26.11.6', '']]}
    client.tasks.get_task.return_value = parent_record()
    client.sections.get_sections_for_project.return_value = [{'gid': 'today', 'name': '11.6执行'}]
    client.tasks.get_tasks_for_section.return_value = []
    client.tasks.create_task.return_value = {'gid': 'new-task'}
    return gs, client


def run_sync(gs, client, **kwargs):
    return m.sync_packages(gs, client, 'sheet', 'project', today=date(2026, 11, 6),
                           preferred_parent_task_gid='555', **kwargs)


def test_new_task_uses_explicit_parent_and_today_section():
    gs, client = setup_sync()
    result = run_sync(gs, client)
    assert result['new_count'] == 1
    body = client.tasks.create_task.call_args.args[0]
    assert body['parent'] == '555'
    assert body['memberships'] == [{'project': 'project', 'section': 'today'}]


def test_yesterday_task_is_reparented_with_same_gid_without_creating_duplicate():
    gs, client = setup_sync()
    name = m.build_task_name('com.example.new')
    old = m.AsanaTaskInfo(name, 'old-task', 'https://app.asana.com/task/old-task')
    with patch.object(m, 'migrate_previous_day_tasks', return_value={name: old}):
        result = run_sync(gs, client)
    assert result['migrated_count'] == 1 and result['new_count'] == 0
    client.tasks.set_parent.assert_called_once_with('old-task', '555')
    client.tasks.create_task.assert_not_called()


def test_parent_read_failure_stops_before_asana_or_sheet_writes():
    gs, client = setup_sync()
    client.tasks.get_task.side_effect = TimeoutError('Asana timeout')
    with pytest.raises(RuntimeError, match='读取失败'):
        run_sync(gs, client)
    client.sections.create_section_for_project.assert_not_called()
    client.tasks.create_task.assert_not_called()
    gs.spreadsheets().values().batchUpdate.assert_not_called()


def test_prevalidated_weekly_parent_cannot_override_configured_parent():
    gs, client = setup_sync()
    wrong = m.AsanaDateParent('weekly', 'weekly', date(2026, 11, 2), date(2026, 11, 6))
    with pytest.raises(RuntimeError, match='不一致'):
        run_sync(gs, client, validated_parent_task=wrong)
    client.tasks.create_task.assert_not_called()


def test_sdk_facade_routes_exact_read_and_parent_write_arguments():
    api = Mock()
    tasks = m._TasksFacade(api)
    tasks.get_task('555', ['gid', 'name'])
    api.get_task.assert_called_once_with('555', {'opt_fields': 'gid,name'})
    tasks.set_parent('child', '555')
    api.set_parent_for_task.assert_called_once_with({'data': {'parent': '555'}}, 'child', {})


class ImmediateThread:
    def __init__(self, target, **_kwargs):
        self.target = target

    def start(self):
        self.target()


@pytest.mark.parametrize('prefill', [False, True])
@pytest.mark.parametrize('use_preferred', [False, True])
def test_both_gui_sync_entries_pass_configured_parent(prefill, use_preferred, monkeypatch):
    import gui
    app = object.__new__(gui.APKToolApp)
    app._sync_running = False
    values = dict(sheet_id='sheet', sheet_name='sheetname', project_gid='project',
                  asana_pat='fake', sa_file='/fake.json', proxy_url='', parent_task_gid='555',
                  cp_adapt_api_url='https://example.test', cp_adapt_x_token='fake',
                  cp_adapt_token='fake', cp_adapt_assign='rain')
    for name, value in values.items():
        setattr(app, name+'_var', SimpleNamespace(get=lambda value=value: value))
    app.use_configured_parent_var = SimpleNamespace(get=lambda: use_preferred)
    for name in ['_save_sync_settings', '_sync_log', '_finish_sync_operation']:
        setattr(app, name, Mock())
    for name in ['_sync_btn', '_prefill_sync_btn', '_sync_status']:
        setattr(app, name, MagicMock())
    app._safe_after = lambda _ms, fn, *args: fn(*args)
    monkeypatch.setattr(gui, 'private_feature_enabled', lambda _: True)
    monkeypatch.setattr(gui.os.path, 'isfile', lambda _: True)
    monkeypatch.setattr(gui.threading, 'Thread', ImmediateThread)
    monkeypatch.setattr(gui, 'build_sync_clients', Mock(return_value=('gs', 'client')))
    chosen = m.parse_asana_adaptation_parent_task(parent_record())
    choose = Mock(return_value=chosen)
    monkeypatch.setattr(gui, 'find_matching_adaptation_parent_task', choose)
    prepare = Mock(return_value=dict(fetched_count=0, reported_total=0, updated_count=0,
                                    appended_count=0, written_count=0))
    monkeypatch.setattr(gui, 'sync_cp_adapt_records_to_sheet', prepare)
    sync = Mock(return_value=dict(sheet_date='26.11.6', section_name='11.6执行', section_gid='today',
        parent_task_name=chosen.name, parent_task_gid='555', total_packages=0, existing_count=0,
        new_count=0, notes_updated_count=0, backfilled_count=0, created_gids=[]))
    monkeypatch.setattr(gui, 'sync_packages', sync)
    if prefill:
        app._on_start_prefill_and_sync()
        assert choose.call_args.kwargs.get('preferred_parent_gid', '') == ('555' if use_preferred else '')
        assert sync.call_args.kwargs['validated_parent_task'] is chosen
    else:
        app._on_start_sync()
    assert sync.call_args.kwargs['preferred_parent_task_gid'] == ('555' if use_preferred else '')
    assert not any('同步失败:' in str(call) for call in app._sync_log.call_args_list)
