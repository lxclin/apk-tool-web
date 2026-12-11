from unittest.mock import MagicMock, patch

import pytest
import requests

from automation_adaptation import (
    add_automation_comment_once,
    aggregation_gate_issue,
    apply_aggregation_type_fallback,
    attribution_gate_issue,
    auto_submit_backend_url,
    build_aggregation_assessment,
    build_backend_submission_payload,
    build_backend_clear_payload,
    build_chrome_submit_script,
    detect_aggregation_with_one_retry,
    detection_field_issue,
    format_google_play_install_count_cn,
    format_aggregation_fields,
    format_detection_review_evidence,
    has_explicit_attribution,
    has_aggregation_type,
    has_partial_aggregation_evidence,
    is_inferred_max_aggregation_result,
    derive_backend_list_url,
    derive_backend_submit_url,
    merge_aggregation_fields_into_notes,
    non_game_empty_backend_note,
    empty_aggregation_download_note,
    requires_af_key,
    clear_backend_adaptation_via_api,
    submit_backend_via_api,
    submit_precheck_blacklist_via_api,
    update_asana_aggregation_notes,
    validate_backend_fields,
    verify_backend_persisted_record,
    _get_with_system_ca_retry,
)


@pytest.mark.parametrize("sdk_name", ["TopOn", "AnyThink", "Fyber", "Digital Turbine"])
def test_new_platform_sdk_key_counts_as_partial_aggregation_evidence(sdk_name):
    fields = {"SDK列表": [{"名称": sdk_name, "key": "sdk-key"}]}
    assert has_partial_aggregation_evidence(fields)
    assert detection_field_issue(fields)[0] == "AGGREGATION_RESULT_INCOMPLETE"


FIELDS = {
    "最终判断": "MAX聚合（强关系证据确认）",
    "初始Activity": "com.demo.MainActivity",
    "应用类型": "Unity",
    "插屏聚合id": "inter-1",
    "激励视频聚合id": "reward-1",
    "归因平台": "AppsFlyer",
    "af_key": "af-key-123",
    "SDK列表": [{"名称": "AppLovin", "key": "sdk-key"}],
}


@pytest.mark.parametrize('extra', [{}, {'_tradplus_config_candidate': True},
                                  {'_tradplus_config_pending_validation': True},
                                  {'_supplement_cadence_deferred': True},
                                  {'_google_play_installs': 1000}])
def test_unfinished_detector_does_not_become_tradplus_or_empty_business_result(extra):
    fields={'_autodetector_report_complete': False, '最终判断': '',
            '完整日志': 'ZGSDK.AutoDetector: 执行动态运行时检测...', **extra}
    code,message=detection_field_issue(fields)
    assert code=='DETECTION_REPORT_INCOMPLETE'
    assert '未输出最终判断' in message and '不要据此判定聚合类型' in message
    assert 'TradPlus' not in message


def test_complete_detector_with_missing_fields_keeps_existing_result():
    fields={'_autodetector_report_complete': True, '_autodetector_result_seen': True,
            '_autodetector_final_verdict': '未检测到主要聚合平台', '最终判断': ''}
    assert detection_field_issue(fields)[0]=='AGGREGATION_TYPE_EMPTY'
    assert detection_field_issue(dict(fields,_tradplus_config_candidate=True))[0]=='AGGREGATION_RESULT_INCOMPLETE'
    assert detection_field_issue(dict(fields,_supplement_cadence_deferred=True,归因平台='Tenjin'))[0]=='AGGREGATION_RESULT_INCOMPLETE'


def test_verdict_without_report_footer_is_distinguished_from_no_verdict():
    fields={'_autodetector_report_complete': False, '_autodetector_result_seen': True,
            '_autodetector_final_verdict': 'AdMob聚合'}
    code,message=detection_field_issue(fields)
    assert code=='DETECTION_REPORT_INCOMPLETE' and '详细报告未完成' in message
    assert '未输出最终判断' not in message


def test_incomplete_report_preserves_independent_environment_interruption():
    fields={'_autodetector_report_complete':False,
            '_final_supplement_interruption':{'code':'ADB_NO_DEVICE','message':'设备断开'}}
    assert detection_field_issue(fields)==('ADB_NO_DEVICE','设备断开')
    fields={'_autodetector_report_complete':False,'归因平台':'Tenjin'}
    assert detection_field_issue(fields)[0]=='UNSUPPORTED_ATTRIBUTION'


def test_incomplete_report_does_not_cut_short_initial_detector_wait():
    extract=MagicMock(side_effect=[{'ok':True,'_autodetector_report_complete':False},
                                  dict(FIELDS,_autodetector_report_complete=True)])
    restart=MagicMock()
    result=detect_aggregation_with_one_retry('com.demo',extract,restart_app=restart,
        initial_wait_seconds=10,sleep=lambda _:None)
    assert result['ok'] and extract.call_count==2
    restart.assert_not_called()


def test_unfinished_first_snapshot_still_accepts_late_complete_result():
    restart=MagicMock()
    final=MagicMock(return_value=dict(FIELDS,_autodetector_report_complete=True))
    result=detect_aggregation_with_one_retry('com.demo',lambda: {},restart_app=restart,
        first_fields={'ok':True,'_autodetector_report_complete':False},
        final_extract_fields=final,sleep=lambda _:None)
    assert result['ok'] and result['fields']['_late_detection_recovered']
    restart.assert_not_called()


def test_incomplete_report_terminal_code_after_wait_budget():
    restart=MagicMock()
    incomplete={'ok':True,'_autodetector_report_complete':False,'_tradplus_config_candidate':True}
    result=detect_aggregation_with_one_retry('com.demo',lambda:dict(incomplete),restart_app=restart,
        initial_wait_seconds=2,initial_poll_seconds=1,sleep=lambda _:None)
    assert not result['ok'] and result['code']=='DETECTION_REPORT_INCOMPLETE'
    restart.assert_not_called()


@pytest.mark.parametrize('other_pid', [False,True])
def test_unfinished_parser_attaches_only_same_process_paired_module_clue(other_pid):
    from adb_pusher import parse_autodetector_fields
    pid='43' if other_pid else '42'
    logs=[
        '11-03 14:45:00.000 42 42 D [ZG:D]: ZGSDK.AutoDetector: 开始聚合平台检测...',
        f'11-03 14:45:01.000 {pid} 99 E ChimeraApkLoader: Failed to load code for module FileApk(/data/user_de/0/com.google.android.gms/app_chimera/m/abc/dl-AdsFdrDynamite.integ.apk)',
        f'11-03 14:45:01.200 {pid} 99 E DynamiteLoaderV2Impl: Failed to create module context.',
        '11-03 14:45:45.000 42 42 D [ZG:D]: ZGSDK.AutoDetector: 执行动态运行时检测...']
    fields=parse_autodetector_fields(logs)
    code,message=detection_field_issue(fields)
    assert code=='DETECTION_REPORT_INCOMPLETE'
    assert ('线索：' in message) is not other_pid


def test_new_detector_round_does_not_inherit_old_complete_verdict_or_module_error():
    from adb_pusher import parse_autodetector_fields
    logs=['11-03 14:40:00.000 42 42 D [ZG:D]: ZGSDK.AutoDetector: 最终判断: AdMob聚合',
          '11-03 14:40:00.001 42 42 D [ZG:D]: ZGSDK.AutoDetector: 日志分析:',
          '11-03 14:45:00.000 43 43 D [ZG:D]: ZGSDK.AutoDetector: 开始聚合平台检测...',
          '11-03 14:45:45.000 43 43 D [ZG:D]: ZGSDK.AutoDetector: 执行动态运行时检测...']
    assert detection_field_issue(parse_autodetector_fields(logs))[0]=='DETECTION_REPORT_INCOMPLETE'


def test_detection_review_evidence_explains_gaps_without_leaking_sdk_keys():
    fields = {
        "最终判断": "未检测到主要聚合平台",
        "_raw_aggregation_verdict": "未检测到主要聚合平台",
        "插屏聚合id": "inter",
        "激励视频聚合id": "",
        "归因平台": "AppsFlyer",
        "SDK列表": [{"名称": "AppLovin", "key": "private-sdk-key"}],
    }
    evidence = format_detection_review_evidence(fields)

    assert "复核缺失项：聚合类型、广告 ID、af_key" in evidence
    assert "SDK 线索：AppLovin" in evidence
    assert "插屏未识别、激励视频未识别" in evidence
    assert "private-sdk-key" not in evidence
    assert fields["最终判断"] == "未检测到主要聚合平台"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {"应用类型": "Native", "最终判断": "未检测到主要聚合平台"},
            "聚合类型识别为空，暂不适配",
        ),
        (
            {"应用类型": "Flutter", "最终判断": "MAX聚合"},
            "聚合id识别为空",
        ),
        (
            {"应用类型": "Unity", "最终判断": ""},
            "",
        ),
        (
            {
                "应用类型": "ReactNative",
                "最终判断": "AdMob聚合",
                "插屏聚合id": "inter-1",
            },
            "",
        ),
    ],
)
def test_non_game_empty_backend_note(fields, expected):
    assert non_game_empty_backend_note(fields) == expected


@pytest.mark.parametrize(
    ("installs", "expected"),
    [
        (5_000, "5000+"),
        (50_000, "5w+"),
        (5_000_000, "500w+"),
        (500_000_000, "50000w+"),
    ],
)
def test_formats_google_play_installs_with_w_unit(installs, expected):
    assert format_google_play_install_count_cn(installs) == expected


@pytest.mark.parametrize("installs,count", [(180000, "18w"), (1000000, "100w"), (5000000, "500w"), (1250000, "125w")])
def test_empty_aggregation_terminal_note_uses_downloads_in_w(installs, count):
    fields = {"应用类型": "Unity", "最终判断": "未检测到主要聚合平台",
              "归因平台": "AppsFlyer, Adjust", "_google_play_installs": installs}
    expected = f"聚合类型识别为空（下载量已经超过{count}），暂不适配"
    assert empty_aggregation_download_note(fields) == expected
    assert non_game_empty_backend_note(fields) == expected
    assert detection_field_issue(fields) == ("AGGREGATION_TYPE_EMPTY", expected)


@pytest.mark.parametrize("extra", [
    {"_google_play_installs": None}, {"_google_play_installs": 1000},
    {"AppLovin SDK Key": "valid-key"}, {"插屏聚合id": "real-id"},
    {"最终判断": "MAX聚合"}, {"_aggregation_evidence_conflict": "conflict"},
    {"_runtime_code": "LOGCAT_ENDED"},
])
def test_download_note_does_not_turn_unknown_or_partial_results_terminal(extra):
    fields = {"应用类型": "Unity", "_google_play_installs": 1000000, **extra}
    assert empty_aggregation_download_note(fields) == ""
    assert non_game_empty_backend_note(fields) == ""


