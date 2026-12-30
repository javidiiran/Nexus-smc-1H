import base64
import gzip
import json
import unittest
from unittest.mock import Mock, patch
from datetime import datetime, timedelta, timezone

from telegram_controller import TelegramAPIError, clear_final_signal_archive, dispatch_listener_restart, handle_update, keyboard, main as poller_main, send_signal_archive_report, send_top10_candidates, send_entry_points_report, send_market_report, send_current_assets_report, send_asset_detail, send_engine2_filter_report, _load_matching_engine1_context, _fresh_engine2_handoff, github_read_json, trigger_full_scan
from main import build_engine1_report


class TelegramControllerTests(unittest.TestCase):
    def test_list_button_keeps_cached_candidates_after_btc_three_hour_window_expires(self):
        expired = {
            "direction": "bullish",
            "started_at": (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat(),
            "expires_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        }
        document = {"btc_gate": {"active": True, "direction": "bullish",
                                  "fatigue_allowed": True,
                                  "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
                                  "rsi_1h": {"status": "ok", "value": 62.0, "signal": 55.0, "allowed": True},
                                  "direction_window": expired},
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "selected_top_20": [{"candidate_id": "old", "symbol": "PF_OLDUSD", "direction": "bullish"}],
                    "active_candidates": [{"candidate_id": "old", "symbol": "PF_OLDUSD", "direction": "bullish"}],
                    "selected_count": 1}
        context = {"btc": {"regime_analysis": {"timeframes": {"1h": {"direction": "bullish"}}},
                            "smc_30m_latest_breakout": {"status": "ok", "direction": "bullish", "color": "green",
                                "event": {"direction": "bullish", "color": "green"}},
                            "smc_15m_latest_breakout": {"status": "ok", "direction": "bullish",
                                "event": {"direction": "bullish"}}}, "assets": {}}
        with (
            patch("telegram_controller.github_read_json", return_value=document),
            patch("telegram_controller._load_matching_engine1_context", return_value=context),
            patch("telegram_controller._load_engine1_snapshot", return_value={"generated_at": document["generated_at"]}),
            patch("telegram_controller.send_report") as send,
            patch("telegram_controller.send_asset_chart_photos") as charts,
        ):
            send_top10_candidates()
        self.assertIn("PF_OLDUSD", send.call_args.args[0])
        self.assertNotIn("پنجرهٔ سه‌ساعته", send.call_args.args[0])
        charts.assert_not_called()

    def test_manual_entry_report_does_not_require_model_b_1h_to_match_smc_permission(self):
        status = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "btc_gate": {"active": True, "direction": "bearish", "timeframe": "30m"},
            "market_context": {
                "btc": {"regime_analysis": {"timeframes": {
                    "1h": {"direction": "bullish", "trend_stage": "developing"},
                    "4h": {"direction": "bullish", "trend_stage": "middle"},
                }}}
            },
            "plans": [{"symbol": "PF_TESTUSD", "direction": "bearish"}],
            "candidate_count": 1,
        }
        with patch("telegram_controller.github_read_json", return_value=status), \
             patch("telegram_controller.send_report") as send, \
             patch("main.build_entry_report", return_value="ENTRY REPORT") as build_report:
            send_entry_points_report()
        build_report.assert_called_once()
        self.assertIn("ENTRY REPORT", send.call_args.args[0])
        self.assertNotIn("جهت یک‌ساعته BTC در snapshot با جهت نامزدها", send.call_args.args[0])

    def test_entry_button_keeps_cached_plans_after_btc_three_hour_window_expires(self):
        expired = {
            "direction": "bearish",
            "started_at": (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat(),
            "expires_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        }
        status = {"checked_at": datetime.now(timezone.utc).isoformat(),
                  "btc_gate": {"active": True, "direction": "bearish", "direction_window": expired},
                  "market_context": {"btc": {"regime_analysis": {"timeframes": {"1h": {"direction": "bearish"}}}}},
                  "plans": [{"symbol": "PF_OLDUSD", "direction": "bearish"}], "candidate_count": 1}
        with (
            patch("telegram_controller.github_read_json", return_value=status),
            patch("telegram_controller.send_report") as send,
            patch("main.build_entry_report", return_value="ENTRY REPORT") as build_report,
        ):
            send_entry_points_report()
        build_report.assert_called_once()
        self.assertIn("ENTRY REPORT", send.call_args.args[0])
        self.assertNotIn("پنجرهٔ سه‌ساعته", send.call_args.args[0])


    @patch("telegram_controller.send_asset_detail")
    @patch("telegram_controller.telegram")
    def test_asset_detail_button_dispatches_to_detail_and_chart_handler(self, tg, detail):
        update = {"callback_query": {"id": "q-detail", "data": "asset_detail|PF_TESTUSD",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        detail.assert_called_once_with("PF_TESTUSD")

    @patch("telegram_controller.telegram")
    @patch("telegram_controller.requests.post")
    @patch("nexus.telegram_charts.fetch_asset_charts")
    @patch("telegram_controller.send_report")
    @patch("telegram_controller.github_read_json")
    def test_asset_detail_sends_full_plan_and_chart_only_after_click(self, read_json, send, fetch_charts, post, tg):
        candidate = {"symbol": "PF_TESTUSD", "candidate_id": "candidate-1",
                     "direction": "bullish", "score": 80}
        engine2 = {"selected_top_20": [candidate]}
        status = {
            "plans": [{"symbol": "PF_TESTUSD", "direction": "bullish",
                       "status": "waiting_confirmation"}],
            "market_context": {"btc": {"daily_trend": {"direction": "bullish"}}},
            "btc_gate": {"active": True, "direction": "bullish"},
        }
        read_json.side_effect = [engine2, status]
        fetch_charts.return_value = ({"PF_TESTUSD": b"png"}, {})
        post.return_value = Mock(raise_for_status=Mock(return_value=None),
                                 json=Mock(return_value={"ok": True, "result": {}}))
        with patch("main.build_entry_report", return_value="FULL DETAIL"), \
             patch("telegram_controller.BOT_TOKEN", "token"), \
             patch("telegram_controller.CHAT_ID", "123"):
            send_asset_detail("PF_TESTUSD")
        self.assertIn("FULL DETAIL", send.call_args.args[0])
        fetch_charts.assert_called_once()
        post.assert_called_once()
        self.assertIn("نمودار درخواستی", post.call_args.kwargs["data"]["caption"])

    def test_every_report_keeps_filter_button_and_buttons_for_named_assets(self):
        from telegram_controller import _merge_report_controls
        report = "BTC | طلا XAUT | PF_TESTUSD در گزارش"
        markup = _merge_report_controls(report, include_menu=False, reply_markup=None)
        callbacks = [button["callback_data"] for row in markup["inline_keyboard"] for button in row]
        self.assertIn("engine2_filter_report", callbacks)
        self.assertIn("asset_detail|PF_XBTUSD", callbacks)
        self.assertIn("asset_detail|PF_XAUTUSD", callbacks)
        self.assertIn("asset_detail|PF_TESTUSD", callbacks)

    def test_keyboard_exposes_watchlist_scan_archive_and_clear_control(self):
        with patch("telegram_controller.GITHUB_TOKEN", ""):
            rows = keyboard()["inline_keyboard"]
        self.assertEqual([row[0]["callback_data"] for row in rows],
                         ["current_assets", "market_report", "show_top10", "engine2_filter_report", "entry_points", "full_scan", "signal_archive", "clear_signal_archive", "market_window_status"])
        self.assertIn("پنجره بسته", rows[-1][0]["text"])
    @patch("telegram_controller.telegram")
    @patch("telegram_controller.clear_final_signal_archive")
    def test_clear_archive_button_requires_explicit_confirmation(self, clear_archive, tg):
        update = {"callback_query": {"id": "q-clear", "data": "clear_signal_archive",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        clear_archive.assert_not_called()
        prompt = next(call.args[1] for call in tg.call_args_list
                      if call.args[0] == "sendMessage")
        self.assertIn("قابل بازگشت نیست", prompt["text"])
        self.assertEqual(prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                         "confirm_clear_signal_archive")

    @patch("telegram_controller.telegram")
    @patch("telegram_controller.clear_final_signal_archive", return_value=7)
    def test_confirm_clear_archive_clears_and_reports_removed_count(self, clear_archive, tg):
        update = {"callback_query": {"id": "q-confirm-clear", "data": "confirm_clear_signal_archive",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        clear_archive.assert_called_once_with()
        sent = [call.args[1].get("text", "") for call in tg.call_args_list
                if call.args[0] == "sendMessage"]
        self.assertTrue(any("تعداد سیگنال‌های حذف‌شده: 7" in value for value in sent))

    @patch("telegram_controller.requests.put")
    @patch("telegram_controller.requests.get")
    def test_clear_final_signal_archive_writes_empty_timestamped_archive(self, get, put):
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "sha": "old-blob",
            "content": base64.b64encode(json.dumps({"events": [{"signal_id": "old"}]}).encode()).decode(),
        }
        put.return_value.status_code = 200
        put.return_value.json.return_value = {"content": {"sha": "new-blob"}}
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch("telegram_controller.REPO", "owner/repo"):
            self.assertEqual(clear_final_signal_archive(), 1)
        self.assertEqual(put.call_count, 2)
        payload = put.call_args_list[0].kwargs["json"]
        self.assertEqual(payload["sha"], "old-blob")
        stored = json.loads(base64.b64decode(payload["content"]).decode())
        self.assertEqual(stored["events"], [])
        self.assertTrue(stored["cleared_at"])
        self.assertEqual(stored["schema_version"], "nexus.engine3.signals.v2")
        pending = json.loads(base64.b64decode(put.call_args_list[1].kwargs["json"]["content"]).decode())
        self.assertEqual(pending["events"], [])
        self.assertEqual(pending["schema_version"], "nexus.engine3.pending-deliveries.v1")

    @patch("telegram_controller.requests.put")
    @patch("telegram_controller.requests.get")
    def test_clear_final_signal_archive_counts_events_in_compressed_history(self, get, put):
        packed = gzip.compress(json.dumps({"events": [{"signal_id": "one"}, {"signal_id": "two"}]}).encode())
        wrapper = {"_nexus_storage_encoding": "gzip+base64", "data": base64.b64encode(packed).decode()}
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "sha": "compressed-blob",
            "content": base64.b64encode(json.dumps(wrapper).encode()).decode(),
        }
        put.return_value.status_code = 200
        put.return_value.json.return_value = {"content": {"sha": "empty-blob"}}
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch("telegram_controller.REPO", "owner/repo"):
            self.assertEqual(clear_final_signal_archive(), 2)

    @patch("telegram_controller.telegram")
    @patch("telegram_controller.trigger_full_scan")
    def test_full_scan_callback_dispatches_scan_and_confirms_start(self, dispatch, tg):
        update = {"callback_query": {"id": "q1", "data": "full_scan",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        dispatch.assert_called_once_with()
        sent = [call.args[1].get("text", "") for call in tg.call_args_list
                if call.args[0] == "sendMessage"]
        self.assertTrue(any("درخواست بازانتخاب کامل فهرست" in value for value in sent))
        confirmation = next(value for value in sent if "درخواست بازانتخاب کامل فهرست" in value)
        self.assertIn("مجوز زندهٔ BTC", confirmation)

    @patch("telegram_controller.requests.post")
    @patch("telegram_controller.github_read_json")
    def test_manual_full_reselection_dispatches_engine2_from_fresh_snapshot(self, read_json, post):
        read_json.return_value = {"generated_at": datetime.now(timezone.utc).isoformat()}
        post.return_value.status_code = 204
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch("telegram_controller.REPO", "owner/repo"):
            trigger_full_scan()
        self.assertIn("nexus-engine2.yml/dispatches", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"], {
            "ref": "main", "inputs": {"force_reselect": "true"}
        })

    @patch("telegram_controller.requests.post")
    @patch("telegram_controller.github_read_json")
    def test_manual_full_reselection_does_not_dispatch_or_clear_when_snapshot_is_stale(self, read_json, post):
        stale = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        read_json.return_value = {"generated_at": stale}
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch("telegram_controller.REPO", "owner/repo"):
            with self.assertRaisesRegex(RuntimeError, "snapshot موتور اول تازه نیست"):
                trigger_full_scan()
        post.assert_not_called()

    @patch("telegram_controller.telegram")
    def test_start_command_sends_menu(self, tg):
        update = {"message": {"text": "/start", "chat": {"id": 123}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        tg.assert_called_once()
        self.assertEqual(tg.call_args.args[0], "sendMessage")
        self.assertEqual(tg.call_args.args[1]["reply_markup"], keyboard())

    def test_market_window_button_color_uses_fresh_engine2_gate_and_fails_closed(self):
        import telegram_controller
        fresh = {"generated_at": datetime.now(timezone.utc).isoformat(),
                 "source_engine1_fresh": True,
                 "btc_gate": {"active": True, "direction": "bullish"}}
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), \
             patch("telegram_controller.github_read_json", return_value=fresh) as read:
            self.assertEqual(telegram_controller._market_window_button_state()[:2],
                             ("🟢", "پنجره باز | BUY مجاز"))
            read.assert_called_with("data/engine2_candidates.json")
        fresh["btc_gate"]["direction"] = "bearish"
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), \
             patch("telegram_controller.github_read_json", return_value=fresh):
            self.assertEqual(telegram_controller._market_window_button_state()[:2],
                             ("🔴", "پنجره باز | SELL مجاز"))
        fresh["btc_gate"]["active"] = False
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), \
             patch("telegram_controller.github_read_json", return_value=fresh):
            self.assertEqual(telegram_controller._market_window_button_state()[0], "⚪")
        fresh["btc_gate"]["active"] = True
        fresh["generated_at"] = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), \
             patch("telegram_controller.github_read_json", return_value=fresh):
            self.assertEqual(telegram_controller._market_window_button_state()[0], "⚪")
        fresh["generated_at"] = datetime.now(timezone.utc).isoformat()
        fresh["source_engine1_fresh"] = False
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), \
             patch("telegram_controller.github_read_json", return_value=fresh):
            self.assertEqual(telegram_controller._market_window_button_state()[0], "⚪")

    def test_closed_market_window_button_lists_all_causes_within_telegram_limit(self):
        import telegram_controller
        fresh = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source_engine1_fresh": True,
            "btc_gate": {
                "active": False,
                "direction": None,
                "rejection_reasons": [
                    "btc_30m_smc_breakout_unavailable",
                    "btc_15m_smc_breakout_missing_or_misaligned_with_30m",
                    "btc_hourly_fatigue_blocked_or_unknown",
                    "btc_hourly_rsi_signal_misaligned_or_unknown",
                ],
            },
        }
        with patch("telegram_controller.GITHUB_TOKEN", "token"), \
             patch.dict("os.environ", {"GITHUB_REPOSITORY": "owner/repo"}), \
             patch("telegram_controller.github_read_json", return_value=fresh):
            icon, label, explanation = telegram_controller._market_window_button_state()
        self.assertEqual(icon, "⚪")
        self.assertLessEqual(len(label), 64)
        self.assertIn("پنجره بسته", label)
        self.assertIn("شکست 30m", label)
        self.assertIn("شکست 15m", label)
        self.assertIn("خستگی 1h", label)
        self.assertIn("RSI 1h", label)
        self.assertIn("شکست معتبر SMC نیم‌ساعته", explanation)
        self.assertIn("پانزده‌دقیقه‌ای BTC", explanation)
        self.assertIn("خستگی یک‌ساعته", explanation)
        self.assertIn("RSI یک‌ساعته", explanation)

    @patch("telegram_controller.send_market_window_status")
    def test_market_window_button_opens_saved_status_report_without_scanning(self, report):
        update = {"callback_query": {"id": "q-window", "data": "market_window_status",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        report.assert_called_once_with()

    @patch("telegram_controller.send_current_assets_report")
    def test_current_assets_button_reads_cached_engine1_status_without_scanning(self, report):
        update = {"callback_query": {"id": "q-assets", "data": "current_assets",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        report.assert_called_once_with()

    @patch("telegram_controller.send_report")
    @patch("telegram_controller._load_engine1_snapshot")
    def test_current_assets_report_formats_saved_assets_and_tehran_timestamp(self, snapshot, send):
        snapshot.return_value = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "btc": {"daily_trend": {"direction": "bearish", "trend_stage": "middle"},
                    "timeframes": {"1h": {"direction": "bearish", "trend_stage": "middle",
                                          "momentum_pct": {"1bar": -0.8}}},
                    "technical_rating": {"ratings": {
                        "5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                        "1h": "BULLISH", "4h": "BEARISH", "1d": "BULLISH",
                    }},
                    "technical_macd": {"status": "ok", "timeframes": {
                        tf: {"macd": 2.0, "signal": 1.0, "direction": "BULLISH"}
                        for tf in ("5m", "15m", "30m", "1h", "4h", "1d")
                    }},
                    "smc_30m_latest_breakout": {"status": "ok", "event": {
                        "event_id": "btc-30m-1", "direction": "bullish",
                        "candle_time": int(datetime.now(timezone.utc).timestamp() * 1000),
                        "low": 90000, "high": 91000, "close": 91200,
                    }},
                    "smc_15m_latest_breakout": {"status": "no_valid_breakout", "event": None}},
            "assets": {
                "PF_XAUTUSD": {"daily_trend": {"direction": "bullish", "trend_stage": "early"},
                               "timeframes": {"1h": {"momentum_pct": {"1bar": 0.4}}},
                               "technical_rating": {}},
            },
            "leaders": [{
                "symbol": "PF_TESTUSD", "direction": "bullish", "score": 82.0,
                "daily_return_24h_pct": 4.2, "hourly": {"return_1h_pct": 1.1},
                "technical_rating": {"ratings": {"5m": "BULLISH"}},
            }],
        }
        send_current_assets_report()
        report = send.call_args.args[0]
        self.assertIn("گزارش وضعیت فعلی بیت‌کوین", report)
        self.assertIn("زمان ثبت آخرین چرخه", report)
        self.assertIn("PF_XBTUSD", report)
        self.assertNotIn("PF_XAUTUSD", report)
        self.assertNotIn("PF_TESTUSD", report)
        self.assertIn("بدون اسکن جدید", report)
        self.assertIn("آخرین شکست SMC نیم‌ساعته", report)
        self.assertIn("آخرین شکست SMC نیم‌ساعته", report)
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]", report)
        self.assertIn("MACD [5m,15m,30m,1h,4h,1d]", report)
        self.assertIn("btc-30m-1", report)

    @patch("telegram_controller.send_market_report")
    def test_market_report_button_reads_latest_engine1_snapshot(self, report):
        update = {"callback_query": {"id": "q-market", "data": "market_report",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        report.assert_called_once_with()

    @patch("telegram_controller.telegram")
    @patch("telegram_controller.trigger_full_scan")
    @patch("telegram_controller.send_top10_candidates")
    def test_top10_button_reads_cached_engine2_output_without_scanning_or_wait_message(
        self, latest, scan, tg
    ):
        update = {"callback_query": {"id": "q-top", "data": "show_top10",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        latest.assert_called_once_with()
        scan.assert_not_called()
        self.assertFalse(any(call.args[0] == "sendMessage" for call in tg.call_args_list))



    @patch("telegram_controller.github_get")
    def test_large_compressed_engine1_snapshot_uses_git_blob_fallback(self, github_get):
        document = {"generated_at": "2026-12-17T00:00:00+00:00",
                    "btc": {"daily_trend": {"direction": "bearish"}}}
        wrapper = {
            "_nexus_storage_encoding": "gzip+base64",
            "data": base64.b64encode(gzip.compress(
                json.dumps(document).encode("utf-8")
            )).decode("ascii"),
        }
        encoded = base64.b64encode(json.dumps(wrapper).encode("utf-8")).decode("ascii")
        github_get.side_effect = [
            {"sha": "large-blob-sha", "content": ""},
            {"encoding": "base64", "content": encoded},
        ]
        self.assertEqual(github_read_json("data/engine1_latest.json"), document)
        self.assertEqual(github_get.call_count, 2)
        self.assertIn("/git/blobs/large-blob-sha", github_get.call_args_list[1].args[0])

    def test_telegram_engine2_handoff_allows_small_clock_skew_only(self):
        now = datetime.now(timezone.utc)
        future = (now + timedelta(minutes=1)).isoformat()
        handoff = {
            "generated_at": future,
            "source_engine1_generated_at": future,
            "source_engine1_fresh": True,
        }
        self.assertTrue(_fresh_engine2_handoff(handoff))
        too_far = {**handoff, "generated_at": (now + timedelta(minutes=6)).isoformat()}
        self.assertFalse(_fresh_engine2_handoff(too_far))

    @patch("telegram_controller.github_get")
    def test_manual_report_loader_prefers_exact_embedded_engine1_context(self, github_get):
        stamp = datetime.now(timezone.utc).isoformat()
        context = {"generated_at": stamp, "btc": {"daily_trend": {"direction": "bearish"}},
                   "assets": {"PF_XAUTUSD": {"last_price": 2600}}}
        document = {"generated_at": stamp, "source_engine1_fresh": True, "source_engine1_generated_at": stamp,
                    "market_context": context}
        self.assertEqual(_load_matching_engine1_context(document), context)
        github_get.assert_not_called()

    @patch("telegram_controller.github_get")
    def test_manual_report_loader_decodes_compressed_engine1_snapshot(self, github_get):
        import base64
        import gzip
        import json
        stamp = datetime.now(timezone.utc).isoformat()
        context = {"generated_at": stamp, "btc": {"daily_trend": {"direction": "bullish"}}}
        compressed = base64.b64encode(gzip.compress(json.dumps(context).encode())).decode()
        stored = {"_nexus_storage_encoding": "gzip+base64", "data": compressed}
        github_get.return_value = {"content": base64.b64encode(json.dumps(stored).encode()).decode()}
        document = {"generated_at": stamp, "source_engine1_fresh": True, "source_engine1_generated_at": stamp}
        self.assertEqual(_load_matching_engine1_context(document), context)

    @patch("telegram_controller.send_report")
    @patch("telegram_controller.github_read_json")
    def test_engine2_filter_report_uses_current_admission_gates_and_level_diagnostics(self, read_json, send):
        read_json.return_value = {
            "generated_at": "2026-12-24T12:00:00+00:00",
            "btc_gate": {"active": True, "direction": "bullish"},
            "universe_count": 3, "eligible_count": 1, "selected_count": 1,
            "selection_diagnostics": {
                "rejection_counts": {
                    "no_recent_confirmed_base_pivot": 2,
                    "asset_hourly_rsi_signal_misaligned_or_unknown": 1,
                    "daily_trend_not_healthy_or_not_aligned": 1,
                    "pullback_base_or_initial_directional_response_not_confirmed": 1,
                },
                "support_box_count": 1, "resistance_box_count": 0,
                "support_resistance_box_1h_count": 1,
                "opportunity_quality_passed_count": 0,
                "opportunity_quality_rejected_count": 1,
                "selection_cap": 10, "persistent_quality_override_count": 1,
            },
            "per_asset": [
                {"symbol": "PF_A", "asset_gate": {"daily_trend_healthy": True,
                 "continuation_structure_1h": True, "rsi_1h": True, "fatigue_1h": True}},
                {"symbol": "PF_B", "asset_gate": {"daily_trend_healthy": False,
                 "continuation_structure_1h": False, "rsi_1h": True, "fatigue_1h": True}},
                {"symbol": "PF_C", "asset_gate": {"daily_trend_healthy": True,
                 "continuation_structure_1h": False, "rsi_1h": False, "fatigue_1h": False}},
            ],
        }
        send_engine2_filter_report()
        report = send.call_args.args[0]
        self.assertIn("روند روزانه سالم و هم‌جهت: عبور 2 | رد 1", report)
        self.assertIn("ساختار اصلاح، کف/سقف و شروع برگشت در 1H: عبور 1 | رد 2", report)
        self.assertIn("هم‌جهتی RSI یک‌ساعته با خط سیگنال: عبور 2 | رد 1", report)
        self.assertIn("معلوم و غیرمسدود بودن خستگی یک‌ساعته: عبور 2 | رد 1", report)
        self.assertIn("باکس حمایت شناسایی‌شده: 1", report)
        self.assertIn("باکس مقاومت شناسایی‌شده: 0", report)
        self.assertIn("شرط اجباری ورود به فهرست نیست", report)
        self.assertIn("عبور از شروط اجباری انتخاب پیش از رتبه‌بندی: 1", report)
        self.assertIn("کیفیت ساختاری (صرفاً تشخیصی، نه فیلتر حذف): 1", report)
        self.assertIn("نامزدهای حفظ‌شده با قاعده ماندگاری: 1", report)
        self.assertNotIn("SQZMOM", report)
        self.assertNotIn("فرصت ۱۲ساعته", report)
        read_json.assert_called_once_with("data/engine2_filter_report.json")

    @patch("telegram_controller.send_report")
    @patch("telegram_controller.github_read_json")
    def test_engine2_filter_report_explains_closed_btc_window_without_asset_scan(self, read_json, send):
        read_json.return_value = {
            "generated_at": "2026-12-24T12:00:00+00:00",
            "btc_gate": {"active": False, "rejection_reasons": ["btc_hourly_rsi_signal_misaligned_or_unknown"]},
            "per_asset": [], "selected_count": 0,
        }
        send_engine2_filter_report()
        report = send.call_args.args[0]
        self.assertIn("ارزیابی ارزها انجام نشده", report)
        self.assertIn("RSI یک‌ساعته BTC هنگام شکست در سمت مجاز سطح ۵۰ نیست", report)

    @patch("telegram_controller.send_asset_chart_photos")
    @patch("telegram_controller.send_report")
    @patch("telegram_controller.github_get")
    def test_top10_report_uses_latest_candidates_and_filters_opposite_direction(self, github_get, send, charts):
        import base64
        import json
        candidates = [
            {"candidate_id": f"candidate-{i}", "symbol": f"PF_COIN{i}USD",
             "direction": "bullish", "score": float(100-i), "rank": i+1,
             "hourly": {"return_1h_pct": 1.25}, "daily_return_24h_pct": 4.5,
             "technical_rating": {"5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                                  "1h": "BULLISH", "4h": "BULLISH", "1d": "BEARISH"}}
            for i in range(10)
        ]
        stamp = datetime.now(timezone.utc).isoformat()
        engine1 = {"generated_at": stamp,
                   "btc": {"symbol": "PF_XBTUSD", "last_price": 90000,
                           "daily_trend": {"direction": "bullish", "trend_stage": "developing", "return_24h_pct": 2.0},
                           "regime_analysis": {"status": "ok", "timeframes": {"1h": {
                               "status": "ok", "direction": "bullish", "stage": "early",
                           }}},
                           "smc_30m_latest_breakout": {"status": "ok", "direction": "bullish", "color": "green",
                               "event": {"direction": "bullish", "color": "green"}},
                           "smc_15m_latest_breakout": {"status": "ok", "direction": "bullish",
                               "event": {"direction": "bullish"}},
                           "timeframes": {"1h": {"trend_score": 70, "momentum_pct": {"1bar": 0.5}}},
                           "technical_rating": {"ratings": {tf: "BULLISH" for tf in ("5m","15m","30m","1h","4h","1d")}}},
                   "assets": {"PF_XAUTUSD": {"symbol": "PF_XAUTUSD", "last_price": 2600,
                           "daily_trend": {"direction": "bearish", "trend_stage": "persistent", "return_24h_pct": -0.5},
                           "timeframes": {"1h": {"trend_score": -65, "momentum_pct": {"1bar": -0.2}}},
                           "technical_rating": {"ratings": {tf: "BEARISH" for tf in ("5m","15m","30m","1h","4h","1d")}}}}}
        active_window = {
            "active": True, "direction": "bullish",
            "started_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2, minutes=50)).isoformat(),
        }
        engine2 = {"btc_gate": {"active": True, "direction": "bullish", "stage_fa": "ابتدای روند",
                                "fatigue_allowed": True,
                                "hourly_fatigue_guard": {"status": "healthy", "blocked": False},
                                "rsi_1h": {"status": "ok", "value": 62.0, "signal": 55.0, "allowed": True},
                                "direction_window": active_window},
                   "generated_at": stamp, "source_engine1_generated_at": stamp,
                   "source_engine1_fresh": True, "selected_count": 10,
                   "selected_top_20": candidates, "active_candidates": candidates}
        github_get.side_effect = [
            {"content": base64.b64encode(json.dumps(engine2).encode()).decode()},
            {"content": base64.b64encode(json.dumps(engine1).encode()).decode()},
            {"content": base64.b64encode(json.dumps(engine1).encode()).decode()},
        ]
        send_top10_candidates()
        report = send.call_args.args[0]
        self.assertEqual(sum("PF_COIN" in line for line in report.splitlines()), 10)
        self.assertNotIn("PF_OPPOSITEUSD", report)
        self.assertIn("🟢 PF_COIN0USD | امتیاز: 100.0 | خستگی ۱H: نامشخص | رشد روزانه: +4.50% | رشد ساعتی: +1.25%", report)
        self.assertEqual(report.count("امتیاز:"), 10)
        self.assertIn("🟢🔴🟡🟢🟢🔴", report)
        self.assertIn("رشد روزانه: +4.50% | رشد ساعتی: +1.25%", report)
        self.assertIn("روند یک‌ساعته BTC: صعودی | مرحله: ابتدای روند", report)
        self.assertIn("🟢 PF_XBTUSD | خستگی ۱H: نامشخص | رشد روزانه: +2.00% | رشد ساعتی: +0.50%", report)
        self.assertIn("🔴 PF_XAUTUSD | خستگی ۱H: نامشخص | رشد روزانه: -0.50% | رشد ساعتی: -0.20%", report)
        self.assertLess(report.index("روند یک‌ساعته BTC:"), report.index("🟢 PF_XBTUSD"))
        self.assertLess(report.index("🟢 PF_XBTUSD"), report.index("🔴 PF_XAUTUSD"))
        self.assertLess(report.index("🔴 PF_XAUTUSD"), report.index("🟢 PF_COIN0USD"))
        self.assertIn("Technical Rating ALL [5m,15m,30m,1h,4h,1d]: 🟢🔴🟡🟢🟢🔴", report)
        self.assertNotIn("5m=صعودی", report)
        coin_line = next(line for line in report.splitlines() if "🟢 PF_COIN9USD" in line)
        self.assertTrue(coin_line.index("🟢 PF_COIN9USD") < coin_line.index("Technical Rating ALL"))
        self.assertIn("\n", report)
        report_controls = send.call_args.kwargs["reply_markup"]["inline_keyboard"]
        report_callbacks = [row[0]["callback_data"] for row in report_controls]
        self.assertIn("asset_detail|PF_XAUTUSD", report_callbacks)
        self.assertIn("asset_detail|PF_COIN0USD", report_callbacks)
        self.assertEqual(
            report_controls[-len(keyboard()["inline_keyboard"]):],
            keyboard()["inline_keyboard"],
        )
        # List reports keep the per-coin buttons; charts are reserved for signal/detail messages.
        charts.assert_not_called()

    @patch("telegram_controller.telegram")
    @patch("telegram_controller.trigger_full_scan")
    @patch("telegram_controller.send_entry_points_report")
    def test_entry_points_button_reads_cached_engine2_signal_output_without_scanning_or_wait_message(
        self, latest, scan, tg
    ):
        update = {"callback_query": {"id": "q-entry", "data": "entry_points",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        latest.assert_called_once_with()
        scan.assert_not_called()
        self.assertFalse(any(call.args[0] == "sendMessage" for call in tg.call_args_list))

    @patch("telegram_controller.send_asset_chart_photos")
    @patch("telegram_controller.send_report")
    @patch("main.build_entry_report", return_value="ENTRY REPORT")
    @patch("telegram_controller.github_get")
    def test_manual_entry_report_uses_the_latest_engine2_signal_snapshot_without_recomputing(
        self, github_get, build_report, send, charts
    ):
        import base64
        import json
        stamp = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
        plans = [
            {"candidate_id": f"candidate-{i}", "symbol": f"PF_COIN{i}USD", "direction": "bullish", "side": "long",
             "score": 90-i, "rank": i+1, "status": "waiting_confirmation",
             "entry": 100.0, "entry_zone": {"low": 99.0, "high": 101.0},
             "stop_loss": 98.0, "targets": {"tp1": 102.0},
             "technical_rating": {"5m": "BULLISH", "15m": "BULLISH",
                 "30m": "NEUTRAL", "1h": "BULLISH", "4h": "BULLISH", "1d": "BULLISH"},
             "hourly": {"return_1h_pct": 1.0}, "daily_return_24h_pct": 5.0,
             "live_price": 101.0, "live_price_inside_entry_zone": True}
            for i in range(10)
        ]
        status = {
            "schema_version": "nexus.engine3.status.v1",
            "checked_at": stamp, "source_engine2_generated_at": stamp,
            "source_engine1_generated_at": stamp,
            "candidate_count": 10, "setup_ready_count": 0,
            "waiting_confirmation_count": 10, "btc_gate": {
                "active": True, "direction": "bullish",
                "direction_window": {
                    "active": True, "direction": "bullish",
                    "started_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
                    "expires_at": (datetime.now(timezone.utc) + timedelta(hours=2, minutes=50)).isoformat(),
                },
            },
            "market_context": {
                "btc": {"daily_trend": {"direction": "bullish", "trend_stage": "developing"},
                        "regime_analysis": {"timeframes": {"1h": {"direction": "bullish"}}}},
                "assets": {"PF_XAUTUSD": {"daily_trend": {"direction": "bearish", "trend_stage": "persistent"}}},
            },
            "plans": plans,
        }
        engine2_candidates = [
            {"candidate_id": plan["candidate_id"], "symbol": plan["symbol"], "direction": plan["direction"]}
            for plan in plans
        ]
        engine2 = {
            "generated_at": (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
            "source_engine1_generated_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            "source_engine1_fresh": False,
            "btc_gate": {"active": True, "direction": "bullish"},
            "selected_count": 10,
            "selected_top_10": engine2_candidates, "selected_top_10": engine2_candidates, "selected_top_20": engine2_candidates,
            "active_candidates": engine2_candidates,
        }
        latest_engine1 = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "btc": {"daily_trend": {"direction": "bullish"}},
        }
        github_get.side_effect = [
            {"content": base64.b64encode(json.dumps(status).encode()).decode()},
            {"content": base64.b64encode(json.dumps(engine2).encode()).decode()},
            {"content": base64.b64encode(json.dumps(latest_engine1).encode()).decode()},
        ]
        send_entry_points_report()
        result = build_report.call_args.args[0]
        self.assertEqual(len(result["plans"]), 10)
        self.assertEqual(result["plans"][0]["symbol"], "PF_COIN0USD")
        self.assertEqual(result["planned_level_count"], 10)
        self.assertEqual(result["structural_target_count"], 10)
        self.assertEqual(result["fully_planned_count"], 10)
        self.assertEqual(build_report.call_args.kwargs["market_context"]["btc"]["daily_trend"]["direction"], "bullish")
        self.assertIn("همان خروجی ۱۰تایی موتور دوم", send.call_args.args[0])
        self.assertIn("منبع موتور اول/دوم قدیمی است", send.call_args.args[0])
        self.assertIn("موتور دوم هنوز آخرین handoff موتور دوم را پردازش نکرده است", send.call_args.args[0])
        self.assertIn("موتور دوم هنوز آخرین snapshot موتور اول را مصرف نکرده است", send.call_args.args[0])
        self.assertEqual(github_get.call_count, 3)
        report_callbacks = [row[0]["callback_data"] for row in send.call_args.kwargs["reply_markup"]["inline_keyboard"]]
        self.assertIn("asset_detail|PF_XAUTUSD", report_callbacks)
        self.assertIn("asset_detail|PF_COIN0USD", report_callbacks)
        chart_callbacks = [row[0]["callback_data"] for row in charts.call_args.kwargs["reply_markup"]["inline_keyboard"]]
        self.assertEqual(chart_callbacks, [row[0]["callback_data"] for row in keyboard()["inline_keyboard"]])

    @patch("telegram_controller.telegram")
    @patch("telegram_controller.send_signal_archive_report")
    def test_signal_archive_callback_sends_engine2_signal_signal_history(self, manual, tg):
        update = {"callback_query": {"id": "q-manual", "data": "signal_archive",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        manual.assert_called_once_with()

    @patch("telegram_controller.send_report")
    @patch("telegram_controller.github_get")
    def test_manual_final_signal_archive_reports_every_saved_event(self, github_get, send):
        import base64
        import json
        events = [
            {"symbol": f"PF_SIGNAL{i}USD", "direction": "bullish",
             "signal_at": f"2026-12-15T{i % 24:02d}:00:00+00:00",
             "signal_price": 100 + i, "price_after_1h": 101 + i,
             "price_after_6h": 106 + i, "price_after_12h": 112 + i,
             "price_after_24h": 124 + i, "live_price": 100 + i,
             "entry_price": 99 + i, "stop_loss": 95 + i,
             "setup_stop_loss_6h": 95 + i, "setup_take_profit_24h": 110 + i,
             "entry_zone": None,
             "planned_entry": 99 + i,
             "planned_entry_zone": {"low": 98.9 + i, "high": 99.1 + i},
             "volume_ratio_5m": 1.4, "volume_confirmation_floor": 0.75,
             "volume_ratio_15m": 1.8, "volume_participation_15m_confirmed": True,
             "five_minute_volume_confirmed": False, "entry_setup_confirmed": True,
             "risk_reward": {"tp1": 1.5}, "nearest_target_reward_risk": 1.5,
             "targets": {"tp1": 105 + i}, "delivery_status": "delivered",
             "technical_rating": {"5m": "BULLISH", "15m": "BEARISH", "30m": "NEUTRAL",
                                  "1h": "BULLISH", "4h": "BULLISH", "1d": "BEARISH"}}
            for i in range(45)
        ]
        events[1]["direction"] = "bearish"
        events[1]["price_after_24h"] = 90
        events[2]["direction"] = "bearish"
        events[2]["price_after_24h"] = 110
        events[6]["asset_1h_log_regression_midline"] = {"candle_position": "below"}
        events[6]["daily_directional_top_10"] = True
        events[7]["direction"] = "bearish"
        events[7]["asset_1h_log_regression_midline"] = {"candle_position": "above"}
        events[7]["daily_directional_top_10"] = True
        events[8]["direction"] = "bearish"
        events[8]["asset_1h_log_regression_midline"] = {"candle_position": "below"}
        events[8]["daily_directional_top_10"] = False
        events[0]["setup_first_touch"] = "tp"
        events[1]["setup_first_touch"] = "sl"
        events[2]["setup_first_touch"] = "ambiguous_same_1m_candle"
        events[3]["setup_first_touch"] = "tp_after_history_gap"
        events[4]["setup_first_touch"] = "sl_after_history_gap"
        events[5]["setup_tracking_history_gap"] = True
        events[0].pop("volume_participation_15m_confirmed")
        events[0]["15m_trigger"] = {"checks": {"volume_participation": True}}
        github_get.return_value = {"content": base64.b64encode(
            json.dumps({"events": events}).encode()
        ).decode()}
        send_signal_archive_report()
        report = send.call_args.args[0]
        for i in range(45):
            self.assertIn(f"PF_SIGNAL{i}USD", report)
        self.assertIn("🟢 PF_SIGNAL0USD | صدور: 100", report)
        self.assertIn("🟢🟢🟣 PF_SIGNAL6USD | صدور: 106", report)
        self.assertIn("🔴🔴🟣 PF_SIGNAL7USD | صدور: 107", report)
        self.assertIn("🔴 PF_SIGNAL8USD | صدور: 108", report)
        self.assertNotIn("🟣 PF_SIGNAL8USD", report)
        self.assertIn("۱ساعت: 101", report)
        self.assertIn("۶ساعت: 106", report)
        self.assertIn("۱۲ساعت: 112", report)
        self.assertIn("۲۴ساعت: 🟩 124 (+24.00%)", report)
        self.assertIn("۲۴ساعت: 🟩 90 (-10.89%)", report)
        self.assertIn("اولین برخورد: 🟩 TP (حد سود زودتر لمس شد)", report)
        self.assertIn("اولین برخورد: 🟥 SL (حد ضرر زودتر لمس شد)", report)
        self.assertIn("اولین برخورد: ⚠️ هر دو حد در یک کندل یک‌دقیقه‌ای؛ ترتیب دقیق نامشخص", report)
        self.assertIn("اولین برخورد: 🟩 TP لمس شد؛ ترتیب قبل از شروع پایش نامشخص", report)
        self.assertIn("اولین برخورد: 🟥 SL لمس شد؛ ترتیب قبل از شروع پایش نامشخص", report)
        self.assertIn("اولین برخورد: ⏳ در حال پایش؛ سابقه پیش از شروع این قابلیت کامل نیست", report)
        self.assertIn("۲۴ساعت: 🟥 110 (+7.84%)", report)
        self.assertNotIn("تعداد سیگنال", report)
        self.assertNotIn("محدوده مرجع", report)
        self.assertNotIn("حجم 5M", report)
        self.assertNotIn("RR:", report)
        self.assertNotIn("وضعیت ستاپ", report)
        self.assertNotIn("BTC", report)

    @patch("telegram_controller.dispatch_listener_restart")
    @patch("telegram_controller.time.sleep")
    @patch("telegram_controller.telegram", side_effect=[
        True,
        True,
        __import__("requests").ConnectionError("temporary connection reset"),
        [],
        [],
    ])
    def test_poller_retries_transient_telegram_network_error(self, tg, sleep, dispatch):
        with patch("telegram_controller.BOT_TOKEN", "token"), \
             patch("telegram_controller.CHAT_ID", "123"), \
             patch("telegram_controller.GITHUB_TOKEN", "gh"), \
             patch("telegram_controller._market_window_button_state", return_value=("⚪", "پنجره بسته | وضعیت نامشخص", "")), \
             patch("telegram_controller.POLL_WINDOW_SECONDS", 270), \
             patch("telegram_controller.time.monotonic", side_effect=lambda: 0 if tg.call_count < 4 else 351):
            poller_main()
        self.assertEqual(tg.call_count, 5)
        self.assertEqual(tg.call_args_list[0].args[0], "deleteWebhook")
        self.assertEqual(tg.call_args_list[1].args[0], "sendMessage")
        self.assertEqual(tg.call_args_list[1].args[1]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"], "market_window_status")
        self.assertEqual(tg.call_args_list[-1].args[1]["timeout"], 0)
        sleep.assert_called_once()
        dispatch.assert_called_once()

    def test_engine1_report_is_readable_multiline_summary(self):
        report = build_engine1_report({
            "generated_at": "2026-12-14T00:00:00Z",
            "market": {"perpetual_universe_count": 100, "regime": "mixed_or_range"},
            "btc": {"timeframes": {"1h": {"direction": "bullish", "trend_score": 50}},
                    "daily_trend": {"direction": "bullish", "trend_stage": "developing"}},
            "leaders": [{"symbol": "BTC", "relative_strength_vs_btc": {"momentum_24h_difference_pct": 0.0}}],
        })
        self.assertIn("موتور اول: گزارش", report)
        self.assertIn("\n", report)
        self.assertIn("BTC", report)

    @patch("telegram_controller.telegram")
    @patch("telegram_controller.send_entry_points_report")
    def test_manual_entry_report_callback_is_no_longer_exposed(self, latest, tg):
        update = {"callback_query": {"id": "q2", "data": "entry_report",
                  "message": {"chat": {"id": 123}}}}
        with patch("telegram_controller.CHAT_ID", "123"):
            self.assertTrue(handle_update(update))
        latest.assert_not_called()
        sent = [call.args[1].get("text", "") for call in tg.call_args_list
                if call.args[0] == "sendMessage"]
        self.assertTrue(any("فرمان ناشناخته" in value for value in sent))

    @patch("telegram_controller.dispatch_listener_restart")
    @patch("telegram_controller.telegram", side_effect=[
        True,
        True,
        [{"update_id": 10, "message": {"text": "/menu", "chat": {"id": 123}}}],
        [{"update_id": 11, "message": {"text": "/menu", "chat": {"id": 123}}}],
        [],
        [],
    ])
    @patch("telegram_controller.handle_update", return_value=True)
    def test_poller_drains_new_batches_without_discarding_updates(self, handle, tg, dispatch):
        with patch("telegram_controller.BOT_TOKEN", "token"), \
             patch("telegram_controller.CHAT_ID", "123"), \
             patch("telegram_controller.GITHUB_TOKEN", "gh"), \
             patch("telegram_controller._market_window_button_state", return_value=("⚪", "پنجره بسته | وضعیت نامشخص", "")), \
             patch("telegram_controller.POLL_WINDOW_SECONDS", 270), \
             patch("telegram_controller.time.monotonic", side_effect=lambda: 0 if tg.call_count < 5 else 351):
            poller_main()
        self.assertEqual(handle.call_count, 2)
        update_calls = [call for call in tg.call_args_list if call.args[0] == "getUpdates"]
        self.assertEqual([call.args[1]["offset"] for call in update_calls], [0, 11, 12, 12])
        self.assertEqual([call.args[1]["timeout"] for call in update_calls], [15, 15, 15, 0])
        self.assertEqual(tg.call_args_list[0].args[0], "deleteWebhook")
        self.assertEqual(tg.call_args_list[1].args[0], "sendMessage")
        self.assertEqual(tg.call_args_list[1].args[1]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"], "market_window_status")
        dispatch.assert_called_once()


    @patch("telegram_controller.dispatch_listener_restart")
    @patch("telegram_controller.time.sleep")
    @patch("telegram_controller.telegram", side_effect=[
        True,
        True,
        TelegramAPIError("getUpdates", 409, "Conflict: terminated by other getUpdates request"),
        [],
        [],
    ])
    def test_poller_recovers_from_telegram_duplicate_polling_conflict(self, tg, sleep, dispatch):
        with patch("telegram_controller.BOT_TOKEN", "token"), \
             patch("telegram_controller.CHAT_ID", "123"), \
             patch("telegram_controller.GITHUB_TOKEN", "gh"), \
             patch("telegram_controller._market_window_button_state", return_value=("⚪", "پنجره بسته | وضعیت نامشخص", "")), \
             patch("telegram_controller.POLL_WINDOW_SECONDS", 270), \
             patch("telegram_controller.time.monotonic", side_effect=lambda: 0 if tg.call_count < 4 else 351):
            poller_main()
        self.assertEqual(tg.call_count, 5)
        self.assertEqual(tg.call_args_list[1].args[0], "sendMessage")
        self.assertEqual(tg.call_args_list[2].args[0], "getUpdates")
        sleep.assert_called_once_with(5)
        dispatch.assert_called_once()

    @patch("telegram_controller.requests.post")
    def test_telegram_api_200_conflict_is_preserved_as_typed_error(self, post):
        response = Mock()
        response.status_code = 200
        response.json.return_value = {
            "ok": False, "error_code": 409,
            "description": "Conflict: terminated by other getUpdates request",
        }
        response.raise_for_status.return_value = None
        post.return_value = response
        with patch("telegram_controller.BOT_TOKEN", "token"):
            with self.assertRaises(TelegramAPIError) as caught:
                from telegram_controller import telegram
                telegram("getUpdates", {"offset": 0, "timeout": 15})
        self.assertEqual(caught.exception.error_code, 409)
        self.assertEqual(caught.exception.method, "getUpdates")

    @patch("telegram_controller.requests.post")
    def test_listener_successor_dispatches_with_actions_api(self, post):
        post.return_value = Mock(status_code=204)
        with patch("telegram_controller.GITHUB_TOKEN", "gh"), \
             patch("telegram_controller.REPO", "owner/repo"):
            dispatch_listener_restart()
        self.assertIn("/actions/workflows/nexus-futures.yml/dispatches", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"], {"ref": "main"})

    @patch("telegram_controller.send_report")
    @patch("nexus.telegram_charts.fetch_asset_charts")
    def test_report_chart_controls_never_generate_or_send_automatic_images(self, fetch_charts, send_report):
        from telegram_controller import send_asset_chart_photos
        with patch("telegram_controller.BOT_TOKEN", "token"), patch("telegram_controller.CHAT_ID", "123"):
            send_asset_chart_photos(["PF_XBTUSD", "PF_XAUTUSD", "PF_TESTUSD"], "گزارش آزمون")
        fetch_charts.assert_not_called()
        send_report.assert_called_once()
        markup = send_report.call_args.kwargs["reply_markup"]
        callbacks = [row[0]["callback_data"] for row in markup["inline_keyboard"]]
        self.assertEqual(callbacks[:3], [
            "asset_detail|PF_XBTUSD", "asset_detail|PF_XAUTUSD", "asset_detail|PF_TESTUSD",
        ])
        self.assertTrue(all("ارز" in row[0]["text"] for row in markup["inline_keyboard"][:3]))
        self.assertIn("هیچ تصویری به‌صورت خودکار ارسال نمی‌شود", send_report.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
