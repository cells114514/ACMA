import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image
from acma.p2_vision import messages
from acma.visuals import load,arguments


class AgentViewTests(unittest.TestCase):
    def test_model_view_can_map_back_to_original_without_changing_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);p=root/'runtime/p1-control/capture.png';p.parent.mkdir(parents=True)
            Image.new('RGB',(3200,2000),'blue').save(p)
            original=p.read_bytes()
            with patch('acma.control.ROOT',root):wire=messages('system',{},[str(p)])
            import json
            meta=json.loads(wire[1]['content'][0]['text'])['visual_view']
            self.assertEqual(meta['image_size'],[1280,800]);self.assertEqual(p.read_bytes(),original)
            view=load(root/'runtime/p1-control/views',meta['view_id'])
            mapped=arguments({'capture':'capture','view_id':meta['view_id'],'coordinate_space':'view_pixels','x':100,'y':100},view)
            self.assertEqual((mapped['x'],mapped['y']),(250,250))
            self.assertNotIn('image_path',meta)

    def test_flat_model_image_prefix_stays_stable_when_observation_changes(self):
        from acma.image_history import ImageHistory
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);folder=root/'runtime/p1-control';folder.mkdir(parents=True)
            a=folder/'a.png';b=folder/'b.png'
            Image.new('RGB',(80,60),'blue').save(a);Image.new('RGB',(80,60),'red').save(b)
            history=ImageHistory()
            with patch('acma.control.ROOT',root):
                first=messages('system',{'task_request':'same task','observation':'one'},[str(a)],history)[1]['content']
                second=messages('system',{'task_request':'same task','observation':'two'},[str(b)],history)[1]['content']
            self.assertEqual(first[:-1],second[:len(first)-1])
            self.assertEqual(len([x for x in second if x['type']=='image_url']),2)