def test_cache_get_retries_ssl_with_trusted_system_ca_without_disabling_verify():
    session = MagicMock()
    response = MagicMock()
    session.get.side_effect = [requests.exceptions.SSLError("missing issuer"), response]

    with patch(
        "automation_adaptation._system_ca_bundle_candidates",
        return_value=["/etc/ssl/cert.pem"],
    ):
        actual = _get_with_system_ca_retry(
            session,
            "https://cache.example.test/a2/delete_a2_package_cache",
            params={"package_name": "com.demo"},
            timeout=10,
        )

    assert actual is response
    assert session.get.call_count == 2
    assert "verify" not in session.get.call_args_list[0].kwargs
    assert session.get.call_args_list[1].kwargs["verify"] == "/etc/ssl/cert.pem"
    assert session.get.call_args_list[1].kwargs["verify"] is not False


def test_formats_fields_like_manual_copy():
    text = format_aggregation_fields(FIELDS)

    assert text.splitlines() == [
        "最终判断:MAX聚合（强关系证据确认）",
        "识别方式:AutoDetector明确判断",
        "识别置信度:高",
        (
            "识别依据:AutoDetector 输出最终判断：MAX聚合（强关系证据确认）；"
            "检测到插屏聚合id：inter-1；检测到激励视频聚合id：reward-1；"
            "检测到归因平台：AppsFlyer"
        ),
        "自动提交策略:允许自动提交",
        "初始Activity:com.demo.MainActivity",
        "af_key校验:仅格式通过，来源未独立核实",
        "AppLovin SDK Key:sdk-key",
        "应用类型:Unity",
        "激励视频聚合id:reward-1",
        "插屏聚合id:inter-1",
        "归因平台:AppsFlyer",
    ]


def test_formats_manifest_attribution_source_and_evidence():
    fields = dict(FIELDS)
    fields["归因平台"] = "Adjust, AppMetrica"
    fields["_attribution_source"] = "AndroidManifest.xml 兜底"
    fields["_attribution_evidence"] = [
        "Adjust: com.adjust.sdk",
        "AppMetrica: io.appmetrica",
    ]

    text = format_aggregation_fields(fields)

    assert "归因平台:Adjust, AppMetrica" in text
    assert "归因识别方式:AndroidManifest.xml 兜底" in text
    assert (
        "归因识别依据:Adjust: com.adjust.sdk；AppMetrica: io.appmetrica"
        in text
    )
    assessment = build_aggregation_assessment(fields)
    assert "Manifest归因兜底" in assessment["method"]
    assert any("Manifest证据" in item for item in assessment["evidence"])


def test_formats_runtime_admob_id_source_confidence_and_candidates():
    fields = dict(FIELDS)
    fields["广告ID识别来源"] = "admob_runtime_log_correlation"
    fields["广告ID识别置信度"] = "中高"
    fields["AdMob运行时候选ID"] = [
        "ca-app-pub-0000000000000001/0000000002",
        "ca-app-pub-0000000000000001/0000000003",
    ]

    text = format_aggregation_fields(fields)

    assert "广告ID识别方式:AdMob运行期日志关联" in text
    assert "广告ID识别置信度:中高" in text
    assert "运行时候选广告ID:ca-app-pub-0000000000000001/0000000002, ca-app-pub-0000000000000001/0000000003" in text


def test_formats_generic_runtime_id_source_and_candidates():
    fields = dict(FIELDS)
    fields["广告ID识别来源"] = "max_runtime_log_explicit"
    fields["广告ID识别置信度"] = "高"
    fields["运行时候选广告ID"] = ["max-inter-123"]

    text = format_aggregation_fields(fields)

    assert "广告ID识别方式:MAX运行期日志明确字段" in text
    assert "广告ID识别置信度:高" in text
    assert "运行时候选广告ID:max-inter-123" in text


def test_merges_below_gp_link_and_replaces_old_result():
    existing = (
        "包名：com.demo\nUP2 appid：app-1\n"
        "GP链接：https://play.google.com/store/apps/details?id=com.demo\n\n"
        "最终判断:旧结果\n插屏聚合id:old\n"
    )

    merged = merge_aggregation_fields_into_notes(existing, "最终判断:新结果")

    assert merged == (
        "包名：com.demo\nUP2 appid：app-1\n"
        "GP链接：https://play.google.com/store/apps/details?id=com.demo\n\n"
        "最终判断:新结果\n"
    )


def test_updates_known_asana_task_notes():
    client = MagicMock()

    merged = update_asana_aggregation_notes(
        client,
        "task-1",
        "包名：com.demo\nUP2 appid：app-1\nGP链接：https://example.test",
        FIELDS,
    )

    client.tasks.update_task.assert_called_once_with("task-1", {"notes": merged})
    assert "最终判断:MAX聚合" in merged


def test_terminal_note_is_written_to_asana_description():
    client = MagicMock()

    merged = update_asana_aggregation_notes(
        client,
        "task-1",
        "包名：com.demo\nGP链接：https://example.test",
        FIELDS,
        terminal_note="未识别出聚合类型，暂不适配",
    )

    assert "适配结论:未识别出聚合类型，暂不适配" in merged
    client.tasks.update_task.assert_called_once_with("task-1", {"notes": merged})


def test_empty_aggregation_type_is_not_written_to_asana_notes():
    client = MagicMock()

    with pytest.raises(ValueError, match="聚合类型识别为空"):
        update_asana_aggregation_notes(
            client,
            "task-1",
            "包名：com.demo\nGP链接：https://example.test",
            {"最终判断": "未提取到"},
        )

    client.tasks.update_task.assert_not_called()


def test_empty_aggregation_type_restarts_and_second_detection_can_succeed():
    restart = MagicMock(return_value=(True, "应用已重新启动"))
    extract = MagicMock(return_value={
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "Adjust",
        "插屏聚合id": "inter-123",
    })
    sleep = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.demo",
        extract,
        first_fields={"ok": True, "最终判断": "未提取到"},
        restart_app=restart,
        wait_seconds=2,
        sleep=sleep,
    )

    assert result["ok"] is True
    assert result["code"] == "AGGREGATION_TYPE_DETECTED_AFTER_RETRY"
    assert result["attempts"] == 2
    restart.assert_called_once_with("com.demo")
    extract.assert_called_once_with()
    # The retry now polls immediately, so a ready verdict is returned without
    # wasting the old fixed two-second sleep.
    sleep.assert_not_called()


def test_retry_grace_poll_catches_final_verdict_arriving_just_after_45_seconds():
    empty = {"ok": True, "最终判断": ""}
    detected = {
        "ok": True,
        "最终判断": "MAX聚合（强关系证据确认）",
        "归因平台": "AppsFlyer",
        "af_key": "qi48MruY6ShSexcEgTDWrm",
        "插屏聚合id": "7f56ca2cd7bc5e7b",
    }
    extract = MagicMock(side_effect=[empty, detected])
    sleep = MagicMock()
    runtime_reset = MagicMock()
    progress = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.mobilityware.MahjongSolitaire",
        extract,
        first_fields=empty,
        restart_app=MagicMock(return_value=(True, "应用已重新启动")),
        wait_seconds=1,
        grace_seconds=10,
        poll_seconds=5,
        sleep=sleep,
        runtime_reset=runtime_reset,
        on_progress=progress,
    )

    assert result["ok"] is True
    assert result["code"] == "AGGREGATION_TYPE_DETECTED_AFTER_RETRY"
    assert result["fields"]["最终判断"].startswith("MAX聚合")
    assert extract.call_count == 2
    assert [call.args[0] for call in sleep.call_args_list] == [5]
    runtime_reset.assert_called_once_with()
    assert any(
        "应用已重新启动" in call.args[0]
        for call in progress.call_args_list
    )


def test_partial_mediation_evidence_is_not_reported_as_empty_type():
    fields = {
        "ok": True,
        "最终判断": "",
        "激励视频聚合id": "1d9ba7a67f93b368, 109629fea9927539",
        "SDK列表": [{"名称": "AppLovin", "key": "sdk-key"}],
    }

    issue = detection_field_issue(fields)

    assert issue[0] == "AGGREGATION_RESULT_INCOMPLETE"
    assert "综合检测结果未完整输出" in issue[1]


def test_retry_polls_past_old_45_second_boundary_until_final_verdict():
    empty = {
        "ok": True,
        "最终判断": "",
        "激励视频聚合id": "reward-1",
        "完整日志": "激励视频广告单元ID列表: [reward-1]",
    }
    detected = {
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "ok": True,
        "最终判断": "MAX聚合（强关系证据确认）",
        "归因平台": "Adjust",
        "激励视频聚合id": "reward-1",
        "完整日志": "最终判断: MAX聚合（强关系证据确认）",
    }
    snapshots = [empty] * 10 + [detected]
    sleep = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.match.mahjong.pair.puzzle",
        MagicMock(side_effect=snapshots),
        first_fields=empty,
        restart_app=MagicMock(return_value=(True, "应用已重新启动")),
        wait_seconds=60,
        grace_seconds=30,
        poll_seconds=5,
        sleep=sleep,
    )

    assert result["ok"] is True
    assert result["fields"]["最终判断"].startswith("MAX聚合")
    # Ten five-second polls prove that the old 45-second cut-off was crossed.
    assert sleep.call_count == 10


def test_initial_empty_snapshot_waits_for_app_detector_before_restart():
    empty = {"ok": True, "最终判断": ""}
    detected = {
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "Adjust",
        "插屏聚合id": "inter-123",
    }
    extract = MagicMock(side_effect=[empty, detected])
    restart = MagicMock()
    sleep = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.havystudio.siegearena",
        extract,
        restart_app=restart,
        initial_wait_seconds=10,
        initial_poll_seconds=5,
        sleep=sleep,
    )

    assert result["ok"] is True
    assert result["attempts"] == 1
    assert result["fields"]["最终判断"] == "MAX聚合"
    restart.assert_not_called()
    assert extract.call_count == 2
    assert sleep.call_count == 1


def test_initial_poll_tolerates_transient_logcat_timeout_and_then_detects():
    transient = {
        "ok": False,
        "error": "设备在线，但 Logcat 读取超时",
        "_runtime_code": "LOGCAT_READ_TIMEOUT",
        "_transient": True,
    }
    detected = {
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "Adjust",
        "插屏聚合id": "inter-123",
    }
    extract = MagicMock(side_effect=[transient, detected])
    restart = MagicMock()
    progress = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.demo",
        extract,
        restart_app=restart,
        initial_wait_seconds=10,
        initial_poll_seconds=5,
        sleep=MagicMock(),
        on_progress=progress,
    )

    assert result["ok"] is True
    assert result["attempts"] == 1
    restart.assert_not_called()
    assert any("Logcat 读取超时" in call.args[0] for call in progress.call_args_list)


