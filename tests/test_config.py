"""配置迁移与持久化测试：旧高度偏置绝不继承。"""

from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qgc_agent.config import AppConfig, ConfigError, ConfigService, LinkConfig  # noqa: E402
from qgc_agent import netctl  # noqa: E402


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "config.json")
        legacy = {
            "px4/ip": "127.0.0.5",
            "px4/port": 18600,
            "qgc/port": 14555,
            "relay/port": 14560,
            "relay/upstream": 14562,
            "rule/offset": 10.0,
            "rule/modify": True,
            "sim/script": "/tmp/start.sh",
            "log/verbose": True,
        }
        service = ConfigService(path, legacy_reader=lambda: legacy)
        config = service.load()
        assert config.link.px4_addresses == ["127.0.0.5"]
        assert config.link.px4_port == 18600
        assert config.link.qgc_port == 14555
        assert config.demo.modify is False, "旧 rule/modify=true 不应继承"
        assert config.demo.offset == 0.0, "旧 +10 m 偏置不应继承"
        assert config.migrated_from_qsettings is True
        assert "强制关闭" in config.migration_message
        assert config.sim_script == "/tmp/start.sh"
        assert config.verbose is True
        print("  旧 QSettings 迁移：端口保留、高度偏置强制关闭 ✅")

        with open(path, "r", encoding="utf-8") as fh:
            stored = json.load(fh)
        assert stored["schema_version"] == 2
        assert stored["demo"]["modify"] is False
        assert stored["demo"]["offset"] == 0.0
        mode = os.stat(path).st_mode & 0o777
        assert mode == 0o600, oct(mode)
        print("  schema_version=2、默认关闭演示、配置文件 0600 ✅")

        # 重新加载
        service2 = ConfigService(path, legacy_reader=lambda: None)
        loaded = service2.load()
        assert loaded.link.px4_port == 18600
        assert loaded.demo.modify is False
        print("  重启恢复配置一致 ✅")

        # 显式演示
        loaded.demo.modify = True
        loaded.demo.offset = 3.0
        service2.save(loaded)
        again = ConfigService(path).load()
        assert again.demo.modify is True and again.demo.offset == 3.0
        print("  显式启用演示可持久化 ✅")

        # 非法配置
        bad = AppConfig(link=LinkConfig(px4_addresses=["not-an-ip"]))
        try:
            bad.validate()
        except ConfigError:
            pass
        else:
            raise AssertionError("非法 IPv4 应被拒绝")

        same = LinkConfig(px4_addresses=["127.0.0.1"], px4_port=14550,
                          qgc_addresses=["127.0.0.1"], qgc_port=14550)
        try:
            same.validate()
        except ConfigError:
            pass
        else:
            raise AssertionError("相同地址+端口应被拒绝")
        print("  非法地址/冲突元组被拒绝 ✅")

        # Real Qt persistence, isolated from this user's actual QSettings.
        from PyQt5.QtCore import QSettings
        QSettings.setPath(QSettings.NativeFormat, QSettings.UserScope, tmp + '/qt')
        settings = QSettings('QGC-Agent', 'qgc-agent')
        settings.setValue('rule/modify', True)
        settings.setValue('rule/offset', 10.0)
        settings.setValue('px4/port', 18620)
        settings.sync()
        migrated = ConfigService(tmp + '/real-qt/config.json').load()
        assert migrated.link.px4_port == 18620
        assert not migrated.demo.modify and migrated.demo.offset == 0
        print('  真实 QSettings 读取迁移：旧启用/+10m清除，端口保留 ✅')

    # 密钥解析
    os.environ["QGC_AGENT_TEST_KEY"] = "sk-test-secret"
    from qgc_agent.config import ApiConfig
    api = ApiConfig(secret_ref="env:QGC_AGENT_TEST_KEY")
    assert api.resolve_key() == "sk-test-secret"
    assert "sk-test" not in json.dumps(config.to_dict())
    print("  密钥仅通过 secret_ref 解析，不进入配置导出 ✅")

    # ss exposes bound sockets as UNCONN and connected UDP sockets as ESTAB.
    # Both must remain hints; candidate discovery never changes user settings.
    ss_sample = (
        "State  Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n"
        "UNCONN 0      0      0.0.0.0:14550      0.0.0.0:* users:((\"QGroundControl\",pid=10,fd=3))\n"
        "ESTAB  0      0      127.0.0.1:18570    127.0.0.2:14550 users:((\"px4\",pid=11,fd=4))\n"
    )
    original_run = netctl._run
    seen_commands = []
    def sample_run(argv, timeout=5.0):
        seen_commands.append(argv)
        return ss_sample if argv[:2] == ["ss", "-u4anp"] else ""
    netctl._run = sample_run
    try:
        candidates = netctl.detect_candidates()
    finally:
        netctl._run = original_run
    assert ["ss", "-u4anp"] in seen_commands, seen_commands
    assert {(item["role"], item["address"], item["port"])
            for item in candidates} == {
                ("qgc", "0.0.0.0", 14550), ("px4", "127.0.0.1", 18570)
            }, candidates
    assert any("ESTAB" in item["evidence"] for item in candidates)
    explicit = LinkConfig(px4_addresses=["192.0.2.20"], px4_port=18570,
                          qgc_addresses=["192.0.2.10"], qgc_port=14550)
    before = explicit.to_dict()
    netctl.detect_candidates()
    assert explicit.to_dict() == before
    print("  UDP 监听与已连接 socket 均显示为候选，显式端点配置保持不变 ✅")
    print("配置测试全部通过 ✅")


if __name__ == "__main__":
    main()
