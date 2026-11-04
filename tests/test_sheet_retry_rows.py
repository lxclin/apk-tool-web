"""Repeated adaptation must update today's owner row, not historical work."""
from copy import deepcopy
from datetime import date
import pytest
from auto_asana.main import plan_automation_outcome_sheet_updates

HEADERS=['包名','任务链接','聚合适配','适配进度','\n完成时间','动作适配','适配进度','完成时间','聚合']
TODAY=date(2026,10,30)
def row(owner='rain', when='26.10.30', action_date=''):
    return ['com.demo.retry','link',owner,'待处理',when,'snow','已完成',action_date,'']
def plan(rows,outcome='success'):
    return plan_automation_outcome_sheet_updates([HEADERS,*rows],sheet_name='26年9-10月',
        package_name='com.demo.retry',outcome=outcome,today=TODAY)

@pytest.mark.parametrize('outcome',['success','not_adapted'])
@pytest.mark.parametrize('old_owner',['snow','rain','Rain'])
def test_current_owner_date_row_wins_in_either_business_outcome(old_owner,outcome):
    rows=[row(old_owner,'26.10.29'),row('rain')];before=deepcopy(rows)
    updates=plan(rows,outcome)
    assert updates and {u.row_number for u in updates}=={3}
    assert not any(u.column_index in (5,6,7) for u in updates)
    assert rows==before

@pytest.mark.parametrize('old_date',['26.10.29','26.10.31'])
def test_never_relabels_a_different_dated_run(old_date):
    assert plan([row(when=old_date)])==[]

def test_duplicate_current_date_is_ambiguous():
    assert plan([row(),row()])==[]

def test_unique_undated_legacy_row_remains_supported():
    updates=plan([row(when='')]);assert updates and {u.row_number for u in updates}=={2}

def test_duplicate_undated_legacy_rows_not_guessed():
    assert plan([row(when=''),row(when='')])==[]

def test_action_completion_date_does_not_select_aggregation_run():
    updates=plan([row(when='26.10.29',action_date='26.10.30'),row()])
    assert updates and {u.row_number for u in updates}=={3}