def test_retry_poll_tolerates_transient_logcat_timeout_and_then_detects():
    first = {"ok": True, "最终判断": ""}
    transient = {
        "ok": False,
        "error": "设备在线，但 Logcat 读取超时",
        "_runtime_code": "LOGCAT_READ_TIMEOUT",
        "_transient": True,
    }
    detected = {
        "ok": True,
        "最终判断": "IronSource聚合",
        "归因平台": "Adjust",
        "插屏聚合id": "real-i",
        "激励视频聚合id": "real-r",
    }

    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(side_effect=[transient, detected]),
        first_fields=first,
        restart_app=MagicMock(return_value=(True, "ok")),
        wait_seconds=10,
        grace_seconds=0,
        poll_seconds=5,
        sleep=MagicMock(),
    )

    assert result["ok"] is True
    assert result["attempts"] == 2
    assert result["fields"]["最终判断"] == "IronSource聚合"


def test_two_empty_aggregation_detections_return_terminal_empty_status():
    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(return_value={"ok": True, "最终判断": ""}),
        first_fields={"ok": True, "最终判断": "未找到"},
        restart_app=MagicMock(return_value=(True, "应用已重新启动")),
        wait_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "AGGREGATION_TYPE_EMPTY"
    assert result["message"] == "聚合类型识别为空"
    assert result["attempts"] == 2
    assert result["fields"]["_aggregation_retry_exhausted"] is True
    assert has_aggregation_type(result["fields"]) is False


def test_appsflyer_attribution_retries_when_af_key_is_empty():
    first = {
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "AppsFlyer, AppMetrica",
        "插屏聚合id": "inter-123",
        "af_key": "暂未找到",
    }
    second = {**first, "af_key": "real-af-key"}

    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(return_value=second),
        first_fields=first,
        restart_app=MagicMock(return_value=(True, "ok")),
        wait_seconds=0,
    )

    assert result["ok"] is True
    assert result["attempts"] == 2
    assert result["message"] == "重启游戏后已提取 af_key"


def test_temporary_missing_af_key_blocks_backend_submission_until_retry():
    fields = {
        "ok": True,
        "最终判断": "IronSource聚合（自动化检测确认）",

        "初始Activity": "com.dootalk.vibe.MainActivity",
        "应用类型": "ReactNative",
        "归因平台": "AppsFlyer",
        "af_key": "暂未找到",
        "激励视频聚合id": "real-r",
        "插屏聚合id": "real-i",
    }

    assert detection_field_issue(fields) == (
        "AF_KEY_EMPTY",
        "af_key为空，再次确认",
    )
    assert "缺少 af_key（归因平台包含 AppsFlyer）" in validate_backend_fields(
        fields, "com.dootalk.vibe"
    )

    result = detect_aggregation_with_one_retry(
        "com.dootalk.vibe",
        MagicMock(return_value=fields),
        first_fields=fields,
        restart_app=MagicMock(return_value=(True, "ok")),
        wait_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "AF_KEY_EMPTY"
    assert result["message"] == "af_key为空，再次确认"


def test_inferred_ironsource_does_not_override_unsupported_attribution_on_retry():
    fields = {
        "ok": True,
        "最终判断": "IronSource聚合（自动化检测确认）",

        "初始Activity": "com.demo.MainActivity",
        "归因平台": "SolarEngine",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }

    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(return_value=fields),
        first_fields={**fields, "归因平台": "AppsFlyer", "af_key": "暂未找到"},
        restart_app=MagicMock(return_value=(True, "ok")),
        wait_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ATTRIBUTION"
    assert result["message"] == "SolarEngine归因，暂不适配"


def test_appsflyer_af_key_still_empty_after_retry_is_terminal():
    fields = {
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "AppsFlyer",
        "激励视频聚合id": "reward-123",
        "af_key": "",
    }

    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(return_value=fields),
        first_fields=fields,
        restart_app=MagicMock(return_value=(True, "ok")),
        wait_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "AF_KEY_EMPTY"
    assert result["message"] == "af_key为空，再次确认"


def test_both_ad_ids_empty_retry_once_but_one_detected_id_is_enough():
    first = {
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "Adjust",
        "插屏聚合id": "",
        "激励视频聚合id": "未找到",
    }
    second = {**first, "激励视频聚合id": "reward-123"}

    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(return_value=second),
        first_fields=first,
        restart_app=MagicMock(return_value=(True, "ok")),
        wait_seconds=0,
    )

    assert result["ok"] is True
    assert result["message"] == "重启游戏后已提取聚合 ID"
    assert detection_field_issue(second) is None


def test_both_ad_ids_still_empty_after_retry_is_terminal():
    fields = {
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "Adjust",
        "插屏聚合id": "inter",
        "激励视频聚合id": "video",
    }

    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(return_value=fields),
        first_fields=fields,
        restart_app=MagicMock(return_value=(True, "ok")),
        wait_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "AD_IDS_EMPTY"
    assert result["message"] == "插屏聚合id和激励视频聚合id均为空，再次确认"


def test_ironsource_symbolic_video_and_inter_are_rejected():
    fields = {
        "最终判断": "IronSource聚合（自动化检测确认）",
        "初始Activity": "com.unity3d.player.UnityPlayerActivity",
        "归因平台": "AppsFlyer",
        "af_key": "3F4A8Ct5TV8mYprgtEZhFF",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
        "SDK列表": [{"名称": "LevelPlay", "key": "19992b405"}],
    }

    assert detection_field_issue(fields)[0] == "AD_IDS_EMPTY"
    assert "插屏和激励视频聚合 ID 均为空" in validate_backend_fields(fields, "com.demo")
    payload = build_backend_submission_payload(fields, "com.demo", "rain")
    assert payload["aggr_platform"] == "iron_source"
    assert payload["aggr_chaping_id"] is None
    assert payload["aggr_jilishipin_id"] is None


def test_tradplus_uses_normal_confidence_and_full_submission():
    fields = {
        "最终判断": "TradPlus聚合（日志与配置综合分析确认）",
        "初始Activity": "com.demo.MainActivity",
        "归因平台": "Adjust",
        "激励视频聚合id": "tp-reward",
        "插屏聚合id": "tp-inter",
        "TradPlus APP ID": "8A52FE0EF90E9109088F111CE218EC11",
        "完整日志": "ZGSDK.AutoDetector: TradPlus: 18 次匹配",
    }
    assert aggregation_gate_issue(fields) is None
    assert detection_field_issue(fields) is None
    assert validate_backend_fields(fields, "com.demo") == []
    assessment = build_aggregation_assessment(fields)
    assert assessment["confidence"] == "高"
    assert assessment["auto_submit"] is True
    assert assessment["terminal_outcome"] == ""
    assert assessment["submit_mode"] == "full"
    assert "日志分析中 TradPlus 匹配 18 次" in assessment["evidence"]
    assert "TradPlus APP ID:" in format_aggregation_fields(fields)

    payload = build_backend_submission_payload(fields, "com.demo")
    assert payload["aggr_platform"] == "tradplus"
    assert payload["manual_applovin_sdk_key"] is None
    session = MagicMock()
    submitted, readback, cache = MagicMock(), MagicMock(), MagicMock()
    submitted.json.return_value = {"code": 200, "data": payload}
    readback.json.return_value = {"code": 200, "data": {"data": [payload], "total": 1}}
    cache.json.return_value = {"code": 200, "message": "success", "data": 1}
    session.post.side_effect = [submitted, readback]
    session.get.return_value = cache
    _prepend_backend_lookup(session, payload)

    result = submit_backend_via_api(
        fields, "com.demo", api_url="https://example.test/cp_adapt/list",
        x_token="session-token", token="fixed-token", session=session,
        readback_delay_seconds=0,
    )
    assert result["ok"] is True
    assert result["backend_readback_verified"] is True
    assert result["device_verification"] == "pending_replay"
    assert session.post.call_args_list[1].kwargs["json"]["aggr_platform"] == "tradplus"



def test_tradplus_app_id_without_ad_units_cannot_submit():
    fields = {
        "最终判断": "TradPlus聚合（日志与配置综合分析确认）",
        "初始Activity": "com.demo.MainActivity",
        "归因平台": "Adjust",
        "TradPlus APP ID": "8A52FE0EF90E9109088F111CE218EC11",
        "激励视频聚合id": "video",  # Other SDK symbolic placements are not TradPlus IDs.
        "插屏聚合id": "inter",
    }
    assert detection_field_issue(fields)[0] == "TRADPLUS_AD_IDS_EMPTY_NOT_ADAPTED"
    assert build_aggregation_assessment(fields)["submit_mode"] == "note_only"
    session = MagicMock()
    result = submit_backend_via_api(
        fields, "com.demo", api_url="https://example.test/cp_adapt/list",
        x_token="session-token", token="fixed-token", session=session,
    )
    assert result["code"] == "BACKEND_VALIDATION_FAILED"
    session.post.assert_not_called()


def test_old_tradplus_unsupported_result_is_reconciled_to_current_rules():
    from automation_adaptation import reconcile_detection_result
    fields = {"最终判断": "TradPlus聚合", "归因平台": "Adjust", "插屏聚合id": "tp-inter"}
    result = reconcile_detection_result({"ok": False, "code": "UNSUPPORTED_AGGREGATION", "fields": fields})
    assert result["ok"] is True
    fields["插屏聚合id"] = ""
    result = reconcile_detection_result({"ok": False, "code": "UNSUPPORTED_AGGREGATION", "fields": fields})
    assert result["code"] == "TRADPLUS_AD_IDS_EMPTY_NOT_ADAPTED"


def test_empty_verdict_symbolic_pair_requires_recheck_without_submission():
    first = {
        "ok": True,
        "最终判断": "",
        "初始Activity": "sheep.animal.parking.puzzle.game.jam.StartAct",
        "归因平台": "AppsFlyer",
        "af_key": "HNAPrdT7tExxnkubcSetvF",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }
    restart = MagicMock(return_value=(True, "ok"))
    result = detect_aggregation_with_one_retry(
        "com.example", MagicMock(return_value=dict(first)), first_fields=first,
        restart_app=restart, wait_seconds=0,
    )
    assert result["ok"] is False
    assert result["attempts"] == 2
    assert result["code"] == "AGGREGATION_TYPE_EMPTY"
    assert not result["fields"].get("_aggregation_type_inferred")
    restart.assert_called_once()
    assert not build_aggregation_assessment(result["fields"])["auto_submit"]


def test_empty_verdict_with_applovin_key_and_ids_is_provisionally_max():
    fields = {
        "ok": True,
        "最终判断": "未检测到主要聚合平台",
        "初始Activity": "com.unity3d.player.UnityPlayerActivity",
        "AppLovin SDK Key": "S-97vthZQs06t7HeooDap3KnwTWEmpBD",
        "应用类型": "Unity",
        "激励视频聚合id": "c5a7a5dc511d56ca",
        "插屏聚合id": "01d45146cc1f9fc4",
        "归因平台": "Adjust",
    }

    result = detect_aggregation_with_one_retry(
        "com.fs.block",
        MagicMock(),
        first_fields=fields,
        restart_app=MagicMock(),
        wait_seconds=0,
    )

    assert result["ok"] is True
    assert result["attempts"] == 1
    assert result["fields"]["最终判断"].startswith("MAX聚合")
    assert is_inferred_max_aggregation_result(result["fields"]) is True
    assessment = build_aggregation_assessment(result["fields"])
    assert assessment["confidence"] == "中"
    assert assessment["auto_submit"] is True
    assert validate_backend_fields(result["fields"], "com.fs.block") == []
    payload = build_backend_submission_payload(
        result["fields"], "com.fs.block", "rain"
    )
    assert payload["aggr_platform"] == "max"
    assert payload["aggr_chaping_id"] == "01d45146cc1f9fc4"
    assert payload["aggr_jilishipin_id"] == "c5a7a5dc511d56ca"


