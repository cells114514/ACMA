import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from acma.p2_metrics import interval_ms,stats,collect


class MetricsTests(unittest.TestCase):
    def test_duration_missing_and_clock_reversal_are_not_zero(self):
        self.assertEqual(interval_ms('2026-11-03T00:00:00+00:00','2026-11-03T00:00:01.250+00:00'),1250)
        self.assertIsNone(interval_ms(None,10));self.assertIsNone(interval_ms(10,9))

    def test_percentiles_include_failures_and_report_sample_count(self):
        result=stats([None,10,20,30])
        self.assertEqual(result['n'],3);self.assertEqual(result['p50_ms'],20)
        self.assertEqual(result['p95_ms'],29)

    def test_resume_event_slice_avoids_counting_previous_run(self):
        record={'id':'task','events':[{'kind':'decision','elapsed_seconds':99,'usage':{}},
            {'kind':'step_started','time':10},
            {'kind':'model_call_failed','elapsed_seconds':.25},
            {'kind':'run_finished','time':11,'state':'needs_review'}]}
        metrics=collect(record,None,event_start=1)
        self.assertEqual(len(metrics['model_calls']),1)
        self.assertEqual(metrics['model_calls'][0]['state'],'failed')
        self.assertEqual(metrics['steps'][0]['elapsed_ms'],1000)


if __name__=='__main__':unittest.main()
