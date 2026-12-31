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


if __name__=='__main__': unittest.main()