def test_ids_without_applovin_key_do_not_infer_max():
    fields = {
        "最终判断": "未检测到主要聚合平台",
        "初始Activity": "MainActivity",
        "应用类型": "Unity",
        "插屏聚合id": "interstitial-123",
        "激励视频聚合id": "rewarded-123",
        "归因平台": "Adjust",
    }

    assert has_aggregation_type(fields) is False
    assert fields["最终判断"] == ""
    assert fields.get("_max_aggregation_type_inferred") is not True


def test_reconcile_does_not_promote_symbolic_pair_to_success():
    from automation_adaptation import reconcile_detection_result

    fields = {
        "ok": True,
        "最终判断": "",
        "初始Activity": "com.DefaultCompany.Makeup.MainActivity",
        "归因平台": "Adjust",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }

    result = reconcile_detection_result(
        {
            "ok": False,
            "code": "AGGREGATION_RESULT_INCOMPLETE",
            "message": "旧的不完整结论",
            "fields": fields,
        }
    )

    assert result["ok"] is False
    assert result["code"] == "AGGREGATION_TYPE_EMPTY"
    assert not result["fields"].get("_aggregation_type_inferred")


def test_reconcile_symbolic_pair_without_install_count_remains_empty():
    from automation_adaptation import reconcile_detection_result

    fields = {
        "ok": True,
        "最终判断": "",
        "初始Activity": "com.DefaultCompany.Makeup.MainActivity",
        "归因平台": "AppsFlyer, AppMetrica",
        "af_key": "暂未找到",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }

    result = reconcile_detection_result(
        {
            "ok": False,
            "code": "AGGREGATION_RESULT_INCOMPLETE",
            "message": "旧的不完整结论",
            "fields": fields,
        }
    )

    assert result["ok"] is False
    assert result["code"] == "AGGREGATION_TYPE_EMPTY"
    assert not result["fields"].get("_aggregation_type_inferred")


def test_explicit_max_retry_resolves_symbolic_first_result():
    first = {
        "ok": True,
        "最终判断": "",
        "初始Activity": "com.easybrain.number.sums.puzzle.SplashActivity",
        "归因平台": "Adjust",
        "应用类型": "Unity",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }
    second = {
        "ok": True,
        "最终判断": "MAX聚合（强关系证据确认）",
        "初始Activity": "com.easybrain.number.sums.puzzle.SplashActivity",
        "归因平台": "Adjust",
        "应用类型": "Unity",
        "激励视频聚合id": "dda50d1ff1b9edcf",
        "插屏聚合id": "7feec795ef299377",
        "SDK列表": [
            {
                "名称": "AppLovin",
                "key": "VZuNZ7p1cRtpHhz4vIOd6XWAq5N",
            }
        ],
    }
    restart = MagicMock(return_value=(True, "应用已重新启动"))

    result = detect_aggregation_with_one_retry(
        "com.easybrain.number.sums.puzzle",
        MagicMock(return_value=second),
        first_fields=first,
        restart_app=restart,
        wait_seconds=0,
        retry_inferred=True,
    )

    assert result["ok"] is True
    assert result["attempts"] == 2
    assert result["code"] == "AGGREGATION_TYPE_DETECTED_AFTER_RETRY"
    assert result["fields"]["最终判断"].startswith("MAX聚合")
    assert result["fields"]["激励视频聚合id"] == "dda50d1ff1b9edcf"
    assert result["fields"]["插屏聚合id"] == "7feec795ef299377"
    assert result["fields"].get("_aggregation_type_inferred") is not True
    payload = build_backend_submission_payload(
        result["fields"], "com.easybrain.number.sums.puzzle", "rain"
    )
    assert payload["aggr_platform"] == "max"
    assert payload["aggr_chaping_id"] == "7feec795ef299377"
    assert payload["aggr_jilishipin_id"] == "dda50d1ff1b9edcf"


@pytest.mark.parametrize(
    ("rewarded", "interstitial"),
    [("video", ""), ("", "inter"), ("inter", "video"), ("rewarded", "inter")],
)
def test_incomplete_or_mismatched_symbolic_ids_do_not_infer_ironsource(
    rewarded, interstitial
):
    fields = {
        "最终判断": "",
        "激励视频聚合id": rewarded,
        "插屏聚合id": interstitial,
    }

    apply_aggregation_type_fallback(fields)

    assert fields["最终判断"] == ""


def test_negative_verdict_does_not_allow_symbolic_ironsource_fallback():
    fields = {
        "最终判断": "未检测到主要聚合平台",
        "归因平台": "Adjust",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }

    apply_aggregation_type_fallback(fields)

    assert fields["最终判断"] == ""
    assert not fields.get("_aggregation_type_inferred")
    assert fields["_raw_aggregation_verdict"] == "未检测到主要聚合平台"
    assert detection_field_issue(fields)[0] == "AGGREGATION_TYPE_EMPTY"


def test_negative_verdict_without_symbolic_ids_is_not_a_valid_aggregation_type():
    fields = {
        "最终判断": "未发现聚合平台",
        "归因平台": "AppsFlyer",
        "激励视频聚合id": "",
        "插屏聚合id": "",
    }

    assert has_aggregation_type(fields) is False
    assert detection_field_issue(fields)[0] == "AGGREGATION_TYPE_EMPTY"


def test_explicit_unsupported_attribution_precedes_empty_aggregation_type():
    fields = {
        "最终判断": "未检测到主要聚合平台",
        "初始Activity": "gametester.io.MainActivity",
        "应用类型": "ReactNative",
        "归因平台": "Singular",
        "激励视频聚合id": "",
        "插屏聚合id": "",
    }

    assert has_aggregation_type(fields) is False
    assert detection_field_issue(fields) == (
        "UNSUPPORTED_ATTRIBUTION",
        "Singular归因，且聚合类型识别为空，暂不适配",
    )


def test_levelplay_symbolic_video_and_inter_are_rejected():
    fields = {
        "最终判断": "LevelPlay聚合（自动化检测确认）",
        "初始Activity": "MainActivity",
        "归因平台": "Adjust",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }

    assert detection_field_issue(fields)[0] == "AD_IDS_EMPTY"
    assert "插屏和激励视频聚合 ID 均为空" in validate_backend_fields(fields, "com.demo")


def test_symbolic_video_and_inter_remain_invalid_for_max():
    fields = {
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "最终判断": "MAX聚合",
        "初始Activity": "MainActivity",
        "归因平台": "Adjust",
        "激励视频聚合id": "video",
        "插屏聚合id": "inter",
    }

    assert detection_field_issue(fields) == (
        "AD_IDS_EMPTY",
        "插屏聚合id和激励视频聚合id均为空，再次确认",
    )
    assert "插屏和激励视频聚合 ID 均为空" in validate_backend_fields(
        fields, "com.demo"
    )


def test_backend_requires_af_key_only_for_appsflyer_attribution():
    appsflyer_fields = {
        "最终判断": "MAX聚合",
        "初始Activity": "Main",
        "归因平台": "AppsFlyer, AppMetrica",
        "插屏聚合id": "inter-123",
    }
    adjust_fields = {**appsflyer_fields, "归因平台": "Adjust"}

    assert "缺少 af_key（归因平台包含 AppsFlyer）" in validate_backend_fields(
        appsflyer_fields, "com.demo"
    )
    assert "缺少 af_key（归因平台包含 AppsFlyer）" not in validate_backend_fields(
        adjust_fields, "com.demo"
    )


def test_mixed_adjust_appsflyer_max_can_submit_without_af_key():
    fields = {
        "最终判断": "MAX聚合（强关系证据确认）",
        "初始Activity": "com.bubble.crush.stick.magicgames.MainActivity",
        "应用类型": "Unity",
        "归因平台": "AppsFlyer, Adjust",
        "af_key": "",
        "激励视频聚合id": "2ed22aa6d089678a",
        "插屏聚合id": "",
    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
    }

    assert detection_field_issue(fields) is None
    assert validate_backend_fields(fields, "com.bubble.crush.stick.magicgames") == []
    assert build_aggregation_assessment(fields)["auto_submit"] is True
    payload = build_backend_submission_payload(fields, "com.bubble.crush.stick.magicgames")
    assert payload["attribution_platform"] == "AppsFlyer, Adjust"
    assert payload["af_key"] is None
    assert payload["manual_applovin_sdk_key"] == "test-sdk-key"
    assert payload["aggr_jilishipin_id"] == "2ed22aa6d089678a"
    assert payload["aggr_chaping_id"] is None

    restart = MagicMock()
    extract = MagicMock()
    result = detect_aggregation_with_one_retry(
        "com.bubble.crush.stick.magicgames",
        extract,
        first_fields={"ok": True, **fields},
        restart_app=restart,
        wait_seconds=0,
    )
    assert result["ok"] is True
    assert result["attempts"] == 1
    restart.assert_not_called()
    extract.assert_not_called()


def test_strong_max_with_appsflyer_thinkingdata_appmetrica_reaches_replay_gate():
    fields = {
        "ok": True,
        "最终判断": "MAX聚合（强关系证据确认）",
        "初始Activity": "com.cocos.game.GameEntryGateActivity",
        "应用类型": "Native",
        "归因平台": "AppsFlyer, ThinkingData, AppMetrica",
        "af_key": "",
        "激励视频聚合id": "8216426572746672",
        "插屏聚合id": "654bbb2eb1908a16, e163dbbe5c6c2638",
        "SDK列表": [
            {"名称": "AppLovin", "key": "test-sdk-key"},
            {"名称": "Appsflyer", "key": "未找到"},
        ],
    }

    assert requires_af_key(fields) is False
    assert detection_field_issue(fields) is None
    assert validate_backend_fields(fields, "com.example.game") == []
    assessment = build_aggregation_assessment(fields)
    assert assessment["auto_submit"] is True
    assert any("混合归因特例" in item for item in assessment["evidence"])
    description = format_aggregation_fields(fields)
    assert "自动提交策略:允许自动提交" in description
    assert "混合归因特例" in description
    payload = build_backend_submission_payload(fields, "com.example.game")
    assert payload["aggr_platform"] == "max"
    assert payload["attribution_platform"] == "AppsFlyer, ThinkingData, AppMetrica"
    assert payload["af_key"] is None
    assert payload["aggr_chaping_id"] == "654bbb2eb1908a16"
    assert payload["aggr_jilishipin_id"] == "8216426572746672"

    restart = MagicMock()
    result = detect_aggregation_with_one_retry(
        "com.example.game",
        MagicMock(),
        first_fields=fields,
        restart_app=restart,
        wait_seconds=0,
    )
    assert result["ok"] is True
    restart.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"归因平台": "AppsFlyer"},
    {"归因平台": "AppsFlyer, AppMetrica"},
    {"归因平台": "AppsFlyer, ThinkingData"},
    {"最终判断": "MAX聚合"},
    {"最终判断": "AdMob聚合（强关系证据确认）"},
    {"初始Activity": ""},
    {"激励视频聚合id": "", "插屏聚合id": ""},
    {"SDK列表": []},
])
def test_mixed_attribution_af_key_exception_requires_complete_max_evidence(changes):
    fields = {
        "最终判断": "MAX聚合（强关系证据确认）",
        "初始Activity": "com.cocos.game.GameEntryGateActivity",
        "归因平台": "AppsFlyer, ThinkingData, AppMetrica",
        "激励视频聚合id": "8216426572746672",
        "插屏聚合id": "654bbb2eb1908a16",
    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
    }
    fields.update(changes)

    assert requires_af_key(fields) is True
    assert detection_field_issue(fields) == (
        "AF_KEY_EMPTY", "af_key为空，再次确认"
    )


