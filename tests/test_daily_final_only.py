from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

from daily_summary import (DailyComment, classify_task_comments, generate_daily_asana_summary,
                           render_daily_summary)
from review_notes import format_manual_review_note
from automation_adaptation import add_automation_comment_once


def test_report_excludes_reviews_from_count_and_rows_and_deduplicates_success():
    text=render_daily_summary(date(2026,10,22),['com.ok','com.ok',''],[
        {'package_name':'com.pending','state':'review','reason':'待人工验证'},
        {'package_name':'com.bad','state':'not_adapted','reason':'疑似白包，暂不适配'}],['com.ok','com.ok'])
    assert '完成1个聚合适配' in text and '完成1个动作适配' in text
    assert '1个聚合适配问题' in text
    assert 'com.pending' not in text and '待人工验证' not in text


def test_boilerplate_conflict_does_not_invent_platform_conflict():
    c=DailyComment('【APK Tool 自动化适配：AGGREGATION_RESULT_INCOMPLETE】\n检测到TopOn集成，参数待确认\nAdMob补查未完成（不可读、归属冲突或超时）')
    r=classify_task_comments('com.demo',[c])
    assert r['aggregation_state']=='review'
    assert '冲突' not in r['aggregation_reason']


def test_human_aggregation_replay_pass_is_success():
    r=classify_task_comments('com.demo',[
        DailyComment('【APK Tool 自动化适配：AGGREGATION_RESULT_INCOMPLETE】\n未知广告类型'),
        DailyComment('聚合回放通过')])
    assert r['aggregation_state']=='success'


def test_notes_describe_missing_type_and_manual_check_not_terminal():
    body='未识别聚合参数\n检测判断：未检测到主要聚合平台\n广告 ID线索：未识别'
    text=format_manual_review_note('AGGREGATION_RESULT_INCOMPLETE',body)
    assert text.startswith('聚合类型和广告ID未识别，待人工验证')
    assert '人工检查：' in text and body in text
    assert '暂不适配' not in text
    assert format_manual_review_note('UNSUPPORTED_ATTRIBUTION','Tenjin归因，暂不适配')=='Tenjin归因，暂不适配'
    assert format_manual_review_note('MANUAL_CHECK_REQUIRED',text)==text


def test_future_asana_comments_use_phenomenon_and_manual_check():
    client=Mock();client.stories.get_stories_for_task.return_value=[]
    assert add_automation_comment_once(client,'task','REPLAY_UNVERIFIED','未确认本轮展示')
    text=client.stories.create_comment.call_args.args[1]
    assert '广告回放未确认真实展示，待人工验证' in text and '人工检查：' in text


def test_package_task_merge_uses_latest_comment_and_lists_reviews_separately():
    rows=[{'gid':'1','name':'聚合/动作适配com.ok'},
          {'gid':'2','name':'聚合/动作适配com.ok'},
          {'gid':'3','name':'聚合/动作适配com.pending'},
          {'gid':'4','name':'没有包名的说明任务'}]
    stories={'1':[{'text':'聚合适配通过','created_at':'2026-10-22T01:00:00Z'}],
             '2':[{'text':'聚合回放通过','created_at':'2026-10-22T02:00:00Z'}],
             '3':[{'text':'【APK Tool 自动化适配：MANUAL_CHECK_REQUIRED】\n聚合类型为空，待人工验证','created_at':'2026-10-22T03:00:00Z'}],
             '4':[{'text':'聚合适配通过','created_at':'2026-10-22T03:00:00Z'}]}
    c=SimpleNamespace(sections=SimpleNamespace(get_sections_for_project=lambda gid:[{'gid':'section','name':'10.22执行'}]),
        tasks=SimpleNamespace(get_tasks_for_section=lambda *a,**kw:rows),
        stories=SimpleNamespace(get_stories_for_task=lambda gid,**kw:stories[gid]))
    r=generate_daily_asana_summary(c,'project',date(2026,10,22))
    assert r['aggregation_success_count']==1 and r['issue_count']==0 and r['review_count']==1
    assert r['skipped_task_gids']==['4']
    assert '0个聚合适配问题' in r['text']
    assert '1个待人工检查\ncom.pending：检测现象已备注，待人工检查' in r['text']
    assert r['text'].count('com.ok')==1



def test_plain_manual_review_note_replaces_old_issue_without_daily_rejection():
    r=classify_task_comments('com.demo',[
        DailyComment('包体闪退，暂不适配'),
        DailyComment('聚合类型为空，待人工验证')])
    assert r['aggregation_state']=='review'
    r=classify_task_comments('com.demo',[
        DailyComment('聚合类型为空，待人工验证'),DailyComment('聚合回放通过')])
    assert r['aggregation_state']=='success'



def test_empty_type_review_has_concrete_note_and_is_excluded_from_daily():
    text=format_manual_review_note('AGGREGATION_TYPE_EMPTY','本轮未检测到主要聚合平台')
    assert text.startswith('聚合类型未识别，待人工验证')
    r=classify_task_comments('com.demo',[DailyComment('【APK Tool 自动化适配：AGGREGATION_TYPE_EMPTY】\n'+text)])
    assert r['aggregation_state']=='review'
    assert format_manual_review_note('AGGREGATION_TYPE_EMPTY_NOT_ADAPTED','聚合类型识别为空（下载量已经超过1000w），暂不适配').endswith('暂不适配')



def test_legacy_explicit_terminal_note_is_not_relabelled_as_review():
    body='聚合类型识别为空（下载量已经超过1000w），暂不适配'
    assert format_manual_review_note('AGGREGATION_TYPE_EMPTY',body)==body
    r=classify_task_comments('com.demo',[DailyComment('【APK Tool 自动化适配：AGGREGATION_TYPE_EMPTY】\n'+body)])
    assert r['aggregation_state']=='not_adapted'
