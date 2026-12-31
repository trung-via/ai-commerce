import unittest
from ai_commerce.scene_dub.scene_analysis import frame_span,timeline_observations,visibility_summary,blind_endings,retrieve_lessons


class SceneAnalysisTest(unittest.TestCase):
    def test_half_open_source_frames(self):
        self.assertEqual(frame_span(11000,3000),(264,336))
        with self.assertRaises(ValueError): frame_span(1,3000)

    def test_late_reveal(self):
        cuts=[dict(scene_id='lead',source='one',in_ms=0,duration_ms=7000),dict(scene_id='end',source='two',in_ms=11000,duration_ms=3000)]
        obs={'one':[dict(from_frame=0,to_frame=168,observation='closed',product_visible=False)],'two':[dict(from_frame=264,to_frame=336,observation='object',product_visible=True)]}
        v=visibility_summary(timeline_observations(cuts,obs))
        self.assertEqual(v['first_observed_visible_frame'],168)
        self.assertEqual(v['frames_from_first_to_end'],72)
        self.assertEqual(v['unknown_frames'],0)

    def test_missing_is_not_absent(self):
        t=dict(total_frames=3,observations=[dict(output_frames=[1,2],product_visible=True)])
        self.assertEqual(visibility_summary(t)['unknown_frames'],2)

    def test_conflict_is_unknown(self):
        t=dict(total_frames=2,observations=[dict(output_frames=[0,2],product_visible=True),dict(output_frames=[1,2],product_visible=False)])
        self.assertEqual(visibility_summary(t)['conflicting_frames'],1)
        self.assertEqual(visibility_summary(t)['unknown_frames'],1)

    def test_blind_ends_same_lead(self):
        card,key=blind_endings('abc','lead',dict(A='spoken',B='silent',C='no product'))
        self.assertEqual(set(key.values()),{'A','B','C'})
        self.assertEqual({c['lead'] for c in card.values()},{'lead'})
        self.assertEqual((card,key),blind_endings('abc','lead',dict(A='spoken',B='silent',C='no product')))

    def test_tag_retrieval(self):
        records=[dict(lesson_id='b',reaction='surprise',situations=['search']),dict(lesson_id='a',reaction='surprise',situations=['search']),dict(lesson_id='x',reaction='laugh',situations=['search'])]
        self.assertEqual([x['lesson_id'] for x in retrieve_lessons(records,'surprise','search')],['a','b'])



class SceneCutSuggestionsTest(unittest.TestCase):
    def test_exact_pts_not_rounded_pts_time(self):
        from ai_commerce.scene_dub.scene_analysis import parse_scene_cut_log
        log = "[Parsed_showinfo_2 @ abc] config in time_base: 1/12288, frame_rate: 24/1\n[Parsed_showinfo_2 @ abc] n: 0 pts: 156160 pts_time:12.708333 fmt:yuv420p\n"
        row, = parse_scene_cut_log(log)
        self.assertEqual(row["relative_pts"], 156160)
        self.assertEqual(row["relative_seconds"], "305/24")
        self.assertEqual(row["in_ms"], 12708)
        self.assertEqual(row["plan_frame"], 305)
        self.assertEqual(row["status"], "SUGGESTION_ONLY")

    def test_zero_candidates_not_error(self):
        from ai_commerce.scene_dub.scene_analysis import parse_scene_cut_log
        self.assertEqual(parse_scene_cut_log("[showinfo] config in time_base: 1/1000"), [])

    def test_malformed_pts_and_missing_timebase(self):
        from ai_commerce.scene_dub.scene_analysis import parse_scene_cut_log
        with self.assertRaises(ValueError): parse_scene_cut_log("[showinfo] n:0 pts: 24 pts_time:1")
        with self.assertRaises(ValueError): parse_scene_cut_log("[showinfo] config in time_base: 1/1000\n[showinfo] n: 0 pts: NOPTS pts_time:NOPTS")

    def test_scene_cut_reads_local_file_and_no_other_effect(self):
        from ai_commerce.scene_dub.scene_analysis import suggest_scene_cuts
        from unittest.mock import patch, Mock
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "test.mp4"
            file.write_bytes(b"local test double only")
            with patch("ai_commerce.scene_dub.scene_analysis.subprocess.run", return_value=Mock(stderr="[showinfo] config in time_base: 1/1000")) as run:
                result = suggest_scene_cuts(file)
                args = run.call_args.args[0]
                self.assertEqual(result["candidates"], [])
                self.assertEqual(args[args.index("-protocol_whitelist")+1], "file")
                self.assertEqual(args[-3:], ["-f", "null", "-"])
                self.assertEqual(args[args.index("-i")+1], str(file.resolve()))
                self.assertIn("gt(scene,0.1)", args[args.index("-vf")+1])
                self.assertTrue(run.call_args.kwargs["check"])
            with self.assertRaises(FileNotFoundError): suggest_scene_cuts(Path(tmp)/"missing.mp4")
            with self.assertRaises(ValueError): suggest_scene_cuts(file, 0)

    def test_lesson_is_explicit_retrieval_not_gate(self):
        from ai_commerce.scene_dub.scene_analysis import retrieve_lessons, SD04_LATE_REVEAL_LESSON
        result = retrieve_lessons([SD04_LATE_REVEAL_LESSON], "surprise", "search")
        self.assertEqual(result[0]["payoff"], "Dạ, có bãi đáp riêng!")
        self.assertEqual(result[0]["evidence"]["scope"], "RETROSPECTIVE_EDITORIAL_EXAMPLE_ONLY")
        self.assertEqual(retrieve_lessons([SD04_LATE_REVEAL_LESSON], "surprise", "unrelated"), [])

if __name__=='__main__': unittest.main()