def test_mixed_adjust_appsflyer_allows_max_type_fallback_without_af_key():
    fields = {
        "最终判断": "",
        "初始Activity": "com.demo.MainActivity",
        "归因平台": "AppsFlyer, Adjust",
        "激励视频聚合id": "reward-1",
    "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
    }

    apply_aggregation_type_fallback(fields)

    assert fields["最终判断"] == "MAX聚合（根据 AppLovin SDK Key 与广告 ID 自动推断）"
    assert fields["_max_aggregation_type_inferred"] is True


@pytest.mark.parametrize(
    "attribution",
    ["Adjust", "AppsFlyer", "Adjust, AppMetrica", "AppsFlyer, Singular"],
)
def test_attribution_gate_allows_values_containing_adjust_or_appsflyer(attribution):
    assert attribution_gate_issue({"归因平台": attribution}) is None


@pytest.mark.parametrize(
    "attribution",
    ["Singular", "Tenjin", "ThinkingData", "AppMetrica", "Airbridge", ""],
)
def test_attribution_gate_rejects_other_or_unknown_platforms(attribution):
    issue = attribution_gate_issue({"归因平台": attribution})

    assert issue[0] == "UNSUPPORTED_ATTRIBUTION"
    assert issue[1] == f"{attribution or '未知'}归因，且聚合类型识别为空，暂不适配"


def test_reset_starts_a_new_comment_deduplication_cycle():
    client = MagicMock()
    failed = {"text": "【APK Tool 自动化适配：AUTOMATION_FAILED】旧失败", "created_at": "2026-09-16T01:00:00Z"}
    reset = {"text": "【APK Tool 自动化适配：RECHECK_REQUESTED】", "created_at": "2026-09-16T02:00:00Z"}
    client.stories.get_stories_for_task.return_value = [reset, failed]
    assert add_automation_comment_once(client, "task", "AUTOMATION_FAILED", "重新执行仍失败") is True
    client.stories.create_comment.assert_called_once()
    client.stories.get_stories_for_task.return_value = [
        reset, failed, {**failed, "created_at": "2026-09-16T03:00:00Z"},
    ]
    assert add_automation_comment_once(client, "task", "AUTOMATION_FAILED", "重复上报") is False
    assert client.stories.create_comment.call_count == 1


def test_tenjin_without_aggregation_is_a_terminal_business_outcome():
    fields = {
        "ok": True,
        "最终判断": "未检测到主要聚合平台",
        "归因平台": "Tenjin",
        "初始Activity": "com.unity3d.player.UnityPlayerActivity",
        "应用类型": "Unity",
    }
    restart = MagicMock()
    extract = MagicMock()
    result = detect_aggregation_with_one_retry(
        "com.infinityfun.yatzychoochoo", extract,
        first_fields=fields, restart_app=restart, wait_seconds=0,
    )
    assert result["code"] == "UNSUPPORTED_ATTRIBUTION"
    assert result["message"] == "Tenjin归因，且聚合类型识别为空，暂不适配"
    restart.assert_not_called()
    extract.assert_not_called()


@pytest.mark.parametrize("attribution", ["Adjust", "AppsFlyer"])
def test_supported_attribution_with_empty_aggregation_still_needs_detection(attribution):
    assert detection_field_issue({
        "最终判断": "未检测到主要聚合平台", "归因平台": attribution,
    }) == ("AGGREGATION_TYPE_EMPTY", "聚合类型识别为空")


def test_unsupported_attribution_stops_without_restart_or_retry():
    fields = {
        "ok": True,
        "最终判断": "MAX聚合",
        "归因平台": "Singular, AppMetrica",
        "插屏聚合id": "inter-123",
    }
    restart = MagicMock()
    extract = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.demo",
        extract,
        first_fields=fields,
        restart_app=restart,
        wait_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ATTRIBUTION"
    assert result["message"] == "Singular, AppMetrica归因，暂不适配"
    assert result["attempts"] == 1
    restart.assert_not_called()
    extract.assert_not_called()


def test_unsupported_attribution_stops_even_when_aggregation_is_empty():
    fields = {
        "ok": True,
        "最终判断": "未检测到主要聚合平台",
        "初始Activity": "gametester.io.MainActivity",
        "应用类型": "ReactNative",
        "归因平台": "Singular",
        "激励视频聚合id": "",
        "插屏聚合id": "",
    }
    restart = MagicMock()
    extract = MagicMock()

    result = detect_aggregation_with_one_retry(
        "gametester.io",
        extract,
        first_fields=fields,
        restart_app=restart,
        wait_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "UNSUPPORTED_ATTRIBUTION"
    assert result["message"] == "Singular归因，且聚合类型识别为空，暂不适配"
    assert result["attempts"] == 1
    restart.assert_not_called()
    extract.assert_not_called()


def test_progressive_final_verdict_waits_for_detailed_attribution_fields():
    verdict_only = {
        "ok": True,
        "最终判断": "MAX聚合（强关系证据确认）",
        "归因平台": "",
        "插屏聚合id": "",
        "激励视频聚合id": "",
        "完整日志": "最终判断: MAX聚合（强关系证据确认）",
    }
    detailed = {
        **verdict_only,
        "初始Activity": "com.pfg.uflm.BootstrapActivity",
        "应用类型": "Native",
        "归因平台": "AppsFlyer",
        "af_key": "oTiS8cJmQRTDXbixob6wQL",
        "插屏聚合id": "inter-1",
        "完整日志": "归因平台: AppsFlyer",
    }
    extract = MagicMock(side_effect=[verdict_only, detailed])
    restart = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.xten.ufl",
        extract,
        first_fields=None,
        restart_app=restart,
        initial_wait_seconds=10,
        initial_poll_seconds=5,
        sleep=lambda _seconds: None,
    )

    assert result["ok"] is True
    assert result["fields"]["归因平台"] == "AppsFlyer"
    assert result["fields"]["af_key"] == "oTiS8cJmQRTDXbixob6wQL"
    restart.assert_not_called()


def test_empty_attribution_is_not_explicit_but_named_platform_is():
    assert has_explicit_attribution({"归因平台": ""}) is False
    assert has_explicit_attribution({"归因平台": "未找到"}) is False
    assert has_explicit_attribution({"归因平台": "SolarEngine"}) is True


def test_runtime_crash_stops_detection_before_empty_field_retry():
    runtime_check = MagicMock(return_value={
        "ok": False,
        "code": "APP_CRASHED",
        "message": "包体在自动化检测过程中闪退，暂不适配",
        "summary": "FATAL EXCEPTION: main",
    })
    restart = MagicMock()

    result = detect_aggregation_with_one_retry(
        "com.demo",
        MagicMock(return_value={"ok": True}),
        first_fields=None,
        restart_app=restart,
        initial_wait_seconds=5,
        initial_poll_seconds=1,
        sleep=lambda _seconds: None,
        runtime_check=runtime_check,
    )

    assert result["ok"] is False
    assert result["code"] == "APP_CRASHED"
    assert result["runtime"]["summary"] == "FATAL EXCEPTION: main"
    restart.assert_not_called()


def test_unsupported_attribution_is_not_written_or_submitted():
    client = MagicMock()
    fields = {
        "最终判断": "MAX聚合",
        "初始Activity": "Main",
        "归因平台": "Tenjin",
        "插屏聚合id": "inter-123",
    }

    with pytest.raises(ValueError, match="Tenjin归因，暂不适配"):
        update_asana_aggregation_notes(client, "task-1", "原描述", fields)
    assert "Tenjin归因，暂不适配" in validate_backend_fields(fields, "com.demo")
    client.tasks.update_task.assert_not_called()


def test_unsupported_attribution_can_be_persisted_by_terminal_workflow():
    client = MagicMock()
    fields = {
        "最终判断": "MAX聚合",
        "初始Activity": "Main",
        "归因平台": "SolarEngine",
        "插屏聚合id": "inter-123",
    }

    merged = update_asana_aggregation_notes(
        client,
        "task-1",
        "包名：com.demo\nGP链接：https://example.test",
        fields,
        allow_unsupported_attribution=True,
    )
    errors = validate_backend_fields(
        fields,
        "com.demo",
        allow_unsupported_attribution=True,
    )

    assert "归因平台:SolarEngine" in merged
    assert errors == []
    client.tasks.update_task.assert_called_once()
    assessment = build_aggregation_assessment(fields)
    assert assessment["auto_submit"] is True
    assert assessment["confidence"] == "不评级"
    assert assessment["policy"] == "仅提交备注并跳过回放"
    assert assessment["submit_mode"] == "note_only"


def test_unsupported_attribution_note_only_payload_clears_all_adaptation_fields():
    payload = build_backend_clear_payload(
        "com.solar.game",
        "rain",
        "归因为SolarEngine，暂不适配",
    )

    assert payload["ps"] == "归因为SolarEngine，暂不适配"
    for field in (
        "aggr_platform",
        "attribution_platform",
        "aggr_chaping_id",
        "aggr_jilishipin_id",
        "block_ps",
        "af_key",
        "manual_applovin_sdk_key",
        "activity_main_page",
        "activity_guide_page",
    ):
        assert payload[field] is None


def test_automation_comment_is_idempotent():
    client = MagicMock()
    client.stories.get_stories_for_task.return_value = [
        {"text": "【APK Tool 自动化适配：AD_REPLAY_FAILED】\n旧评论"}
    ]

    created = add_automation_comment_once(
        client, "task-1", "AD_REPLAY_FAILED", "新评论"
    )

    assert created is False
    client.stories.create_comment.assert_not_called()


