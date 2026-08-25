from core import ledger


def test_selection_roundtrip(tmp_path):
    ledger.set_selected(tmp_path, [{"display_name": "张三", "selected": True}])
    sel = ledger.get_selected(tmp_path)
    assert len(sel) == 1 and sel[0]["display_name"] == "张三"


def test_merge_consumer_contacts(tmp_path):
    stats = ledger.merge_consumer_contacts(tmp_path, [{"name": "李四", "streak": "🔥 81"}])
    assert stats["total"] == 1
    entries = ledger.load_ledger(tmp_path)
    assert entries[0]["display_name"] == "李四"
    assert entries[0]["streak_days"] == 81


def test_merge_consumer_contacts_removes_stale(tmp_path):
    """全量覆盖：换 state.json 后旧联系人直接删除，不留残留。"""
    # 第一次同步：添加 张三、李四
    ledger.merge_consumer_contacts(tmp_path, [
        {"name": "张三", "streak": "🔥 5"},
        {"name": "李四", "streak": "🔥 10"},
    ])
    assert len(ledger.load_ledger(tmp_path)) == 2

    # 第二次同步：只有 李四（模拟换了 state.json，聊天列表变了）
    stats = ledger.merge_consumer_contacts(tmp_path, [{"name": "李四", "streak": "🔥 11"}])
    entries = ledger.load_ledger(tmp_path)
    names = [e["display_name"] for e in entries]
    assert "张三" not in names, "张三应该被全量覆盖清理"
    assert "李四" in names
    assert stats["removed"] == 1
    assert stats["total"] == 1


def test_merge_consumer_contacts_full_overwrite_with_sent_history(tmp_path):
    """全量覆盖：即使有发送记录的旧 consumer 联系人也一并删除。"""
    ledger.merge_consumer_contacts(tmp_path, [{"name": "张三", "streak": "🔥 5"}])
    # 模拟发送过消息
    entries = ledger.load_ledger(tmp_path)
    entries[0]["last_sent_at"] = "2026-01-01T00:00:00+00:00"
    ledger._save(tmp_path, entries)

    # 再次同步，张三不在列表中 → 全量覆盖，直接删除
    stats = ledger.merge_consumer_contacts(tmp_path, [{"name": "李四", "streak": ""}])
    entries = ledger.load_ledger(tmp_path)
    names = [e["display_name"] for e in entries]
    assert "张三" not in names, "全量覆盖模式下旧联系人应被删除"
    assert "李四" in names
    assert stats["removed"] == 1
    assert stats["total"] == 1


def test_ledger_isolated_between_users(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    ledger.set_selected(a, [{"display_name": "甲", "selected": True}])
    ledger.set_selected(b, [{"display_name": "乙", "selected": True}])
    assert [e["display_name"] for e in ledger.get_selected(a)] == ["甲"]
    assert [e["display_name"] for e in ledger.get_selected(b)] == ["乙"]
