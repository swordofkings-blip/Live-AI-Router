"""
@title Stage 2.5 Session Buffer 受け入れテスト (tests/test_session_buffer.py)
@description
  1. 単体テスト: 保存 → 物理立て直し検出（経路A/B）→ 復元パケット生成（予算・pinned・作業状態・直近・意味検索・24h期限切れ・RAG共存・Stage1タグ化前提）
  2. 模擬立て直しシナリオ: 「MODULE_ALPHAではなくMODULE_BETAを頼んだ」→ 物理立て直し → 「さっき頼んだのはどっち？」で B が復元されること
  3. fail-open テスト: Embedding 無効化・第一候補失敗→フォールバック・全Embedding失敗でも会話が止まらず a+b+c で継続すること
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROUTER_DIR = Path(__file__).resolve().parent.parent
if str(ROUTER_DIR) not in sys.path:
    sys.path.insert(0, str(ROUTER_DIR))

from live_backend import _compact_turns
from irodori_say import is_background_request
from secure_tags import SecureTagger
from session_buffer import SessionBuffer, inject_restore_packet_into_messages


def _fake_embed_vector(text: str) -> list[float]:
    """テスト用の決定論的4次元擬似ベクトル（キーワード軸でコサイン類似度を再現）。"""
    t = text.lower()
    return [
        1.0 if ("alpha" in t or "beta" in t or "頼んだ" in t or "どっち" in t) else 0.05,
        1.0 if ("deploy" in t or "デプロイ" in t or "手順" in t) else 0.05,
        1.0 if ("cache" in t or "キャッシュ" in t or "redis" in t) else 0.05,
        1.0 if ("test" in t or "テスト" in t or "検証" in t) else 0.05,
    ]


class TestSessionBuffer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "session_buffer.db"
        self.sb = SessionBuffer(self.db_path)
        self.base_cfg = {
            "enabled": True,
            "embedding_enabled": True,
            "primary_embed_model": "models/gemini-embedding-2",
            "fallback_embed_model": "models/gemini-embedding-001",
            "embed_timeout_sec": 2.0,
            "max_restore_chars": 3200,
            "recent_turns": 6,
            "semantic_top_k": 5,
            "min_similarity": 0.35,
            "expire_hours": 24,
            "archive_retention_days": 7,
            "fallback_idle_minutes": 30,
            "resume_expired_hint": True,
        }

    def tearDown(self) -> None:
        self.sb.close()
        self._tmp.cleanup()

    def test_01_save_detect_reset_and_restore_packet_full(self) -> None:
        """受け入れテスト1: 保存 → 物理立て直し検出 → 復元パケット生成（a/b/c/d・予算・非対称タスク種別・ログ安全性）。"""
        embed_calls: list[tuple[str, str]] = []

        def fake_call(api_key: str, model: str, text: str, task_type: str, timeout_sec: float) -> list[float]:
            embed_calls.append((model, task_type))
            return _fake_embed_vector(text)

        self.sb._call_embed_api = fake_call  # type: ignore[method-assign]
        t0 = 1_700_000_000.0
        headers = {"X-Hermes-Session-Id": "sess-unit-01", "X-Hermes-Profile": "default"}

        # 複数ターンを蓄積（ツール状態・訂正・過去トピックを含む）
        m1 = [{"role": "user", "content": "キャッシュ設定(cache)とデプロイ(deploy)の手順を整理して"}]
        r1 = self.sb.prepare_turn(m1, self.base_cfg, "dummy-key", headers=headers, now_ts=t0, sync_embed=True)
        self.assertFalse(r1.physical_reset)
        self.sb.record_assistant_reply(r1.session_id, "キャッシュとデプロイ手順の整理を始めます。", self.base_cfg, "dummy-key", now_ts=t0 + 2, sync_embed=True)

        # ツール実行ありのターン（write_file 成功 + skill_manage 失敗）
        m2 = m1 + [
            {"role": "assistant", "content": "キャッシュとデプロイ手順の整理を始めます。"},
            {"role": "user", "content": "いや、デプロイではなくテスト手順を優先にして進めて"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "write_file", "arguments": json.dumps({"path": "E:/tmp/sample.py"})}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "write_file", "content": json.dumps({"bytes_written": 120, "resolved_path": "E:\\tmp\\sample.py"})},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c2", "function": {"name": "skill_manage", "arguments": json.dumps({"name": "demo"})}}]},
            {"role": "tool", "tool_call_id": "c2", "name": "skill_manage", "content": json.dumps({"success": False, "error": "content is required"})},
        ]
        r2 = self.sb.prepare_turn(m2, self.base_cfg, "dummy-key", headers=headers, now_ts=t0 + 60, sync_embed=True)
        self.assertFalse(r2.physical_reset)
        self.sb.record_assistant_reply(r2.session_id, "テスト手順優先に切り替えます。", self.base_cfg, "dummy-key", now_ts=t0 + 65, sync_embed=True)

        # 追加ターンを積んで最初の cache ターンを直近6件の外へ押し出す
        hist = [
            {"role": "user", "content": "キャッシュ設定(cache)とデプロイ(deploy)の手順を整理して"},
            {"role": "assistant", "content": "キャッシュとデプロイ手順の整理を始めます。"},
            {"role": "user", "content": "いや、デプロイではなくテスト手順を優先にして進めて"},
            {"role": "assistant", "content": "テスト手順優先に切り替えます。"},
        ]
        for idx in range(4):
            hist.append({"role": "user", "content": f"確認ターン{idx}: 進捗を箇条書きで教えて"})
            r_mid = self.sb.prepare_turn(hist, self.base_cfg, "dummy-key", headers=headers, now_ts=t0 + 120 + idx * 20, sync_embed=True)
            hist.append({"role": "assistant", "content": f"確認ターン{idx}への回答です。"})
            self.sb.record_assistant_reply(r_mid.session_id, f"確認ターン{idx}への回答です。", self.base_cfg, "dummy-key", now_ts=t0 + 125 + idx * 20, sync_embed=True)

        # 物理セッション立て直しを模擬（8分経過後、1メッセージだけの新規物理リクエストが来る）
        log_buf = io.StringIO()
        with contextlib.redirect_stdout(log_buf):
            r_reset = self.sb.prepare_turn(
                [{"role": "user", "content": "さっきのキャッシュ(cache)とデプロイ(deploy)の件はどうなった？"}],
                self.base_cfg,
                "dummy-key",
                headers=headers,
                now_ts=t0 + 500,
                sync_embed=True,
            )

        self.assertTrue(r_reset.physical_reset)
        self.assertGreater(r_reset.injected_chars, 0)
        self.assertLessEqual(r_reset.injected_chars, self.base_cfg["max_restore_chars"])
        # a. pinned, b. 作業状態, c. 直近, d. 意味検索 が揃っていること
        self.assertIn("確定・訂正事項 (pinned", r_reset.restore_packet)
        self.assertIn("デプロイではなくテスト手順を優先", r_reset.restore_packet)
        self.assertIn("作業状態スナップショット", r_reset.restore_packet)
        self.assertIn("completed:", r_reset.restore_packet)
        self.assertIn("failed:", r_reset.restore_packet)
        self.assertIn("直近の会話", r_reset.restore_packet)
        self.assertGreaterEqual(r_reset.semantic_hits, 1)
        self.assertIn("関連する過去発言（意味検索）", r_reset.restore_packet)
        # 非対称 Embedding (RETRIEVAL_DOCUMENT + RETRIEVAL_QUERY) が使われていること
        task_types = {tt for _, tt in embed_calls}
        self.assertIn("RETRIEVAL_DOCUMENT", task_types)
        self.assertIn("RETRIEVAL_QUERY", task_types)
        # ログには注入字数と検索ヒット件数のみ含まれ、会話本文が含まれないこと
        logs = log_buf.getvalue()
        self.assertIn("injected_chars=", logs)
        self.assertIn("semantic_hits=", logs)
        self.assertNotIn("デプロイではなく", logs)

    def test_02_correction_survives_physical_rebuild_scenario(self) -> None:
        """受け入れテスト2: 「MODULE_ALPHAではなくMODULE_BETAを頼んだ」→ 立て直し → 「さっき頼んだのはどっち？」で B が復元されること。"""
        self.sb._call_embed_api = lambda k, m, txt, tt, to: _fake_embed_vector(txt)  # type: ignore[method-assign]
        t0 = 1_700_001_000.0
        # ヘッダなし（フォールバック：同一プロファイル＋30分以内）で検証
        m1 = [{"role": "user", "content": "最初に MODULE_ALPHA の調査をお願いしたい"}]
        r1 = self.sb.prepare_turn(m1, self.base_cfg, "dummy-key", now_ts=t0, sync_embed=True)
        self.sb.record_assistant_reply(r1.session_id, "MODULE_ALPHA の調査を受け付けました。", self.base_cfg, "dummy-key", now_ts=t0 + 5, sync_embed=True)

        # 訂正ターン（pinned 検出される）
        m2 = [
            {"role": "user", "content": "最初に MODULE_ALPHA の調査をお願いしたい"},
            {"role": "assistant", "content": "MODULE_ALPHA の調査を受け付けました。"},
            {"role": "user", "content": "違う、MODULE_ALPHAではなくMODULE_BETAを頼んだんだよ"},
        ]
        r2 = self.sb.prepare_turn(m2, self.base_cfg, "dummy-key", now_ts=t0 + 60, sync_embed=True)
        self.assertEqual(r2.session_id, r1.session_id)
        self.sb.record_assistant_reply(r2.session_id, "失礼しました、MODULE_BETA に切り替えます。", self.base_cfg, "dummy-key", now_ts=t0 + 65, sync_embed=True)

        # 8分後の物理立て直し（経路 A: クライアント履歴がリセットされて1発話だけ届く）
        m_after = [{"role": "user", "content": "さっき頼んだのはどっち？"}]
        r3 = self.sb.prepare_turn(m_after, self.base_cfg, "dummy-key", now_ts=t0 + 540, sync_embed=True)
        self.assertEqual(r3.session_id, r1.session_id)
        self.assertTrue(r3.physical_reset)
        self.assertIn("MODULE_ALPHAではなくMODULE_BETAを頼んだ", r3.restore_packet)

        injected = inject_restore_packet_into_messages(m_after, r3.restore_packet)
        self.assertEqual(injected[0]["role"], "system")
        self.assertIn("MODULE_BETA", injected[0]["content"])

        # 経路 B（Live WS 再接続の _compact_turns 注入）も確認
        r_ws = self.sb.prepare_turn(
            m2 + [{"role": "assistant", "content": "失礼しました、MODULE_BETA に切り替えます。"}, {"role": "user", "content": "さっき頼んだのはどっち？"}],
            self.base_cfg,
            "dummy-key",
            now_ts=t0 + 560,
            sync_embed=True,
        )
        ws_pkt = self.sb.build_packet_for_ws_reconnect(r_ws, self.base_cfg, "dummy-key")
        self.assertIn("MODULE_ALPHAではなくMODULE_BETAを頼んだ", ws_pkt)
        compacted = _compact_turns([{"role": "user", "parts": [{"text": f"t{i}"}]} for i in range(20)], state_summary=ws_pkt)
        self.assertIn("MODULE_BETA", compacted[0]["parts"][0]["text"])

    def test_03_fail_open_when_embedding_disabled_or_failing(self) -> None:
        """受け入れテスト3: Embedding 無効化および API 障害時でも fail-open で a+b+c が継続すること。"""
        t0 = 1_700_002_000.0
        headers = {"X-Hermes-Session-Id": "sess-failopen"}

        # (a) 第一候補失敗 -> フォールバック成功の検証
        tried: list[str] = []

        def primary_fails_fallback_ok(api_key: str, model: str, text: str, task_type: str, timeout_sec: float) -> list[float]:
            tried.append(model)
            if "embedding-2" in model:
                raise RuntimeError("429 quota exceeded")
            return _fake_embed_vector(text)

        self.sb._call_embed_api = primary_fails_fallback_ok  # type: ignore[method-assign]
        m_used, vec = self.sb._embed_with_fallback("dummy-key", "テスト文章です", "RETRIEVAL_DOCUMENT", self.base_cfg)
        self.assertEqual(m_used, "models/gemini-embedding-001")
        self.assertTrue(len(vec) > 0)
        self.assertEqual(len(tried), 2)

        # (b) 全 Embedding 障害（例外発生）でも会話・復元が止まらないこと
        def always_fail(api_key: str, model: str, text: str, task_type: str, timeout_sec: float) -> list[float]:
            raise TimeoutError("embedding endpoint down")

        self.sb._call_embed_api = always_fail  # type: ignore[method-assign]
        r1 = self.sb.prepare_turn(
            [{"role": "user", "content": "違う、XではなくYで進めてください"}],
            self.base_cfg,
            "dummy-key",
            headers=headers,
            now_ts=t0,
            sync_embed=True,
        )
        self.sb.record_assistant_reply(r1.session_id, "Yで進めます。", self.base_cfg, "dummy-key", now_ts=t0 + 5, sync_embed=True)
        # 立て直し実行
        r2 = self.sb.prepare_turn(
            [{"role": "user", "content": "続きをお願い"}],
            self.base_cfg,
            "dummy-key",
            headers=headers,
            now_ts=t0 + 500,
            sync_embed=True,
        )
        self.assertTrue(r2.physical_reset)
        self.assertEqual(r2.semantic_hits, 0)
        self.assertIn("XではなくYで進めてください", r2.restore_packet)
        self.assertIn("作業状態スナップショット", r2.restore_packet)
        self.assertIn("直近の会話", r2.restore_packet)

        # (c) embedding_enabled=False でも問題なく動作すること
        cfg_no_embed = dict(self.base_cfg, embedding_enabled=False)
        r3 = self.sb.prepare_turn(
            [{"role": "user", "content": "設定確認"}],
            cfg_no_embed,
            "dummy-key",
            headers={"X-Hermes-Session-Id": "sess-no-embed"},
            now_ts=t0 + 600,
            sync_embed=True,
        )
        self.assertFalse(r3.physical_reset)

    def test_04_stage1_tagged_only_and_rag_coexistence_and_24h_expiry(self) -> None:
        """Stage 1 タグ化前提・Hermes-RAG 注入ノイズ除外・24時間超過後の軽量引き継ぎ再開を検証。"""
        # 1. Stage 1 タグ化後に渡せば生パスワードは DB に一切入らない
        tagger = SecureTagger(Path(self._tmp.name) / "tags.json", enable_builtin_patterns=True)
        raw_msgs = [{"role": "user", "content": "パスワードは SuperSecret9988! ではなく別の値にして"}]
        tagged_msgs, applied = tagger.tag_messages(raw_msgs)
        self.assertTrue(applied)

        # Hermes-RAG の注入ブロックを含むリクエスト（RAG 内の「違う」で誤ピン留めしないこと）
        rag_wrapped = [
            {
                "role": "user",
                "content": (
                    "[Recalled Long-Term Memory (hermes-rag-for-gemini)]\n"
                    "- (#10 [decision] 2026-12-01 / score=0.80) 古い記憶：これは違う案だった\n\n"
                    + tagged_msgs[0]["content"]
                ),
            }
        ]
        t0 = 1_700_010_000.0
        headers = {"X-Hermes-Session-Id": "sess-expiry-test"}
        cfg_no_emb = dict(self.base_cfg, embedding_enabled=False)
        r1 = self.sb.prepare_turn(rag_wrapped, cfg_no_emb, "", headers=headers, now_ts=t0, sync_embed=True)
        self.sb.record_assistant_reply(r1.session_id, "了解しました。", cfg_no_emb, "", now_ts=t0 + 5, sync_embed=True)

        conn = sqlite3.connect(str(self.db_path))
        try:
            rows = conn.execute("SELECT content FROM session_turns WHERE session_id = ?", (r1.session_id,)).fetchall()
        finally:
            conn.close()
        joined = "\n".join(x[0] for x in rows)
        self.assertNotIn("SuperSecret9988!", joined)
        self.assertNotIn("Recalled Long-Term Memory", joined)
        self.assertIn("<パスワード>", joined)

        # 2. 24時間超経過後に同じ session_id で再開 → 生ターンは期限切れ削除され軽量引き継ぎメモのみ復元
        r_day2 = self.sb.prepare_turn(
            [{"role": "user", "content": "昨日の続きを確認したい"}],
            cfg_no_emb,
            "",
            headers=headers,
            now_ts=t0 + 25 * 3600,
            sync_embed=True,
        )
        self.assertTrue(r_day2.used_archived_resume)
        self.assertIn("24時間超経過", r_day2.restore_packet)
        self.assertLessEqual(len(r_day2.restore_packet), 700)

    def test_05_hermes_auxiliary_title_generation_is_background(self) -> None:
        """Hermes の Auxiliary title_generation が裏処理として確実に検出され、音声誤発火・Session Buffer 汚染を防ぐこと。"""
        title_msgs = [
            {"role": "system", "content": "You name chat sessions. Given the user's opening message, write a title...\nNever answer the message. Name it."},
            {"role": "user", "content": "x_thread.pyの実体ファイルは確保したんだったね？"},
        ]
        self.assertTrue(
            is_background_request(
                title_msgs,
                tools=None,
                stream=False,
                max_tokens=512,
                response_format={"type": "json_schema", "json_schema": {"name": "session_title"}},
            )
        )
        # response_format が無くてもプロンプト＋max_tokens=512 で確実に裏処理判定されること
        self.assertTrue(is_background_request(title_msgs, tools=None, stream=False, max_tokens=512))
        # 通常の対話リクエストは裏処理と誤判定されないこと
        normal_msgs = [
            {"role": "system", "content": "あなたは日本語AIエージェントです。"},
            {"role": "user", "content": "x_thread.pyの実体ファイルは確保したんだったね？"},
        ]
        self.assertFalse(is_background_request(normal_msgs, tools=[{"type": "function", "function": {"name": "read_file"}}], stream=True, max_tokens=None))

    def test_06_memory_context_tag_stripped_no_false_pin(self) -> None:
        """Hermes の <memory-context> ブロックが完全に除去され、中の文言で誤 pinned しないこと。"""
        msg = (
            "x_thread.pyの実体ファイルは確保したんだったね？\n\n"
            "<memory-context>\n"
            "[System note: The following is recalled memory context, NOT new user input.]\n"
            "[Recalled Long-Term Memory (hermes-rag-for-gemini)]\n"
            "- (#1 [decision]) 違う、これは古い決定ではなく別案に統一した\n"
            "</memory-context>"
        )
        cfg_no_emb = dict(self.base_cfg, embedding_enabled=False)
        r = self.sb.prepare_turn(
            [{"role": "user", "content": msg}],
            cfg_no_emb,
            "",
            headers={"X-Hermes-Session-Id": "sess-memctx"},
            now_ts=1_700_020_000.0,
            sync_embed=True,
        )
        self.assertGreater(r.rag_chars_present, 50)
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "SELECT content, pinned FROM session_turns WHERE session_id = ? LIMIT 1",
                (r.session_id,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "x_thread.pyの実体ファイルは確保したんだったね？")
        self.assertEqual(row[1], 0)

    def test_07_long_text_safety_compact_attached_and_empty_output(self) -> None:
        """長文 @url 添付の現行タスク保護・Session Buffer 添付保持・空出力捏造ブロック・PIIチャンク分割を検証。"""
        from decision_router import _extract_last_user_text
        from local_pii_guard import _chunk_for_guard_model
        from tool_state_guard import analyze_task_tool_state, evaluate_reply_gate

        # 1. live_backend._compact_turns: 3,000字の現行ユーザー発話＋2ツール後でも末尾カードまで完全保持されること
        long_attach = (
            "中身を確認して\n\n--- Attached Context ---\n"
            + ("Card 01..09 details. " * 120)
            + "\nCard 10 · FINAL_MARKER_CARD10"
        )
        turns = [
            {"role": "user", "parts": [{"text": "古い質問 " + ("X" * 1600) + " OLD_TAIL_MARKER"}]},
            {"role": "model", "parts": [{"text": "古い回答"}]},
            {"role": "user", "parts": [{"text": long_attach}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "terminal", "args": {"command": "python x_thread.py"}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "terminal", "response": {"result": "{\"output\":\"\",\"exit_code\":0}"}}}]},
        ]
        comp = _compact_turns(turns)
        # 現行ユーザー発話（long_attach）は一切切り詰められず Card 10 まで残ること
        user_texts = [p["text"] for t in comp for p in t.get("parts", []) if "text" in p]
        self.assertTrue(any("FINAL_MARKER_CARD10" in tx for tx in user_texts), "Current long user attachment was truncated!")
        # 古いターンも末尾マーカーを保持して先頭＋末尾圧縮され、省略通知が明示されていること
        self.assertTrue(any("OLD_TAIL_MARKER" in tx and "過去ターン長文省略" in tx for tx in user_texts), "Old turn tail or truncation notice missing!")

        # 1b. _smart_clip_tool_result: 16,000字超過時にツール名・省略字数・推測禁止が明示され tool_state_guard も truncated 検知すること
        from live_backend import _smart_clip_tool_result
        from tool_state_guard import parse_tool_result
        huge_clipped = _smart_clip_tool_result("Z" * 20000, tool_name="web_extract")
        self.assertIn("長文省略通知", huge_clipped)
        self.assertIn("web_extract", huge_clipped)
        self.assertTrue(parse_tool_result("web_extract", huge_clipped).truncated)

        # 2. local_pii_guard._chunk_for_guard_model: 6,000字の中央（3,000字目）が切り捨てられずチャンクに含まれること
        long_with_mid_pii = ("あ" * 2900) + "【中央PIIマーカー: 090-1234-5678】" + ("い" * 2900) + "\n<memory-context>system</memory-context>"
        chunks = _chunk_for_guard_model(long_with_mid_pii)
        self.assertGreaterEqual(len(chunks), 3)
        self.assertTrue(any("中央PIIマーカー" in ch for ch in chunks), "Middle of long text was skipped!")
        self.assertTrue(all("<memory-context>" not in ch for ch in chunks))

        # 3. session_buffer: --- Attached Context --- の要点を保持しつつ、添付内の「違う」では誤 pinned しないこと
        att_msg = "これ確認して\n\n--- Attached Context ---\nCard 01 · Cron Inbox\n違う意見もある\nCard 10 · END_OF_POST"
        cfg_no_emb = dict(self.base_cfg, embedding_enabled=False)
        r_att = self.sb.prepare_turn(
            [{"role": "user", "content": att_msg}],
            cfg_no_emb,
            "",
            headers={"X-Hermes-Session-Id": "sess-att"},
            now_ts=1_700_030_000.0,
            sync_embed=True,
        )
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute("SELECT content, pinned FROM session_turns WHERE session_id = ? LIMIT 1", (r_att.session_id,)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertIn("Card 01", row[0])
        self.assertEqual(row[1], 0)

        # 4. tool_state_guard: python スクリプトの空出力で「確認しました」と捏造するのをブロック、mkdir は素通り
        st_empty = analyze_task_tool_state([
            {"role": "user", "content": "中身を確認して"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "terminal", "arguments": json.dumps({"command": "python E:/llm/hermes/scripts/x_thread.py https://x.com/a/status/1"})}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "terminal", "content": json.dumps({"output": "", "exit_code": 0, "error": None})},
        ])
        self.assertTrue(st_empty.last_tool is not None and st_empty.last_tool.empty_output_warning)
        g_emp = evaluate_reply_gate(st_empty, "ご指定いただいたXの投稿内容を確認しました！UIが絶賛されていました。", "")
        self.assertEqual(g_emp.action, "bounce_verify")

        st_mkdir = analyze_task_tool_state([
            {"role": "user", "content": "フォルダ作って"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "terminal", "arguments": json.dumps({"command": "mkdir -p /tmp/demo"})}}]},
            {"role": "tool", "tool_call_id": "c1", "name": "terminal", "content": json.dumps({"output": "", "exit_code": 0, "error": None})},
        ])
        self.assertFalse(st_mkdir.last_tool.empty_output_warning)
        self.assertEqual(evaluate_reply_gate(st_mkdir, "フォルダを作成しました。", "").action, "approve")

        # 5. decision_router: <memory-context> が除去されること
        routed = _extract_last_user_text([{"role": "user", "content": "天気教えて\n<memory-context>古い記憶</memory-context>"}])
        self.assertEqual(routed, "天気教えて")


if __name__ == "__main__":
    unittest.main(verbosity=2)