def test_validates_at_least_one_ad_id():
    errors = validate_backend_fields(
        {"最终判断": "MAX聚合", "初始Activity": "Main"},
        "com.demo",
    )
    assert "插屏和激励视频聚合 ID 均为空" in errors


def test_derives_submit_endpoint_from_configured_list_endpoint():
    assert derive_backend_submit_url(
        "http://192.0.2.10/admin/gd_web/overseas/cp_adapt/list"
    ) == "http://192.0.2.10/admin/gd_web/overseas/s10_package_info"


def test_derives_list_endpoint_from_submit_endpoint():
    assert derive_backend_list_url(
        "http://192.0.2.10/admin/gd_web/overseas/s10_package_info"
    ) == "http://192.0.2.10/admin/gd_web/overseas/cp_adapt/list"


def test_builds_api_payload_with_same_mapping_as_manual_url():
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")

    assert payload == {
        "package_name": "com.demo",
        "aggr_platform": "max",
        "attribution_platform": "AppsFlyer",
        "aggr_chaping_id": "inter-1",
        "aggr_jilishipin_id": "reward-1",
        "ps": None,
        "block_ps": None,
        "af_key": "af-key-123",
        "manual_applovin_sdk_key": "sdk-key",
        "activity_main_page": "com.demo.MainActivity",
        "activity_guide_page": None,
        "user_name": "rain",
    }


def test_api_submit_posts_tokens_and_verifies_response_fields():
    session = MagicMock()
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    submit_response = MagicMock()
    submit_response.json.return_value = {
        "code": 200,
        "data": payload,
    }
    readback_response = MagicMock()
    readback_response.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [payload], "total": 1},
    }
    session.post.side_effect = [submit_response, readback_response]
    cache_response = MagicMock()
    cache_response.json.return_value = {
        "code": 200,
        "message": "success",
        "data": 1,
    }
    session.get.return_value = cache_response

    _prepend_backend_lookup(session, payload)

    result = submit_backend_via_api(
        FIELDS,
        "com.demo",
        api_url="http://192.0.2.10/admin/gd_web/overseas/cp_adapt/list",
        x_token="session-token",
        token="fixed-token",
        user_name="rain",
        readback_delay_seconds=0,
        session=session,
    )

    assert result["ok"] is True
    assert result["code"] == "BACKEND_SUBMITTED"
    assert result["backend_readback_verified"] is True
    assert result["device_verification"] == "pending_replay"
    request = session.post.call_args_list[1]
    assert request.args[0].endswith("/s10_package_info")
    assert request.kwargs["headers"]["X-Token"] == "session-token"
    assert request.kwargs["headers"]["token"] == "fixed-token"
    assert request.kwargs["json"]["package_name"] == "com.demo"
    readback_request = session.post.call_args_list[2]
    assert readback_request.args[0].endswith("/cp_adapt/list")
    assert readback_request.kwargs["json"]["package_name"] == "com.demo"
    cache_request = session.get.call_args
    assert cache_request.args[0].endswith("/a2/delete_a2_package_cache")
    assert cache_request.kwargs["params"] == {"package_name": "com.demo"}
    assert cache_request.kwargs["headers"]["X-Token"] == "session-token"



def test_inferred_replay_failure_clears_all_backend_fields_and_keeps_note():
    session = MagicMock()
    payload = build_backend_clear_payload("com.inferred.game", "rain")
    submit_response = MagicMock()
    submit_response.json.return_value = {"code": 200, "data": payload}
    readback_response = MagicMock()
    readback_response.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [payload], "total": 1},
    }
    session.post.side_effect = [submit_response, readback_response]
    cache_response = MagicMock()
    cache_response.json.return_value = {
        "code": 200,
        "message": "success",
        "data": 1,
    }
    session.get.return_value = cache_response

    _prepend_backend_lookup(session, payload)

    result = clear_backend_adaptation_via_api(
        "com.inferred.game",
        api_url="http://192.0.2.10/admin/gd_web/overseas/cp_adapt/list",
        x_token="session-token",
        token="fixed-token",
        user_name="rain",
        readback_delay_seconds=0,
        session=session,
    )

    assert result["ok"] is True
    submitted = session.post.call_args_list[1].kwargs["json"]
    assert submitted["ps"] == "未识别出聚合类型，暂不适配"
    for field in (
        "aggr_platform",
        "attribution_platform",
        "aggr_chaping_id",
        "aggr_jilishipin_id",
        "block_ps",
        "af_key",
        "manual_applovin_sdk_key",
        "activity_main_page",
        "activity_guide_page",
    ):
        assert submitted[field] is None
    session.get.assert_called_once()


def test_launch_failure_clears_only_aggregation_and_verifies_backend_readback():
    from automation_adaptation import BACKEND_AGGREGATION_FIELDS, LAUNCH_UNCONFIRMED_NOTE
    session = MagicMock()
    payload = build_backend_clear_payload("com.launch.review", note=LAUNCH_UNCONFIRMED_NOTE)
    preserved = {'attribution_platform': 'AppsFlyer', 'af_key': 'example-key',
                 'activity_main_page': 'com.launch.Main', 'activity_guide_page': 'com.launch.Guide'}
    payload.update(preserved)
    old = {**payload, 'aggr_platform': 'admob',
           'aggr_chaping_id': 'ca-app-pub-1234567890123456/1234567890',
           'aggr_jilishipin_id': 'ca-app-pub-1234567890123456/1234567891',
           'manual_applovin_sdk_key': 'old-sdk-key'}
    submitted = MagicMock()
    submitted.json.return_value = {'code': 200, 'data': payload}
    readback = MagicMock()
    readback.json.return_value = {'code': 200, 'data': {'data': [payload], 'total': 1}}
    session.post.side_effect = [submitted, readback]
    _prepend_backend_lookup(session, old)
    session.get.return_value.json.return_value = {'code': 200, 'message': 'success', 'data': 1}

    result = clear_backend_adaptation_via_api(
        'com.launch.review', api_url='http://example.test/admin/gd_web/overseas/cp_adapt/list',
        x_token='test-x-token', token='test-token', note=LAUNCH_UNCONFIRMED_NOTE,
        aggregation_only=True, readback_delay_seconds=0, session=session)

    assert result['ok'] and result['backend_readback_verified']
    written = session.post.call_args_list[1].kwargs['json']
    assert all(written[key] is None for key in BACKEND_AGGREGATION_FIELDS)
    assert {key: written[key] for key in preserved} == preserved
    assert written['ps'] == LAUNCH_UNCONFIRMED_NOTE



@pytest.mark.parametrize(
    ("result_code", "package_name", "reason"),
    [
        ("IAP_ONLY", "com.iap.game", "应用内购，无广告，加黑"),
        ("JAPANESE_PACKAGE", "com.jp.game", "日本包体，加黑"),
    ],
)
def test_precheck_blacklist_preserves_record_submits_reason_and_clears_cache(
    result_code, package_name, reason
):
    session = MagicMock()
    existing = {
        "package_name": package_name,
        "a2_open": True,
        "aggr_platform": None,
        "attribution_platform": None,
        "aggr_chaping_id": None,
        "aggr_jilishipin_id": None,
        "ps": "旧备注",
        "block_ps": None,
        "af_key": None,
        "manual_applovin_sdk_key": None,
        "activity_main_page": None,
        "activity_guide_page": None,
    }
    lookup = MagicMock()
    lookup.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [existing], "total": 1},
    }
    submitted = {
        **existing,
        "block_ps": reason,
        "a2_open": False,
        "user_name": "rain",
    }
    submit = MagicMock()
    submit.json.return_value = {"code": 200, "data": submitted}
    readback = MagicMock()
    readback.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [submitted], "total": 1},
    }
    session.post.side_effect = [lookup, submit, readback]
    cache = MagicMock()
    cache.json.return_value = {"code": 200, "message": "success", "data": 1}
    session.get.return_value = cache

    result = submit_precheck_blacklist_via_api(
        {"code": result_code, "package_name": package_name},
        api_url="http://example.test/cp_adapt/list",
        x_token="session-token",
        token="fixed-token",
        readback_delay_seconds=0,
        session=session,
    )

    assert result["ok"] is True
    assert result["code"] == "PRECHECK_BLACKLIST_SUBMITTED"
    submit_request = session.post.call_args_list[1]
    assert submit_request.args[0].endswith("/s10_package_info")
    assert submit_request.kwargs["json"]["block_ps"] == reason
    assert submit_request.kwargs["json"]["a2_open"] is False
    assert result["a2_disable_verified"] is True
    assert submit_request.kwargs["json"]["ps"] == "旧备注"
    assert session.get.call_args.kwargs["params"] == {"package_name": package_name}


@pytest.mark.parametrize("code", ["GOOGLE_LOGIN_REQUIRED", "GOOGLE_LOGIN_REVIEW", "LOGIN_ENTRY_REVIEW"])
@pytest.mark.parametrize("nested", [False, True])
def test_login_review_cannot_call_any_backend_endpoint(code, nested):
    session = MagicMock()
    result = submit_precheck_blacklist_via_api(
        {"code": "IAP_ONLY" if nested else code, "package_name": "com.google.login.game",
         "launch_result": {"code": code} if nested else {}},
        api_url="http://example.test/cp_adapt/list", x_token="x", token="fixed", session=session,
    )
    assert result["code"] == "LOGIN_REVIEW_ASANA_ONLY"
    session.post.assert_not_called()
    session.get.assert_not_called()


def test_precheck_blacklist_rejects_non_blacklist_result():
    result = submit_precheck_blacklist_via_api(
        {"code": "HAS_ADS", "package_name": "com.ads.game"},
        api_url="http://example.test/cp_adapt/list",
        x_token="x",
        token="fixed",
    )

    assert result["ok"] is False
    assert result["code"] == "PRECHECK_BLACKLIST_VALIDATION_FAILED"


def test_precheck_blacklist_finds_and_reads_back_package_on_second_page():
    session = MagicMock()
    package = "com.datemyage"
    first = [{"package_name": f"com.other.app{i}"} for i in range(999)]
    existing = {"package_name": package, "ps": "保留备注"}
    reason = "应用内购，无广告，加黑"
    submitted = {**existing, "block_ps": reason, "a2_open": False}

    def response(records, total=1074):
        r = MagicMock()
        r.json.return_value = {"code": 200, "data": {"code": 200, "data": records, "total": total}}
        return r

    submit = MagicMock()
    submit.json.return_value = {"code": 200, "data": submitted}
    session.post.side_effect = [response(first), response([existing]), submit,
                                response(first), response([submitted])]
    session.get.return_value.json.return_value = {"code": 200, "message": "success"}
    result = submit_precheck_blacklist_via_api(
        {"code": "IAP_ONLY", "package_name": package},
        api_url="http://example.test/cp_adapt/list", x_token="x", token="fixed",
        session=session, readback_attempts=1,
    )
    assert result["ok"]
    calls = session.post.call_args_list
    assert [calls[i].kwargs["json"]["page"] for i in (0, 1, 3, 4)] == [1, 2, 1, 2]
    assert calls[2].kwargs["json"]["package_name"] == package
    assert calls[2].kwargs["json"]["ps"] == "保留备注"


