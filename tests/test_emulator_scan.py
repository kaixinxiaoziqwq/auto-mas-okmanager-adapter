from ok_manager_adapter.emulator_scan import parse_ldplayer_instances, parse_mumu_instances


MUMU = {
    "id": r"e:\game\mumu\nx_main\mumumanager.exe",
    "type": "MuMu",
    "brand": "MuMu模拟器",
    "manager_path": r"E:\Game\MuMu\nx_main\MuMuManager.exe",
}

LD = {
    "id": r"e:\game\ld\ldconsole.exe",
    "type": "LDPlayer",
    "brand": "雷电模拟器",
    "manager_path": r"E:\Game\LD\ldconsole.exe",
}


def test_parse_mumu_single_object_and_inferred_adb():
    raw = '{"index":"0","name":"MuMu模拟器12","is_android_started":false,"is_process_started":false}'
    instances = parse_mumu_instances(MUMU, raw)
    assert len(instances) == 1
    item = instances[0]
    assert item["key"] == MUMU["id"] + "::0"
    assert item["label"] == "MuMu模拟器 #0（MuMu模拟器12）"
    assert item["short_label"] == "MuMu模拟器 #0"
    assert item["status"] == "offline"
    assert item["adb_address"] == "127.0.0.1:5555"
    assert item["adb_inferred"] is True


def test_parse_mumu_map_with_log_noise_and_explicit_adb():
    raw = "\n".join(
        [
            "add record:{\"noise\": true}",
            '{"0":{"index":0,"name":"MuMu安卓设备","is_android_started":true,"is_process_started":true,"adb_host_ip":"127.0.0.1","adb_port":16416},',
            ' "2":{"index":"2","name":"小号","is_android_started":false,"is_process_started":true}}',
        ]
    )
    instances = parse_mumu_instances(MUMU, raw)
    assert [item["index"] for item in instances] == ["0", "2"]
    assert [item["status"] for item in instances] == ["online", "starting"]
    assert instances[0]["adb_address"] == "127.0.0.1:16416"
    assert instances[0]["adb_inferred"] is False
    assert instances[1]["adb_address"] == "127.0.0.1:5559"
    assert instances[1]["adb_inferred"] is True


def test_parse_mumu_returns_empty_when_no_json_instances():
    assert parse_mumu_instances(MUMU, "") == []
    assert parse_mumu_instances(MUMU, "MuMuManager error") == []
    assert parse_mumu_instances(MUMU, '{"index":0}') == []


def test_parse_ldplayer_list2_rows():
    raw = "\n".join(
        [
            "0,雷电模拟器,1,0,1,0,0,1280,720,0",
            "2,小号,0,0,0,0,0,1920,1080,0,123,extra",
            "garbage,line",
            "1,雷电模拟器9,0,0,2,0,0,0,0,0",
        ]
    )
    instances = parse_ldplayer_instances(LD, raw)
    assert [item["index"] for item in instances] == ["0", "1", "2"]
    assert [item["status"] for item in instances] == ["online", "starting", "offline"]
    assert instances[0]["name"] == "雷电模拟器"
    assert instances[0]["label"] == "雷电模拟器 #0（雷电模拟器）"
    assert instances[0]["adb_address"] == "emulator-5554"
    assert instances[1]["key"] == LD["id"] + "::1"
    assert instances[1]["adb_address"] == "emulator-5556"
    assert instances[2]["name"] == "小号"
    assert instances[2]["adb_address"] == "emulator-5558"
