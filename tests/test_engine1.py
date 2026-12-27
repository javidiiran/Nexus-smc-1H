import unittest
from nexus.engine1 import (_closed_candles,_correlation,_rsi,_rsi_signal_pair,_macd,_dmi_adx,
                           _bollinger,_snapshot,_structure,_efficiency_ratio,_daily_trend_profile,
                           _classify_market_state,_sqzmom,_swing_trigger_15m,
                           _annotate_btc_smc_permission_on_assets)


def candles_from_closes(closes):
    return [{"time":i*3600000,"open":x-.2,"high":x+.6,"low":x-.6,"close":x,
             "volume":100+i} for i,x in enumerate(closes)]


class EngineOneTests(unittest.TestCase):

    def test_three_market_states_require_btc_confirmation(self):
        bull = {"status":"ok","direction":"bullish","trend_score":75,
                "adx14":30}
        bear = {"status":"ok","direction":"bearish","trend_score":-75,
                "adx14":30}
        bull4 = {"status":"ok","direction":"bullish"}
        bear4 = {"status":"ok","direction":"bearish"}
        self.assertEqual(_classify_market_state(65, 20, bull, bull4), "strong_bullish")
        self.assertEqual(_classify_market_state(20, 65, bear, bear4), "strong_bearish")
        self.assertEqual(_classify_market_state(65, 20, bear, bear4), "range")
        self.assertEqual(_classify_market_state(45, 35, bull, bull4), "range")

    def test_closed_candles_excludes_live_bar(self):
        now=1_800_000_000_000
        raw=[{"time":now-7_200_000,"open":"10","high":"12","low":"9","close":"11","volume":"5"},
             {"time":now-1_800_000,"open":"11","high":"13","low":"10","close":"12","volume":"6"}]
        rows=_closed_candles(raw,3600,now)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["close"],11.0)

    def test_correlation(self):
        self.assertAlmostEqual(_correlation(list(range(1,13)),[2*x for x in range(1,13)]),1.0)

    def test_rsi_bounds(self):
        self.assertEqual(_rsi([float(x) for x in range(30)]),100.0)
        self.assertEqual(_rsi([float(30-x) for x in range(30)]),0.0)

    def test_rsi_signal_pair_matches_chart_smma14_and_sma9(self):
        rising = [{"close": 100.0} for _ in range(25)] + [{"close": float(100+i)} for i in range(1, 6)]
        falling = [{"close": 100.0} for _ in range(25)] + [{"close": float(100-i)} for i in range(1, 6)]
        rsi_up, signal_up = _rsi_signal_pair(rising)
        rsi_down, signal_down = _rsi_signal_pair(falling)
        self.assertGreater(rsi_up, signal_up)
        self.assertLess(rsi_down, signal_down)

    def test_macd_available_after_warmup(self):
        m=_macd([100+i for i in range(80)])
        self.assertIsNotNone(m["histogram"])
        self.assertGreater(m["line"],0)

    def test_dmi_adx(self):
        c=candles_from_closes([100+i for i in range(80)])
        d=_dmi_adx(c)
        self.assertGreater(d["plus_di"],d["minus_di"])
        self.assertIsNotNone(d["adx"])

    def test_bollinger(self):
        b=_bollinger([100+i for i in range(30)])
        self.assertGreater(b["upper"],b["middle"])
        self.assertGreater(b["middle"],b["lower"])

    def test_structure(self):
        self.assertEqual(_structure(candles_from_closes([100+i for i in range(25)]))["state"],
                         "higher_highs_higher_lows")

    def test_confirmed_swing_metadata_includes_pivot_sequence(self):
        closes = [10, 9, 8, 9, 11, 10, 9, 10, 12, 11, 10, 11, 13, 12, 11, 12, 14, 13, 12, 13, 15, 14, 13, 14, 16, 15, 14, 15, 17, 16]
        rows = [{"time": i*3600000, "open": x, "high": x+0.2,
                 "low": x-0.2, "close": x, "volume": 100} for i, x in enumerate(closes)]
        swing = _structure(rows, n=20)["swing"]
        self.assertEqual(swing["pivot_confirmation_bars"], 2)
        self.assertIn("recent_pivot_sequence", swing)
        self.assertIn("structure_sequence_valid", swing)

    def test_sqzmom_produces_histogram_and_squeeze_state(self):
        rows = candles_from_closes([100 + i * 0.2 + (i % 5) * 0.1 for i in range(90)])
        result = _sqzmom(rows)
        self.assertIsNotNone(result["histogram"])
        self.assertIsNotNone(result["histogram_previous"])
        self.assertIn("squeeze_on", result)

    def test_15m_smc_break_confirms_after_counter_swing_pivot(self):
        rows = []
        values = [100.0 for _ in range(50)]
        values += [105, 107, 109, 108, 106, 104, 102, 100, 101, 102, 111]
        for i, close in enumerate(values):
            open_price = close - 0.2
            if i == len(values) - 2:
                open_price = close + 0.4
            if i == len(values) - 1:
                open_price = 108.0
            rows.append({
                "time": i * 900000, "open": open_price,
                "high": max(open_price, close) + 0.1,
                "low": min(open_price, close) - 0.1,
                "close": close, "volume": 200.0 if i == len(values)-1 else 100.0,
            })
        result = _swing_trigger_15m(rows, "bullish", 111.0)
        trigger = result["swing_trigger"]
        self.assertIn("smc_break", trigger)
        self.assertTrue(trigger["smc_break"]["confirmed"], trigger["smc_break"])
        self.assertEqual(trigger["smc_break"]["side"], "bullish")
        self.assertGreaterEqual(trigger["trigger_confirmation_count"], 1)

    def test_15m_smc_break_confirms_bearish_after_counter_swing_high(self):
        rows = []
        values = [100.0 for _ in range(50)]
        values += [95, 93, 91, 92, 94, 96, 98, 100, 99, 98, 89]
        for i, close in enumerate(values):
            open_price = close + 0.2
            if i == len(values) - 2:
                open_price = close - 0.4
            if i == len(values) - 1:
                open_price = 92.0
            rows.append({
                "time": i * 900000, "open": open_price,
                "high": max(open_price, close) + 0.1,
                "low": min(open_price, close) - 0.1,
                "close": close, "volume": 200.0 if i == len(values)-1 else 100.0,
            })
        result = _swing_trigger_15m(rows, "bearish", 89.0)
        trigger = result["swing_trigger"]
        self.assertTrue(trigger["smc_break"]["confirmed"], trigger["smc_break"])
        self.assertEqual(trigger["smc_break"]["side"], "bearish")
        self.assertIsNotNone(trigger["smc_break"]["order_block"])

    def test_15m_swing_trigger_uses_confirmed_counter_swing_and_momentum(self):
        closes = [100, 99, 98, 99, 101, 100, 99, 100, 102, 101, 100, 101,
                  103, 102, 101, 102, 104, 103, 102, 103, 105, 104, 103, 104,
                  106, 105, 104, 105, 107, 106, 105, 106, 108, 107, 106, 107,
                  109, 108, 107, 108, 110, 109, 108, 109, 111, 110, 109, 110,
                  112, 111, 110, 111, 113, 112, 111, 112, 114, 113, 112, 113, 114]
        rows = [{"time": i*900000, "open": x, "high": x+0.15, "low": x-0.15,
                 "close": x, "volume": 100+i} for i, x in enumerate(closes)]
        result = _swing_trigger_15m(rows, "bullish", 113.8)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["swing_trigger"]["qualified"])
        self.assertIn("momentum_confirmation_count", result["swing_trigger"])
        self.assertEqual(result["swing_trigger"]["pivot_confirmation_bars"], 2)

    def test_btc_smc_permission_never_overwrites_asset_model_b_trends(self):
        assets = {
            "PF_TESTUSD": {
                "timeframes": {
                    "1h": {"direction": "bullish", "stage": "developing"},
                    "4h": {"direction": "neutral", "stage": "range"},
                }
            }
        }
        _annotate_btc_smc_permission_on_assets(assets, "bearish")
        self.assertEqual(assets["PF_TESTUSD"]["timeframes"]["1h"]["direction"], "bullish")
        self.assertEqual(assets["PF_TESTUSD"]["timeframes"]["4h"]["direction"], "neutral")
        self.assertEqual(assets["PF_TESTUSD"]["btc_smc_permission_direction"], "bearish")

    def test_snapshot_has_two_timeframes_and_indicators(self):
        c1=candles_from_closes([100+i*.3 for i in range(90)])
        c4=candles_from_closes([100+i for i in range(80)])
        snap=_snapshot("PF_TESTUSD",c1,c4,[.001]*89,20.0,{"volumeQuote":"1000","fundingRate":"0.0001"})
        self.assertIn("1h",snap["timeframes"])
        self.assertIn("4h",snap["timeframes"])
        self.assertIn("dmi_adx14",snap["timeframes"]["1h"])
        self.assertEqual(snap["data_status"],"ok")
        self.assertEqual(snap["derivatives"]["funding_context"],"positive")
        self.assertEqual(len(snap["discovery_1h_candles"]), 90)
        self.assertEqual(snap["discovery_1h_candles"][-1]["close"], c1[-1]["close"])

    def test_daily_efficiency_ratio_rewards_smooth_trend(self):
        smooth=[100+i for i in range(20)]
        choppy=[100,104,99,105,100,106,101,107,102,108,103,109,104,110,105,111,106,112,107,113]
        self.assertGreater(_efficiency_ratio(smooth,14),_efficiency_ratio(choppy,14))

    def test_daily_profile_reports_adx_er_and_persistence(self):
        c=candles_from_closes([100+i*1.5 for i in range(40)])
        profile=_daily_trend_profile(c)
        self.assertEqual(profile["status"],"ok")
        self.assertEqual(profile["direction"],"bullish")
        self.assertIsNotNone(profile["adx14"])
        self.assertIsNotNone(profile["efficiency_ratio_14d"])
        self.assertIn("directional_consistency_7d",profile)

    def test_missing_data_record_is_still_possible(self):
        snap=_snapshot("PF_EMPTY",[],[],[],None,{})
        self.assertEqual(snap["symbol"],"PF_EMPTY")
        self.assertEqual(snap["data_status"],"candle_fetch_failed_or_empty")


if __name__=="__main__":
    unittest.main()