@pytest.mark.parametrize("case", ["rejected", "repeated_page", "missing_page", "absent"])
def test_precheck_blacklist_lookup_never_submits_on_incomplete_or_absent_result(case):
    session = MagicMock()

    def response(records, total):
        r = MagicMock()
        r.json.return_value = {"code": 200, "data": {"code": 200, "data": records, "total": total}}
        return r

    page = response([{"package_name": "com.other.app"}], 2)
    if case == "rejected":
        page.json.return_value = {"code": 401, "message": "expired"}
        session.post.side_effect = [page]
    elif case == "repeated_page":
        session.post.side_effect = [page, page]
    elif case == "missing_page":
        session.post.side_effect = [page, response([], 2)]
    else:
        session.post.side_effect = [page, response([{"package_name": "com.other.second"}], 2)]
    result = submit_precheck_blacklist_via_api(
        {"code": "IAP_ONLY", "package_name": "com.datemyage"},
        api_url="http://example.test/cp_adapt/list", x_token="x", token="fixed", session=session,
    )
    assert result["code"] == ("PRECHECK_BLACKLIST_RECORD_NOT_FOUND" if case == "absent"
                              else "PRECHECK_BLACKLIST_LOOKUP_FAILED")
    assert all(call.args[0].endswith('/cp_adapt/list') for call in session.post.call_args_list)
    session.get.assert_not_called()


def test_api_submit_rejects_response_field_mismatch():
    session = MagicMock()
    response = MagicMock()
    record = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    record["aggr_chaping_id"] = "wrong-id"
    response.json.return_value = {"code": 200, "data": record}
    session.post.return_value = response

    _prepend_backend_lookup(session, record)

    result = submit_backend_via_api(
        FIELDS,
        "com.demo",
        api_url="http://example.test/cp_adapt/list",
        x_token="x",
        token="fixed",
        session=session,
    )

    assert result["ok"] is False
    assert result["code"] == "BACKEND_VERIFY_FAILED"
    assert "aggr_chaping_id" in result["message"]
    session.get.assert_not_called()



def test_api_submit_does_not_succeed_when_cache_clear_fails():
    session = MagicMock()
    response = MagicMock()
    response.json.return_value = {
        "code": 200,
        "data": build_backend_submission_payload(FIELDS, "com.demo", "rain"),
    }
    session.post.return_value = response
    cache_response = MagicMock()
    cache_response.json.return_value = {
        "code": 500,
        "message": "failed",
        "data": 0,
    }
    session.get.return_value = cache_response

    _prepend_backend_lookup(session, build_backend_submission_payload(FIELDS, "com.demo"))

    result = submit_backend_via_api(
        FIELDS,
        "com.demo",
        api_url="http://example.test/cp_adapt/list",
        x_token="x",
        token="fixed",
        session=session,
    )

    assert result["ok"] is False
    assert result["code"] == "BACKEND_CACHE_CLEAR_REJECTED"
    assert "已提交" in result["message"]



def test_api_submit_blocks_replay_when_readback_fields_do_not_match():
    session = MagicMock()
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    submit_response = MagicMock()
    submit_response.json.return_value = {"code": 200, "data": payload}
    wrong_record = {**payload, "aggr_jilishipin_id": "stale-reward-id"}
    readback_response = MagicMock()
    readback_response.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [wrong_record], "total": 1},
    }
    session.post.side_effect = [
        submit_response,
        readback_response,
        readback_response,
        readback_response,
    ]
    cache_response = MagicMock()
    cache_response.json.return_value = {
        "code": 200,
        "message": "success",
        "data": 1,
    }
    session.get.return_value = cache_response

    _prepend_backend_lookup(session, payload)

    result = submit_backend_via_api(
        FIELDS,
        "com.demo",
        api_url="http://example.test/cp_adapt/list",
        x_token="x",
        token="fixed",
        readback_delay_seconds=0,
        session=session,
    )

    assert result["ok"] is False
    assert result["code"] == "BACKEND_READBACK_MISMATCH"
    assert result["mismatches"] == ["aggr_jilishipin_id"]
    assert session.post.call_count == 5



def test_backend_readback_finds_exact_package_on_second_page():
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    first_page = MagicMock()
    first_page.json.return_value = {
        "code": 200,
        "data": {
            "code": 200,
            "data": [{"package_name": f"com.other.{index}"} for index in range(999)],
            "total": 1007,
        },
    }
    second_page = MagicMock()
    second_page.json.return_value = {
        "code": 200,
        "data": {
            "code": 200,
            "data": [{"package_name": f"com.extra.{index}"} for index in range(4)]
            + [payload]
            + [{"package_name": f"com.extra.{index}"} for index in range(4, 7)],
            "total": 1007,
        },
    }
    session = MagicMock()
    session.post.side_effect = [first_page, second_page]

    result = verify_backend_persisted_record(
        session,
        api_url="http://example.test/cp_adapt/list",
        headers={},
        payload=payload,
        attempts=1,
        delay_seconds=0,
    )

    assert result["ok"] is True
    assert result["code"] == "BACKEND_READBACK_VERIFIED"
    assert [call.kwargs["json"]["page"] for call in session.post.call_args_list] == [1, 2]


def test_backend_readback_second_page_still_requires_field_match():
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    first_page = MagicMock()
    first_page.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [
            {"package_name": f"com.other.{index}"} for index in range(999)
        ], "total": 1000},
    }
    second_page = MagicMock()
    second_page.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [
            {**payload, "aggr_chaping_id": "wrong-id"}
        ], "total": 1000},
    }
    session = MagicMock()
    session.post.side_effect = [first_page, second_page]

    result = verify_backend_persisted_record(
        session,
        api_url="http://example.test/cp_adapt/list",
        headers={},
        payload=payload,
        attempts=1,
        delay_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "BACKEND_READBACK_MISMATCH"
    assert result["mismatches"] == ["aggr_chaping_id"]


def test_backend_readback_rejects_repeated_page_instead_of_claiming_not_found():
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    repeated_page = MagicMock()
    repeated_page.json.return_value = {
        "code": 200,
        "data": {
            "code": 200,
            "data": [{"package_name": f"com.other.{index}"} for index in range(999)],
            "total": 1007,
        },
    }
    session = MagicMock()
    session.post.return_value = repeated_page

    result = verify_backend_persisted_record(
        session,
        api_url="http://example.test/cp_adapt/list",
        headers={},
        payload=payload,
        attempts=1,
        delay_seconds=0,
    )

    assert result["ok"] is False
    assert result["code"] == "BACKEND_READBACK_PAGINATION_FAILED"
    assert session.post.call_count == 2


def test_backend_readback_rejects_missing_page_when_total_says_more():
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    first_page = MagicMock()
    first_page.json.return_value = {
        "code": 200,
        "data": {
            "code": 200,
            "data": [{"package_name": f"com.other.{index}"} for index in range(999)],
            "total": 1007,
        },
    }
    empty_second_page = MagicMock()
    empty_second_page.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [], "total": 1007},
    }
    session = MagicMock()
    session.post.side_effect = [first_page, empty_second_page]

    result = verify_backend_persisted_record(
        session,
        api_url="http://example.test/cp_adapt/list",
        headers={},
        payload=payload,
        attempts=1,
        delay_seconds=0,
    )

    assert result["code"] == "BACKEND_READBACK_PAGINATION_FAILED"


def test_backend_readback_checks_all_pages_before_not_found():
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    first_page = MagicMock()
    first_page.json.return_value = {
        "code": 200,
        "data": {
            "code": 200,
            "data": [{"package_name": f"com.other.{index}"} for index in range(999)],
            "total": 1000,
        },
    }
    second_page = MagicMock()
    second_page.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [{"package_name": "com.not-target"}], "total": 1000},
    }
    session = MagicMock()
    session.post.side_effect = [first_page, second_page]

    result = verify_backend_persisted_record(
        session,
        api_url="http://example.test/cp_adapt/list",
        headers={},
        payload=payload,
        attempts=1,
        delay_seconds=0,
    )

    assert result["code"] == "BACKEND_READBACK_NOT_FOUND"
    assert "已检查 2 页" in result["message"]


def test_api_submit_succeeds_when_persisted_record_is_on_second_page():
    payload = build_backend_submission_payload(FIELDS, "com.demo", "rain")
    submit_response = MagicMock()
    submit_response.json.return_value = {"code": 200, "data": payload}
    first_page = MagicMock()
    first_page.json.return_value = {
        "code": 200,
        "data": {
            "code": 200,
            "data": [{"package_name": f"com.other.{index}"} for index in range(999)],
            "total": 1000,
        },
    }
    second_page = MagicMock()
    second_page.json.return_value = {
        "code": 200,
        "data": {"code": 200, "data": [payload], "total": 1000},
    }
    cache_response = MagicMock()
    cache_response.json.return_value = {"code": 200, "message": "success", "data": 1}
    session = MagicMock()
    session.post.side_effect = [submit_response, first_page, second_page]
    session.get.return_value = cache_response

    _prepend_backend_lookup(session, payload)

    result = submit_backend_via_api(
        FIELDS,
        "com.demo",
        api_url="http://example.test/cp_adapt/list",
        x_token="x",
        token="fixed",
        session=session,
        readback_delay_seconds=0,
    )

    assert result["ok"] is True
    assert result["backend_readback_verified"] is True
    assert [call.kwargs["json"]["page"] for call in session.post.call_args_list[2:]] == [1, 2]



def test_placeholder_ad_ids_are_not_treated_as_real_parameters():
    errors = validate_backend_fields(
        {
            "最终判断": "MAX聚合",
            "初始Activity": "Main",
            "插屏聚合id": "未找到",
            "激励视频聚合id": "N/A",
        },
        "com.demo",
    )

    assert "插屏和激励视频聚合 ID 均为空" in errors


def test_chrome_script_contains_url_and_submit_action():
    script = build_chrome_submit_script(
        "http://example.test/?a=1",
        wait_seconds=20,
        expected_package="com.demo",
    )

    assert "http://example.test/?a=1" in script
    assert "提交" in script
    assert "submitted" in script
    assert "make new tab" in script
    assert "execute targetTab javascript" in script
    assert "com.demo" in script
    assert "set URL of active tab" not in script


@patch("automation_adaptation.subprocess.Popen")
@patch("automation_adaptation.subprocess.run")
def test_auto_submit_reports_success(mock_run, mock_popen):
    mock_run.return_value = MagicMock(stdout="Darwin\n", returncode=0)
    process = MagicMock()
    process.poll.return_value = 0
    process.communicate.return_value = ("submitted\n", "")
    process.returncode = 0
    process.args = ["osascript"]
    mock_popen.return_value = process

    result = auto_submit_backend_url(FIELDS, "com.demo", wait_seconds=20)

    assert result["ok"] is True
    assert result["code"] == "BACKEND_SUBMITTED"


