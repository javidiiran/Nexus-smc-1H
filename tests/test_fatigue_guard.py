import math
import unittest
from nexus.fatigue_guard import evaluate_hourly_fatigue

def candles_from_closes(closes):
    rows=[]
    for i, close in enumerate(closes):
        previous=closes[i-1] if i else close
        rows.append({"time":i*3_600_000,"open":previous,"high":max(previous,close)+0.2,"low":min(previous,close)-0.2,"close":close,"volume":1000.0})
    return rows

class HourlyFatigueGuardTests(unittest.TestCase):
    def test_healthy_trend_is_not_blocked_by_extension_or_macd_alone(self):
        result=evaluate_hourly_fatigue(candles_from_closes([100+i*0.5 for i in range(100)]),"bullish")
        self.assertFalse(result["blocked"]); self.assertEqual(result["evidence_group_count"],1)
    def test_reversal_vote_without_score_60_is_diagnostic_only(self):
        closes=[100+i*0.45 for i in range(80)]+[135.55,136.0,136.2,136.1,135.6,134.9,134.2,133.7,133.1,132.7,132.1,131.8,131.5,131.2,130.9,130.6,130.3,130.0,129.7,129.4]
        result=evaluate_hourly_fatigue(candles_from_closes(closes),"bullish")
        self.assertTrue(result["reversal_confirmed"])
        self.assertEqual(result["score"],57)
        self.assertFalse(result["blocked"])

    def test_convergent_bullish_top_rejection_is_blocked(self):
        closes=[100+i*0.4 for i in range(100)]
        rows=candles_from_closes(closes)
        last=closes[-1]
        additions=[
            {"open":last,"high":last+0.3,"low":last-0.2,"close":last+0.1,"volume":1000.0},
            {"open":last+0.1,"high":last+0.4,"low":last-0.1,"close":last+0.2,"volume":1000.0},
            {"open":last+0.2,"high":last+0.6,"low":last-0.2,"close":last+0.05,"volume":1000.0},
            {"open":last+0.25,"high":last+0.65,"low":last-0.15,"close":last+0.15,"volume":1000.0},
        ]
        for row in additions:
            rows.append({"time":len(rows)*3_600_000,**row})
        result=evaluate_hourly_fatigue(rows,"bullish")
        self.assertGreaterEqual(result["score"],60)
        self.assertGreaterEqual(result["evidence_group_count"],2)
        self.assertTrue(result["blocked"])
    def test_smooth_trend_with_small_noise_is_not_blocked(self):
        result=evaluate_hourly_fatigue(candles_from_closes([100+i*0.3+math.sin(i/2)*0.1 for i in range(100)]),"bullish")
        self.assertFalse(result["blocked"])
    def test_bearish_guard_is_directional(self):
        result=evaluate_hourly_fatigue(candles_from_closes([200-i*0.5 for i in range(100)]),"bearish")
        self.assertFalse(result["blocked"])
    def test_bullish_fatigue_uses_upper_wick_rejection(self):
        closes=[100+i*0.4 for i in range(100)]
        rows=candles_from_closes(closes)
        previous=closes[-2]
        rows[-1].update({"open":previous+0.1,"high":previous+0.3,"low":previous-0.05,"close":previous+0.05})
        result=evaluate_hourly_fatigue(rows,"bullish")
        self.assertEqual(result["components"]["extreme_rejection"],20)

    def test_bearish_fatigue_uses_lower_wick_rejection(self):
        closes=[200-i*0.4 for i in range(100)]
        rows=candles_from_closes(closes)
        previous=closes[-2]
        rows[-1].update({"open":previous-0.1,"high":previous+0.05,"low":previous-0.3,"close":previous-0.05})
        result=evaluate_hourly_fatigue(rows,"bearish")
        self.assertEqual(result["components"]["extreme_rejection"],20)

    def test_missing_history_returns_unknown(self):
        result=evaluate_hourly_fatigue(candles_from_closes([100+i for i in range(30)]),"bullish")
        self.assertEqual(result["status"],"unknown"); self.assertIsNone(result["score"])
    def test_invalid_direction_returns_unknown(self):
        result=evaluate_hourly_fatigue(candles_from_closes([100+i*0.1 for i in range(80)]),"neutral")
        self.assertEqual(result["status"],"unknown")

if __name__=="__main__": unittest.main()