@patch("automation_adaptation.subprocess.Popen")
@patch("automation_adaptation.subprocess.run")
def test_auto_submit_can_be_stopped(mock_run, mock_popen):
    import threading

    mock_run.return_value = MagicMock(stdout="Darwin\n", returncode=0)
    process = MagicMock()
    process.poll.return_value = None
    process.wait.return_value = 0
    mock_popen.return_value = process
    stopped = threading.Event()
    stopped.set()

    result = auto_submit_backend_url(
        FIELDS, "com.demo", wait_seconds=20, stop_event=stopped
    )

    assert result["code"] == "USER_STOPPED"
    process.terminate.assert_called_once()


@pytest.mark.parametrize(
    ("page_text", "expected"),
    [
        ("Rated 3+ 50,000+ downloads", (50000, "50,000+")),
        (
            '<div class="ClM7O">1K+</div><div class="g1rdde">Downloads</div>',
            (1000, "1K+"),
        ),
        (
            '<div class="ClM7O">0+</div><div class="g1rdde">Downloads</div>',
            (0, "0+"),
        ),
        ("1.5M+ installs", (1500000, "1.5M+")),
    ],
)
def test_parses_google_play_download_bucket(page_text, expected):
    from automation_adaptation import parse_google_play_install_count

    assert parse_google_play_install_count(page_text) == expected


def test_fetches_google_play_download_bucket_from_official_page():
    from automation_adaptation import fetch_google_play_install_count

    response = MagicMock(text="App details 10,000+ Downloads")
    response.raise_for_status.return_value = None
    session = MagicMock()
    session.get.return_value = response

    result = fetch_google_play_install_count(
        "com.example.game", session=session
    )

    assert result["ok"] is True
    assert result["installs"] == 10000
    assert result["display"] == "10,000+"
    assert "play.google.com/store/apps/details?id=com.example.game" in result["url"]


def test_fetches_google_play_download_bucket_through_configured_proxy():
    from automation_adaptation import fetch_google_play_install_count

    response = MagicMock(text="App details 500+ Downloads")
    session = MagicMock()
    session.get.return_value = response

    result = fetch_google_play_install_count(
        "com.example.game", session=session, proxy_url="http://127.0.0.1:7897"
    )

    assert result["ok"] is True
    assert result["installs"] == 500
    assert session.get.call_args.kwargs["proxies"] == {
        "http": "http://127.0.0.1:7897",
        "https": "http://127.0.0.1:7897",
    }


@pytest.mark.parametrize(
    ("fields", "expected_code"),
    [
        (
            {
                "最终判断": "",
                "归因平台": "AppsFlyer",
                "_google_play_installs": 50000,
                "_google_play_installs_text": "50,000+",
            },
            "SUSPECTED_WHITE_PACKAGE",
        ),
        (
            {
                "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                "最终判断": "MAX聚合",
                "归因平台": "Adjust",
                "插屏聚合id": "",
                "激励视频聚合id": "",
                "_google_play_installs": 99999,
                "_google_play_installs_text": "50,000+",
            },
            "AD_IDS_EMPTY",
        ),
        (
            {
                "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
                "最终判断": "MAX聚合",
                "归因平台": "Adjust",
                "插屏聚合id": "",
                "激励视频聚合id": "",
                "_google_play_installs": 100000,
                "_google_play_installs_text": "100,000+",
            },
            "AD_IDS_EMPTY",
        ),
    ],
)
def test_low_download_white_package_rule(fields, expected_code):
    assert detection_field_issue(fields)[0] == expected_code


@pytest.mark.parametrize("installs,expected", [(100000, True), (160000, True), (179999, True), (180000, False), (500000, False)])
def test_white_package_180k_boundary(installs, expected):
    fields = {"最终判断": "未检测到主要聚合平台", "归因平台": "Adjust", "_google_play_installs": installs}
    assert (detection_field_issue(fields)[0] == "SUSPECTED_WHITE_PACKAGE") is expected
    # Install count alone never turns a complete mediation result into white.
    complete_fields = {"SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}], "最终判断": "MAX聚合", "归因平台": "Adjust", "_google_play_installs": installs, "插屏聚合id": "inter-123"}
    assert detection_field_issue(complete_fields) is None


def test_suspected_white_package_uses_canonical_conclusion():
    fields = {
        "最终判断": "未检测到主要聚合平台",
        "归因平台": "Adjust",
        "_google_play_installs": 10000,
        "_google_play_installs_text": "10,000+",
    }

    assert detection_field_issue(fields) == (
        "SUSPECTED_WHITE_PACKAGE",
        "疑似白包，暂不适配\nGoogle Play 下载量10,000+，且未发现可用聚合线索",
    )


def test_explicit_max_without_ids_is_not_mislabeled_white_package():
    fields = {
        "SDK列表": [{"名称": "AppLovin", "key": "test-sdk-key"}],
        "最终判断": "MAX聚合",
        "归因平台": "Adjust",
        "插屏聚合id": "",
        "激励视频聚合id": "",
        "_google_play_installs": 10000,
        "_google_play_installs_text": "10,000+",
    }

    assessment = build_aggregation_assessment(fields)

    assert assessment["terminal_outcome"] == ""
    assert assessment["auto_submit"] is False
    assert detection_field_issue(fields)[0] == "AD_IDS_EMPTY"
    assert "Google Play下载量:10,000+" in format_aggregation_fields(fields)


def test_low_install_with_ad_id_or_sdk_key_is_not_called_white_package():
    base = {
        "最终判断": "",
        "归因平台": "Adjust",
        "_google_play_installs": 500,
    }
    with_id = dict(base, **{"插屏聚合id": "inter-123"})
    with_sdk_key = dict(base, **{"AppLovin SDK Key": "valid-sdk-key"})

    assert detection_field_issue(with_id)[0] == "AGGREGATION_RESULT_INCOMPLETE"
    assert detection_field_issue(with_sdk_key)[0] == "AGGREGATION_RESULT_INCOMPLETE"


@pytest.mark.parametrize(
    "extra,expected_code",
    [
        ({}, "SUSPECTED_WHITE_PACKAGE"),
        ({"_google_play_installs": 180000}, "AGGREGATION_TYPE_EMPTY"),
        ({"_google_play_installs": None}, "AGGREGATION_TYPE_EMPTY"),
        ({"插屏聚合id": "real-interstitial"}, "AGGREGATION_RESULT_INCOMPLETE"),
        ({"AppLovin SDK Key": "real-key"}, "AGGREGATION_RESULT_INCOMPLETE"),
        ({"_aggregation_evidence_conflict": "平台冲突"}, "AGGREGATION_RESULT_INCOMPLETE"),
    ],
)
def test_rejected_symbolic_ids_do_not_veto_white_package_rule(extra, expected_code):
    from adb_pusher import parse_autodetector_fields

    fields = parse_autodetector_fields([
        "ZGSDK.AutoDetector: 最终判断: 未检测到主要聚合平台",
        "ZGSDK.AutoDetector: 初始页面Activity: com.wise.rare.fly.crane.MainActivity",
        "ZGSDK.AutoDetector: 应用类型: Native",
        "ZGSDK.AutoDetector: AppLovin:",
        "ZGSDK.AutoDetector: SDK Key: 未找到",
        "ZGSDK.AutoDetector: IronSource:",
        "ZGSDK.AutoDetector: 激励视频聚合id: video",
        "ZGSDK.AutoDetector: 插屏聚合id: inter",
        "ZGSDK.AutoDetector: 归因平台: [AppsFlyer, Adjust]",
        "ZGSDK.AutoDetector: 日志分析:",
    ])
    apply_aggregation_type_fallback(fields)
    fields.update(_google_play_installs=1000, _google_play_installs_text="1K+")
    fields.update(extra)

    assert fields["_symbolic_ad_ids_rejected"]
    assert not has_aggregation_type(fields)
    assert not fields.get("_aggregation_type_inferred")
    assert detection_field_issue(fields)[0] == expected_code


@pytest.mark.parametrize("installs,expected", [(10000, "SUSPECTED_WHITE_PACKAGE"), (180000, "AGGREGATION_RESULT_INCOMPLETE")])
def test_failed_symbolic_ironsource_replay_rechecks_white_despite_sdk_key(installs, expected):
    fields = {
        "最终判断": "",
        "归因平台": "Adjust",
        "SDK列表": [{"名称": "AppLovin", "key": "present-sdk-key"}],
        "插屏聚合id": "",
        "激励视频聚合id": "",
        "_google_play_installs": installs,
        "_inferred_ironsource_failed_replay_code": "REPLAY_NOT_TRIGGERED",
    }
    assert detection_field_issue(fields)[0] == expected
    assert fields["SDK列表"][0]["key"] == "present-sdk-key"
    fields["最终判断"] = "MAX聚合"
    assert detection_field_issue(fields)[0] == "AD_IDS_EMPTY"


def test_environment_failure_does_not_bypass_sdk_evidence_for_white_package():
    fields = {
        "最终判断": "", "归因平台": "Adjust",
        "AppLovin SDK Key": "present-sdk-key",
        "_google_play_installs": 10000,
        "_inferred_ironsource_failed_replay_code": "LOGCAT_ENDED",
    }
    assert detection_field_issue(fields)[0] == "AGGREGATION_RESULT_INCOMPLETE"


def test_asana_update_allows_missing_aggregation_for_white_package_terminal():
    client = MagicMock()
    fields = {
        "最终判断": "",
        "归因平台": "AppsFlyer",
        "_google_play_installs": 10000,
        "_google_play_installs_text": "10,000+",
    }

    merged = update_asana_aggregation_notes(
        client,
        "task-1",
        "包名：com.example.game\nGP链接： https://play.google.com/test",
        fields,
        allow_unsupported_attribution=True,
        allow_missing_aggregation=True,
        terminal_note="疑似白包，暂不适配",
    )

    assert "适配结论:疑似白包，暂不适配" in merged
    client.tasks.update_task.assert_called_once()


def test_tradplus_app_id_alone_is_partial_evidence_not_a_platform_verdict():
    fields = {"TradPlus APP ID": "tp-app", "归因平台": "Adjust"}
    assert detection_field_issue(fields)[0] == "AGGREGATION_RESULT_INCOMPLETE"
    assessment = build_aggregation_assessment(fields)
    assert assessment["confidence"] == "低"
    assert assessment["auto_submit"] is False


@pytest.fixture(autouse=True)
def isolate_backend_journal(tmp_path, monkeypatch):
    monkeypatch.setattr("backend_write_guard.ROOT", tmp_path / "backend_history")


def _prepend_backend_lookup(session, payload):
    response = MagicMock()
    response.json.return_value = {"code": 200, "data": {"data": [{**payload, "ps": None, "block_ps": None}], "total": 1}}
    existing = list(session.post.side_effect) if session.post.side_effect is not None else [session.post.return_value] * 10
    session.post.side_effect = [response] + existing
